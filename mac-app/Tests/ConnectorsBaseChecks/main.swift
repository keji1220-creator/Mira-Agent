import Foundation

// =============================================================================
// ConnectorsBaseChecks — plain-Swift assertion runner for the connector
// base classes (BaseEmitter + MacAppReverseRPCToolBase).
//
//   - 不依赖 XCTest (CLT-only 机器没有 XCTest.framework)
//   - 通过 symlink 把生产源文件链进 test target → zero drift
//   - 退出码 0 = all pass, 1 = 任一 fail
//
// 覆盖目标:
//   * BaseEmitter (5+ assertion): envelope shape, sanitize, ISO8601, 静默
//     fail, retry-then-give-up
//   * MacAppReverseRPCToolBase (5+ assertion): method validation, dispatch
//     route, timeout, error wrapping shape
//
// Run with: swift run ConnectorsBaseChecks
// =============================================================================

var failures: [String] = []
var passed = 0

/// 不 fail-fast — 跑完所有断言后统一报告, 一次能看到全部问题。
func check(_ condition: @autoclosure () -> Bool, _ name: String, _ msg: String) {
    if condition() {
        passed += 1
        print("  PASS  \(name)")
    } else {
        failures.append("\(name): \(msg)")
        print("  FAIL  \(name) — \(msg)")
    }
}

/// 等待异步操作完成 — emitter 用 Task.detached, 调用 emitEnvelope 之后
/// 实际发送在另一条线程。测试里我们 sleep 几个 100ms 给 Task 跑完。
/// 不靠 expectation/condvar 因为 dispatcher 是裸 fire-and-forget,
/// 不暴露 completion signal — 故意这么设计 (emitter 契约是 fire-forget)。
func sleepMs(_ ms: Int) {
    Thread.sleep(forTimeInterval: Double(ms) / 1000.0)
}

// -----------------------------------------------------------------------------
// Mock EmitterTransport — 收集 envelope, 可选模拟错误。
//
// 用 actor 包 mutable state 让多 attempt retry 不出 data race。
// -----------------------------------------------------------------------------

actor MockTransport: EmitterTransport {
    var received: [[String: Any]] = []
    var sendCount = 0
    /// 如果设置, send 抛这个错; 配合 failFirstN 用来模拟"前 N 次失败,
    /// 后续成功"。
    var failError: Error? = nil
    /// 前几次 send 失败 — 之后成功 (failError 置空)。
    var failFirstN: Int = 0

    init(failError: Error? = nil, failFirstN: Int = 0) {
        self.failError = failError
        self.failFirstN = failFirstN
    }

    func send(envelope: [String: Any]) async throws {
        sendCount += 1
        if let err = failError, sendCount <= failFirstN || failFirstN == Int.max {
            throw err
        }
        received.append(envelope)
    }

    func snapshot() -> (sendCount: Int, received: [[String: Any]]) {
        return (sendCount, received)
    }
}

/// MockTransport 是 actor 但 EmitterTransport 协议没标 actor-isolated —
/// 用一个 nonisolated wrapper 桥接, 让 BaseEmitter 能调 (BaseEmitter 用的是
/// `try await transport.send(...)`, 已经是 async context, 直接调 actor 方法
/// 可以)。
///
/// 实际上 actor 实例本身就 conform protocol — protocol 方法是 async throws,
/// actor 方法也是 async throws, Swift 自动桥接。所以不需要 wrapper。

// -----------------------------------------------------------------------------
// BaseEmitter checks
// -----------------------------------------------------------------------------

print("==> ConnectorsBaseChecks")
print("")
print("[group] BaseEmitter — envelope shape")
do {
    let mock = MockTransport()
    let emitter = BaseEmitter(connectorId: "test_source", transport: mock)
    let payload: [String: Any] = ["foo": "bar", "n": 42]
    emitter.emitEnvelope(eventType: "test.event_type", payload: payload)

    // 等 Task.detached 跑完。retry 有 backoff, 但 mock 不抛错应该一次性成功。
    // 给 500ms 余量 (Task 调度 + actor hop)。
    sleepMs(500)

    let snap = await mock.snapshot()
    check(snap.sendCount == 1,
          "envelopeSentOnce",
          "BaseEmitter should send envelope exactly once when transport succeeds. Got sendCount=\(snap.sendCount)")
    check(snap.received.count == 1,
          "envelopeReceivedOnce",
          "MockTransport should have received exactly 1 envelope. Got \(snap.received.count)")

    if let env = snap.received.first {
        check(env["source"] as? String == "test_source",
              "envelopeHasSourceField",
              "envelope.source must equal connectorId. Got \(env["source"] ?? "nil")")
        check(env["type"] as? String == "test.event_type",
              "envelopeHasTypeField",
              "envelope.type must equal eventType. Got \(env["type"] ?? "nil")")
        check(env["time"] is String,
              "envelopeHasTimeField",
              "envelope.time must be a String (ISO8601). Got \(type(of: env["time"] ?? "<missing>"))")
        // ISO8601 with fractional seconds
        // 检查 the basics: 包含 'T' 和 'Z' / '+' offset
        let timeStr = (env["time"] as? String) ?? ""
        check(timeStr.contains("T") && (timeStr.contains("Z") || timeStr.contains("+")),
              "envelopeTimeIsISO8601",
              "envelope.time should be RFC3339 / ISO8601 format. Got '\(timeStr)'")
        if let pl = env["payload"] as? [String: Any] {
            check(pl["foo"] as? String == "bar" && pl["n"] as? Int == 42,
                  "envelopePayloadPreserved",
                  "envelope.payload should preserve all caller-provided keys verbatim")
        } else {
            check(false, "envelopePayloadIsDict",
                  "envelope.payload should be a [String: Any] dict")
        }
    } else {
        check(false, "envelopePresent", "no envelope received at all")
    }
}

print("")
print("[group] BaseEmitter — sanitizeTitle filters control chars + OTP keywords")
do {
    // Control chars: should be stripped
    let dirty = "hello\u{0001}world\u{0008}foo"
    let clean = BaseEmitter.sanitizeTitle(dirty)
    check(!clean.contains("\u{0001}") && !clean.contains("\u{0008}"),
          "sanitizeTitleStripsControlChars",
          "sanitizeTitle must strip ASCII control chars (0x01-0x1F except tab/LF/CR). Got: '\(clean)'")
    check(clean == "helloworldfoo",
          "sanitizeTitleStripsExactly",
          "sanitizeTitle should give 'helloworldfoo' for clean output. Got: '\(clean)'")

    // OTP keyword should redact
    let otpTitle = "Your verification code is 123456"
    let red = BaseEmitter.sanitizeTitle(otpTitle)
    check(red == "<redacted-title>",
          "sanitizeTitleRedactsOTP",
          "sanitizeTitle must redact titles containing 'verification code'. Got: '\(red)'")

    // Length cap
    let longRaw = String(repeating: "a", count: 500)
    let capped = BaseEmitter.sanitizeTitle(longRaw, maxLen: 200)
    check(capped.count == 200,
          "sanitizeTitleCapsLength",
          "sanitizeTitle must cap at maxLen. Got length \(capped.count) for maxLen=200")
}

print("")
print("[group] BaseEmitter — isoString format")
do {
    let date = Date(timeIntervalSince1970: 1_716_249_600) // 固定时间
    let s = BaseEmitter.isoString(from: date)
    check(s.contains("T") && (s.contains("Z") || s.contains("+")),
          "isoStringIsRFC3339",
          "isoString should produce RFC3339-compatible output. Got: '\(s)'")
    check(s.contains("."),
          "isoStringHasFractionalSeconds",
          "isoString should include fractional seconds (per ScreenTriggerEngine convention). Got: '\(s)'")
}

print("")
print("[group] BaseEmitter — silent fail on transport failure")
do {
    enum TestError: Error { case simulated }
    // 让 transport 永远失败 — 模拟 daemon 不通。
    let mock = MockTransport(failError: TestError.simulated, failFirstN: Int.max)
    // 用 0 backoff 让 3 次 retry 几乎立刻结束 — 避免测试运行变慢。
    let emitter = BaseEmitter(
        connectorId: "test_silent_fail",
        transport: mock,
        maxAttempts: 3,
        backoffBaseSec: 0.0
    )
    // 这个调用绝不能抛错 / crash — 它是 fire-and-forget, 静默 fail 是契约。
    // 我们调它本身就是验证 — 如果它抛错, 测试 binary 会 crash, 报告
    // 不出来。
    emitter.emitEnvelope(eventType: "test.will_fail", payload: ["x": 1])
    sleepMs(500)  // 给 retry 跑完

    let snap = await mock.snapshot()
    check(snap.sendCount == 3,
          "retryThreeTimes",
          "BaseEmitter should retry exactly maxAttempts=3 times. Got sendCount=\(snap.sendCount)")
    check(snap.received.isEmpty,
          "noEnvelopeOnTotalFailure",
          "MockTransport should never store envelope when send always throws. Got \(snap.received.count) stored.")
    // 如果走到这一行 → 没 crash → silent fail 契约成立。
    check(true,
          "silentFailDoesNotCrash",
          "emitEnvelope must not throw or crash even when all attempts fail")
}

print("")
print("[group] BaseEmitter — retry then success")
do {
    enum TestError: Error { case transient }
    // 前 2 次失败, 第 3 次成功。
    let mock = MockTransport(failError: TestError.transient, failFirstN: 2)
    let emitter = BaseEmitter(
        connectorId: "test_retry_success",
        transport: mock,
        maxAttempts: 3,
        backoffBaseSec: 0.0
    )
    emitter.emitEnvelope(eventType: "test.eventually_succeeds", payload: ["k": "v"])
    sleepMs(500)

    let snap = await mock.snapshot()
    check(snap.sendCount == 3,
          "retryUntilSuccess",
          "BaseEmitter should keep retrying until success or maxAttempts. Got sendCount=\(snap.sendCount)")
    check(snap.received.count == 1,
          "envelopeDeliveredAfterRetry",
          "MockTransport should receive exactly 1 envelope after 2 fail + 1 succeed. Got \(snap.received.count)")
}

// -----------------------------------------------------------------------------
// MacAppReverseRPCToolBase checks
// -----------------------------------------------------------------------------

/// 测试用 subclass — 暴露 3 个 method, 各自行为不同, 演示 base 的 dispatch 路径。
///
/// `@unchecked Sendable` restate: base 自己是 @unchecked Sendable, Swift 6
/// 要求 subclass 显式确认 — 我们这个测试 subclass 确实有 mutable 字段
/// (`lastCalledMethod` / `lastArgs`), 但单测里串行调用, 无并发写, 安全。
final class TestDispatcher: MacAppReverseRPCToolBase, @unchecked Sendable {
    var lastCalledMethod: String?
    var lastArgs: [String: Any]?

    override var supportedMethods: [String] {
        return ["test_echo", "test_throws_bad_args", "test_sleeps_forever"]
    }

    override func invoke(method: String, args: [String: Any]) async throws -> [String: Any] {
        lastCalledMethod = method
        lastArgs = args
        switch method {
        case "test_echo":
            return ["echoed": args]
        case "test_throws_bad_args":
            throw RPCError.badArgs(reason: "missing field 'x'")
        case "test_sleeps_forever":
            // 故意 sleep 比 timeout 还久 — 用来验证 base 的 timeout 兜底。
            try await Task.sleep(nanoseconds: 60_000_000_000) // 60s
            return ["never": "returned"]
        default:
            // 不应该到这里 — base 已经 method validation。
            throw RPCError.methodNotFound(method: method, connectorId: connectorId)
        }
    }
}

print("")
print("[group] MacAppReverseRPCToolBase — method validation")
do {
    let d = TestDispatcher(connectorId: "test_rpc", timeoutSeconds: 2.0)
    do {
        _ = try await d.dispatch(method: "not_in_whitelist", args: [:])
        check(false, "methodNotInSupportedThrows",
              "dispatch should throw RPCError.methodNotFound for unsupported method, but returned normally")
    } catch let rpc as RPCError {
        if case .methodNotFound(let m, let cid) = rpc {
            check(m == "not_in_whitelist" && cid == "test_rpc",
                  "methodNotFoundCarriesContext",
                  "methodNotFound should carry the offending method name + connectorId")
        } else {
            check(false, "methodNotFoundCorrectKind",
                  "expected methodNotFound but got \(rpc.kind)")
        }
    } catch {
        check(false, "methodNotFoundIsRPCError",
              "expected RPCError but got \(type(of: error)): \(error)")
    }
    // subclass invoke 不应该被调用 — base 在 dispatch 入口就拒绝。
    check(d.lastCalledMethod == nil,
          "rejectedMethodSkipsInvoke",
          "subclass.invoke should NOT be called when method validation fails. lastCalledMethod=\(d.lastCalledMethod ?? "nil")")
}

print("")
print("[group] MacAppReverseRPCToolBase — successful dispatch routes to invoke")
do {
    let d = TestDispatcher(connectorId: "test_rpc", timeoutSeconds: 2.0)
    let result = try? await d.dispatch(method: "test_echo", args: ["a": 1, "b": "two"])
    check(result != nil,
          "validMethodReturns",
          "dispatch should return non-nil result for valid method")
    if let r = result, let echoed = r["echoed"] as? [String: Any] {
        check(echoed["a"] as? Int == 1 && echoed["b"] as? String == "two",
              "argsPassedThroughToInvoke",
              "args should pass through to invoke verbatim")
    } else {
        check(false, "resultShape", "dispatch result should be {echoed: <args>}")
    }
    check(d.lastCalledMethod == "test_echo",
          "invokeCalledForValidMethod",
          "subclass.invoke should be called for valid method")
}

print("")
print("[group] MacAppReverseRPCToolBase — timeout wraps invoke")
do {
    // timeout 1s, invoke sleep 60s → 应该 1s 后 throw RPCError.timeout。
    let d = TestDispatcher(connectorId: "test_rpc", timeoutSeconds: 1.0)
    let startedAt = Date()
    do {
        _ = try await d.dispatch(method: "test_sleeps_forever", args: [:])
        check(false, "timeoutTriggers",
              "dispatch should throw RPCError.timeout when invoke exceeds timeoutSeconds, but returned normally")
    } catch let rpc as RPCError {
        if case .timeout(let secs) = rpc {
            check(secs == 1.0,
                  "timeoutCarriesSeconds",
                  "RPCError.timeout should carry the configured timeoutSeconds=1.0. Got \(secs)")
        } else {
            check(false, "timeoutCorrectKind",
                  "expected timeout but got \(rpc.kind): \(rpc.message)")
        }
    } catch {
        check(false, "timeoutIsRPCError",
              "expected RPCError but got \(type(of: error)): \(error)")
    }
    let elapsed = Date().timeIntervalSince(startedAt)
    // 应该 ~1s 就 timeout, 留 ~3s 余量给 Task 调度 / actor hop。如果 > 5s 说明
    // timeout 完全没生效。
    check(elapsed < 5.0,
          "timeoutDoesNotWaitFullSleep",
          "dispatch should return within ~1s of timeout, not the full 60s sleep. Got elapsed=\(elapsed)s")
}

print("")
print("[group] MacAppReverseRPCToolBase — error envelope shape")
do {
    let d = TestDispatcher(connectorId: "test_rpc", timeoutSeconds: 2.0)
    do {
        _ = try await d.dispatch(method: "test_throws_bad_args", args: [:])
        check(false, "subclassErrorPropagates",
              "dispatch should re-throw RPCError from invoke, but returned normally")
    } catch let rpc as RPCError {
        if case .badArgs = rpc {
            check(true, "subclassRPCErrorPassesThrough",
                  "subclass-thrown RPCError should pass through with same kind")
        } else {
            check(false, "subclassErrorKindPreserved",
                  "expected badArgs but got \(rpc.kind)")
        }
        // 测试静态 envelope helper 的 shape
        let env = MacAppReverseRPCToolBase.errorEnvelope(from: rpc)
        if let errBody = env["error"] as? [String: Any] {
            check(errBody["kind"] as? String == "bad_args",
                  "errorEnvelopeHasKind",
                  "errorEnvelope.error.kind should equal RPCError.kind. Got \(errBody["kind"] ?? "nil")")
            check(errBody["message"] is String,
                  "errorEnvelopeHasMessage",
                  "errorEnvelope.error.message should be String. Got \(type(of: errBody["message"] ?? "<missing>"))")
        } else {
            check(false, "errorEnvelopeShape",
                  "errorEnvelope should be {error: {kind, message}}")
        }
    } catch {
        check(false, "subclassErrorIsRPCError",
              "expected RPCError but got \(type(of: error)): \(error)")
    }
}

print("")
print("[group] MacAppReverseRPCToolBase — non-RPCError gets wrapped as toolError")
do {
    enum CustomError: Error { case oopsie }

    /// subclass 抛非 RPCError, base 应该 wrap 成 toolError。
    final class WrappingDispatcher: MacAppReverseRPCToolBase, @unchecked Sendable {
        override var supportedMethods: [String] { ["raises_custom"] }
        override func invoke(method: String, args: [String: Any]) async throws -> [String: Any] {
            throw CustomError.oopsie
        }
    }

    let d = WrappingDispatcher(connectorId: "wrap_test", timeoutSeconds: 2.0)
    do {
        _ = try await d.dispatch(method: "raises_custom", args: [:])
        check(false, "nonRPCErrorWrapped",
              "dispatch should wrap non-RPCError as RPCError.toolError, but returned normally")
    } catch let rpc as RPCError {
        if case .toolError = rpc {
            check(true, "nonRPCErrorBecomesToolError",
                  "non-RPCError thrown by invoke should become RPCError.toolError")
        } else {
            check(false, "nonRPCErrorWrappedKind",
                  "expected toolError but got \(rpc.kind)")
        }
    } catch {
        check(false, "wrappedErrorIsRPCError",
              "expected RPCError but got \(type(of: error)): \(error)")
    }
}

// -----------------------------------------------------------------------------
// Summary
// -----------------------------------------------------------------------------
print("")
print("==> summary: \(passed) passed, \(failures.count) failed")
if !failures.isEmpty {
    print("")
    print("FAILURES:")
    for f in failures { print("  - \(f)") }
    exit(1)
}
exit(0)
