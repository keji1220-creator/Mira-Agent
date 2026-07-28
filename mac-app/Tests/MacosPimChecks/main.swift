import Foundation
import EventKit

// =============================================================================
// MacosPimChecks — plain-Swift assertion runner for macos_pim 的非 EventKit
// 直接 IO 路径 (parseISODate / supportedMethods / router / sanitize 复用 / etc).
//
// 跟 ConnectorsBaseChecks 同 pattern:
//   - 不依赖 XCTest (CLT-only 机器没有 XCTest.framework)
//   - 通过 symlink 把生产源文件链进 test target → zero drift
//   - 退出码 0 = all pass, 1 = 任一 fail
//
// **测试边界说明**: EKEventStore 的 query/save 操作需要 TCC 授权 +
// 实际 reminder/calendar 数据, 这些路径 (remindersList / calendarEventsToday)
// 在 CI / 干净测试机里跑不了 (会被系统弹窗 / silently 返空)。本 runner
// 只 cover:
//
//   1. MacosPimToolDispatcher.supportedMethods 是 8 个对的 method 名
//   2. methodNotFound 错误路径走 base，并在这里验证 connector-specific 行为
//   3. parseISODate / dateToComponents helper 在边界值上不崩
//   4. MacosPimToolRouter 注册 / 注销 / maybeDispatch 路由对
//   5. emitter init 不崩 (不 start — start 会注册 NotificationCenter
//      observer + DispatchSourceTimer, 测试不需要副作用)
//
// EventKit 真接口 (fetchReminders / save) 走文档中的手工 smoke 验证,
// 不在 swift run unit-check 里。
//
// Run with: swift run MacosPimChecks
// =============================================================================

var failures: [String] = []
var passed = 0

func check(_ condition: @autoclosure () -> Bool, _ name: String, _ msg: String) {
    if condition() {
        passed += 1
        print("  PASS  \(name)")
    } else {
        failures.append("\(name): \(msg)")
        print("  FAIL  \(name) — \(msg)")
    }
}

// 不靠 expectations — 用 sleep 短间隔让 detached task 跑完。
func sleepMs(_ ms: Int) {
    Thread.sleep(forTimeInterval: Double(ms) / 1000.0)
}

print("==> MacosPimChecks")
print("")

// -----------------------------------------------------------------------------
// 1. MacosPimToolDispatcher: supportedMethods exact list
// -----------------------------------------------------------------------------

print("[group] MacosPimToolDispatcher — supported methods whitelist")
do {
    // 用真实 EKEventStore — store 实例化不需要 TCC, 只是个 Apple framework 句柄。
    let store = EKEventStore()
    let d = MacosPimToolDispatcher(store: store)
    let expected: Set<String> = [
        "macos_pim_reminders_list",
        "macos_pim_reminders_create",
        "macos_pim_reminders_complete",
        "macos_pim_calendar_events_today",
        "macos_pim_calendar_events_upcoming",
        "macos_pim_calendar_event_create",
        "macos_pim_calendar_event_cancel",
        "macos_pim_lists_summary",
    ]
    let actual = Set(d.supportedMethods)
    check(actual == expected,
          "supportedMethodsExactSet",
          "supportedMethods should be exactly 8 macos_pim_* names. Got: \(actual.sorted())")
    check(d.supportedMethods.count == 8,
          "supportedMethodsCount",
          "supportedMethods should have exactly 8 entries. Got \(d.supportedMethods.count)")
    check(d.connectorId == "macos_pim",
          "dispatcherConnectorId",
          "connectorId should be 'macos_pim'. Got '\(d.connectorId)'")
}

// -----------------------------------------------------------------------------
// 2. methodNotFound on unrecognized method
// -----------------------------------------------------------------------------

print("")
print("[group] MacosPimToolDispatcher — methodNotFound for unsupported method")
do {
    let store = EKEventStore()
    let d = MacosPimToolDispatcher(store: store, timeoutSeconds: 2.0)
    do {
        _ = try await d.dispatch(method: "notion_search_pages", args: [:])
        check(false, "rejectsForeignMethod",
              "dispatch should throw RPCError.methodNotFound for non-macos_pim method")
    } catch let rpc as RPCError {
        if case .methodNotFound(let m, let cid) = rpc {
            check(m == "notion_search_pages" && cid == "macos_pim",
                  "methodNotFoundCarriesContext",
                  "methodNotFound should carry the offending name + connectorId. Got m=\(m) cid=\(cid)")
        } else {
            check(false, "methodNotFoundCorrectKind",
                  "expected methodNotFound but got \(rpc.kind)")
        }
    } catch {
        check(false, "methodNotFoundIsRPCError",
              "expected RPCError but got \(type(of: error))")
    }
}

// -----------------------------------------------------------------------------
// 3. parseISODate edge cases
// -----------------------------------------------------------------------------

print("")
print("[group] MacosPimToolDispatcher — parseISODate handles common formats")
do {
    // RFC 3339 with fractional seconds (BaseEmitter 出产格式)
    let withFrac = "2025-01-01T18:00:00.123Z"
    let d1 = MacosPimToolDispatcher.parseISODate(withFrac)
    check(d1 != nil,
          "parseISOFractional",
          "should parse '\(withFrac)'. Got nil")

    // RFC 3339 without fractional seconds (常见外部输入)
    let noFrac = "2025-01-01T18:00:00Z"
    let d2 = MacosPimToolDispatcher.parseISODate(noFrac)
    check(d2 != nil,
          "parseISONoFractional",
          "should parse '\(noFrac)'. Got nil")

    // 带 timezone offset
    let withTZ = "2025-01-01T18:00:00+08:00"
    let d3 = MacosPimToolDispatcher.parseISODate(withTZ)
    check(d3 != nil,
          "parseISOWithTZOffset",
          "should parse '\(withTZ)'. Got nil")

    // 空字符串 → nil
    let empty = MacosPimToolDispatcher.parseISODate("")
    check(empty == nil,
          "parseISOEmptyIsNil",
          "should return nil for empty string. Got \(String(describing: empty))")

    // 垃圾输入 → nil 不崩
    let garbage = MacosPimToolDispatcher.parseISODate("not a date")
    check(garbage == nil,
          "parseISOGarbageIsNil",
          "should return nil for garbage input. Got \(String(describing: garbage))")
}

// -----------------------------------------------------------------------------
// 4. dateToComponents: 标准化转换
// -----------------------------------------------------------------------------

print("")
print("[group] MacosPimToolDispatcher — dateToComponents preserves Y/M/D/H/M")
do {
    // 使用一个固定时间点
    var comps = DateComponents()
    comps.year = 2025
    comps.month = 1
    comps.day = 1
    comps.hour = 18
    comps.minute = 30
    let cal = Calendar.current
    guard let d = cal.date(from: comps) else {
        check(false, "fixtureDateBuilt", "could not construct test date from components")
        exit(1)
    }
    let out = MacosPimToolDispatcher.dateToComponents(d)
    check(out.year == 2025 && out.month == 1 && out.day == 1,
          "dateComponentsYMDPreserved",
          "should preserve Y/M/D. Got y=\(out.year ?? -1) m=\(out.month ?? -1) d=\(out.day ?? -1)")
    check(out.hour == 18 && out.minute == 30,
          "dateComponentsHourMinPreserved",
          "should preserve hour+minute. Got h=\(out.hour ?? -1) m=\(out.minute ?? -1)")
}

// -----------------------------------------------------------------------------
// 5. MacosPimToolRouter — register / unregister / maybeDispatch routing
// -----------------------------------------------------------------------------

print("")
print("[group] MacosPimToolRouter — registration + routing")
do {
    // 起手 router 没注册任何 dispatcher → maybeDispatch 应该返回 nil
    MacosPimToolRouter.shared.unregister()
    let r1 = await MacosPimToolRouter.shared.maybeDispatch(
        name: "macos_pim_reminders_list", args: [:], timeout: 2.0
    )
    check(r1 == nil,
          "unregisteredRouterReturnsNil",
          "unregistered router should return nil for any name. Got non-nil")

    let store = EKEventStore()
    let d = MacosPimToolDispatcher(store: store, timeoutSeconds: 2.0)
    MacosPimToolRouter.shared.register(dispatcher: d)

    // foreign method → 注册了但 dispatcher 不认领 → router 仍 nil (fallthrough)
    let r2 = await MacosPimToolRouter.shared.maybeDispatch(
        name: "notion_search_pages", args: [:], timeout: 2.0
    )
    check(r2 == nil,
          "registeredRouterStillNilForForeign",
          "router should return nil for method not in supportedMethods (fallthrough). Got non-nil")

    // 已知 method → router 应该 dispatch (return non-nil). 实际调用会因为没 TCC
    // 返回 PERMISSION_DENIED — 但 router 自己只关心"是否 route"; 不为 nil 就对。
    let r3 = await MacosPimToolRouter.shared.maybeDispatch(
        name: "macos_pim_lists_summary", args: [:], timeout: 5.0
    )
    check(r3 != nil,
          "registeredRouterRoutesSupportedMethod",
          "router should NOT return nil for supportedMethod. Got nil")

    // 清理 — singleton 不要污染下一次运行
    MacosPimToolRouter.shared.unregister()
}

// -----------------------------------------------------------------------------
// 6. MacosPimEmitter — init 不崩 + connectorId 正确
// -----------------------------------------------------------------------------

print("")
print("[group] MacosPimEmitter — init + transport wired correctly")

// 复用 ConnectorsBaseChecks 的 MockTransport pattern (不需要 actor — 我们这里
// 只 check init 路径不副作用; 不调 start, 不实际 emit)。
actor MockTransportForPim: EmitterTransport {
    var sendCount = 0
    func send(envelope: [String: Any]) async throws {
        sendCount += 1
    }
    func snapshot() -> Int { return sendCount }
}

do {
    let mock = MockTransportForPim()
    let emitter = MacosPimEmitter(transport: mock, pollIntervalSec: 60)
    check(emitter.connectorId == "macos_pim",
          "emitterConnectorId",
          "MacosPimEmitter.connectorId should be 'macos_pim'. Got '\(emitter.connectorId)'")
    check(emitter.pollIntervalSec == 60,
          "emitterPollIntervalDefault",
          "pollIntervalSec should default to 60. Got \(emitter.pollIntervalSec)")
    // pollIntervalSec clamp: 极小值被 clamp 到 5
    let fast = MacosPimEmitter(transport: mock, pollIntervalSec: 1)
    check(fast.pollIntervalSec == 5,
          "emitterPollIntervalClamped",
          "pollIntervalSec < 5 should clamp to 5. Got \(fast.pollIntervalSec)")
    // 不调 start() — 那会注册 NotificationCenter observer + DispatchSourceTimer
    // 副作用, 单测路径不需要。
}

// -----------------------------------------------------------------------------
// 7. Serialize 不崩 even on minimal EKEvent/EKReminder
// -----------------------------------------------------------------------------

print("")
print("[group] MacosPimEmitter — serialize handles minimal EK objects")
do {
    let store = EKEventStore()
    // EKReminder — 不 save, 只 in-memory; 测 serialize 不读 storage
    let reminder = EKReminder(eventStore: store)
    reminder.title = "测试 reminder"
    let payload = MacosPimEmitter.serializeReminder(reminder)
    check(payload["title"] as? String == "测试 reminder",
          "serializeReminderTitle",
          "serializeReminder should preserve title. Got \(String(describing: payload["title"]))")
    check(payload["completed"] as? Bool == false,
          "serializeReminderCompletedDefault",
          "new EKReminder should be completed=false. Got \(String(describing: payload["completed"]))")
    check(payload["has_notes"] as? Bool == false,
          "serializeReminderNoNotesByDefault",
          "new EKReminder without notes should be has_notes=false")
    // priority=0 → "none"
    check(payload["priority"] as? String == "none",
          "serializeReminderPriorityNone",
          "default EKReminder priority=0 should map to 'none'. Got \(String(describing: payload["priority"]))")

    // EKEvent — same shape check
    let event = EKEvent(eventStore: store)
    event.title = "Verification code 123456"  // 应该被 sanitize 成 <redacted>
    event.startDate = Date()
    event.endDate = Date().addingTimeInterval(3600)
    let ep = MacosPimEmitter.serializeCalendarEvent(event)
    check(ep["title"] as? String == "<redacted-title>",
          "serializeEventTitleSanitized",
          "title with 'verification code' should be redacted by BaseEmitter.sanitizeTitle. Got \(String(describing: ep["title"]))")
    check((ep["start"] as? String) != nil && (ep["end"] as? String) != nil,
          "serializeEventStartEndPresent",
          "start/end should be ISO8601 strings")
    check(ep["all_day"] as? Bool == false,
          "serializeEventAllDayDefault",
          "default event should not be all_day")
}

// -----------------------------------------------------------------------------
// Summary
// -----------------------------------------------------------------------------

print("")
if failures.isEmpty {
    print("==> summary: \(passed) passed, 0 failed")
    exit(0)
} else {
    print("==> summary: \(passed) passed, \(failures.count) failed")
    print("")
    print("FAILURES:")
    for f in failures {
        print("  - \(f)")
    }
    exit(1)
}
