import Foundation

// =============================================================================
// MacAppReverseRPCToolBase — mac-app side 共享 reverse-RPC dispatcher 基类。
//
// "Reverse-RPC" 指的是: daemon (Python 那一端) 是 caller, mac-app 是 callee。
// 通过 daemon → mac 的请求线 (HermesBackend.handleHermesRequest), daemon 用
// method=fg_tool / params={name, args} 把工具调用转发到 mac-app 侧执行 ——
// 因为有些 macOS 工具 (Reminders / Calendar / Mail / AX 操作) 只能在 mac-app
// 进程内 (mac-app 持有 EventKit / AppleScript / TCC 授权)。
//
// 已有的 DefaultFgToolDispatcher (HermesBackend.swift 末尾) 把 fg_tool 名映射
// 到 `IndustrialComputerUseTools.all` (computer-use / screenshot 那批)。但
// connector 工具 — macos_pim_reminders_list / mail_compose_draft / 等等 —
// 用的是同一条 reverse-RPC 通路, 只是 method 名空间不同, dispatch 表不同。
//
// 这个 base 把 "怎么把一组 method 名 → handler 函数注册起来 + dispatch +
// 错误包装" 抽出来, 让 macos_pim + mail subclass 只关心 "这个 method 名做
// 什么具体的事"。
//
// 设计目标:
//
//   1. method 验证: 不在 supportedMethods 里的调用立刻 throw methodNotFound,
//      不让一个 typo 静默吃掉 daemon-side 的工具调用。
//   2. timeout: macOS API 偶尔 hang (EventKit 大批量 query / AppleScript 卡 Mail.app)。
//      base 强制每个 dispatch 套一层 30s 上限, 防 daemon ReAct loop 被一个
//      tool call 挂死。
//   3. 错误包装: subclass 抛出的 typed error → 统一 `{kind, message, details?}`
//      envelope, daemon 端 ToolCallEnd 拿到结构化错误而不是"unknown".
//
// 设计反例 (subclass 别这么做):
//
//   - 不要 override `dispatch`, override `invoke(method:args:)`。dispatch 是
//     final, 它做 method 验证 + timeout 包装; subclass 只实现 invoke 即可。
//   - 不要在 invoke 里偷偷重抛 RPCError 用别的 kind 名 — 那是 base 的工作。
//     subclass 抛 connector-specific error type, base 把它 wrap 成
//     `{kind: "tool_error", details: <localizedDescription>}`。
//
// 见 HermesBackend.swift §"Reverse RPC: hermes → mac" 看 daemon-side 是怎么
// 调过来的 (FgToolDispatcher.dispatch)。
//
// =============================================================================

/// reverse-RPC 错误。
///
/// 设计为公开 enum 而不是 LocalizedError struct: kind 字符串 daemon 那
/// 边需要 pattern match, struct 包不住 (Codable 会把 enum case 序成
/// 大括号包对象, 不友好)。
public enum RPCError: Error, Equatable {
    /// method 名不在 supportedMethods 里。subclass 不会看到 — base 在 dispatch
    /// 入口就 throw 了。
    case methodNotFound(method: String, connectorId: String)

    /// arg 缺失 / 类型错。Subclass 在 invoke 内手动抛 — 校验 args 太复杂
    /// 不强制 base 做, 但鼓励 subclass 用这个 kind 统一回报。
    case badArgs(reason: String)

    /// invoke 执行超过 dispatch 的 timeout 上限。base 自动抛。
    case timeout(seconds: Double)

    /// 通用工具错误 — subclass 抛任何其它 Error, base 包装成这个 kind。
    /// `underlying` 字段在 envelope 里展开为 `details`。
    case toolError(underlyingDescription: String)

    /// 用于序列化到 daemon 端: 一个统一 kind 字符串。
    public var kind: String {
        switch self {
        case .methodNotFound: return "method_not_found"
        case .badArgs:        return "bad_args"
        case .timeout:        return "timeout"
        case .toolError:      return "tool_error"
        }
    }

    /// 人类可读, 写日志 + envelope 的 message 字段。
    public var message: String {
        switch self {
        case .methodNotFound(let m, let cid):
            return "method '\(m)' not supported by connector '\(cid)'"
        case .badArgs(let reason):
            return "bad arguments: \(reason)"
        case .timeout(let secs):
            return "dispatch timeout exceeded \(Int(secs))s"
        case .toolError(let desc):
            return desc
        }
    }
}

/// mac-app side reverse-RPC base class。
///
/// 用法 (macos_pim subclass 的样子):
///
///     final class MacosPimToolDispatcher: MacAppReverseRPCToolBase {
///         init() {
///             super.init(connectorId: "macos_pim", timeoutSeconds: 30.0)
///         }
///
///         override var supportedMethods: [String] {
///             [
///                 "macos_pim_reminders_list",
///                 "macos_pim_reminders_create",
///                 "macos_pim_calendar_events_today",
///                 // ... 8 个 tool 全列出
///             ]
///         }
///
///         override func invoke(method: String, args: [String: Any]) async throws -> [String: Any] {
///             switch method {
///             case "macos_pim_reminders_list":
///                 return try await remindersList(args: args)
///             case "macos_pim_reminders_create":
///                 return try await remindersCreate(args: args)
///             // ...
///             default:
///                 // 不会到这里 — base 已经做了 method validation
///                 throw RPCError.methodNotFound(method: method, connectorId: connectorId)
///             }
///         }
///     }
///
/// **不要 override `dispatch`** — final 标记防止。
class MacAppReverseRPCToolBase: @unchecked Sendable {

    // MARK: - Stored config

    /// 跟 BaseEmitter.connectorId 同义, 跟 daemon 端 source 字符串严格对齐。
    /// 错误 envelope 里会带上, 方便 daemon-side ReAct loop 知道哪个 connector
    /// 报错。
    let connectorId: String

    /// 单次 invoke 的 wallclock 上限。超过 base 抛 `RPCError.timeout`。
    /// 默认 30s — 跟 HermesBackend 默认 fgToolTimeoutSeconds 一致, 这样
    /// daemon 那边不会还没 timeout, mac-app 这边已经 timeout 了 (避免重复
    /// 报错)。
    let timeoutSeconds: Double

    // MARK: - Subclass override points

    /// 这个 connector 暴露的 method 名白名单。subclass MUST override
    /// 给出实际方法名 — 默认空数组意味着所有调用都 throw methodNotFound。
    ///
    /// 故意写成 computed `var` 而不是 stored 字段: subclass 可以根据 init
    /// 时的 feature flag 动态生成列表 (e.g. "如果用户没授权日历, 不暴露
    /// calendar_* methods")。
    open var supportedMethods: [String] {
        return []
    }

    /// 实际执行 method 的入口。base 已经做了 method validation + timeout,
    /// subclass 只关心业务逻辑。
    ///
    /// - 返回值: tool 执行结果 dict, daemon 那边作为 `tool_call_end.result`
    ///   的 body 传给 LLM。
    /// - 抛错: 任意 Error 都可以抛, base 会捕获并 wrap 成 RPCError.toolError;
    ///   抛 RPCError.badArgs 是最佳实践 (能让 daemon 知道是 args 问题而非
    ///   内部错误)。
    open func invoke(method: String, args: [String: Any]) async throws -> [String: Any] {
        // 默认实现强制 subclass override — base 没有任何业务知识。
        throw RPCError.methodNotFound(method: method, connectorId: connectorId)
    }

    // MARK: - Init

    /// - Parameters:
    ///   - connectorId: 同 BaseEmitter, e.g. "macos_pim"。
    ///   - timeoutSeconds: 默认 30s, 对应 HermesBackend.Config.fgToolTimeoutSeconds。
    ///     允许 subclass 调低 (例: pure local 操作 5s 足够) 或调高
    ///     (e.g. mail 大量 thread 拉取 60s)。
    init(connectorId: String, timeoutSeconds: Double = 30.0) {
        self.connectorId = connectorId
        // 防御性 clamp: 0 / 负数会让 Task.sleep 立刻返回, 工具直接全部
        // timeout — 不是我们想要的 fail-closed 行为。最小 1s, 最大 600s
        // (10 分钟 — 任何工具运行超过 10 分钟一定是出问题了)。
        self.timeoutSeconds = max(1.0, min(timeoutSeconds, 600.0))
    }

    // MARK: - Public dispatch entry (called from FgToolDispatcher)

    /// daemon 走 reverse-RPC 调过来, FgToolDispatcher 把 method 名落到我们
    /// 这边 → 调用这个 dispatch。base 负责:
    ///
    ///   1. method 名校验 (不在 supportedMethods 直接 throw methodNotFound)
    ///   2. invoke timeout 包装 (用 TaskGroup race, 任一先到先返回)
    ///   3. error wrapping (subclass 抛非 RPCError → 包成 toolError)
    ///
    /// 故意 final — subclass 不应该 override dispatch, 应该 override
    /// invoke。这样 method validation / timeout / wrapping 永远生效。
    final func dispatch(method: String, args: [String: Any]) async throws -> [String: Any] {
        // 1. 白名单校验。早 throw 比让 subclass invoke 自己处理"unknown method"
        //    更便宜也更可测试。
        guard supportedMethods.contains(method) else {
            throw RPCError.methodNotFound(method: method, connectorId: connectorId)
        }

        // 2. timeout 包装。用 TaskGroup race: invoke 自身 vs 一个 sleep,
        //    哪个先完成走哪个。先返回的那个 cancel 另一个 — Swift Task
        //    cancellation 是合作式的, invoke 内部如果有大循环也应该
        //    `try Task.checkCancellation()` 但 base 不强制 (subclass
        //    自己决定; 工具大多是 single Foundation call, 不在乎)。
        return try await withThrowingTaskGroup(of: [String: Any].self) { group in
            // 真正的 invoke
            group.addTask {
                // 不在这里 catch — subclass 抛的错走到下面 group.next() 一并处理。
                return try await self.invoke(method: method, args: args)
            }
            // sleep 哨兵 — 到点抛 RPCError.timeout
            let timeoutSec = self.timeoutSeconds
            group.addTask {
                let nanos = UInt64(timeoutSec * 1_000_000_000)
                try await Task.sleep(nanoseconds: nanos)
                throw RPCError.timeout(seconds: timeoutSec)
            }
            // 拿先完成的那一个; 错误也算"完成", group.next() rethrow。
            do {
                guard let first = try await group.next() else {
                    // group 不应该空, 但防御性返回 — 用 toolError 表达
                    // "内部状态异常"。
                    throw RPCError.toolError(
                        underlyingDescription: "dispatch finished with no result"
                    )
                }
                group.cancelAll()
                return first
            } catch let rpc as RPCError {
                // RPCError 直接重抛 — kind/message 已经对齐。
                group.cancelAll()
                throw rpc
            } catch {
                // 任何其它 Error: wrap 成 toolError, daemon 看到统一形态。
                group.cancelAll()
                throw RPCError.toolError(underlyingDescription: error.localizedDescription)
            }
        }
    }

    // MARK: - Error envelope helper (供 FgToolDispatcher 序列化用)

    /// 把 RPCError 转成统一 `{error: {kind, message}}` envelope。
    ///
    /// HermesBackend 那边在收到 fg_tool 失败时, 用 `{ok: false, error: ...}`
    /// 包好回给 daemon。这个 helper 提供更结构化的 error body, 让 daemon-side
    /// 的 LLM 能根据 kind 做不同决策 (e.g. method_not_found → 不要重试 vs
    /// timeout → 改 args 重试)。
    ///
    /// 静态方法因为它跟具体 dispatcher 状态无关。
    static func errorEnvelope(from error: RPCError) -> [String: Any] {
        return [
            "error": [
                "kind": error.kind,
                "message": error.message,
            ]
        ]
    }
}
