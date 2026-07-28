import Foundation
import EventKit

extension Notification.Name {
    static let fgMacosPimPermissionsChanged = Notification.Name("FGMacosPimPermissionsChanged")
}

// =============================================================================
// MacosPimEmitter — mac-app 侧 macos_pim connector 的纯事件 emitter。
//
// 监听 EventKit (Reminders + Calendar 合一 — 共享
// EKEventStore) 的变化, 把每条新事件包成 {source: "macos_pim", type, time,
// payload} envelope 发到 daemon 的 trigger 引擎。
//
// 设计要点 (跟 ScreenTriggerEngine.swift 对齐, 但 connector 化):
//
//   1. **合一 connector** — 一个 emitter 同时管 reminders + calendar。
//      EventKit 用同一个 EKEventStore 实例覆盖两域, TCC 权限模型也是 entity-
//      based (.event vs .reminder), 两个 entity 公用 1 个 store 实例
//      内存 + 权限响应耦合最低。
//
//   2. **EventKit 通知 + 60s poll 兜底** — `EKEventStore.eventStoreChanged.NSNotification`
//      是 push, 延迟 ms 级, 但偶尔漏发 (Apple bug); 60s 全 scan 兜底 due_soon /
//      starting_soon 这种"时间到点才该 fire"的事件。
//
//   3. **冷启动不刷历史** — 进程启动时先把当前所有事件标 `seenIDs` 不 emit,
//      避免每次重启都把 inbox 里所有 reminders 当 created 发出去。第一轮
//      poll 完成后 emitter 才进入"diff 模式"。
//
//   4. **静默 fail** — emit 失败由 BaseEmitter 走 retry → silent fail。emitter
//      自身没业务侧错误处理, 只关心"看见变化 → 立刻 emit"。
//
//   5. **权限缺失不崩** — EventKit auth 未授时 `requestAccess` 不会自动弹
//      (per 上下游惯例: 让 user-facing UI 决定何时请求), emitter 静默 idle,
//      `start()` 只在已授权时启动 observer。settings 里授权完跑 `restart()`。
//
// 跟 `CalendarSensor.swift` 解耦: CalendarSensor 是 chat prompt 注入用的
// "current calendar context" 读 helper, 它继续存在且不被本 emitter 引用。
// =============================================================================

/// Reminders + Calendar 合一 emitter。
///
/// 用法 (AppDelegate 启动时):
///
///     let transport = HermesBackendEmitterTransport(backend: hermesBackend)
///     let emitter = MacosPimEmitter(transport: transport)
///     emitter.start()
///
/// 权限授予后 `restart()` 一次刷新 observer 状态。
final class MacosPimEmitter: BaseEmitter, @unchecked Sendable {

    // MARK: - Stored state

    /// EventKit 主 store — Reminders + Calendar 共享。**故意 retain 一个实例**:
    /// 频繁创建/销毁 EKEventStore 在 macOS 上会让通知投递不稳 (Apple 文档建
    /// 议长期持有), 也保证 observer token 跟它生命周期对齐。
    private let store: EKEventStore

    /// 暴露 store 给 reverse-RPC dispatcher 共享 — 必须跟 emitter 用同一个
    /// 实例, 否则写操作 (e.g. createReminder) 走 dispatcher 的 store, emitter
    /// 这边的 push 通知不一定触发 → reminder 已写到 Apple DB 但 emitter 视角
    /// 像没发生过。
    ///
    /// 标 `internal` (默认) 而非 public; 同 module 内 (AppDelegate +
    /// MacosPimToolDispatcher) 拿到, 外部 module 拿不到 — 防止有人在
    /// 别的 connector 里偷用。
    var eventStore: EKEventStore { store }

    /// EKEventStoreChanged 通知 token。`start()` 注册, `stop()` 注销。
    private var changeObserver: NSObjectProtocol?

    /// 60s 兜底 poll 的 timer。EventKit 通知偶尔漏发 + due_soon 这种"时间
    /// 到点才该 fire"的事件不靠通知触发, 必须 wallclock poll。
    private var pollTimer: DispatchSourceTimer?

    /// 内部 lock — 保护 `started` / `seenReminderIDs` / `seenCalendarEventIDs`
    /// / `notifiedDueIDs` 的并发访问。
    private let lock = NSLock()

    /// 启动状态。`start()` 设 true, `stop()` 设 false。重复 start no-op。
    private var started: Bool = false

    /// 冷启动后第一轮 poll 是否完成 — 完成前我们处于"baseline 模式",
    /// 只填 seenIDs 不 emit。否则进程每次重启都会把整个 inbox 当新事件喷出去。
    private var baselineEstablished: Bool = false

    /// 已观察过的 reminder id。第一轮 poll 后填满, 之后 diff 新增 / 状态变化
    /// 走 emit。cap 默认 5000 — 个人 inbox 几千上限够 (B 模式)。
    private var seenReminderIDs: Set<String> = []

    /// reminder id → 完成状态快照 (true=completed)。用于 detect "未完成 →
    /// 已完成"切换 (emit `reminder_completed`); 注意我们不持久化, 进程重启
    /// 后 baseline 重建, completed 状态切换在重启边界上不会重发。
    private var reminderCompletionState: [String: Bool] = [:]

    /// 已观察过的 calendar event id (event.eventIdentifier)。
    private var seenCalendarEventIDs: Set<String> = []

    /// event id → (start_at, end_at) 快照, 用来 detect modify (起止时间变了)。
    private var calendarEventTimeState: [String: (Date, Date)] = [:]

    /// 已 emit 过 due_soon notification 的 reminder id 集合 (跨 poll cycle 去重)。
    /// 一个 reminder 只 emit 一次 due_soon (15min ahead); 已 emit 不再重发。
    /// reminder 被 complete 或者 due_at 跳变后会从这里清出去。
    private var notifiedDueReminderIDs: Set<String> = []

    /// 已 emit 过 starting (15 / 5 / 0 min) 通知的 event id+bucket 组合。
    /// key 形如 `"<eventID>:15"` / `":5"` / `":0"`。
    private var notifiedStartingBuckets: Set<String> = []

    /// 60s 兜底 poll 的间隔, 默认 60s。测试可调小。
    let pollIntervalSec: Int

    // MARK: - Init

    /// - Parameters:
    ///   - transport: 实际把 envelope 投递到 daemon 的传输。生产用
    ///     `HermesBackendEmitterTransport(backend:)`。
    ///   - pollIntervalSec: 兜底 poll 间隔, 默认 60s。
    init(transport: EmitterTransport, pollIntervalSec: Int = 60) {
        self.store = EKEventStore()
        self.pollIntervalSec = max(5, pollIntervalSec)
        super.init(connectorId: "macos_pim", transport: transport)
    }

    // MARK: - Lifecycle

    /// 启动 observer + 兜底 poll。**幂等** — 已 started 再调 no-op。
    /// 权限缺失时 observer 仍能注册 (EKEventStoreChanged 通知不要求授权),
    /// 但 `pollOnce` 会 short-circuit 因为 query 返回 nil。
    func start() {
        lock.lock()
        defer { lock.unlock() }
        if started { return }
        started = true

        // 1) 注册 EKEventStoreChanged 通知。NotificationCenter 默认 main
        //    queue, 我们 hop 到 utility 后台跑 diff (避免拖慢 UI)。
        let token = NotificationCenter.default.addObserver(
            forName: .EKEventStoreChanged,
            object: store,
            queue: nil
        ) { [weak self] _ in
            // detached + utility QoS, mirror BaseEmitter.emitEnvelope 的思路。
            Task.detached(priority: .utility) { [weak self] in
                await self?.handleEventKitChange()
            }
        }
        changeObserver = token

        // 2) 起 60s 兜底 timer。用 DispatchSourceTimer 而不是 Timer.scheduledTimer:
        //    后者要 main RunLoop, 会跟 mac-app 的 modal sheet / window 卡顿
        //    互相影响。pollTimer 跑在 utility QoS 的串行 queue 上。
        let q = DispatchQueue(label: "fg.macos_pim.poll", qos: .utility)
        let t = DispatchSource.makeTimerSource(queue: q)
        t.schedule(deadline: .now() + 2.0, repeating: .seconds(pollIntervalSec))
        t.setEventHandler { [weak self] in
            Task.detached(priority: .utility) { [weak self] in
                await self?.pollOnce()
            }
        }
        t.resume()
        pollTimer = t

        NSLog("[FG.MacosPim] emitter started (poll=%ds)", pollIntervalSec)
    }

    /// 停止 observer + 兜底 timer。**幂等**。
    func stop() {
        lock.lock()
        let token = changeObserver
        let t = pollTimer
        changeObserver = nil
        pollTimer = nil
        started = false
        lock.unlock()
        if let token { NotificationCenter.default.removeObserver(token) }
        t?.cancel()
    }

    /// 权限 toggle 完 / Settings 里点 "重新授权" 后调。重启 observer 链。
    func restart() {
        stop()
        start()
    }

    // MARK: - 权限 helpers

    /// Reminders 是否已授权 (full access on 14+, legacy authorized on 13)。
    private func remindersAuthorized() -> Bool {
        if #available(macOS 14.0, *) {
            return EKEventStore.authorizationStatus(for: .reminder) == .fullAccess
        } else {
            return EKEventStore.authorizationStatus(for: .reminder) == .authorized
        }
    }

    /// Calendar 是否已授权。
    private func calendarAuthorized() -> Bool {
        if #available(macOS 14.0, *) {
            return EKEventStore.authorizationStatus(for: .event) == .fullAccess
        } else {
            return EKEventStore.authorizationStatus(for: .event) == .authorized
        }
    }

    // MARK: - Change handling

    /// EKEventStoreChanged 通知回调。push 路径, 立刻拉一次 diff。
    /// 跟 pollOnce 共用同一份 diff 逻辑, 区别在于 push 路径不重置 timer。
    private func handleEventKitChange() async {
        await self.pollOnce(triggeredByPush: true)
    }

    /// 兜底 poll 实现。被 timer 周期触发 OR push 通知 piggyback。
    ///
    /// 1) reminders + calendar 各拉全量当前快照。
    /// 2) 第一次跑 → 填 baseline, 不 emit。
    /// 3) 之后 → diff against state, 对每个变化分类 emit。
    /// 4) 时间敏感事件 (due_soon / starting_soon) 用 wallclock 判定。
    private func pollOnce(triggeredByPush: Bool = false) async {
        let remindersOk = remindersAuthorized()
        let calendarOk = calendarAuthorized()

        // 两边都没授权 → 跳过, 让 user-facing UI 走 requestAccess。
        // 注意: emitter 不主动调 requestAccess — 那是 onboarding / settings
        // 的事, 在背景里弹 TCC dialog 用户体验差 (cf. the permission contract
        // 一律 gate behind explicit user action").
        if !remindersOk && !calendarOk {
            return
        }

        var newReminders: [String: EKReminder] = [:]
        var newCalendarEvents: [String: EKEvent] = [:]

        // -------- reminders pull --------
        if remindersOk {
            let predicate = store.predicateForReminders(in: nil)
            // fetchReminders 是 async API (基于 completion handler), 包成
            // continuation 让我们能 await。
            let reminders: [EKReminder] = await withCheckedContinuation { cont in
                store.fetchReminders(matching: predicate) { result in
                    cont.resume(returning: result ?? [])
                }
            }
            for r in reminders {
                let rid = r.calendarItemIdentifier
                if rid.isEmpty { continue }
                newReminders[rid] = r
            }
        }

        // -------- calendar events pull --------
        // window: 过去 1 小时 ~ 未来 7 天; "starting soon"
        // 关注的是未来 15 分钟, 但 modified detection 拉广一点防漏发。
        if calendarOk {
            let now = Date()
            let from = now.addingTimeInterval(-3600)            // 1h ago
            let to = now.addingTimeInterval(7 * 24 * 3600)      // +7d
            let calendars = store.calendars(for: .event)
            // 空 calendars (cold case: store 还在初始化) → skip
            if !calendars.isEmpty {
                let pred = store.predicateForEvents(withStart: from, end: to, calendars: calendars)
                let events = store.events(matching: pred)
                for e in events {
                    let eid = e.eventIdentifier ?? ""
                    if eid.isEmpty { continue }
                    newCalendarEvents[eid] = e
                }
            }
        }

        // -------- baseline 模式: 第一次跑只填快照 --------
        lock.lock()
        let alreadyBaseline = baselineEstablished
        if !baselineEstablished {
            // 把当前所有 reminders / events id 写入 seen, 状态写入 state。
            // 不 emit。下次 poll 时 diff 才生效。
            for (rid, r) in newReminders {
                seenReminderIDs.insert(rid)
                reminderCompletionState[rid] = r.isCompleted
            }
            for (eid, e) in newCalendarEvents {
                seenCalendarEventIDs.insert(eid)
                calendarEventTimeState[eid] = (e.startDate ?? Date(), e.endDate ?? Date())
            }
            baselineEstablished = true
            lock.unlock()
            NSLog(
                "[FG.MacosPim] baseline established: reminders=%d events=%d push=%@",
                newReminders.count, newCalendarEvents.count,
                triggeredByPush ? "yes" : "no"
            )
            return
        }
        // 拷贝 baseline state 出来在 lock 外做 diff (减小临界区)。
        let prevSeenReminders = seenReminderIDs
        let prevReminderCompleted = reminderCompletionState
        let prevSeenEvents = seenCalendarEventIDs
        let prevEventTimes = calendarEventTimeState
        var notifiedDue = notifiedDueReminderIDs
        var notifiedStarting = notifiedStartingBuckets
        lock.unlock()
        _ = alreadyBaseline  // silence unused

        // -------- diff: reminders --------
        var nextSeenReminders = Set<String>()
        var nextReminderCompleted: [String: Bool] = [:]
        let now = Date()
        for (rid, r) in newReminders {
            nextSeenReminders.insert(rid)
            let completed = r.isCompleted
            nextReminderCompleted[rid] = completed

            // 1) 新增 reminder
            if !prevSeenReminders.contains(rid) {
                emitReminderCreated(reminder: r)
            } else {
                // 2) 状态变化 (open → completed)
                if let prev = prevReminderCompleted[rid], prev == false, completed == true {
                    emitReminderCompleted(reminder: r)
                    notifiedDue.remove(rid)  // 完成了就不再 due 提醒
                }
            }

            // 3) due_soon (15min 内 + 未完成 + 未通知过)
            if !completed,
               let due = r.dueDateComponents?.date,
               !notifiedDue.contains(rid)
            {
                let minutesToDue = due.timeIntervalSince(now) / 60.0
                if minutesToDue > 0 && minutesToDue <= 15.0 {
                    emitReminderDueSoon(reminder: r, minutesAhead: Int(minutesToDue.rounded()))
                    notifiedDue.insert(rid)
                }
            }
        }
        // reminder 被删除时不 emit deleted (taxonomy 未声明), 直接忘掉
        // 防止 reminderCompletionState 长期累积。

        // -------- diff: calendar events --------
        var nextSeenEvents = Set<String>()
        var nextEventTimes: [String: (Date, Date)] = [:]
        for (eid, e) in newCalendarEvents {
            nextSeenEvents.insert(eid)
            let start = e.startDate ?? Date()
            let end = e.endDate ?? Date()
            nextEventTimes[eid] = (start, end)

            // 1) 新增
            if !prevSeenEvents.contains(eid) {
                emitCalendarEventCreated(event: e)
            } else {
                // 2) 修改 (起或止时间变了)
                if let prev = prevEventTimes[eid],
                   prev.0 != start || prev.1 != end
                {
                    emitCalendarEventModified(event: e, oldStart: prev.0, oldEnd: prev.1)
                }
            }

            // 3) starting_soon — 15 / 5 / 0 min bucket。每 bucket 只发一次。
            let minutesToStart = start.timeIntervalSince(now) / 60.0
            if minutesToStart > 0 {
                for bucket in [15, 5] {
                    let key = "\(eid):\(bucket)"
                    let lo = Double(bucket) - 1.0
                    let hi = Double(bucket) + 1.0
                    if minutesToStart >= lo && minutesToStart <= hi,
                       !notifiedStarting.contains(key)
                    {
                        emitCalendarEventStarting(event: e, minutesAhead: bucket)
                        notifiedStarting.insert(key)
                    }
                }
            } else if minutesToStart > -1.0 {
                // 0 分钟桶: 事件刚开始 ([-1min, 0]).
                let key = "\(eid):0"
                if !notifiedStarting.contains(key) {
                    emitCalendarEventStarting(event: e, minutesAhead: 0)
                    notifiedStarting.insert(key)
                }
            }
        }

        // -------- 写回 state --------
        lock.lock()
        seenReminderIDs = nextSeenReminders
        reminderCompletionState = nextReminderCompleted
        seenCalendarEventIDs = nextSeenEvents
        calendarEventTimeState = nextEventTimes
        // 清掉 due 提醒已经不在 inbox 的 reminder id (避免 set 长期增长)。
        notifiedDueReminderIDs = notifiedDue.intersection(nextSeenReminders)
        // notifiedStartingBuckets 类似清理: event 不在新快照里就丢。
        notifiedStartingBuckets = Set(notifiedStarting.filter { key in
            let parts = key.split(separator: ":", maxSplits: 1)
            guard let eid = parts.first else { return false }
            return nextSeenEvents.contains(String(eid))
        })
        lock.unlock()
    }

    // MARK: - typed emit helpers (subclass-facing)

    private func emitReminderCreated(reminder: EKReminder) {
        let payload = serializeReminder(reminder)
        emitEnvelope(eventType: "macos_pim.reminder_created", payload: payload)
    }

    private func emitReminderCompleted(reminder: EKReminder) {
        var payload = serializeReminder(reminder)
        if let date = reminder.completionDate {
            payload["completed_at"] = Self.isoString(from: date)
        }
        emitEnvelope(eventType: "macos_pim.reminder_completed", payload: payload)
    }

    private func emitReminderDueSoon(reminder: EKReminder, minutesAhead: Int) {
        var payload = serializeReminder(reminder)
        payload["minutes_to_due"] = minutesAhead
        emitEnvelope(eventType: "macos_pim.reminder_due_soon", payload: payload)
    }

    private func emitCalendarEventCreated(event: EKEvent) {
        let payload = serializeCalendarEvent(event)
        emitEnvelope(eventType: "macos_pim.calendar_event_created", payload: payload)
    }

    private func emitCalendarEventModified(event: EKEvent, oldStart: Date, oldEnd: Date) {
        var payload = serializeCalendarEvent(event)
        payload["old_start"] = Self.isoString(from: oldStart)
        payload["old_end"] = Self.isoString(from: oldEnd)
        emitEnvelope(eventType: "macos_pim.calendar_event_modified", payload: payload)
    }

    private func emitCalendarEventStarting(event: EKEvent, minutesAhead: Int) {
        var payload = serializeCalendarEvent(event)
        payload["minutes_to_start"] = minutesAhead
        emitEnvelope(eventType: "macos_pim.calendar_event_starting", payload: payload)
    }

    // MARK: - Serialization (EKReminder / EKEvent → payload dict)

    /// 把 EKReminder 序列化成 payload dict。
    ///
    /// 字段选择: 跟 ARCHITECTURE.md 表对齐。`title` 走
    /// `BaseEmitter.sanitizeTitle` 防 OTP / verification code 泄漏 (rare
    /// 但便宜的防御)。
    static func serializeReminder(_ r: EKReminder) -> [String: Any] {
        return Self._serializeReminderImpl(r)
    }

    private func serializeReminder(_ r: EKReminder) -> [String: Any] {
        return Self._serializeReminderImpl(r)
    }

    private static func _serializeReminderImpl(_ r: EKReminder) -> [String: Any] {
        var payload: [String: Any] = [
            "id": r.calendarItemIdentifier,
            "title": BaseEmitter.sanitizeTitle(r.title ?? ""),
            "completed": r.isCompleted,
        ]
        if let due = r.dueDateComponents?.date {
            payload["due_at"] = BaseEmitter.isoString(from: due)
        }
        // priority: EventKit 用 0=无 / 1=highest / 5=medium / 9=lowest。
        // 翻译成人话更方便 daemon 端 rule 写 `priority_in: [high, medium]`。
        payload["priority"] = mapEKPriorityToString(r.priority)
        // list_name: reminder.calendar 是 EKCalendar?, 可能为 nil
        if let cal = r.calendar {
            payload["list_name"] = cal.title
            payload["list_id"] = cal.calendarIdentifier
        }
        // notes: 可能包含敏感内容, 不放原文 — 只放是否有 notes + 长度
        // (rule 可基于 has_notes 触发, 真要看内容用 reverse-RPC tool 拉)。
        if let notes = r.notes, !notes.isEmpty {
            payload["has_notes"] = true
            payload["notes_length"] = notes.count
        } else {
            payload["has_notes"] = false
        }
        return payload
    }

    /// 把 EKEvent 序列化成 payload dict。
    static func serializeCalendarEvent(_ e: EKEvent) -> [String: Any] {
        return Self._serializeCalendarEventImpl(e)
    }

    private func serializeCalendarEvent(_ e: EKEvent) -> [String: Any] {
        return Self._serializeCalendarEventImpl(e)
    }

    private static func _serializeCalendarEventImpl(_ e: EKEvent) -> [String: Any] {
        var payload: [String: Any] = [
            "id": e.eventIdentifier ?? "",
            "title": BaseEmitter.sanitizeTitle(e.title ?? ""),
        ]
        if let start = e.startDate {
            payload["start"] = BaseEmitter.isoString(from: start)
        }
        if let end = e.endDate {
            payload["end"] = BaseEmitter.isoString(from: end)
        }
        if let loc = e.location, !loc.isEmpty {
            payload["location"] = BaseEmitter.sanitizeTitle(loc, maxLen: 200)
        }
        if let cal = e.calendar {
            payload["calendar_title"] = cal.title
            payload["calendar_id"] = cal.calendarIdentifier
        }
        // attendee 数量 (不放姓名 — 隐私); 真要拉详情用 reverse-RPC tool。
        if let attendees = e.attendees {
            payload["attendee_count"] = attendees.count
        }
        payload["all_day"] = e.isAllDay
        return payload
    }

    /// EventKit 优先级 0/1-9 → 字符串。
    private static func mapEKPriorityToString(_ p: Int) -> String {
        switch p {
        case 0: return "none"
        case 1, 2, 3, 4: return "high"
        case 5: return "medium"
        case 6, 7, 8, 9: return "low"
        default: return "none"
        }
    }
}
