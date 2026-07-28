import Foundation
import EventKit

// =============================================================================
// MacosPimToolDispatcher — mac-app 侧 macos_pim 8 个 reverse-RPC tool 的
// 派发器。daemon 通过 fg_tool 反向调过来, 这里把 method 名落到具体的
// EventKit 调用上。
//
// Agent tools:
//
//   1. macos_pim_reminders_list — 列出 reminders (按 list / completed 过滤)
//   2. macos_pim_reminders_create — 新增 reminder
//   3. macos_pim_reminders_complete — 标完成
//   4. macos_pim_calendar_events_today — 今日所有 event
//   5. macos_pim_calendar_events_upcoming — 未来 N 小时
//   6. macos_pim_calendar_event_create — 新建 event
//   7. macos_pim_calendar_event_cancel — 取消 event
//   8. macos_pim_lists_summary — 所有 reminder lists + 数量
//
// 设计契约:
//
//   - 权限缺失统一返回 service_notice 形态 (kind=PERMISSION_DENIED) — 由
//     daemon 端 tool wrapper 透传给 LLM, model 可以决定是否 chain
//     macos-pim-setup skill 引导用户授权。
//   - dispatch 的 timeout / methodNotFound / error wrapping 全由 base 处理,
//     子类只关心业务执行。
//   - 写操作 (create / complete / cancel) 在执行后立刻 `commit` — EKEventStore
//     不会自动持久化, 不 commit 会让用户看不到变化。
// =============================================================================

/// macos_pim 的 reverse-RPC dispatcher。**与 MacosPimEmitter 共享同一个
/// EKEventStore 实例最优** — 通过 init 注入。这样:
///   - 权限请求只走一次 (EventKit 把授权状态记在 store 实例上)
///   - 写操作 (createReminder) 后 emitter 立刻能在下一轮 poll 看到
final class MacosPimToolDispatcher: MacAppReverseRPCToolBase, @unchecked Sendable {

    /// 跟 emitter 共享同一个 store。生产线由 AppDelegate 注入 emitter 拥有的
    /// store; 单测可以传一个新的。
    private let store: EKEventStore

    init(store: EKEventStore, timeoutSeconds: Double = 30.0) {
        self.store = store
        super.init(connectorId: "macos_pim", timeoutSeconds: timeoutSeconds)
    }

    override var supportedMethods: [String] {
        return [
            "macos_pim_reminders_list",
            "macos_pim_reminders_create",
            "macos_pim_reminders_complete",
            "macos_pim_calendar_events_today",
            "macos_pim_calendar_events_upcoming",
            "macos_pim_calendar_event_create",
            "macos_pim_calendar_event_cancel",
            "macos_pim_lists_summary",
        ]
    }

    override func invoke(method: String, args: [String: Any]) async throws -> [String: Any] {
        switch method {
        case "macos_pim_reminders_list":
            return try await remindersList(args: args)
        case "macos_pim_reminders_create":
            return try await remindersCreate(args: args)
        case "macos_pim_reminders_complete":
            return try await remindersComplete(args: args)
        case "macos_pim_calendar_events_today":
            return try await calendarEventsToday(args: args)
        case "macos_pim_calendar_events_upcoming":
            return try await calendarEventsUpcoming(args: args)
        case "macos_pim_calendar_event_create":
            return try await calendarEventCreate(args: args)
        case "macos_pim_calendar_event_cancel":
            return try await calendarEventCancel(args: args)
        case "macos_pim_lists_summary":
            return try await listsSummary(args: args)
        default:
            // base 已经做了 method validation, 这里不会到。
            throw RPCError.methodNotFound(method: method, connectorId: connectorId)
        }
    }

    // MARK: - Permission gating helpers

    private func remindersAuthorized() -> Bool {
        let status = EKEventStore.authorizationStatus(for: .reminder)
        let ok: Bool
        if #available(macOS 14.0, *) {
            ok = status == .fullAccess
        } else {
            ok = status == .authorized
        }
        if !ok {
            NSLog("[FG.MacosPim] reminders permission denied status=%d", status.rawValue)
        }
        return ok
    }

    private func calendarAuthorized() -> Bool {
        let status = EKEventStore.authorizationStatus(for: .event)
        let ok: Bool
        if #available(macOS 14.0, *) {
            ok = status == .fullAccess
        } else {
            ok = status == .authorized
        }
        if !ok {
            NSLog("[FG.MacosPim] calendar permission denied status=%d", status.rawValue)
        }
        return ok
    }

    /// 构造 service_notice 形态的权限错误。daemon 端 tool wrapper 看到这个
    /// kind 会把它 surface 给 LLM, model 可以决定 chain setup skill。
    private static func permissionDenied(domain: String) -> [String: Any] {
        return [
            "ok": false,
            "error_kind": "PERMISSION_DENIED",
            "error": "macos_pim: \(domain) access not granted in TCC",
            "remediation": "请在 系统设置 → 隐私与安全性 → \(domain == "reminders" ? "提醒事项" : "日历") 里授权 Mira.app，然后重试。",
        ]
    }

    // MARK: - 1. macos_pim_reminders_list

    /// args:
    ///   - list_id: 可选 — 按 calendarIdentifier 过滤
    ///   - completed: 可选 — true=只看已完成, false=只看未完成, 不传=全部
    ///   - limit: 可选 — 默认 100, 上限 500
    private func remindersList(args: [String: Any]) async throws -> [String: Any] {
        guard remindersAuthorized() else {
            return Self.permissionDenied(domain: "reminders")
        }
        let listID = args["list_id"] as? String
        let completedFilter = args["completed"] as? Bool
        let limit = clampLimit(args["limit"], default: 100, max: 500)

        // calendars(for:) 返回所有 reminder lists; 按 list_id 过滤。
        let allCalendars = store.calendars(for: .reminder)
        let calendars: [EKCalendar]
        if let lid = listID, !lid.isEmpty {
            calendars = allCalendars.filter { $0.calendarIdentifier == lid }
            if calendars.isEmpty {
                return [
                    "ok": false,
                    "error_kind": "NOT_FOUND",
                    "error": "no reminder list with id=\(lid)",
                ]
            }
        } else {
            calendars = allCalendars
        }

        let predicate = store.predicateForReminders(in: calendars)
        let reminders: [EKReminder] = await withCheckedContinuation { cont in
            store.fetchReminders(matching: predicate) { result in
                cont.resume(returning: result ?? [])
            }
        }

        var filtered = reminders
        if let cf = completedFilter {
            filtered = filtered.filter { $0.isCompleted == cf }
        }
        // 按 due 排序: 有 due 的先 (近的在前), 无 due 的最后
        filtered.sort { a, b in
            let aDue = a.dueDateComponents?.date
            let bDue = b.dueDateComponents?.date
            if aDue == nil && bDue == nil { return false }
            if aDue == nil { return false }
            if bDue == nil { return true }
            return (aDue!) < (bDue!)
        }
        if filtered.count > limit {
            filtered = Array(filtered.prefix(limit))
        }

        let items = filtered.map { MacosPimEmitter.serializeReminder($0) }
        return [
            "ok": true,
            "data": [
                "items": items,
                "count": items.count,
                "total_unfiltered": reminders.count,
            ],
        ]
    }

    // MARK: - 2. macos_pim_reminders_create

    /// args:
    ///   - title (required): reminder title
    ///   - due_at (optional): ISO8601 截止时间
    ///   - list_id (optional): 写到指定 list, 不传走 defaultCalendarForNewReminders
    ///   - notes (optional): notes 字段
    private func remindersCreate(args: [String: Any]) async throws -> [String: Any] {
        guard remindersAuthorized() else {
            return Self.permissionDenied(domain: "reminders")
        }
        guard let title = (args["title"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !title.isEmpty
        else {
            throw RPCError.badArgs(reason: "title is required and must be non-empty string")
        }
        let dueAt = (args["due_at"] as? String).flatMap(Self.parseISODate)
        let listID = args["list_id"] as? String
        let notes = args["notes"] as? String

        let reminder = EKReminder(eventStore: store)
        reminder.title = title
        if let notes { reminder.notes = notes }
        if let due = dueAt {
            reminder.dueDateComponents = Self.dateToComponents(due)
        }
        // 选 list: 优先用户指定; 否则 store.defaultCalendarForNewReminders;
        // 都没有就拿第一个 reminder calendar。
        let candidateCalendars = store.calendars(for: .reminder)
        let target: EKCalendar? = {
            if let lid = listID, let cal = candidateCalendars.first(where: { $0.calendarIdentifier == lid }) {
                return cal
            }
            return store.defaultCalendarForNewReminders() ?? candidateCalendars.first
        }()
        guard let cal = target else {
            return [
                "ok": false,
                "error_kind": "NO_LIST",
                "error": "no reminder list available — create one in Reminders.app first",
            ]
        }
        reminder.calendar = cal

        do {
            try store.save(reminder, commit: true)
        } catch {
            return [
                "ok": false,
                "error_kind": "SAVE_FAILED",
                "error": "save reminder failed: \(error.localizedDescription)",
            ]
        }
        return [
            "ok": true,
            "data": MacosPimEmitter.serializeReminder(reminder),
        ]
    }

    // MARK: - 3. macos_pim_reminders_complete

    /// args:
    ///   - id (required): reminder calendarItemIdentifier
    private func remindersComplete(args: [String: Any]) async throws -> [String: Any] {
        guard remindersAuthorized() else {
            return Self.permissionDenied(domain: "reminders")
        }
        guard let id = (args["id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !id.isEmpty
        else {
            throw RPCError.badArgs(reason: "id is required and must be non-empty string")
        }

        // EventKit 没有 reminderWithIdentifier API; 必须 fetchReminders +
        // 过滤。性能 OK — 用户 reminders 通常几十到几百条。
        let predicate = store.predicateForReminders(in: nil)
        let reminders: [EKReminder] = await withCheckedContinuation { cont in
            store.fetchReminders(matching: predicate) { result in
                cont.resume(returning: result ?? [])
            }
        }
        guard let target = reminders.first(where: { $0.calendarItemIdentifier == id }) else {
            return [
                "ok": false,
                "error_kind": "NOT_FOUND",
                "error": "no reminder with id=\(id)",
            ]
        }
        target.isCompleted = true
        // completionDate 在 isCompleted = true 时由 EventKit 自动设, 但偶尔
        // 不及时, 显式 set 保证准确。
        if target.completionDate == nil {
            target.completionDate = Date()
        }
        do {
            try store.save(target, commit: true)
        } catch {
            return [
                "ok": false,
                "error_kind": "SAVE_FAILED",
                "error": "mark complete failed: \(error.localizedDescription)",
            ]
        }
        return [
            "ok": true,
            "data": MacosPimEmitter.serializeReminder(target),
        ]
    }

    // MARK: - 4. macos_pim_calendar_events_today

    /// args: 无 (今日 = wall clock 当前 day in local TZ)
    private func calendarEventsToday(args: [String: Any]) async throws -> [String: Any] {
        guard calendarAuthorized() else {
            return Self.permissionDenied(domain: "calendar")
        }
        let cal = Calendar.current
        let now = Date()
        let startOfDay = cal.startOfDay(for: now)
        guard let endOfDay = cal.date(byAdding: .day, value: 1, to: startOfDay) else {
            return ["ok": false, "error_kind": "DATE_ERROR", "error": "could not compute end-of-day"]
        }
        return collectCalendarEvents(from: startOfDay, to: endOfDay)
    }

    // MARK: - 5. macos_pim_calendar_events_upcoming

    /// args:
    ///   - hours (optional): 默认 4, 上限 168 (7 天)
    private func calendarEventsUpcoming(args: [String: Any]) async throws -> [String: Any] {
        guard calendarAuthorized() else {
            return Self.permissionDenied(domain: "calendar")
        }
        let hours = clampLimit(args["hours"], default: 4, max: 168)
        let now = Date()
        let to = now.addingTimeInterval(Double(hours) * 3600.0)
        return collectCalendarEvents(from: now, to: to)
    }

    private func collectCalendarEvents(from: Date, to: Date) -> [String: Any] {
        let calendars = store.calendars(for: .event)
        if calendars.isEmpty {
            return ["ok": true, "data": ["items": [[String: Any]](), "count": 0]]
        }
        let predicate = store.predicateForEvents(withStart: from, end: to, calendars: calendars)
        let events = store.events(matching: predicate)
            .sorted { ($0.startDate ?? Date()) < ($1.startDate ?? Date()) }
        let items = events.map { MacosPimEmitter.serializeCalendarEvent($0) }
        return [
            "ok": true,
            "data": [
                "items": items,
                "count": items.count,
            ],
        ]
    }

    // MARK: - 6. macos_pim_calendar_event_create

    /// args:
    ///   - title (required)
    ///   - start (required): ISO8601
    ///   - end (required): ISO8601
    ///   - location (optional)
    ///   - calendar_id (optional): 不传走 defaultCalendarForNewEvents
    private func calendarEventCreate(args: [String: Any]) async throws -> [String: Any] {
        guard calendarAuthorized() else {
            return Self.permissionDenied(domain: "calendar")
        }
        guard let title = (args["title"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !title.isEmpty
        else {
            throw RPCError.badArgs(reason: "title is required")
        }
        guard let startStr = args["start"] as? String,
              let start = Self.parseISODate(startStr) else {
            throw RPCError.badArgs(reason: "start must be ISO8601 date-time")
        }
        guard let endStr = args["end"] as? String,
              let end = Self.parseISODate(endStr) else {
            throw RPCError.badArgs(reason: "end must be ISO8601 date-time")
        }
        if end <= start {
            throw RPCError.badArgs(reason: "end must be after start")
        }
        let location = args["location"] as? String
        let calendarID = args["calendar_id"] as? String

        let candidateCalendars = store.calendars(for: .event)
        let target: EKCalendar? = {
            if let cid = calendarID, let cal = candidateCalendars.first(where: { $0.calendarIdentifier == cid }) {
                return cal
            }
            return store.defaultCalendarForNewEvents ?? candidateCalendars.first
        }()
        guard let cal = target else {
            return [
                "ok": false,
                "error_kind": "NO_CALENDAR",
                "error": "no writable calendar available",
            ]
        }

        let event = EKEvent(eventStore: store)
        event.calendar = cal
        event.title = title
        event.startDate = start
        event.endDate = end
        if let location, !location.isEmpty {
            event.location = location
        }
        do {
            try store.save(event, span: .thisEvent, commit: true)
        } catch {
            return [
                "ok": false,
                "error_kind": "SAVE_FAILED",
                "error": "save event failed: \(error.localizedDescription)",
            ]
        }
        return [
            "ok": true,
            "data": MacosPimEmitter.serializeCalendarEvent(event),
        ]
    }

    // MARK: - 7. macos_pim_calendar_event_cancel

    /// args:
    ///   - id (required): event.eventIdentifier
    private func calendarEventCancel(args: [String: Any]) async throws -> [String: Any] {
        guard calendarAuthorized() else {
            return Self.permissionDenied(domain: "calendar")
        }
        guard let id = (args["id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !id.isEmpty
        else {
            throw RPCError.badArgs(reason: "id is required")
        }
        guard let event = store.event(withIdentifier: id) else {
            return [
                "ok": false,
                "error_kind": "NOT_FOUND",
                "error": "no event with id=\(id)",
            ]
        }
        do {
            try store.remove(event, span: .thisEvent, commit: true)
        } catch {
            return [
                "ok": false,
                "error_kind": "REMOVE_FAILED",
                "error": "remove event failed: \(error.localizedDescription)",
            ]
        }
        return [
            "ok": true,
            "data": [
                "id": id,
                "removed": true,
            ],
        ]
    }

    // MARK: - 8. macos_pim_lists_summary

    /// args: 无 — 返回用户所有 reminder lists + (可选) 所有 calendar 列表。
    private func listsSummary(args: [String: Any]) async throws -> [String: Any] {
        // 权限只看 reminders 是否授权 — calendar 部分授权时也尽量返回。
        let remOk = remindersAuthorized()
        let calOk = calendarAuthorized()
        if !remOk && !calOk {
            return Self.permissionDenied(domain: "reminders")
        }

        var reminderLists: [[String: Any]] = []
        var calendarLists: [[String: Any]] = []

        if remOk {
            // 拉一次全 reminders 算 per-list 计数 + open 计数
            let predicate = store.predicateForReminders(in: nil)
            let allReminders: [EKReminder] = await withCheckedContinuation { cont in
                store.fetchReminders(matching: predicate) { result in
                    cont.resume(returning: result ?? [])
                }
            }
            var perListTotal: [String: Int] = [:]
            var perListOpen: [String: Int] = [:]
            for r in allReminders {
                guard let cid = r.calendar?.calendarIdentifier else { continue }
                perListTotal[cid, default: 0] += 1
                if !r.isCompleted {
                    perListOpen[cid, default: 0] += 1
                }
            }
            for cal in store.calendars(for: .reminder) {
                let cid = cal.calendarIdentifier
                reminderLists.append([
                    "id": cid,
                    "title": cal.title,
                    "total": perListTotal[cid] ?? 0,
                    "open": perListOpen[cid] ?? 0,
                    "is_default": store.defaultCalendarForNewReminders()?.calendarIdentifier == cid,
                ])
            }
        }

        if calOk {
            for cal in store.calendars(for: .event) {
                calendarLists.append([
                    "id": cal.calendarIdentifier,
                    "title": cal.title,
                    "is_default": store.defaultCalendarForNewEvents?.calendarIdentifier == cal.calendarIdentifier,
                    "allows_modify": cal.allowsContentModifications,
                ])
            }
        }

        return [
            "ok": true,
            "data": [
                "reminder_lists": reminderLists,
                "calendar_lists": calendarLists,
            ],
        ]
    }

    // MARK: - 内部 helpers

    /// 把 args 里数字 clamp 到合理上下限 — Python 端传过来可能是 Int / Double /
    /// String, 都处理一下。
    private func clampLimit(_ raw: Any?, default def: Int, max maxVal: Int) -> Int {
        let n: Int
        switch raw {
        case let v as Int:    n = v
        case let v as Double: n = Int(v)
        case let v as String: n = Int(v) ?? def
        default: n = def
        }
        return max(1, min(maxVal, n))
    }

    /// 解析 ISO8601 / RFC3339 字符串到 Date。
    /// 支持两种形态: 带 fractional seconds vs 不带 — 用 ISO8601DateFormatter
    /// 两个 instance 各试一次。
    static func parseISODate(_ s: String) -> Date? {
        let cleaned = s.trimmingCharacters(in: .whitespacesAndNewlines)
        if cleaned.isEmpty { return nil }
        let f1 = ISO8601DateFormatter()
        f1.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = f1.date(from: cleaned) { return d }
        let f2 = ISO8601DateFormatter()
        f2.formatOptions = [.withInternetDateTime]
        return f2.date(from: cleaned)
    }

    /// Date → DateComponents (year/month/day/hour/min)。EKReminder 的 dueDate
    /// 是 DateComponents 而非 Date 是个 Apple 历史包袱; 我们做转换隐藏掉。
    static func dateToComponents(_ d: Date) -> DateComponents {
        let cal = Calendar.current
        return cal.dateComponents(
            [.year, .month, .day, .hour, .minute],
            from: d
        )
    }
}
