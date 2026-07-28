import Foundation

// =============================================================================
// HermesBackendEmitterTransport — 生产环境的 EmitterTransport 实现。
//
// BaseEmitter 定义了 EmitterTransport 抽象 (只关心 "把 envelope 异步发出去"
// 这一件事), 这个文件提供"通过 HermesBackend 发到 daemon socket"的实现。
//
// 拆到独立文件的理由:
//
//   1. BaseEmitter.swift 通过 symlink 链到 Tests/ConnectorsBaseChecks/ 用于
//      单测; 测试 target 里没有 HermesBackend 这个 type, 编译会炸。把
//      transport adapter 拆开 → BaseEmitter.swift 本身不引用 HermesBackend,
//      测试 target 只链 BaseEmitter + MacAppReverseRPCToolBase 就够了。
//
//   2. 依赖方向更干净: connector → emitter → transport (抽象);
//      transport 实现 → HermesBackend。BaseEmitter 不依赖具体后端。
//
// 这个文件只在生产 FocusGuardian target 编译, 不进测试。
// =============================================================================

/// 默认 transport: 把 envelope 转发给 HermesBackend.sendTriggerEvent。
///
/// 这是生产环境唯一的实现。HermesBackend 已经处理:
///   - daemon 连接 / 重连 / launchd bootstrap (ensureDaemon)
///   - 行分隔 JSON 写 socket (writeJSON)
///   - 错误经由 BackendError 抛出
///
/// 我们只是把 envelope 透传 — 不在这里做 retry / sanitize, 那是
/// BaseEmitter 的工作。Single Responsibility。
///
/// weak 持有 HermesBackend: 4 个 connector emitter 都会持有一份 transport,
/// transport 不应该参与 backend 生命周期 (backend 由 AppDelegate / 之类
/// 强引用)。如果 transport.send 时 backend 已经死了 → throw
/// EmitterTransportError.backendUnavailable, BaseEmitter retry → silent fail。
final class HermesBackendEmitterTransport: EmitterTransport {

    private weak var backend: HermesBackend?

    init(backend: HermesBackend) {
        self.backend = backend
    }

    func send(envelope: [String: Any]) async throws {
        guard let backend = self.backend else {
            // weak ref 被释放 — backend 在我们之前死了, app 大概在退出。
            // throw 出去走 retry, 多半全部尝试都会失败, 然后落到 silent
            // fail 路径。比直接吞了好 — 至少日志能看到 connector 在发但
            // 没人收。
            throw EmitterTransportError.backendUnavailable
        }
        try await backend.sendTriggerEvent(payload: envelope)
    }
}
