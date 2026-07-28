import Foundation
import Security

/// `AgentBackend` adapter that drives a long-running `hermes-agent` Python
/// daemon (`proactive-engine/fg_runtime.py --serve-stdio`) via bidirectional
/// stdio JSON-RPC.
///
/// **Why a separate process** (see the repository-root `ARCHITECTURE.md`): hermes-agent is a 14400-
/// line Python ReAct loop. We vendor it untouched at `agent-runtime/` and let
/// it run as its own daemon. The Mac side only owns:
///   1. perception + actuation tools (`IndustrialComputerUseTools`)
///   2. UI / voice link / pet integration, implemented outside this file
///   3. this adapter — translates between hermes' streaming events and the
///      `AgentBackend` protocol the Swift side consumes
///
/// **Protocol** (full spec in `ARCHITECTURE.md`):
///   - One JSON object per `\n`-delimited line
///   - Envelope: `{"id": Int|null, "direction": "request"|"response"|"event",
///                 "from": "mac"|"hermes", ...}`
///   - mac → hermes: `chat` / `reset` / `cancel` requests
///   - hermes → mac: `text_delta` / `tool_call_start` / `tool_call_end` /
///     `usage` / `done` events; AND `fg_tool` / `episodic_write` requests
///     that the daemon makes BACK to us when it wants to drive the UI
///   - mac → hermes (response): result of a `fg_tool` reverse call
///
/// **What this adapter does NOT do**:
///   - Spawn one daemon per request. The daemon is long-lived; we keep
///     stdio pipes open and re-use across many `sendStreaming` calls.
///   - Re-implement the ReAct loop. That's hermes' job.
///   - Translate tool schemas. Hermes' Python plugins own that — Swift
///     only dispatches by name when hermes calls back.
@MainActor
final class HermesBackend: AgentBackend, @unchecked Sendable {

    // MARK: - AgentBackend conformance

    let displayName: String = "Mira"
    let supportsStreaming: Bool = true
    var modelID: String { config.model }

    // MARK: - Configuration

    struct Config: Sendable {
        let pythonInterpreter: String      // absolute path
        let hermesRepoPath: String         // absolute path to agent-runtime/ (the hermes-fg fork)
        let provider: String               // e.g. "moonshot-cn"
        let apiKeyAvailable: Bool          // true when runtime env/config has a usable key
        let model: String                  // e.g. "kimi-k2.7-code"
        let baseURL: String                // e.g. "https://api.moonshot.cn/v1"
        let dataRoot: URL                  // ~/.focusguardian (FG_DATA_ROOT)
        let fgToolTimeoutSeconds: Double   // default 60
        // Optional proxy URLs forwarded into daemon plist EnvironmentVariables.
        // Empty = no proxy. Read from config.json::hermes.proxy in resolve().
        let httpProxy: String
        let httpsProxy: String
        let noProxy: String
    }

    private let config: Config
    private let dispatcher: FgToolDispatcher

    // MARK: - Daemon connection state
    //
    // The daemon is launchd-managed and the app connects through a Unix
    // domain socket using the runtime's JSON-RPC envelope.

    private var socketClient: DaemonSocketClient?
    private var launchAgent: FgDaemonLaunchAgent?
    /// True between successful `ensureConnected()` and disconnect callback.
    /// Decoupled from the daemon's own lifecycle (which launchd owns).
    private var daemonAlive: Bool = false
    /// Latch the connect attempt so concurrent first-chats don't race the
    /// `installAndLoad + connect` sequence. Reused across reconnects.
    private var connectingLatch: Bool = false

    // MARK: - RPC bookkeeping

    private var nextID: Int = 1
    /// Per-chat-request streaming continuation. Removed on `done`/`error`
    /// or when the AsyncStream is cancelled by the consumer.
    private var pendingChats: [Int: AsyncThrowingStream<AgentBackendChunk, Error>.Continuation] = [:]

    /// Buffer tool_call args while a tool_call_start..end pair is in flight,
    /// keyed by `call_id`. We emit ONE `.toolCall` chunk on `tool_call_end`.
    private var toolCallStarts: [String: (chatID: Int, name: String, args: String)] = [:]

    /// Pending hermes→mac requests we've answered to but the daemon hasn't
    /// confirmed (none of our methods need confirm; fire-and-forget).
    private var deferredResponses: Set<Int> = []

    // MARK: - Init

    init(config: Config, dispatcher: FgToolDispatcher) {
        self.config = config
        self.dispatcher = dispatcher
    }

    // MARK: - AgentBackend.sendStreaming

    nonisolated func sendStreaming(
        request: AgentBackendRequest
    ) -> AsyncThrowingStream<AgentBackendChunk, Error> {
        AsyncThrowingStream { continuation in
            Task { @MainActor in
                await self.handleSend(request: request, continuation: continuation)
            }
        }
    }

    private func handleSend(
        request: AgentBackendRequest,
        continuation: AsyncThrowingStream<AgentBackendChunk, Error>.Continuation
    ) async {
        // 1. Make sure the daemon is up.
        do {
            try ensureDaemon()
        } catch {
            continuation.finish(throwing: BackendError.daemonStartFailed(error.localizedDescription))
            return
        }

        // 2. Pull the most-recent user message + attachments.
        guard let lastUser = request.messages.last(where: { $0.role == .user }) else {
            continuation.finish(throwing: BackendError.noUserMessage)
            return
        }

        // 3. Allocate a chat id, register the continuation, send `chat` request.
        let chatID = takeNextID()
        pendingChats[chatID] = continuation

        // Build multimodal user message content. Ship images as
        // {type:"image_path", path:"..."} blocks — the daemon translates
        // each path → "image_url:data:image/png;base64,..." just before
        // calling the LLM client (the only step where the OpenAI-compatible
        // protocol mandates base64 inline; everything before it can stay
        // path-only).
        //
        // Why this instead of inline base64 here:
        //   - Mac-app→daemon socket is on the same machine. base64 +
        //     JSON-string-escaping inflates each image ~50%, peaks 5×
        //     copies in memory (Data → b64 String → JSON Data → asyncio
        //     bytes → Python str), and forces a 16MB readline buffer. Path
        //     reference: tens of bytes on the wire, daemon reads the same
        //     PNG once at the LLM boundary.
        //   - Anchor PNGs are already persisted on disk by
        //     PointingCoordinator; reading them again on daemon side has
        //     no cost (they're on the same APFS volume mac-app just wrote).
        let imageAttachments = lastUser.attachments.filter { $0.kind == .imageFile }
        let nonImageAttachments = lastUser.attachments.filter { $0.kind != .imageFile }

        let messageValue: Any
        if imageAttachments.isEmpty {
            messageValue = lastUser.content
        } else {
            var blocks: [[String: Any]] = []
            if !lastUser.content.isEmpty {
                blocks.append(["type": "text", "text": lastUser.content])
            }
            for att in imageAttachments {
                blocks.append([
                    "type": "image_path",
                    "path": att.path.path,
                ])
            }
            messageValue = blocks
        }

        let attachmentsArray: [[String: Any]] = nonImageAttachments.map { att in
            [
                "kind": att.kind.rawValue,
                "path": att.path.path,
                "label": att.label ?? ""
            ]
        }

        var params: [String: Any] = [
            "message": messageValue,
            "attachments": attachmentsArray
        ]
        if let kind = request.sessionKind, !kind.isEmpty {
            params["session_kind"] = kind
        }
        if let modality = request.inputModality, !modality.isEmpty {
            params["input_modality"] = modality
        }
        // Route to a specific multi-session history. Falls back to
        // the trace tag for back-compat (older code paths used traceTag as
        // the session id), otherwise the daemon defaults to "default".
        if let sid = request.sessionID, !sid.isEmpty {
            params["session_id"] = sid
        } else if let tag = request.traceTag {
            params["session_id"] = tag
        }
        // When the user reached this turn by tapping a notification
        // (cron-spawned heartbeat, feishu-spawned trigger, etc.), the chat
        // model passes the SessionStore-allocated session_id of THAT
        // conversation as `resumeSessionID`. The daemon then calls
        // `SessionStore.switch_session(mac_session_key, target_id)` so the
        // mac-app's session_key re-keys to that target. After this round-trip
        // the mac-app's chat namespace is permanently bound to the resumed
        // session — subsequent chats don't need to re-pass `resume_session_id`.
        // See ARCHITECTURE.md.
        if let resume = request.resumeSessionID, !resume.isEmpty {
            params["resume_session_id"] = resume
        }
        if !request.systemPrompt.isEmpty {
            params["system_prompt_extra"] = request.systemPrompt
        }
        // The agent loop on the Swift side hands schemas through; pass them
        // along so hermes can register them too if it wants. Hermes-side
        // FG plugins will mostly own these, but keep the option open.
        if !request.tools.isEmpty {
            params["available_tools"] = request.tools.map { schema in
                [
                    "name": schema.name,
                    "description": schema.description,
                    "parameters_json": schema.parametersJSON
                ]
            }
        }

        let envelope: [String: Any] = [
            "id": chatID,
            "direction": "request",
            "from": "mac",
            "method": "chat",
            "params": params
        ]

        do {
            try writeJSON(envelope)
        } catch {
            pendingChats.removeValue(forKey: chatID)
            continuation.finish(throwing: BackendError.writeFailed(error.localizedDescription))
            return
        }

        // 4. Honour cancellation: if the consumer stops iterating, send
        //    a `cancel` request to the daemon so it stops the ReAct loop.
        continuation.onTermination = { @Sendable [weak self] reason in
            Task { @MainActor in
                guard let self = self else { return }
                // If we already removed the chat (done event arrived first),
                // skip sending cancel.
                guard self.pendingChats[chatID] != nil else { return }
                if case .cancelled = reason {
                    self.sendCancel(chatID: chatID)
                }
                self.pendingChats.removeValue(forKey: chatID)
            }
        }
    }

    // MARK: - Daemon lifecycle

    /// Path of the daemon's Unix socket. Daemon (`gateway/platforms/macapp_stdio.py`)
    /// binds; mac-app's `DaemonSocketClient` connects.
    private var socketPath: String {
        config.dataRoot.appendingPathComponent("runtime/macapp.sock").path
    }

    /// Ensure the launchd-managed daemon is loaded AND the Unix socket is
    /// connected. Idempotent: returns immediately when already connected.
    /// Throws on configuration errors (missing API key, bad python path,
    /// launchctl bootstrap failure, persistent connect failure).
    private func ensureDaemon() throws {
        if daemonAlive, let c = socketClient, c.state == .connected { return }
        // When auto-reconnect is in flight, don't start a parallel
        // installAndLoad+connect path that would race with the existing
        // client. Surface a friendly error so the caller knows to retry.
        // The next chat after onReconnected fires will succeed.
        if let c = socketClient, case .reconnecting = c.state {
            throw BackendError.daemonStartFailed(
                "daemon reconnect in flight; retry shortly"
            )
        }
        if connectingLatch { return }   // another caller is mid-connect
        connectingLatch = true
        defer { connectingLatch = false }

        // Fail-fast on runtime prerequisites so we get a clean error rather
        // than a silent launchd / EOF dance.
        guard FileManager.default.fileExists(atPath: config.pythonInterpreter) else {
            throw BackendError.pythonNotFound(config.pythonInterpreter)
        }
        // The hermes runtime must contain either source `gateway/run.py`
        // (development checkout) or compiled `gateway/run.pyc` (packaged
        // app payload). launchd runs `python -m gateway.run`, which works
        // against a pyc-only package layout as long as PYTHONPATH points at
        // the packaged runtime root.
        guard HermesBackend.Config.isAgentRuntimePathValid(config.hermesRepoPath) else {
            throw BackendError.hermesRepoInvalid(config.hermesRepoPath)
        }
        // 1. Generate / re-load the launchd plist. Idempotent on unchanged
        //    non-sensitive config. Provider secrets are resolved by the daemon
        //    at runtime from runtime configuration or the process environment.
        let agent = FgDaemonLaunchAgent(
            label: FgDaemonLaunchAgent.defaultLabel,
            pythonInterpreter: config.pythonInterpreter,
            pythonPath: config.hermesRepoPath,
            dataRoot: config.dataRoot,
            provider: config.provider,
            model: config.model,
            baseURL: config.baseURL,
            socketPath: socketPath,
            httpProxy: config.httpProxy,
            httpsProxy: config.httpsProxy,
            noProxy: config.noProxy,
        )
        do {
            let pid = try agent.installAndLoad()
            Log.i(Log.llm, "fg-daemon: launchd bootstrap ok (pid=\(pid))")
        } catch {
            Log.e(Log.llm, "fg-daemon: launchd bootstrap failed: \(error)")
            throw BackendError.daemonStartFailed(String(describing: error))
        }
        self.launchAgent = agent

        // 2. Connect Unix socket with retry — launchd may still be bringing
        //    the daemon up, so the socket file might not exist yet. Cap at
        //    ~6s of backoff; fail loudly past that.
        let client = DaemonSocketClient(socketPath: socketPath)
        client.onMessage = { [weak self] data in
            // Hop into MainActor to keep state mutations serialised.
            Task { @MainActor in self?.handleLine(data) }
        }
        client.onDisconnect = { [weak self] reason in
            Task { @MainActor in self?.handleDaemonDisconnect(reason: reason) }
        }
        client.onConnect = { [weak self] in
            Task { @MainActor in self?.handleDaemonConnected() }
        }
        // Auto-reconnect after EOF (for example, after a daemon restart).
        // The callback fires only after the daemon's `ready` event confirms
        // the reconnection is non-zombie; daemonAlive flips back to true.
        client.onReconnected = { [weak self] attempt in
            Task { @MainActor in self?.handleDaemonReconnected(attempt: attempt) }
        }

        // Wait for the daemon to bind the socket file before attempting
        // connect. Two-stage rationale:
        //   1. launchctl bootstrap returns once the daemon Python process
        //      is forked, NOT once it's bound the socket. Python imports
        //      + GatewayRunner instantiation = ~1–2s before
        //      asyncio.start_unix_server creates the socket file.
        //   2. asyncio.start_unix_server creates the socket inode + calls
        //      listen() atomically, so:  file exists ⇒ daemon is listening.
        //      We can poll file existence (cheap stat) and then issue a
        //      SINGLE connect — guaranteed to succeed.
        //
        // This replaces the previous connect-with-backoff loop that
        // produced "connect attempt N failed" log spam on every cold
        // start. Same total wait time, zero failed attempts in the log,
        // single happy-path syscall trace.
        let waitDeadline = Date().addingTimeInterval(30.0)
        let pollInterval: TimeInterval = 0.05  // 50 ms
        let socketURL = URL(fileURLWithPath: socketPath)
        while !FileManager.default.fileExists(atPath: socketPath) {
            if Date() >= waitDeadline {
                throw BackendError.daemonStartFailed(
                    "daemon socket \(socketPath) didn't appear within 30s of launchd bootstrap"
                )
            }
            Thread.sleep(forTimeInterval: pollInterval)
        }
        Log.i(Log.llm, "fg-daemon: socket file appeared (\(socketURL.lastPathComponent))")

        do {
            try client.connect()
        } catch {
            // The socket file existed when we polled, but connect() failed
            // anyway — possible races: daemon crashed between bind + accept,
            // or the file is a stale leftover from a prior daemon. Surface
            // distinctly so it doesn't masquerade as the cold-start case.
            throw BackendError.daemonStartFailed(
                "socket file present but connect failed: \(error)"
            )
        }
        self.socketClient = client
        self.daemonAlive = true
        // Enable auto-reconnect AFTER the first successful connect
        // returns. Initial connect failures still surface synchronously here
        // (we own prerequisite checks like "is launchd actually running the
        // daemon at all"). Auto-reconnect is for transparent daemon bounces
        // while we WERE connected — e.g. `launchctl kickstart -k`.
        client.enableAutoReconnect()
        Log.i(Log.llm, "fg-daemon: connected via \(socketPath)")
    }

    nonisolated private static func makeLaunchAgent(config: Config, socketPath: String) -> FgDaemonLaunchAgent {
        FgDaemonLaunchAgent(
            label: FgDaemonLaunchAgent.defaultLabel,
            pythonInterpreter: config.pythonInterpreter,
            pythonPath: config.hermesRepoPath,
            dataRoot: config.dataRoot,
            provider: config.provider,
            model: config.model,
            baseURL: config.baseURL,
            socketPath: socketPath,
            httpProxy: config.httpProxy,
            httpsProxy: config.httpsProxy,
            noProxy: config.noProxy
        )
    }

    nonisolated private static func validateDaemonPrerequisites(config: Config) throws {
        guard FileManager.default.fileExists(atPath: config.pythonInterpreter) else {
            throw BackendError.pythonNotFound(config.pythonInterpreter)
        }
        guard Config.isAgentRuntimePathValid(config.hermesRepoPath) else {
            throw BackendError.hermesRepoInvalid(config.hermesRepoPath)
        }
    }

    nonisolated private static func waitForDaemonSocket(socketPath: String, timeout: TimeInterval = 30.0) throws {
        let waitDeadline = Date().addingTimeInterval(timeout)
        let pollInterval: TimeInterval = 0.05
        while !FileManager.default.fileExists(atPath: socketPath) {
            if Date() >= waitDeadline {
                throw BackendError.daemonStartFailed(
                    "daemon socket \(socketPath) didn't appear within \(Int(timeout))s of launchd bootstrap"
                )
            }
            Thread.sleep(forTimeInterval: pollInterval)
        }
    }

    private func handleDaemonConnected() {
        // Connection-up bookkeeping. Currently the `ready` event from the
        // adapter signals readiness; this hook currently records the
        // connection transition.
    }

    private func handleDaemonDisconnect(reason: String) {
        // Distinguish transient (auto-reconnect in flight) from
        // terminal (explicit shutdown / auto-reconnect disabled). For a
        // transient disconnect we keep `socketClient` alive — the client
        // owns the backoff loop and will fire `onReconnected` when it
        // gets a healthy daemon back. Either way, in-flight chats are
        // gone (we lost the request id mapping the daemon was tracking)
        // so we still finish their continuations with an error.
        let transient: Bool = {
            guard let client = socketClient else { return false }
            if case .reconnecting = client.state { return true }
            return false
        }()

        if transient {
            Log.i(Log.llm,
                  "fg-daemon: transient disconnect — \(reason); auto-reconnect in flight")
        } else {
            Log.e(Log.llm, "fg-daemon: disconnected — \(reason)")
            socketClient = nil
        }
        daemonAlive = false

        let err = BackendError.daemonExited(Int(0))
        for (chatID, cont) in pendingChats {
            cont.finish(throwing: err)
            _ = chatID
        }
        pendingChats.removeAll()
        toolCallStarts.removeAll()
        // launchd will respawn the daemon if it crashed. For terminal
        // disconnects, the next chat call will re-run `ensureDaemon()` and
        // reconnect. For transient ones the DaemonSocketClient's backoff
        // loop reconnects itself and fires `handleDaemonReconnected`.
    }

    /// Fires when DaemonSocketClient's auto-reconnect succeeds AND
    /// the daemon's `ready` event confirmed a non-zombie connection. Flips
    /// `daemonAlive` back to true so the next chat call doesn't go through
    /// the full `ensureDaemon()` cold-path. Pending chats from before the
    /// disconnect are NOT resurrected — those request IDs are gone on the
    /// daemon side; the user has to send a new chat.
    private func handleDaemonReconnected(attempt: Int) {
        Log.i(Log.llm,
              "fg-daemon: auto-reconnected after \(attempt) attempts")
        daemonAlive = true
    }

    /// Disconnect the socket. Called when user switches backends or app
    /// terminates. Does NOT stop the daemon — launchd owns its lifecycle;
    /// a crash on our side should not take down a daemon serving cron /
    /// heartbeat work. To fully stop the daemon, call ``uninstallDaemon()``.
    func shutdown() {
        socketClient?.disconnect(reason: "backend shutdown")
        socketClient = nil
        daemonAlive = false
    }

    /// Tear down the launchd job entirely (uninstall + unload). Used by
    /// Settings UI when the user disables FG or switches the daemon path
    /// (e.g. opting back into the legacy serve_stdio for dev). Best-effort.
    func uninstallDaemon() {
        shutdown()
        if let agent = launchAgent {
            try? agent.uninstall()
        }
        launchAgent = nil
    }

    /// Explicit user-triggered restart after runtime settings changed.
    ///
    /// Diagnostics can update runtime metadata in config.json; the launchd
    /// daemon only sees those changes after its plist
    /// is re-rendered and the socket reconnects. This method gives the UI a
    /// safe product path instead of asking users to run launchctl manually.
    func restartDaemon() throws {
        shutdown()
        if let agent = launchAgent {
            try? agent.uninstall()
        }
        launchAgent = nil
        try ensureDaemon()
    }

    /// Async Settings path: launchctl and socket-wait work can take seconds.
    /// Keep that off the MainActor so the app does not freeze while restarting
    /// Hermes after model/key/runtime changes.
    func restartDaemonAsync() async throws {
        let oldAgent = launchAgent
        let currentConfig = config
        let currentSocketPath = socketPath

        shutdown()
        launchAgent = nil

        let (agent, client) = try await Task.detached(priority: .userInitiated) {
            try Self.validateDaemonPrerequisites(config: currentConfig)
            if let oldAgent {
                try? oldAgent.uninstall()
            }
            let agent = Self.makeLaunchAgent(config: currentConfig, socketPath: currentSocketPath)
            do {
                _ = try agent.installAndLoad()
            } catch {
                throw BackendError.daemonStartFailed(String(describing: error))
            }
            try Self.waitForDaemonSocket(socketPath: currentSocketPath)
            let client = DaemonSocketClient(socketPath: currentSocketPath)
            do {
                try client.connect()
            } catch {
                throw BackendError.daemonStartFailed(
                    "socket file present but connect failed: \(error)"
                )
            }
            return (agent, client)
        }.value

        client.onMessage = { [weak self] data in
            Task { @MainActor in self?.handleLine(data) }
        }
        client.onDisconnect = { [weak self] reason in
            Task { @MainActor in self?.handleDaemonDisconnect(reason: reason) }
        }
        client.onConnect = { [weak self] in
            Task { @MainActor in self?.handleDaemonConnected() }
        }
        client.onReconnected = { [weak self] attempt in
            Task { @MainActor in self?.handleDaemonReconnected(attempt: attempt) }
        }

        launchAgent = agent
        socketClient = client
        daemonAlive = true
        client.enableAutoReconnect()
        Log.i(Log.llm, "fg-daemon: restarted via async Settings path")
    }

    /// Start the daemon at app boot so enabled background services do not
    /// depend on the user opening chat.
    ///
    /// `warmUp` is fire-and-forget: any spawn failure (missing API key,
    /// missing python, etc.) is logged, not raised. The user's first real
    /// chat will still try `ensureDaemon()` and surface the error normally.
    /// This way a degraded boot doesn't crash the app.
    func warmUp() {
        guard !daemonAlive else { return }
        do {
            try ensureDaemon()
            Log.i(Log.llm, "hermes-daemon: eager-spawned at boot (warmUp)")
        } catch {
            Log.i(Log.llm,
                  "hermes-daemon eager-spawn skipped: \(error.localizedDescription) " +
                  "(will retry lazily on first chat)")
        }
    }

    // MARK: - Multi-session RPCs

    /// Tell the daemon to clear conversation state for the given session_id.
    /// Used when the mac app starts a fresh chat — daemon's `_session_messages[id]`
    /// is emptied and the persisted messages_history is also cleared so a
    /// cold restart matches in-memory state.
    func resetSession(sessionID: String) {
        guard daemonAlive else { return }
        let envelope: [String: Any] = [
            "id": takeNextID(),
            "direction": "request",
            "from": "mac",
            "method": "reset",
            "params": ["session_id": sessionID],
        ]
        do {
            try writeJSON(envelope)
        } catch {
            Log.e(Log.llm, "resetSession write failed: \(error)")
        }
    }

    // MARK: - Inbound line dispatch (called from DaemonSocketClient.onMessage)
    //
    // Pre-E.4 we owned the stdin/stdout pipe + chunked + line-split here.
    // Post-E.4 the DaemonSocketClient does the line-splitting natively
    // (DispatchSourceRead → readBuffer → \n split → onMessage(line)), and
    // hands us each complete line as Data — same contract `handleLine`
    // already expected.

    private func handleLine(_ data: Data) {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            if let s = String(data: data, encoding: .utf8) {
                Log.i(Log.llm, "hermes-daemon: unparseable line: \(s.prefix(200))")
            }
            return
        }
        let direction = obj["direction"] as? String ?? ""
        switch direction {
        case "event":
            handleEvent(obj)
        case "request":
            // Only `from = hermes` requests arrive here (we never
            // request from ourselves). E.g. fg_tool / episodic_write.
            handleHermesRequest(obj)
        case "response":
            // Hermes acknowledging some mac→hermes request OTHER than
            // chat. (chat reply comes as event `done`.) Currently we
            // don't wait for response on reset/cancel, so just log.
            if let id = obj["id"] as? Int {
                deferredResponses.remove(id)
            }
        default:
            Log.i(Log.llm, "hermes-daemon: unknown direction '\(direction)'")
        }
    }

    private func handleEvent(_ obj: [String: Any]) {
        let type = obj["type"] as? String ?? ""
        // The Python daemon (`fg_runtime.py`) tags each event with
        // `request_id` referring back to the originating mac→us chat
        // request. Older drafts of the protocol called this `chat_id`;
        // accept both for forward-compat. The `ready` event has no
        // associated chat — handled as special case in switch.
        let chatID = (obj["request_id"] as? Int) ?? (obj["chat_id"] as? Int) ?? -1

        // `ready` event arrives at startup before any chat — handle
        // here since we don't have a continuation for it. Also tell
        // the socket client this is the daemon's healthy-handshake signal,
        // so its auto-reconnect loop (if in flight) can confirm the
        // reconnect is non-zombie and fire `onReconnected`.
        if type == "ready" {
            if let proto = obj["protocol_version"] as? Int,
               let model = obj["model"] as? String {
                Log.i(Log.llm, "hermes-daemon ready (proto=\(proto), model=\(model))")
            }
            socketClient?.confirmReady()
            return
        }

        // KAIROS proactive ping. Not tied to any chat — fired by the
        // daemon's TriggerRunner whenever KAIROS decides to surface a
        // candidate message to the user. Forward via NotificationCenter so
        // AppDelegate / DriftNotifier can show a UN notification with
        // action buttons; HermesChatPaneView injects the message into the
        // chat when the user opens it.
        if type == "notify_active" {
            handleKAIROSNotify(obj)
            return
        }

        // A session row in agent_sessions changed (created, message
        // appended, KAIROS post-processed, Dream completed). SessionListView
        // observes this and refreshes its sidebar via AgentSessionAdapter.
        if type == "session_updated" {
            NotificationCenter.default.post(
                name: .fgAgentSessionUpdated,
                object: nil,
                userInfo: [
                    "session_id": obj["session_id"] as? String ?? "",
                    "session_type": obj["session_type"] as? String ?? "",
                    "turn_count": obj["turn_count"] as? Int ?? 0,
                ]
            )
            return
        }

        // Source-agnostic trigger event. Emitted
        // by the daemon for every fired rule (screen / feishu / future
        // notion / slack / ...). DriftNotifier observes this and posts a
        // UN notification carrying the SessionStore session_id so the user's
        // tap brings them into that conversation via `resume_session_id`.
        //
        // mac-app subscribes to ``trigger_result`` for every source,
        // including screen.
        if type == "trigger_result" {
            NotificationCenter.default.post(
                name: .fgTriggerFired,
                object: nil,
                userInfo: [
                    "source": obj["source"] as? String ?? "",
                    "rule_id": obj["rule_id"] as? String ?? "",
                    "decision": obj["decision"] as? String ?? "",
                    "surface_type": obj["surface_type"] as? String ?? "",
                    "session_id": obj["session_id"] as? String ?? "",
                    "final_response": obj["final_response"] as? String ?? "",
                    // Producer-stamped event_type, empty when absent.
                    "event_type": obj["event_type"] as? String ?? "",
                ]
            )
            return
        }

        // Cron-job deliveries arrive as `service_notice` events with
        // `metadata.session_id` carrying the SessionStore session_id of the
        // cron run. Mirror this into `fgTriggerFired` (treating cron as a
        // synthetic source) so the same DriftNotifier code path surfaces
        // it as a notification + sets up the resume flow.
        if type == "service_notice" {
            let metadata = obj["metadata"] as? [String: Any] ?? [:]
            let sourceTag = metadata["source"] as? String ?? "service"
            let sessionID = metadata["session_id"] as? String ?? ""
            let jobID = metadata["job_id"] as? String ?? ""
            let text = obj["text"] as? String ?? ""
            // Only fan out when the daemon stamped a session_id we can
            // resume into; otherwise legacy service_notice handling
            // (e.g. feishu listener auth notices) wins by falling through.
            if !sessionID.isEmpty {
                NotificationCenter.default.post(
                    name: .fgTriggerFired,
                    object: nil,
                    userInfo: [
                        "source": sourceTag,
                        "rule_id": jobID,
                        "decision": "fired",
                        "surface_type": "user_notify",
                        "session_id": sessionID,
                        "final_response": text,
                        // Cron deliveries do not carry an event type.
                        "event_type": "",
                    ]
                )
                return
            }
        }

        guard let cont = pendingChats[chatID] else {
            // Late event after we already cleaned up (cancel+done race);
            // ignore.
            return
        }
        switch type {
        case "text_delta":
            if let t = obj["text"] as? String, !t.isEmpty {
                cont.yield(.textDelta(t))
            }
        case "thinking":
            // Reasoning is disabled by default in fg_runtime.py — but if a
            // user re-enables it via FG_REASONING_EFFORT=low|medium|high,
            // we silently swallow the thinking events here so the visible
            // chat transcript stays clean. Future: add a UI toggle and
            // emit a dedicated `.thinkingDelta` chunk instead.
            break
        case "tool_call_start":
            // fg_runtime.py uses tool_name / tool_call_id; older drafts
            // used name / call_id — accept both.
            let callID = (obj["tool_call_id"] as? String) ?? (obj["call_id"] as? String) ?? ""
            let name = (obj["tool_name"] as? String) ?? (obj["name"] as? String) ?? ""
            guard !callID.isEmpty, !name.isEmpty else { return }
            // Record start; emit when end arrives. fg_runtime.py emits
            // args at start (already complete) under `tool_args`.
            let argsJSON: String
            if let argsObj = obj["tool_args"] ?? obj["args"] {
                argsJSON = stringifyJSON(argsObj) ?? "{}"
            } else {
                argsJSON = "{}"
            }
            toolCallStarts[callID] = (chatID, name, argsJSON)
        case "tool_call_end":
            let callID = (obj["tool_call_id"] as? String) ?? (obj["call_id"] as? String) ?? ""
            guard !callID.isEmpty else { return }
            if let started = toolCallStarts.removeValue(forKey: callID) {
                let call = AgentToolCall(id: callID, name: started.name, argsJSON: started.args)
                cont.yield(.toolCall(call))
            }
        case "usage":
            let inp = obj["input_tokens"] as? Int ?? 0
            let out = obj["output_tokens"] as? Int ?? 0
            cont.yield(.usage(input: inp, output: out))
        case "done":
            // fg_runtime.py: {"ok": bool, "error"?: str}.
            // Older draft: {"stop_reason": str}.
            let reason: AgentBackendChunk.DoneReason
            if let ok = obj["ok"] as? Bool {
                if ok {
                    reason = .stop
                } else {
                    // Surface the daemon's reported error text via the
                    // stream, then mark as `.error`.
                    if let errText = obj["error"] as? String, !errText.isEmpty {
                        cont.finish(throwing: BackendError.daemonError(errText))
                        pendingChats.removeValue(forKey: chatID)
                        return
                    }
                    reason = .error
                }
            } else {
                let stopRaw = obj["stop_reason"] as? String ?? "stop"
                reason = Self.normalizeDoneReason(stopRaw)
            }
            cont.yield(.done(reason: reason))
            cont.finish()
            pendingChats.removeValue(forKey: chatID)
        case "error":
            // Daemon error format may be either a flat string `"error": "..."`
            // or a structured dict `"error": {"code": ..., "message": ...}`.
            let msg: String
            if let s = obj["error"] as? String {
                msg = s
            } else if let dict = obj["error"] as? [String: Any] {
                msg = (dict["message"] as? String) ?? "daemon error"
            } else if let m = obj["message"] as? String {
                msg = m
            } else {
                msg = "unknown daemon error"
            }
            cont.finish(throwing: BackendError.daemonError(msg))
            pendingChats.removeValue(forKey: chatID)
            // If fatal, kill daemon so the next request triggers respawn.
            if (obj["fatal"] as? Bool) == true {
                shutdown()
            }
        default:
            Log.i(Log.llm, "hermes-daemon: unknown event type '\(type)'")
        }
    }

    // MARK: - KAIROS proactive notify

    /// Forward a KAIROS `notify_active` payload to the rest of the app via
    /// NotificationCenter. Decoupled from UI so HermesBackend stays a pure
    /// transport adapter — AppDelegate listens and decides what to do with
    /// the ping (show a UN notification, log it, etc).
    private func handleKAIROSNotify(_ obj: [String: Any]) {
        let payload = KAIROSNotifyPayload(
            reflectionID: obj["reflection_id"] as? String,
            message: (obj["message"] as? String) ?? "",
            triggerType: obj["trigger_type"] as? String,
            urgency: obj["urgency"] as? String,
            relatedCommitment: obj["related_commitment"] as? String,
            receivedAt: Date(),
            kairosSessionID: obj["kairos_session_id"] as? String
        )
        guard !payload.message.isEmpty else {
            Log.i(Log.llm, "hermes-daemon: notify_active dropped — empty message")
            return
        }
        Log.i(Log.llm, "hermes-daemon: KAIROS ping (\(payload.triggerType ?? "?")) — \(payload.message.prefix(80))")
        NotificationCenter.default.post(
            name: .fgKAIROSPing,
            object: nil,
            userInfo: payload.userInfo
        )
    }

    // MARK: - Reverse RPC: hermes → mac (fg_tool / episodic_write)

    private func handleHermesRequest(_ obj: [String: Any]) {
        guard let id = obj["id"] as? Int,
              let method = obj["method"] as? String else {
            Log.i(Log.llm, "hermes-daemon: malformed request, missing id/method")
            return
        }
        let params = obj["params"] as? [String: Any] ?? [:]

        Task { @MainActor in
            let resultDict: [String: Any]
            switch method {
            case "fg_tool":
                let name = (params["name"] as? String) ?? ""
                let args = (params["args"] as? [String: Any]) ?? [:]
                let timeout = (params["timeout_seconds"] as? Double)
                    ?? self.config.fgToolTimeoutSeconds
                let outcome = await self.dispatcher.dispatch(
                    name: name, args: args, timeout: timeout
                )
                switch outcome {
                case .success(let value):
                    resultDict = ["ok": true, "data": value]
                case .failure(let err):
                    resultDict = ["ok": false, "error": err.localizedDescription]
                }
            case "episodic_write":
                // Stub: route into existing FG episodic-writer (Agent C).
                // For now, accept-and-no-op so daemon never blocks on us.
                resultDict = ["ok": true]
            default:
                resultDict = ["ok": false, "error": "unknown method '\(method)'"]
            }
            let response: [String: Any] = [
                "id": id,
                "direction": "response",
                "from": "mac",
                "result": resultDict
            ]
            try? self.writeJSON(response)
        }
    }

    // MARK: - Outbound writes

    private func writeJSON(_ obj: [String: Any]) throws {
        guard let client = socketClient else {
            throw BackendError.daemonNotRunning
        }
        try client.sendLine(obj)
    }

    /// Send a trigger envelope to the daemon's unified trigger engine.
    ///
    /// The envelope is routed through ``agent-runtime/triggers/engine.handle_event``.
    /// The engine owns match / cooldown / prompt build / agent
    /// dispatch / trace persistence; mac-app only ships raw events with
    /// ``{source, type, time, payload}`` — no ``rule_id`` and no client-side
    /// match evaluation. For ``surface_type=user_notify`` rules the daemon
    /// emits a ``trigger_result`` event back over the same socket for UN
    /// delivery.
    ///
    /// The producer (here, ``ScreenTriggerEngine``) MUST set ``params.source``
    /// (e.g. ``"screen"``). The only supported wire ``method`` is
    /// ``"trigger"``.
    ///
    /// Fire-and-forget: we don't await a response. The daemon's dispatch can
    /// take 5–20 s; hanging the emitter's hot path on it would back up
    /// subsequent AX events. Errors are surfaced via stdio `error` event.
    ///
    /// - Parameter payload: the envelope body (``{source, type, time, payload}``)
    ///   built by ``ScreenTriggerEngine.emit``.
    /// - Returns: nothing; the daemon's reply lands as a ``trigger_result``
    ///   event handled elsewhere in this client (``{"ok": true, "fired": [...]}``
    ///   shape inside the event body).
    nonisolated func sendTriggerEvent(payload: [String: Any]) async throws {
        try await Task { @MainActor in
            try ensureDaemon()
            let id = takeNextID()
            let envelope: [String: Any] = [
                "id": id,
                "direction": "request",
                "from": "mac",
                "method": "trigger",
                "params": payload,
            ]
            try writeJSON(envelope)
        }.value
    }

    /// Best-effort cancellation. The stream continuation is removed locally by
    /// the caller, and this request tells the daemon to interrupt the matching
    /// chat run so a hidden/background conversation does not keep occupying the
    /// long-lived desktop agent.
    private func sendCancel(chatID: Int) {
        let id = takeNextID()
        let envelope: [String: Any] = [
            "id": id,
            "direction": "request",
            "from": "mac",
            "method": "cancel",
            "params": [
                "request_id": chatID
            ],
        ]
        do {
            try writeJSON(envelope)
            Log.i(Log.llm, "hermes-daemon: chat \(chatID) cancel requested")
        } catch {
            Log.i(Log.llm, "hermes-daemon: chat \(chatID) cancel request failed: \(error.localizedDescription)")
        }
    }

    // MARK: - Helpers

    private func takeNextID() -> Int {
        defer { nextID += 1 }
        return nextID
    }

    /// Map Python-style stop_reason strings ("tool_use", "max_tokens") to
    /// our Swift enum cases ("toolUse", "maxTokens"). Robust to camelCase
    /// senders too, since both spellings appear in the wider ecosystem.
    private static func normalizeDoneReason(_ raw: String) -> AgentBackendChunk.DoneReason {
        switch raw {
        case "stop", "Stop":
            return .stop
        case "tool_use", "toolUse", "tool-use":
            return .toolUse
        case "max_tokens", "maxTokens", "max-tokens", "length":
            return .maxTokens
        case "interrupted", "Interrupted", "cancelled", "canceled":
            return .interrupted
        case "error", "Error":
            return .error
        default:
            return .stop
        }
    }

    private func stringifyJSON(_ value: Any) -> String? {
        if let s = value as? String { return s }
        if JSONSerialization.isValidJSONObject(value) {
            if let d = try? JSONSerialization.data(withJSONObject: value, options: []),
               let s = String(data: d, encoding: .utf8) {
                return s
            }
        }
        return nil
    }

    // MARK: - Errors

    enum BackendError: LocalizedError {
        case noUserMessage
        case daemonStartFailed(String)
        case daemonNotRunning
        case daemonExited(Int)
        case daemonError(String)
        case pythonNotFound(String)
        case hermesRepoInvalid(String)
        case writeFailed(String)
        case unknownFgTool(String)

        var errorDescription: String? {
            switch self {
            case .noUserMessage:
                return "no user message in request"
            case .daemonStartFailed(let m):
                return "hermes daemon spawn failed: \(m)"
            case .daemonNotRunning:
                return "hermes daemon not running"
            case .daemonExited(let c):
                return "hermes daemon exited with code \(c)"
            case .daemonError(let m):
                return "hermes daemon error: \(m)"
            case .pythonNotFound(let p):
                return "python interpreter not found at \(p)"
            case .hermesRepoInvalid(let p):
                return "hermes repo invalid (no hermes_cli/serve_stdio.py at \(p))"
            case .writeFailed(let m):
                return "stdin write failed: \(m)"
            case .unknownFgTool(let n):
                return "unknown fg_tool '\(n)'"
            }
        }
    }
}

// MARK: - FgToolDispatcher protocol

/// Bridges hermes' reverse fg_tool calls to the Swift-side tool implementations
/// (`IndustrialComputerUseTools`).
///
/// **Why a protocol** — lets tests inject a mock dispatcher that doesn't
/// actually need ScreenCaptureKit / AX permissions to drive a daemon test
/// loop end to end.
@MainActor
protocol FgToolDispatcher: AnyObject {
    func dispatch(
        name: String,
        args: [String: Any],
        timeout: Double
    ) async -> Result<Any, Error>
}

/// Default dispatcher that routes fg_tool name → `IndustrialComputerUseTools`.
@MainActor
final class DefaultFgToolDispatcher: FgToolDispatcher {

    /// Map from hermes tool name → MCP tool implementation. We re-use the
    /// existing `IndustrialComputerUseTools` definitions so the agent path
    /// (claude CLI MCP) and the hermes path see the EXACT same behaviour.
    private let toolByName: [String: MCPStdioServer.Tool]

    init() {
        var map: [String: MCPStdioServer.Tool] = [:]
        for tool in IndustrialComputerUseTools.all {
            map[tool.name] = tool
        }
        self.toolByName = map
    }

    func dispatch(
        name: String,
        args: [String: Any],
        timeout: Double
    ) async -> Result<Any, Error> {
        // 先问 connector router 是否认领。MacosPimToolRouter
        // 在 AppDelegate 启动时注册了 MacosPimToolDispatcher (供 8 个
        // macos_pim_* method)。router 不认领时 (nil) 走原来的 IndustrialComputerUseTools 路径。
        // 用 nil/non-nil 分流避免在 IndustrialComputerUseTools.all 里塞跨
        // connector 的 tool 名 — 后者只暴露 6 个标准 computer-use tool 的 MCP 形态,
        // 我们的 macos_pim_* 是异步业务工具, shape 不一样。
        if let result = await MacosPimToolRouter.shared.maybeDispatch(
            name: name, args: args, timeout: timeout
        ) {
            return result
        }

        guard let tool = toolByName[name] else {
            return .failure(HermesBackend.BackendError.unknownFgTool(name))
        }

        // Run the tool with a timeout. invokeMulti can block on
        // ScreenCaptureKit / AX queries, so wrap in a Task.
        return await withTaskGroup(of: Result<Any, Error>.self) { group in
            group.addTask { @MainActor in
                do {
                    if let multi = tool.invokeMulti {
                        let blocks = try multi(args)
                        let asDicts = blocks.map { $0.mcpDict }
                        return .success(asDicts)
                    } else {
                        let s = try tool.invoke(args)
                        return .success(["text": s])
                    }
                } catch {
                    return .failure(error)
                }
            }
            group.addTask {
                try? await Task.sleep(nanoseconds: UInt64(timeout * 1_000_000_000))
                return .failure(HermesBackend.BackendError.daemonError(
                    "fg_tool '\(name)' timed out after \(Int(timeout))s"
                ))
            }
            // Take whichever finishes first; cancel the rest.
            if let first = await group.next() {
                group.cancelAll()
                return first
            }
            return .failure(HermesBackend.BackendError.daemonError(
                "fg_tool dispatch finished with no result"
            ))
        }
    }
}

// MARK: - Config resolution

extension HermesBackend.Config {
    static func isAgentRuntimePathValid(_ path: String) -> Bool {
        let trimmed = path.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return false }
        let sourceEntrypoint = "\(trimmed)/gateway/run.py"
        let compiledEntrypoint = "\(trimmed)/gateway/run.pyc"
        return FileManager.default.fileExists(atPath: sourceEntrypoint) ||
            FileManager.default.fileExists(atPath: compiledEntrypoint)
    }

    static func bundledAgentRuntimePath() -> String? {
        guard let resources = Bundle.main.resourceURL else { return nil }
        let runtime = resources.appendingPathComponent("agent-runtime").path
        return isAgentRuntimePathValid(runtime) ? runtime : nil
    }

    /// A bundled, relocatable CPython 3.11 lives at
    /// `Contents/Resources/python/bin/python3.11` for externally distributed
    /// self-contained builds. It carries the full runtime
    /// dependency closure (openai, lark-oapi, fastapi, …) in its own
    /// site-packages, so the daemon does NOT need `~/.focusguardian/venv`
    /// or any dev environment on the target machine.
    ///
    /// Returns the absolute path only when the interpreter exists, is the
    /// expected 3.11 layout, and is executable. Cheap structural checks only
    /// (no subprocess) — this runs on the app-launch path and the bundled
    /// interpreter version is pinned at build time.
    static func bundledPythonInterpreter() -> String? {
        guard let resources = Bundle.main.resourceURL else { return nil }
        let interp = resources
            .appendingPathComponent("python")
            .appendingPathComponent("bin")
            .appendingPathComponent("python3.11").path
        let fm = FileManager.default
        guard fm.isExecutableFile(atPath: interp) else { return nil }
        // The relocatable distribution resolves sys.prefix from the executable
        // location and needs its sibling stdlib tree; require it to be present
        // so we never hand launchd an interpreter that dies with
        // "No module named 'encodings'".
        let stdlib = resources
            .appendingPathComponent("python")
            .appendingPathComponent("lib")
            .appendingPathComponent("python3.11").path
        var isDir: ObjCBool = false
        guard fm.fileExists(atPath: stdlib, isDirectory: &isDir), isDir.boolValue else {
            return nil
        }
        return interp
    }

    /// Resolve from env > `~/.focusguardian/config.json` `hermes` section >
    /// sane defaults. Returns nil only when API key is missing (the one
    /// strictly required value).
    ///
    /// Resolution order for every field:
    ///   1. Environment variable (highest precedence — eg `MOONSHOT_API_KEY`,
    ///      `OPENROUTER_API_KEY`, `FG_PYTHON`, `FG_LLM_MODEL`,
    ///      `FG_LLM_BASE_URL`)
    ///   2. `~/.focusguardian/config.json` → `hermes.<field>` (or
    ///      `agent.openrouter_api_key` for the api key, for legacy compat)
    ///   3. Built-in default (interpreter probe, repo-relative cwd probe,
    ///      `anthropic/claude-opus-4-7`, etc.)
    static func resolve() -> HermesBackend.Config? {
        let env = ProcessInfo.processInfo.environment

        // Load config.json once
        let cfg: AppConfig? = ConfigLoader.load()
        let rawConfigDict: [String: Any]? = {
            guard let data = try? Data(contentsOf: ConfigLoader.dataRoot
                    .appendingPathComponent("config.json")),
                  let dict = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                return nil
            }
            return dict
        }()
        let hermesCfg = cfg?.hermes
        let agentCfg = cfg?.agent

        func cleaned(_ value: String?) -> String? {
            guard let value = value?.trimmingCharacters(in: .whitespacesAndNewlines),
                  !value.isEmpty else { return nil }
            return value
        }

        func isKimiCodingPlanKey(_ value: String?) -> Bool {
            guard let value = cleaned(value)?.lowercased() else { return false }
            return value.hasPrefix("sk-kimi-")
        }

        func isKimiOpenPlatformKey(_ value: String?) -> Bool {
            ConfigManager.isKimiOpenPlatformKey(value)
        }

        func openPlatformKimiKey(_ value: String?) -> String? {
            ConfigManager.openPlatformKimiKey(value)
        }

        func isKimiProvider(_ value: String?) -> Bool {
            ConfigManager.isKimiProductProviderAlias(value)
        }

        func isKimiCodingProvider(_ value: String?) -> Bool {
            guard let value = cleaned(value)?.lowercased() else { return false }
            return value == "kimi-coding" &&
                env["FG_ENABLE_KIMI_CODING_ENDPOINT"] == "1"
        }

        func isOpenRouterURL(_ value: String?) -> Bool {
            guard let value = cleaned(value)?.lowercased() else { return false }
            return value.contains("openrouter.ai")
        }

        func isRawKimiCodingURL(_ value: String?) -> Bool {
            guard let value = cleaned(value)?.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "/")) else {
                return false
            }
            return value == "https://api.kimi.com/coding"
        }

        func isKimiCodingURL(_ value: String?) -> Bool {
            guard let value = cleaned(value)?.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "/")) else {
                return false
            }
            return value == "https://api.kimi.com/coding" ||
                value == "https://api.kimi.com/coding/v1"
        }

        func rawConfigString(section: String, key: String) -> String? {
            guard let sectionDict = rawConfigDict?[section] as? [String: Any] else { return nil }
            return cleaned(sectionDict[key] as? String)
        }

        // -- Python interpreter --
        let python: String = {
            if let p = env["FG_PYTHON"], FileManager.default.fileExists(atPath: p) {
                return p
            }
            // Bundled relocatable CPython (externally distributed builds). Probed
            // BEFORE config.json and the venv candidate chain — symmetric with
            // `hermesRepo` preferring `bundledAgentRuntimePath()` — so a stale
            // `hermes.python_interpreter` or a leftover `~/.focusguardian/venv`
            // on the target machine can never shadow the self-contained
            // interpreter we shipped inside the .app.
            if let bundled = bundledPythonInterpreter() {
                return bundled
            }
            if let p = hermesCfg?.pythonInterpreter,
               !p.isEmpty,
               FileManager.default.fileExists(atPath: p) {
                return p
            }
            let candidates = [
                "\(NSHomeDirectory())/.focusguardian/venv/bin/python",
                "\(NSHomeDirectory())/.local/bin/python3",
                "/opt/homebrew/bin/python3",
                "/usr/local/bin/python3",
                // System python3 is the WORST fallback — macOS ships 3.9 which
                // doesn't grok ``Path | None`` type unions used pervasively in
                // hermes-agent. Daemon spawn will exit code 1. Last resort only.
                "/usr/bin/python3"
            ]
            for c in candidates where FileManager.default.fileExists(atPath: c) {
                return c
            }
            return "/usr/bin/python3"
        }()

        // -- hermes-fg runtime (agent-runtime/) --
        // Must contain gateway/run.py (dev) or gateway/run.pyc (packaged app).
        let hermesRepo: String = {
            if let p = env["FG_HERMES_REPO"], isAgentRuntimePathValid(p) {
                return p
            }
            if let bundled = bundledAgentRuntimePath() {
                return bundled
            }
            if let p = hermesCfg?.hermesRepoPath,
               !p.isEmpty,
               isAgentRuntimePathValid(p) {
                return p
            }
            // Repo-relative probe (when running `swift run` from <repo>/mac-app/
            // the cwd is mac-app — so go up one level to find sibling agent-runtime/)
            let cwd = FileManager.default.currentDirectoryPath
            for probe in [
                "\(cwd)/agent-runtime",
                "\(cwd)/../agent-runtime"
            ] {
                let resolved = URL(fileURLWithPath: probe).standardized.path
                if isAgentRuntimePathValid(resolved) {
                    return resolved
                }
            }
            // Final fallback: ~/.focusguardian/runtime/hermes/agent-runtime
            return ConfigLoader.dataRoot
                .appendingPathComponent("runtime/hermes/agent-runtime").path
        }()

        // -- Provider + API key (required) --
        let explicitProvider = cleaned(env["FG_LLM_PROVIDER"])
            ?? cleaned(env["HERMES_INFERENCE_PROVIDER"])
            ?? cleaned(env["HERMES_PROVIDER"])
            ?? cleaned(hermesCfg?.provider)

        let legacyAgentOpenRouterKey: String? = {
            // Legacy: some users may have put the key under agent.* — keep
            // reading it raw for back-compat (Agent Codable wraps only
            // default_backend so we re-read the dict directly here).
            if let dict = rawConfigDict,
               let agentDict = dict["agent"] as? [String: Any],
               let k = cleaned(agentDict["openrouter_api_key"] as? String) {
                return k
            }
            return nil
        }()

        // Product path must never probe the login keychain from the foreground app:
        // doing so can trigger a macOS password prompt while merely opening Today/Chat.
        // Runtime credentials come from daemon/runtime config; Keychain reads are reserved
        // for explicit debug-only settings actions.

        let explicitProviderIsKimi = isKimiProvider(explicitProvider)
        let explicitProviderIsCoding = isKimiCodingProvider(explicitProvider)

        let llmAPIKey = cleaned(cfg?.llm.apiKey) ?? rawConfigString(section: "llm", key: "api_key")
        let llmProvider = cleaned(cfg?.llm.provider) ?? rawConfigString(section: "llm", key: "provider")
        let sharedLLMProductKimiKey = openPlatformKimiKey(llmAPIKey)
        let llmProductKimiKey: String? = {
            guard let key = sharedLLMProductKimiKey else {
                return nil
            }
            if isKimiProvider(llmProvider) {
                return key
            }
            return nil
        }()
        let llmCodingKimiKey: String? = {
            guard let key = llmAPIKey else {
                return nil
            }
            return isKimiCodingPlanKey(key) ? key : nil
        }()

        let genericHermesKey = cleaned(hermesCfg?.apiKey)
        let hermesKimiKey = cleaned(hermesCfg?.kimiAPIKey)
        let envOrConfigProductKimiKey = ConfigManager.resolveKimiProductAPIKey(
            env: env,
            explicitProvider: explicitProvider,
            hermesAPIKey: genericHermesKey,
            hermesKimiAPIKey: hermesKimiKey,
            llmProvider: llmProvider,
            llmAPIKey: llmAPIKey,
            keychainKimiKey: nil
        )
        let envOrConfigCodingKimiKey = cleaned(env["KIMI_CODING_API_KEY"])
            ?? {
                let key = cleaned(env["KIMI_API_KEY"])
                return isKimiCodingPlanKey(key) ? key : nil
            }()
            ?? (isKimiCodingPlanKey(hermesKimiKey) ? hermesKimiKey : nil)
            ?? (explicitProviderIsCoding && isKimiCodingPlanKey(genericHermesKey) ? genericHermesKey : nil)
            ?? llmCodingKimiKey
        let productKimiKey = envOrConfigProductKimiKey
        let kimiKey = explicitProviderIsCoding ? envOrConfigCodingKimiKey : productKimiKey
        let legacyProvidersEnabled = env["FG_ENABLE_LEGACY_BACKENDS"] == "1" ||
            env["FG_ENABLE_OPENROUTER_RUNTIME"] == "1"
        let openRouterKey = legacyProvidersEnabled ? cleaned(env["OPENROUTER_API_KEY"])
            ?? cleaned(hermesCfg?.openRouterAPIKey)
            ?? (!explicitProviderIsKimi && !isKimiCodingPlanKey(genericHermesKey) ? genericHermesKey : nil)
            ?? legacyAgentOpenRouterKey : nil

        let provider: String = {
            if let explicit = explicitProvider {
                if isKimiCodingProvider(explicit) { return "kimi-coding" }
                if isKimiProvider(explicit) { return ConfigManager.kimiProductProvider }
                if legacyProvidersEnabled { return explicit }
            }
            return ConfigManager.kimiProductProvider
        }()

        let providerIsKimiCoding = provider == "kimi-coding"
        let providerIsKimiProduct = ConfigManager.isKimiProductProviderAlias(provider) && !providerIsKimiCoding
        let providerIsKimi = providerIsKimiCoding || providerIsKimiProduct
        let apiKey = providerIsKimi ? kimiKey : openRouterKey
        if apiKey == nil {
            Log.i(Log.session,
                  "HermesBackend.Config.resolve: missing api key " +
                  "(cfgLoaded=\(cfg != nil), rawLoaded=\(rawConfigDict != nil), " +
                  "explicitProvider=\(explicitProvider ?? "<nil>"), provider=\(provider), " +
                  "llmProvider=\(llmProvider ?? "<nil>"), " +
                  "llmProductKey=\(llmProductKimiKey != nil), sharedLLMKey=\(sharedLLMProductKimiKey != nil), " +
                  "hermesKimiKey=\(openPlatformKimiKey(hermesKimiKey) != nil), " +
                  "genericHermesKey=\(explicitProviderIsKimi && openPlatformKimiKey(genericHermesKey) != nil), " +
                  "foregroundKeychainProbe=false, legacyOpenRouter=\(openRouterKey != nil), " +
                  "pythonExists=\(FileManager.default.fileExists(atPath: python)), hermesRepoExists=\(FileManager.default.fileExists(atPath: hermesRepo)))")
        }
        _ = agentCfg  // silence unused

        // -- Model + base URL --
        let envModel = cleaned(env["FG_LLM_MODEL"]) ?? cleaned(env["HERMES_MODEL"])
        let cfgModel = cleaned(hermesCfg?.model)
        let model: String = {
            if let envModel { return envModel }
            if providerIsKimiProduct {
                if let cfgModel,
                   cfgModel.lowercased().contains("kimi"),
                   cfgModel.lowercased() != "kimi-for-coding" {
                    return cfgModel
                }
                return ConfigManager.kimiProductModel
            }
            if providerIsKimiCoding {
                if let cfgModel, cfgModel.lowercased().contains("kimi") {
                    return cfgModel
                }
                return ConfigManager.kimiProductModel
            }
            return cfgModel ?? "anthropic/claude-opus-4-7"
        }()

        let rawBaseURL = cleaned(env["FG_LLM_BASE_URL"])
            ?? cleaned(env["HERMES_BASE_URL"])
            ?? cleaned(hermesCfg?.baseURL)
        let baseURL: String = {
            if providerIsKimiProduct {
                if rawBaseURL == nil || isOpenRouterURL(rawBaseURL) || isKimiCodingURL(rawBaseURL) {
                    return ConfigManager.kimiProductBaseURL
                }
                return rawBaseURL!
            }
            if providerIsKimiCoding {
                if rawBaseURL == nil || isOpenRouterURL(rawBaseURL) || isRawKimiCodingURL(rawBaseURL) {
                    return "https://api.kimi.com/coding/v1"
                }
                return rawBaseURL!
            }
            return rawBaseURL ?? "https://openrouter.ai/api/v1"
        }()
        if providerIsKimi {
            _ = ConfigManager.shared.syncHermesRuntimeModelConfig(
                provider: provider,
                model: model,
                baseURL: baseURL
            )
        }
        let timeout: Double = {
            if let s = env["FG_TOOL_TIMEOUT"], let v = Double(s) { return v }
            return 60
        }()

        // -- Proxy (optional) --
        // Resolution: env > config.json::hermes.proxy > empty (no proxy).
        // Empty string means "don't write a PROXY env var into the daemon
        // plist", so non-VPN users aren't broken by an empty value.
        let proxyHTTP = env["HTTP_PROXY"]
            ?? hermesCfg?.proxy?.http
            ?? ""
        let proxyHTTPS = env["HTTPS_PROXY"]
            ?? hermesCfg?.proxy?.https
            ?? ""
        let proxyNo = env["NO_PROXY"]
            ?? hermesCfg?.proxy?.noProxy
            ?? ""

        return HermesBackend.Config(
            pythonInterpreter: python,
            hermesRepoPath: hermesRepo,
            provider: provider,
            apiKeyAvailable: apiKey != nil,
            model: model,
            baseURL: baseURL,
            dataRoot: ConfigLoader.dataRoot,
            fgToolTimeoutSeconds: timeout,
            httpProxy: proxyHTTP,
            httpsProxy: proxyHTTPS,
            noProxy: proxyNo
        )
    }
}
