import Foundation

/// Pluggable LLM backend for Focus Guardian's agent loop.
///
/// **Design intent** (see `ARCHITECTURE.md`): the agent
/// loop owns ReAct mechanics (iteration budget, steer, tool dispatch). The
/// backend only knows how to call **one** LLM API and stream results.
///
/// `ClaudeCLIBridge` is exposed through the concrete `ClaudeCLIBackend`.
/// Other conforming backends can use the same call-site contract.
///
/// **All v1 protocol surface is OpenAI-flavor** because:
///   - Doubao / Kimi / Qwen / DeepSeek are OpenAI-compatible
///   - Claude has an official OpenAI-compat shim (and we already use it
///     via the CLI which speaks its own format internally — the CLI
///     backend will translate)
///   - Hermes Agent's `run_agent.py` carries OpenAI-flavor messages all
///     the way through ~14k LOC and only adapts at provider boundary
public protocol AgentBackend: AnyObject, Sendable {
    /// Human-readable identifier for UI ("Doubao", "Claude", "Claude CLI").
    var displayName: String { get }

    /// Specific model id this backend is configured to call.
    var modelID: String { get }

    /// Whether this backend supports streaming. All production backends
    /// must return true; non-streaming is reserved for batch/curator use.
    var supportsStreaming: Bool { get }

    /// One LLM round-trip. The agent loop calls this in a `while` loop,
    /// appending tool_results between calls. Returns chunks until the
    /// model says "done" (no more tool_calls or text).
    ///
    /// **Cancellation**: respect `Task.isCancelled` — stop the network
    /// stream and finish the AsyncStream.
    func sendStreaming(
        request: AgentBackendRequest
    ) -> AsyncThrowingStream<AgentBackendChunk, Error>
}

// MARK: - Request / response types

/// One agent-loop request. Snapshots the conversation as the agent loop
/// sees it; the backend translates into provider-specific format.
public struct AgentBackendRequest: Sendable {
    /// System prompt — already includes memory provider blocks etc.
    public let systemPrompt: String

    /// Full conversation in OpenAI-flavor. Includes user/assistant/tool
    /// messages. Backend may reorder for provider quirks but must not
    /// drop information.
    public let messages: [AgentMessage]

    /// Tool schemas this backend should advertise to the LLM.
    public let tools: [AgentToolSchema]

    /// Sampling parameters. Defaults are sensible for chat.
    public let temperature: Double
    public let maxTokens: Int?

    /// Per-call optional metadata for tracing / debugging.
    public let traceTag: String?

    /// Mira run profile key consumed by the Hermes daemon. This is about
    /// runtime contract (prompt/tool/model policy), not UI modality.
    /// Examples: "chat", "hotkey_voice".
    public let sessionKind: String?

    /// Input modality inside the session kind. Chat voice remains
    /// sessionKind="chat" with inputModality="voice"; global right-command
    /// voice wake is sessionKind="hotkey_voice".
    public let inputModality: String?

    /// Chat session id. Backends that support multi-session conversations
    /// (Hermes daemon does, via per-session messages stack) use this to route
    /// the request to the right history. Nil → backend-default ("default"
    /// single conversation; legacy behavior).
    public let sessionID: String?

    /// SessionStore-allocated session_id the user wants to RESUME.
    /// Set by the chat model when a notification tap (cron-spawned heartbeat
    /// session / feishu-spawned trigger session) brought the user into this
    /// turn. Threaded into the daemon's `chat` envelope as `resume_session_id`,
    /// triggering `SessionStore.switch_session(mac_session_key, this_id)` on
    /// the daemon side so the conversation continues in the named session.
    ///
    /// Cleared after the first chat envelope consumes it — SessionStore
    /// re-keys the mac-app's session_key once, then subsequent chats stay
    /// in that session without re-passing this field.
    ///
    /// See ARCHITECTURE.md.
    public let resumeSessionID: String?

    public init(
        systemPrompt: String,
        messages: [AgentMessage],
        tools: [AgentToolSchema] = [],
        temperature: Double = 0.4,
        maxTokens: Int? = nil,
        traceTag: String? = nil,
        sessionKind: String? = nil,
        inputModality: String? = nil,
        sessionID: String? = nil,
        resumeSessionID: String? = nil
    ) {
        self.systemPrompt = systemPrompt
        self.messages = messages
        self.tools = tools
        self.temperature = temperature
        self.maxTokens = maxTokens
        self.traceTag = traceTag
        self.sessionKind = sessionKind
        self.inputModality = inputModality
        self.sessionID = sessionID
        self.resumeSessionID = resumeSessionID
    }
}

/// OpenAI-flavor message. We reuse this shape across all backends; each
/// backend adapter translates to provider-native at the wire boundary.
public struct AgentMessage: Sendable, Codable {
    public enum Role: String, Sendable, Codable {
        case system, user, assistant, tool
    }

    public let role: Role

    /// For user / assistant / system / tool messages: the text content.
    /// Multimodal attachments live separately so backends can handle
    /// them (or skip them) explicitly.
    public let content: String

    /// Multimodal: file paths the model should "see". The backend is
    /// responsible for translating to provider-specific image content
    /// (data URL inline / file id / ignore if unsupported).
    public let attachments: [AgentAttachment]

    /// For assistant messages that contain tool_calls. Empty otherwise.
    public let toolCalls: [AgentToolCall]

    /// For tool messages: which tool_call this is the response to.
    public let toolCallID: String?

    public init(
        role: Role,
        content: String,
        attachments: [AgentAttachment] = [],
        toolCalls: [AgentToolCall] = [],
        toolCallID: String? = nil
    ) {
        self.role = role
        self.content = content
        self.attachments = attachments
        self.toolCalls = toolCalls
        self.toolCallID = toolCallID
    }
}

public struct AgentAttachment: Sendable, Codable, Equatable {
    public enum Kind: String, Sendable, Codable, Equatable {
        case imageFile, audioFile, documentFile
    }

    public let kind: Kind
    public let path: URL
    public let label: String?

    public init(kind: Kind, path: URL, label: String? = nil) {
        self.kind = kind
        self.path = path
        self.label = label
    }

    public static func inferred(fileURL: URL, label: String? = nil) -> AgentAttachment {
        let ext = fileURL.pathExtension.lowercased()
        let imageExtensions = Set(["png", "jpg", "jpeg", "heic", "webp", "gif"])
        let audioExtensions = Set(["m4a", "mp3", "wav", "aac", "flac", "ogg"])
        let kind: Kind
        if imageExtensions.contains(ext) {
            kind = .imageFile
        } else if audioExtensions.contains(ext) {
            kind = .audioFile
        } else {
            kind = .documentFile
        }
        return AgentAttachment(
            kind: kind,
            path: fileURL,
            label: label ?? fileURL.lastPathComponent
        )
    }
}

public struct AgentToolSchema: Sendable, Codable {
    public let name: String
    public let description: String
    /// Already-encoded JSON Schema string. Each backend re-decodes if it
    /// needs to massage the schema (e.g. Anthropic uses a slightly
    /// different shape for `properties`).
    public let parametersJSON: String

    public init(name: String, description: String, parametersJSON: String) {
        self.name = name
        self.description = description
        self.parametersJSON = parametersJSON
    }
}

public struct AgentToolCall: Sendable, Codable, Identifiable {
    public let id: String              // Provider-issued tool_call id
    public let name: String            // Tool name
    public let argsJSON: String        // Raw JSON-encoded args

    public init(id: String, name: String, argsJSON: String) {
        self.id = id
        self.name = name
        self.argsJSON = argsJSON
    }
}

/// One piece of streamed output. The agent loop pattern-matches on these.
public enum AgentBackendChunk: Sendable {
    /// Plain assistant text delta — append to the active assistant turn.
    case textDelta(String)

    /// One complete tool_call (name + args). Some providers stream tool
    /// args incrementally; the backend buffers them and emits ONE
    /// `toolCall` chunk per call once args are complete. (Demo mode of
    /// "show args while typing" can be added later as `toolCallDelta`.)
    case toolCall(AgentToolCall)

    /// Token-usage report at end of stream. Optional; not all backends
    /// surface this.
    case usage(input: Int, output: Int)

    /// Backend is signalling end of THIS API call. The agent loop checks
    /// whether any tool_calls accumulated; if yes → execute + loop.
    case done(reason: DoneReason)

    public enum DoneReason: String, Sendable {
        case stop          // model said "I'm done"
        case toolUse       // model wants tools run
        case maxTokens     // hit max_tokens
        case interrupted   // we cancelled mid-stream
        case error         // provider/network error (separate Error in stream)
    }
}
