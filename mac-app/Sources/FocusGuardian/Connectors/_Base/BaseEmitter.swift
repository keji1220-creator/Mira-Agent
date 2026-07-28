import Foundation

// =============================================================================
// BaseEmitter — mac-app side 共享 "pure event emitter" 基类。
//
// 把"组装 envelope → 发送到 daemon → 静默 fail"的通用逻辑放在这里,
// 让 mac-app side connectors 不再各自复制粘贴
// emitter 骨架。subclass 只需:
//
//   1. 在 init 里固定 connectorId, 把 transport 传上来。
//   2. 暴露 typed 方法 (e.g. notifyNoteCreated / notifyAppointmentChanged),
//      内部组装 payload dict 再走 self.emit(...)。
//
// 故意 NOT 用 protocol: connector subclass 数量小 (~5), 跨 connector 行为
// 一致 (sanitize / ISO8601 / 静默 fail / retry), 用 abstract base class +
// final emit 实现成本最低, 也比 protocol + default impl 更易调试 (堆栈一目
// 了然)。
//
// 设计契约 (子类不能违反):
//
//   - emit 是 fire-and-forget: 异步 detached Task, 调用者立刻返回。
//     连接器永远不能阻塞 mac-app 的 hot path (e.g. obsidian FSEvents 回调,
//     mail Apple Script 拉到事件那一刻)。
//   - 失败永远 silent: daemon socket 不通 / 反序列化失败 / writeLine 抛错,
//     全部走 NSLog + Log.e, 不弹 UI 通知不抛错。emitter 契约就是"不打扰
//     用户"。
//   - retry 有上限: 3 次, 指数 backoff (1s / 2s / 4s)。超过即丢弃, 数据
//     不持久化重放；这是"近 real-time, allow tail loss"而不是
//     "at-least-once delivery"。
//
// 抽象边界:
//
//   - BaseEmitter 不知道任何 connector 的业务 payload schema —
//     payload 由 subclass 组装好后整体作为 [String: Any] 传入。
//   - BaseEmitter 知道 envelope 的外层 shape: {source, type, time, payload}。
//     这个 shape 跟 ScreenTriggerEngine + HermesBackend.sendTriggerEvent
//     完全一致, 所以新 connector 接入 daemon 端无需改 router。
//
// 见 ScreenTriggerEngine.swift §payload doc 作为 reference 实现。
// =============================================================================

/// 把 envelope 发到 daemon 的传输抽象。生产代码用 HermesBackend (其
/// `sendTriggerEvent(payload:)` 已经 wrap 了 Unix socket); 单测注入
/// mock 实现来检查 envelope 内容 / 模拟 daemon 不通。
///
/// 故意写成 protocol 而不是直接拿 HermesBackend 的指针: 1) 单测时不
/// 想拉起整个 launchd 链, 2) 避免 emitter 与具体 daemon transport 耦合。
protocol EmitterTransport: AnyObject {
    /// 把一条 envelope 异步发出去。throws = 这一次发送失败, BaseEmitter
    /// 会根据 retry 策略决定是否再试。**永远不要在这里弹 UI 通知**:
    /// transport 是 dumb pipe, decision 留给 BaseEmitter。
    func send(envelope: [String: Any]) async throws
}

/// 4 个 mac-app side connector 共享的 emitter 基类。
///
/// **子类不要 override `emitEnvelope` / `sanitizeTitle` / `isoString`**
/// (final 标记防止)。如果子类有 connector-specific 的 sanitize 需求,
/// 在 subclass 自己加 helper 并在 typed 方法里在调 emitEnvelope 前就处理
/// 完。
class BaseEmitter: @unchecked Sendable {

    // MARK: - Stored config

    /// envelope 的 `source` 字段。daemon-side 的 triggers/sources/<name>.py
    /// matcher 通过这个字段 dispatch — 必须跟 daemon 端 source 名严格对齐。
    /// e.g. "macos_pim", "mail", "obsidian"。
    let connectorId: String

    /// 实际把 envelope 投递到 daemon 的传输。生产环境 = HermesBackend
    /// (它内部走 ~/.focusguardian/runtime/macapp.sock); 测试环境 = mock。
    private let transport: EmitterTransport

    /// 单次 emit 的总 retry 次数上限。包含首发 (so 3 = 首发 + 2 次重试)。
    /// 默认 3, subclass init 时可覆盖。
    private let maxAttempts: Int

    /// 第 N 次重试前 sleep 的秒数: backoffBaseSec * 2^(attempt-1)。
    /// 默认 1s → 1s / 2s / 4s。
    private let backoffBaseSec: Double

    // MARK: - Shared formatters

    /// envelope `time` 字段用的 RFC 3339 / ISO8601 formatter,
    /// `withInternetDateTime + withFractionalSeconds` = `2025-01-01T03:00:00.123Z`
    /// 跟 ScreenTriggerEngine 输出一致, daemon 端不需要 per-source 分流。
    /// formatOptions 一旦构造好, formatter 本身就是 thread-safe (DateFormatter
    /// 不是, 但 ISO8601DateFormatter 是)。
    static let isoFormatter: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    // MARK: - Init

    /// - Parameters:
    ///   - connectorId: e.g. "macos_pim" — 必须跟 daemon 端 source 字符串
    ///     严格一致, 否则 trigger router 静默丢弃。
    ///   - transport: 实际把 envelope 投递到 daemon 的传输。生产环境
    ///     用 `HermesBackendEmitterTransport` (本文件后半部分)。
    ///   - maxAttempts: 总尝试次数 (含首发)。默认 3。≥ 1。
    ///   - backoffBaseSec: 重试间 sleep 起点。默认 1.0s, 指数翻倍。
    init(
        connectorId: String,
        transport: EmitterTransport,
        maxAttempts: Int = 3,
        backoffBaseSec: Double = 1.0
    ) {
        // 防御性 clamp — connector 写错也不让 emitter 退化成"无重试"。
        self.connectorId = connectorId
        self.transport = transport
        self.maxAttempts = max(1, maxAttempts)
        self.backoffBaseSec = max(0.0, backoffBaseSec)
    }

    // MARK: - Public emit API (子类调用)

    /// 组装 envelope 并异步投递到 daemon。
    ///
    /// 失败策略:
    /// - 最多 `maxAttempts` 次尝试; 每次失败间隔 `backoffBaseSec * 2^(n-1)` 秒。
    /// - 全部失败 → NSLog + Log.e, 丢弃。**不抛错** — 这是 emitter 的
    ///   核心契约, 调用者已经把上下文 commit 给业务逻辑, 不应该被 daemon
    ///   暂时不可达拽下来。
    ///
    /// - Parameters:
    ///   - eventType: envelope `type` 字段。subclass 选定 taxonomy
    ///     (e.g. "obsidian.note_created", "macos_pim.reminders_changed")。
    ///   - payload: connector-specific 业务数据。BaseEmitter 不审计内容,
    ///     subclass 必须保证不放敏感原文 (密码 / TOTP) — 跟 ScreenTrigger
    ///     的 sanitizeTitle 同一层契约。
    ///   - firedAt: 事件发生时间, 默认 `Date()` (i.e. emit 调用时)。
    ///     subclass 在事件源头能拿到更准的时间戳时应该传入 — 真实事件时间
    ///     比 emit 时间更有用 (例: Obsidian FSEvent 触发到 emit 调用之间
    ///     可能有 ms 级 debounce)。
    final func emitEnvelope(
        eventType: String,
        payload: [String: Any],
        firedAt: Date = Date()
    ) {
        // 组 envelope 在调用线程上做 (`JSONSerialization` 用 dict-of-Any
        // 时性能足够); 网络 IO 才放 detached Task。这样 envelope 在调用
        // 现场就被快照, 后续业务代码修改 payload dict 不会影响 in-flight
        // envelope。
        let envelope: [String: Any] = [
            "source": connectorId,
            "type": eventType,
            "time": Self.isoFormatter.string(from: firedAt),
            "payload": payload,
        ]

        // detached + utility QoS: 不阻塞 caller, 不抢 UI 优先级。
        // 错误统一在 Task 内 swallow — 这是 emitter 契约的核心。
        let cid = self.connectorId
        let maxN = self.maxAttempts
        let base = self.backoffBaseSec
        let txp = self.transport
        Task.detached(priority: .utility) {
            await Self.sendWithRetry(
                envelope: envelope,
                eventType: eventType,
                connectorId: cid,
                maxAttempts: maxN,
                backoffBaseSec: base,
                transport: txp
            )
        }
    }

    // MARK: - 共享 sanitize / formatter helpers (subclass 直接调)

    /// 复用 ScreenTriggerEngine.sanitizeTitle 那套逻辑: 限长 + 关键词
    /// blocklist 撞击替换。subclass 拿来给 window_title / 邮件 subject /
    /// note path 这种"可能不小心带密码"的字段用。
    ///
    /// 不是普适脱敏 — 真正的脱敏应该在数据源头 (mail body / note content)
    /// 由 connector subclass 写更严格的规则。这个函数只是 first-line of
    /// defense, 防 obvious-OTP-in-title 那种 case。
    static func sanitizeTitle(_ raw: String, maxLen: Int = 200) -> String {
        // 1. 去空白后限长 — 防超长字符串拖慢后续 regex / contains 检查。
        var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if s.count > maxLen {
            s = String(s.prefix(maxLen))
        }
        // 2. 也过滤 ASCII control characters (除了 \n \t) — daemon 那边
        //    JSON serialization 也能 handle, 但日志里看到原始 control char
        //    会让人困惑。 等 PII 也别让它穿过。
        let scalars = s.unicodeScalars.filter { scalar in
            let v = scalar.value
            if v == 0x09 || v == 0x0A || v == 0x0D { return true }  // tab/LF/CR
            return v >= 0x20 && v != 0x7F                            // printable
        }
        s = String(String.UnicodeScalarView(scalars))
        // 3. obvious OTP / passcode blocklist (同 ScreenTrigger)。
        let lower = s.lowercased()
        if lower.contains("password") || lower.contains("passcode") ||
           lower.contains("verification code") || lower.contains("one-time") {
            return "<redacted-title>"
        }
        return s
    }

    /// 按 RFC 3339 / ISO8601 ms-精度格式化 — connector subclass 在 payload
    /// 里需要带额外时间戳字段时直接调这个, 不要自己 new 一个 formatter。
    static func isoString(from date: Date) -> String {
        isoFormatter.string(from: date)
    }

    // MARK: - 内部 retry 循环

    /// 静态版 send + 指数 backoff retry。
    ///
    /// 故意写成 static 接收所有参数: emitEnvelope 在调用现场已经 capture
    /// 了 self 的不可变字段 (connectorId / maxAttempts / backoffBaseSec /
    /// transport), 没必要让 Task closure 捕获 `self` 引用 — emitter 多半
    /// 是长生命周期的, 但减少 retain count 操作能让 hot path 更便宜。
    private static func sendWithRetry(
        envelope: [String: Any],
        eventType: String,
        connectorId: String,
        maxAttempts: Int,
        backoffBaseSec: Double,
        transport: EmitterTransport
    ) async {
        var lastError: Error?
        for attempt in 1...maxAttempts {
            do {
                try await transport.send(envelope: envelope)
                if attempt > 1 {
                    NSLog(
                        "[FG.Emitter:%@] sent type=%@ after %d attempts",
                        connectorId, eventType, attempt
                    )
                }
                return
            } catch {
                lastError = error
                // 最后一次失败不再 sleep — 直接落到下面统一 log。
                guard attempt < maxAttempts else { break }
                let delaySec = backoffBaseSec * pow(2.0, Double(attempt - 1))
                let nanos = UInt64(delaySec * 1_000_000_000)
                if nanos > 0 {
                    try? await Task.sleep(nanoseconds: nanos)
                }
            }
        }
        // 全部 attempt 用完都失败 — 走 silent fail 契约: NSLog 留底,
        // 不抛错不弹 UI。
        let errMsg = lastError.map { $0.localizedDescription } ?? "<unknown>"
        NSLog(
            "[FG.Emitter:%@] drop type=%@ after %d attempts: %@",
            connectorId, eventType, maxAttempts, errMsg
        )
    }
}

/// transport 层错误。emitter 不区分这些 — 都走 retry → silent fail。
/// 单独列出来主要是为了 NSLog 时能看到 root cause 类别。
///
/// 故意定义在 BaseEmitter.swift 而不是和具体 transport 实现 (例:
/// HermesBackendEmitterTransport) 同文件: subclass / 测试 mock 都
/// 可能复用这套错误 kind, 不应该跟某个具体 transport 绑死。
enum EmitterTransportError: LocalizedError {
    case backendUnavailable

    var errorDescription: String? {
        switch self {
        case .backendUnavailable:
            return "transport backend reference was released before send completed"
        }
    }
}
