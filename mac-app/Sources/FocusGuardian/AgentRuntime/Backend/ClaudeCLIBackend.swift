import Foundation

/// `AgentBackend` adapter that drives the existing `ClaudeCLIBridge`.
///
/// The adapter calls into the existing
/// `ClaudeCLIBridge` and translates its callback-shaped output into the
/// `AgentBackendChunk` stream consumed by the agent loop.
///
/// **What this adapter does NOT do**:
///   - Tool dispatch loop (Claude CLI does that internally)
///   - Iteration budget enforcement (Claude CLI handles)
///   - Tool schemas pass-through (Claude CLI uses MCP, not the agent
///     loop's `tools` arg)
///
/// In other words, when the `ClaudeCLIBackend` is the active backend,
/// the LLM-side ReAct loop runs **inside Claude CLI**, and the agent
/// loop on our side is a passthrough.
@MainActor
final class ClaudeCLIBackend: AgentBackend, @unchecked Sendable {

    let displayName: String = "Claude (CLI)"
    let supportsStreaming: Bool = true

    var modelID: String { configuredModel ?? "claude-sonnet-4" }

    // Configurable knobs (UI / settings can mutate)
    var configuredModel: String? = nil
    var workingDirectory: URL = ClaudeCLIBridge.defaultWorkingDirectory()

    /// One bridge instance per session. Re-used across calls so Claude
    /// CLI's `--resume` continuity is preserved.
    private var bridges: [String: ClaudeCLIBridge] = [:]

    init() {}

    // MARK: - AgentBackend

    nonisolated func sendStreaming(
        request: AgentBackendRequest
    ) -> AsyncThrowingStream<AgentBackendChunk, Error> {
        AsyncThrowingStream { continuation in
            Task { @MainActor in
                await self.runRequest(request, continuation: continuation)
            }
        }
    }

    private func runRequest(
        _ request: AgentBackendRequest,
        continuation: AsyncThrowingStream<AgentBackendChunk, Error>.Continuation
    ) async {
        let sessionID = request.traceTag ?? ConversationStore.shared.ensureActiveSession()
        let bridge = ensureBridge(sessionID: sessionID)

        // Snapshot the last user message + its attachments. Earlier
        // messages are managed by Claude CLI's own `--resume` session
        // state — re-sending them through `--append-system-prompt`
        // would duplicate the conversation.
        guard let lastUser = request.messages.last(where: { $0.role == .user }) else {
            continuation.finish(throwing: BackendError.noUserMessage)
            return
        }

        // Bridge attachment shape
        let bridgeAttachments: [ClaudeCLIBridge.Attachment] = lastUser.attachments.map {
            ClaudeCLIBridge.Attachment(
                label: $0.label ?? $0.kind.rawValue,
                filePath: $0.path,
                inlineText: nil
            )
        }

        // Wire bridge callbacks → stream chunks. Each callback enqueues
        // one chunk; final completion / error closes the stream.
        bridge.onDelta = { delta in
            guard delta.blockKind == .text else { return }
            continuation.yield(.textDelta(delta.textChunk))
        }
        bridge.onToolUseInputClosed = { name, blockIndex, argsJSON in
            let call = AgentToolCall(
                id: "tool-\(blockIndex)",
                name: name,
                argsJSON: argsJSON
            )
            continuation.yield(.toolCall(call))
        }
        bridge.onFinalMessage = { _ in
            // The CLI ran its own ReAct loop; from our perspective this
            // is a single backend call that produced text + (maybe)
            // tool calls and is now done. Emit `.done(.stop)` so the
            // outer agent loop exits cleanly without trying to dispatch
            // further tools.
            continuation.yield(.done(reason: .stop))
            continuation.finish()
        }
        bridge.onError = { msg in
            continuation.finish(throwing: BackendError.bridgeFailed(msg))
        }

        // Honour Task cancellation by cancelling the bridge.
        continuation.onTermination = { @Sendable [weak bridge] _ in
            Task { @MainActor in bridge?.cancel() }
        }

        bridge.send(
            prompt: lastUser.content,
            attachments: bridgeAttachments,
            model: request.maxTokens != nil ? configuredModel : nil,
            extraSystemPrompt: request.systemPrompt
        )
    }

    // MARK: - Internal

    private func ensureBridge(sessionID: String) -> ClaudeCLIBridge {
        if let existing = bridges[sessionID] {
            return existing
        }
        let bridge = ClaudeCLIBridge(sessionId: sessionID)
        bridge.workingDirectory = self.workingDirectory
        bridges[sessionID] = bridge
        return bridge
    }

    enum BackendError: LocalizedError {
        case noUserMessage
        case bridgeFailed(String)

        var errorDescription: String? {
            switch self {
            case .noUserMessage: return "no user message in request"
            case .bridgeFailed(let m): return "Claude CLI bridge failed: \(m)"
            }
        }
    }
}
