import Foundation

// =============================================================================
// MacosPimToolRouter — singleton 路由器, 把 DefaultFgToolDispatcher 收到的
// fg_tool 调用 fallthrough 到 MacosPimToolDispatcher.dispatch。
//
// 为什么需要这一层:
//   - HermesBackend.DefaultFgToolDispatcher 现在用一个 [name: Tool] map
//     dispatch, map 只包含 IndustrialComputerUseTools.all (6 个标准工具)。
//   - 新 connector 想暴露自己的 reverse-RPC tool 时, 改 DefaultFgToolDispatcher
//     的 init 直接塞 8 个 macos_pim_* 进 map 不对 — 那些 tool 不是
//     MCPStdioServer.Tool 形态, 它们是 async dispatch(method, args) 风格。
//   - 折中: DefaultFgToolDispatcher 在 toolByName 查不到时, 询问
//     MacosPimToolRouter.shared (可选注册), 看新 connector 是否认领这个 method。
//
// 用 singleton 的代价: 单测里多个 dispatcher 实例可能互相覆盖。但 mac-app
// 只有一个 AppDelegate, 同一时刻只有一个 emitter 实例 — singleton 在生产
// 模型下是正确的。
//
// 当前只注册 macos_pim dispatcher；未识别的方法返回 nil，让现有
// dispatcher 链继续处理。
// =============================================================================

/// 单 connector 路由器 — singleton 把 DefaultFgToolDispatcher 路由到
/// MacosPimToolDispatcher。
///
/// 用法 (AppDelegate 启动时):
///
///     let dispatcher = MacosPimToolDispatcher(store: pim.eventStore)
///     MacosPimToolRouter.shared.register(dispatcher: dispatcher)
///
/// 使用方 (DefaultFgToolDispatcher.dispatch 内):
///
///     if let result = await MacosPimToolRouter.shared.maybeDispatch(
///         name: name, args: args, timeout: timeout
///     ) {
///         return result
///     }
///     // fallthrough to 原 unknownFgTool error
final class MacosPimToolRouter: @unchecked Sendable {

    static let shared = MacosPimToolRouter()

    /// 当前注册的 dispatcher。`register` 设值, `unregister` 清空。
    /// nil = 这个 router 没认领任何 method, 所有调用走 fallback。
    private var dispatcher: MacosPimToolDispatcher?

    /// 受保护的注册操作。Singleton 注册一次 (AppDelegate startup), 多次
    /// register 替换前者 — 故意不报错, 测试需要 swap mock dispatcher。
    private let lock = NSLock()

    private init() {}

    func register(dispatcher: MacosPimToolDispatcher) {
        lock.lock()
        self.dispatcher = dispatcher
        lock.unlock()
    }

    func unregister() {
        lock.lock()
        self.dispatcher = nil
        lock.unlock()
    }

    /// 尝试 dispatch 一个 method:
    ///   - 注册的 dispatcher 认领这个 method (在 supportedMethods 里) → 走它,
    ///     return Result
    ///   - 没注册 / 不认领 → return nil (调用方 fallthrough)
    ///
    /// dispatch / timeout / error wrapping 全由 MacAppReverseRPCToolBase 处理。
    /// 这里只负责"该不该 route 给 macos_pim"的决策。
    func maybeDispatch(
        name: String,
        args: [String: Any],
        timeout: Double
    ) async -> Result<Any, Error>? {
        lock.lock()
        let d = dispatcher
        lock.unlock()
        guard let d else { return nil }
        // base 的 supportedMethods 检查在 dispatch 内部跑; 但提前判一次能省一
        // 个 actor hop + 让 fallback 路径走 unknownFgTool error 而非
        // RPCError.methodNotFound (语义不同 — methodNotFound 是 connector 已知
        // 但不支持; unknownFgTool 是 mac-app 完全不认这个名)。
        guard d.supportedMethods.contains(name) else { return nil }
        do {
            let result = try await d.dispatch(method: name, args: args)
            return .success(result)
        } catch {
            return .failure(error)
        }
    }
}
