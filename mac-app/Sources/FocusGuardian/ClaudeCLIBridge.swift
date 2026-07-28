import Foundation

/// Wraps a `claude -p` subprocess and streams its `--output-format stream-json`
/// events back to SwiftUI as parsed model output.
///
/// Why a fresh subprocess per turn:
///   - `claude -p` reads one prompt from argv (or stdin), prints stream-json,
///     exits. It is not a persistent server.
///   - Multi-turn is achieved by passing `--session-id <uuid>` consistently,
///     OR `--resume <uuid>` after the first turn. We use `--session-id` set
///     once per chat thread so the session id is stable & predictable.
///   - This keeps the bridge stateless except for the single sessionId.
///
/// Why stream-json instead of plain text:
///   - We want incremental rendering, not 5-second blocking until the full
///     answer arrives.
///   - The stream-json format gives us tool calls, thinking blocks, and
///     usage info — useful for the agent test page.
@MainActor
final class ClaudeCLIBridge: ObservableObject {

    // MARK: - Public types

    enum BlockKind: String {
        case text, thinking, toolUse = "tool_use", toolResult = "tool_result", system, error
    }

    /// One streamed delta. UI appends to a transcript model.
    struct Delta {
        let blockKind: BlockKind
        let textChunk: String
        /// Index of the content block within the current assistant message.
        let blockIndex: Int
        /// Optional tool name when blockKind == .toolUse.
        let toolName: String?
    }

    enum BridgeState: Equatable {
        case idle
        case starting
        case streaming
        case finished(durationMs: Int, exitCode: Int32)
        case failed(message: String)
    }

    // MARK: - Published state

    @Published var state: BridgeState = .idle

    /// Stable session id across the whole chat thread. We pin this on the
    /// first turn so subsequent `--session-id <same>` continues the convo.
    /// (Claude CLI persists session transcripts on disk; we don't have to.)
    let sessionId: String

    /// Working directory passed to `claude -p`. Defaults to a scratch dir
    /// owned by the app — claude CLI's `cwd` controls which CLAUDE.md and
    /// workspace files it can see.
    var workingDirectory: URL

    /// Path to the `claude` binary. Resolved at init time; can be overridden
    /// for testing or for users with non-standard installs.
    let claudeBinaryPath: String

    // MARK: - Internal

    private var process: Process?
    private var stdoutPipe: Pipe?
    private var stderrPipe: Pipe?
    private var stdinPipe: Pipe?
    private var lineBuffer = Data()
    private var startedAt: Date?
    /// Track tool-use blocks across the stream so we can emit start/close
    /// events correctly when partial-input json deltas arrive.
    private var toolNamesByIndex: [Int: String] = [:]
    private var toolArgsBufferByIndex: [Int: String] = [:]
    /// Has claude already created this session id? On first send we use
    /// `--session-id <uuid>` to create it; on subsequent sends we MUST
    /// use `--resume <uuid>` instead — passing `--session-id <uuid>`
    /// twice triggers "Session ID is already in use" and claude exits
    /// with code 1.
    ///
    /// Persisted to disk (per-session-id) so we don't lose track when
    /// the .app restarts mid-conversation.
    private var sessionWasCreated: Bool = false

    /// Streaming callbacks. Set by the chat view-model.
    var onDelta: ((Delta) -> Void)?
    var onFinalMessage: ((String) -> Void)?      // full assistant text on completion
    /// Fires exactly ONCE per send(), when the entire agent turn has
    /// concluded — process exited cleanly AND stdout fully drained
    /// AND any "result" event has been consumed. Use this for
    /// programmatic callers (evals harness) that want a clean
    /// edge-trigger without dealing with multiple assistant snapshots.
    var onTurnComplete: (() -> Void)?
    var onError: ((String) -> Void)?

    /// A new tool-use block was opened. Triggered once per call, before
    /// any input json deltas. Use to draw a "tool starting" card in the UI.
    var onToolUseStarted: ((_ name: String, _ blockIndex: Int) -> Void)?

    /// A tool-use block finished accumulating input json. The string
    /// passed back is the raw partial-json concatenation we observed; the
    /// UI can pretty-print it.
    var onToolUseInputClosed: ((_ name: String, _ blockIndex: Int, _ argsJSON: String) -> Void)?

    /// A tool-result message arrived from claude — i.e. the tool ran and
    /// produced output that's about to feed back into the model. We
    /// surface the brief preview so the dialog UI can fold it under the
    /// matching tool-use card.
    var onToolResult: ((_ blockIndex: Int, _ resultText: String) -> Void)?

    // MARK: - Init

    init(sessionId: String? = nil,
         workingDirectory: URL? = nil,
         claudeBinaryPath: String? = nil) {
        self.sessionId = sessionId ?? UUID().uuidString
        self.workingDirectory = workingDirectory
            ?? Self.defaultWorkingDirectory()
        self.claudeBinaryPath = claudeBinaryPath ?? Self.resolveClaudePath()
    }

    static func defaultWorkingDirectory() -> URL {
        // We give claude its own scratch dir under our data root so its
        // workspace-trust prompts and any files it creates don't pollute
        // user dirs.
        let url = ConfigLoader.dataRoot.appendingPathComponent("agent-workspace")
        try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    /// Write (idempotent) the MCP server config JSON that claude reads.
    /// The config tells claude to spawn THIS binary in `--mcp-stdio` mode
    /// as a child process and route tool calls to it.
    ///
    /// Path: `<dataRoot>/agent-workspace/mcp-config.json`
    /// Shape (claude expects this exact key layout):
    ///
    ///     {
    ///       "mcpServers": {
    ///         "focus-guardian": {
    ///           "type": "stdio",
    ///           "command": "/path/to/FocusGuardian",
    ///           "args": ["--mcp-stdio"],
    ///           "env": {}
    ///         }
    ///       }
    ///     }
    ///
    /// Returns the file URL on success, or nil if we couldn't determine
    /// our own executable path (which would mean MCP is silently
    /// unavailable for this run — claude still works, just without our
    /// custom tools).
    private func ensureMCPConfigOnDisk() -> URL? {
        let exePath = Bundle.main.executablePath
            ?? CommandLine.arguments.first
            ?? ""
        guard !exePath.isEmpty,
              FileManager.default.fileExists(atPath: exePath) else {
            return nil
        }
        let workspace = workingDirectory
        try? FileManager.default.createDirectory(at: workspace,
                                                  withIntermediateDirectories: true)
        let url = workspace.appendingPathComponent("mcp-config.json")
        let body: [String: Any] = [
            "mcpServers": [
                "focus-guardian": [
                    "type": "stdio",
                    "command": exePath,
                    "args": ["--mcp-stdio"],
                    "env": [:] as [String: String]
                ]
            ]
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: body,
                                                     options: [.prettyPrinted]) else {
            return nil
        }
        // Only rewrite if changed — avoids a churning mtime when claude is
        // invoked many times.
        if let existing = try? Data(contentsOf: url), existing == data {
            return url
        }
        try? data.write(to: url, options: .atomic)
        return url
    }

    /// Best-effort resolve `claude` from common install paths. NPM global,
    /// Homebrew, and Anthropic's installer all land in different places.
    static func resolveClaudePath() -> String {
        let candidates = [
            "\(NSHomeDirectory())/.npm-global/bin/claude",
            "\(NSHomeDirectory())/.local/bin/claude",
            "/opt/homebrew/bin/claude",
            "/usr/local/bin/claude",
            "\(NSHomeDirectory())/.bun/bin/claude",
        ]
        for c in candidates where FileManager.default.fileExists(atPath: c) {
            return c
        }
        // Fall back to plain "claude" — relies on PATH inheritance, which
        // may or may not work from a launched .app bundle.
        return "claude"
    }

    // MARK: - Send a turn

    /// Send a user prompt. The bridge spawns `claude -p`, streams its output
    /// through `onDelta`, and resolves once the process exits. If a previous
    /// turn is still running, it is cancelled.
    ///
    /// `effort`: maps to `claude --effort <level>` (low/medium/high/xhigh/max).
    /// Lower effort skips/shortens extended thinking — significantly faster
    /// for action-oriented tasks where the model isn't doing hard reasoning.
    /// Pass `"low"` for evals to drop thinking overhead. `nil` = CLI default.
    func send(prompt: String,
              attachments: [Attachment] = [],
              model: String? = nil,
              effort: String? = nil,
              extraSystemPrompt: String? = nil) {
        cancel()
        state = .starting
        startedAt = Date()
        lineBuffer = Data()
        toolNamesByIndex.removeAll(keepingCapacity: true)
        toolArgsBufferByIndex.removeAll(keepingCapacity: true)
        // Reset finalize-tracking flags so a new send can complete fresh.
        stdoutEOFReached = false
        processExitCode = nil
        didFinalize = false

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: claudeBinaryPath)
        proc.currentDirectoryURL = workingDirectory

        // Session continuity:
        //   • First send for this session id → --session-id <uuid>
        //     (creates a fresh session in Claude's local storage)
        //   • All later sends → --resume <uuid>
        //     (continues that same session — passing --session-id again
        //     triggers "Session ID is already in use" and claude exits.)
        // We persist a marker file at agent-workspace/sessions/<uuid>.created
        // so the choice is correct across .app restarts.
        let sessionMarker = workingDirectory
            .appendingPathComponent("sessions", isDirectory: true)
            .appendingPathComponent("\(sessionId).created")
        let sessionExists = sessionWasCreated
            || FileManager.default.fileExists(atPath: sessionMarker.path)

        var args: [String] = ["-p"]
        if sessionExists {
            args.append("--resume")
            args.append(sessionId)
        } else {
            args.append("--session-id")
            args.append(sessionId)
        }
        args.append(contentsOf: [
            "--output-format", "stream-json",
            "--include-partial-messages",
            "--verbose",
            "--permission-mode", "bypassPermissions",
        ])
        if let model = model, !model.isEmpty {
            args.append("--model")
            args.append(model)
        }
        if let effort = effort, !effort.isEmpty {
            args.append("--effort")
            args.append(effort)
        }
        if let extra = extraSystemPrompt, !extra.isEmpty {
            args.append("--append-system-prompt")
            args.append(extra)
        }
        // Wire in our local MCP server. We re-exec our own binary with
        // `--mcp-stdio` so claude finds our `ask_doubao_vision`,
        // `query_timeline`, and `query_memory` tools alongside its
        // built-in ones (Read, Bash, etc.).
        if let mcpConfig = ensureMCPConfigOnDisk() {
            args.append("--mcp-config")
            args.append(mcpConfig.path)
        }

        // Build the user message. Attachments (e.g. cursor crop png) get
        // saved to a tmp dir we tell claude about via --add-dir, and the
        // prompt text references their absolute paths so claude can Read
        // them as needed.
        //
        // CRITICAL: we feed the prompt via stdin, NOT argv. Otherwise any
        // line in the prompt that starts with `--` or `---` (e.g. anchor
        // section separators, OCR text, or user speech transcripts that
        // happen to start with a dash) gets parsed by claude's CLI as
        // an unknown flag and the process exits with code 1 immediately.
        // Stdin avoids the flag-parser entirely.
        let (richPrompt, addDirs) = embedAttachments(prompt: prompt, attachments: attachments)
        for dir in addDirs {
            args.append("--add-dir")
            args.append(dir)
        }

        proc.arguments = args

        // Inherit PATH so any tool the agent shells out to works.
        var env = ProcessInfo.processInfo.environment
        env["TERM"] = "xterm-256color"
        // Force claude into headless-friendly mode.
        env["CI"] = "1"
        proc.environment = env

        let stdout = Pipe()
        let stderr = Pipe()
        let stdin = Pipe()
        proc.standardOutput = stdout
        proc.standardError = stderr
        proc.standardInput = stdin
        self.stdoutPipe = stdout
        self.stderrPipe = stderr
        self.stdinPipe = stdin

        stdout.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
                // Now that the stream is fully drained, mark the bridge
                // as having seen end-of-stream. handleTermination uses
                // this to know when it's safe to fire the "we're done"
                // signal; without it we sometimes fire onFinalMessage
                // BEFORE the final "result" block has been parsed.
                Task { @MainActor in
                    self?.stdoutEOFReached = true
                    self?.maybeFinalize()
                }
                return
            }
            Task { @MainActor in
                self?.consumeStdout(data)
            }
        }
        stderr.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            if let s = String(data: data, encoding: .utf8) {
                Log.e(Log.llm, "claude stderr: \(s.trimmingCharacters(in: .whitespacesAndNewlines))")
            }
            _ = self  // silence weak-self warning
        }
        proc.terminationHandler = { [weak self] p in
            Task { @MainActor in
                self?.handleTermination(exitCode: p.terminationStatus)
            }
        }

        do {
            try proc.run()
            self.process = proc
            self.state = .streaming
            // Mark this session as "created in claude's local store" so
            // the next send uses --resume instead of --session-id.
            if !sessionExists {
                try? FileManager.default.createDirectory(
                    at: sessionMarker.deletingLastPathComponent(),
                    withIntermediateDirectories: true)
                FileManager.default.createFile(atPath: sessionMarker.path, contents: nil)
                self.sessionWasCreated = true
            }
            // Feed the prompt via stdin and close the pipe so claude knows
            // input is complete. Without close, `claude -p` will hang
            // waiting for more bytes.
            if let data = richPrompt.data(using: .utf8) {
                try? stdin.fileHandleForWriting.write(contentsOf: data)
            }
            try? stdin.fileHandleForWriting.close()
        } catch {
            state = .failed(message: "spawn failed: \(error.localizedDescription)")
            onError?(error.localizedDescription)
        }
    }

    func cancel() {
        process?.terminate()
        process = nil
        stdoutPipe?.fileHandleForReading.readabilityHandler = nil
        stderrPipe?.fileHandleForReading.readabilityHandler = nil
        stdoutPipe = nil
        stderrPipe = nil
        stdinPipe = nil
    }

    // MARK: - Attachments

    struct Attachment {
        /// e.g. "cursor crop ≈600×400 around the user's pointer"
        let label: String
        /// Local file path written before claude is invoked. Should be
        /// inside `claudeWorkingDirectory` so --add-dir gives access.
        let filePath: URL
        /// Optional plain-text body alongside the file (e.g. the AX chain
        /// dump). When set, we inline it in the prompt rather than as a
        /// file reference.
        let inlineText: String?
    }

    /// Embed the attachments into the prompt text + return any extra
    /// directories claude needs read access to.
    private func embedAttachments(prompt: String,
                                  attachments: [Attachment]) -> (String, [String]) {
        if attachments.isEmpty { return (prompt, []) }
        var lines: [String] = []
        var dirs = Set<String>()
        for a in attachments {
            if let inline = a.inlineText, !inline.isEmpty {
                lines.append("--- \(a.label) ---")
                lines.append(inline)
            } else {
                let dir = a.filePath.deletingLastPathComponent().path
                dirs.insert(dir)
                lines.append("--- \(a.label) ---")
                lines.append("(file: \(a.filePath.path))")
            }
        }
        lines.append("")
        lines.append("--- user question ---")
        lines.append(prompt)
        return (lines.joined(separator: "\n"), Array(dirs))
    }

    // MARK: - Stdout parsing

    private func consumeStdout(_ chunk: Data) {
        lineBuffer.append(chunk)
        // Stream-json emits one JSON object per newline.
        while let nl = lineBuffer.firstIndex(of: 0x0A) {
            let line = lineBuffer[lineBuffer.startIndex..<nl]
            lineBuffer.removeSubrange(lineBuffer.startIndex...nl)
            if line.isEmpty { continue }
            handleStreamLine(Data(line))
        }
    }

    private func handleStreamLine(_ data: Data) {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        let type = obj["type"] as? String ?? ""

        switch type {
        case "stream_event":
            // Incremental chunks
            guard let event = obj["event"] as? [String: Any] else { return }
            handleStreamEvent(event)
        case "assistant":
            // Full assistant message snapshot — useful for "final answer"
            handleAssistantSnapshot(obj)
        case "system":
            // init / status — ignore for now (could surface in UI later)
            break
        case "result":
            // Final summary block
            if let result = obj["result"] as? String, !result.isEmpty {
                onFinalMessage?(result)
            }
        case "user":
            // Echoed user message. When claude calls a tool, the tool's
            // OUTPUT comes back as a `user`-role message containing one
            // or more `tool_result` content blocks — that's how the
            // CLI loops the result back to the model. Surface those so
            // the dialog UI can fold them under the tool-use card.
            handleUserMessageForToolResults(obj)
        default:
            break
        }
    }

    /// User-role messages carrying tool_result blocks (sent by the CLI
    /// after a tool runs).
    private func handleUserMessageForToolResults(_ obj: [String: Any]) {
        guard let msg = obj["message"] as? [String: Any],
              let content = msg["content"] as? [[String: Any]] else { return }
        for c in content {
            guard (c["type"] as? String) == "tool_result" else { continue }
            // `content` here is either a string or an array of blocks
            // depending on the tool. Flatten to text best-effort.
            var preview = ""
            if let s = c["content"] as? String {
                preview = s
            } else if let blocks = c["content"] as? [[String: Any]] {
                for b in blocks {
                    if (b["type"] as? String) == "text",
                       let s = b["text"] as? String {
                        preview += s
                    }
                }
            }
            // Block index doesn't directly map back here; we forward
            // the tool_use_id instead for the UI to correlate. For
            // now we just emit with an opaque negative index — the
            // dialog UI matches by "last tool with no result".
            onToolResult?(-1, preview)
        }
    }

    private func handleStreamEvent(_ event: [String: Any]) {
        let etype = event["type"] as? String ?? ""
        switch etype {
        case "content_block_start":
            // New block — note the kind so subsequent deltas know how to be tagged.
            let idx = event["index"] as? Int ?? 0
            if let block = event["content_block"] as? [String: Any] {
                let kindStr = block["type"] as? String ?? "text"
                let kind = BlockKind(rawValue: kindStr) ?? .text
                let toolName = block["name"] as? String
                if kind == .toolUse {
                    let name = toolName ?? "tool"
                    toolNamesByIndex[idx] = name
                    toolArgsBufferByIndex[idx] = ""
                    onToolUseStarted?(name, idx)
                    onDelta?(Delta(blockKind: .toolUse,
                                   textChunk: "[\(name)]",
                                   blockIndex: idx,
                                   toolName: name))
                }
            }
        case "content_block_delta":
            let idx = event["index"] as? Int ?? 0
            guard let delta = event["delta"] as? [String: Any] else { return }
            let dtype = delta["type"] as? String ?? ""
            if dtype == "text_delta", let chunk = delta["text"] as? String {
                onDelta?(Delta(blockKind: .text, textChunk: chunk, blockIndex: idx, toolName: nil))
            } else if dtype == "thinking_delta", let chunk = delta["thinking"] as? String {
                onDelta?(Delta(blockKind: .thinking, textChunk: chunk, blockIndex: idx, toolName: nil))
            } else if dtype == "input_json_delta", let chunk = delta["partial_json"] as? String {
                toolArgsBufferByIndex[idx, default: ""] += chunk
                onDelta?(Delta(blockKind: .toolUse, textChunk: chunk, blockIndex: idx,
                               toolName: toolNamesByIndex[idx]))
            }
        case "content_block_stop":
            // If the closing block is a tool_use, hand the accumulated
            // partial-json over to the UI so it can show full args.
            let idx = event["index"] as? Int ?? 0
            if let name = toolNamesByIndex[idx] {
                let args = toolArgsBufferByIndex[idx] ?? ""
                onToolUseInputClosed?(name, idx, args)
            }
        case "message_stop", "message_delta", "message_start":
            break
        default:
            break
        }
    }

    private func handleAssistantSnapshot(_ obj: [String: Any]) {
        // Used as a safety net if we ever miss deltas — pull final text.
        guard let msg = obj["message"] as? [String: Any],
              let content = msg["content"] as? [[String: Any]] else { return }
        var combined = ""
        for c in content {
            if c["type"] as? String == "text", let s = c["text"] as? String {
                combined += s
            }
        }
        if !combined.isEmpty {
            onFinalMessage?(combined)
        }
    }

    /// Set when stdout's readabilityHandler has hit EOF.
    private var stdoutEOFReached: Bool = false
    /// Set when the process has terminated.
    private var processExitCode: Int32?
    /// Whether we've already fired the "all done" signal — prevents
    /// duplicate fires when stdoutEOF and termination interleave.
    private var didFinalize: Bool = false

    private func handleTermination(exitCode: Int32) {
        let durMs = Int((Date().timeIntervalSince(startedAt ?? Date())) * 1000)
        if exitCode == 0 {
            state = .finished(durationMs: durMs, exitCode: exitCode)
        } else {
            state = .failed(message: "claude exited with \(exitCode)")
            var stderrText = ""
            if let pipe = stderrPipe {
                let data = pipe.fileHandleForReading.availableData
                stderrText = String(data: data, encoding: .utf8) ?? ""
            }
            let msg = "claude exit \(exitCode)" + (stderrText.isEmpty ? "" : ": \(stderrText.prefix(300))")
            onError?(msg)
            didFinalize = true   // error path fired its own signal
        }
        processExitCode = exitCode
        process = nil
        // If stdout already drained, finalize now; otherwise wait for
        // the readabilityHandler EOF callback to call us back.
        maybeFinalize()
    }

    /// Fire onFinalMessage("") iff we haven't already AND both the
    /// process has exited cleanly AND stdout has drained. This makes
    /// the "all done" signal independent of whether claude emitted a
    /// "result" stream event (which it sometimes skips). Idempotent.
    private func maybeFinalize() {
        guard !didFinalize else { return }
        guard processExitCode == 0 else { return }    // error path already signalled
        guard stdoutEOFReached else { return }        // wait for full stream
        didFinalize = true
        onTurnComplete?()
    }
}
