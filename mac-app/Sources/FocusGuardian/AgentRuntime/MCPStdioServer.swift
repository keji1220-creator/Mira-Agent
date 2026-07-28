import Foundation

/// Stand-alone MCP (Model Context Protocol) JSON-RPC server, served over
/// the process's stdin/stdout. Spawned as a child of the `claude` CLI via
/// `--mcp-config`, this exposes Mira's custom tools to the
/// agent so Claude can call them like any built-in (Read, Bash, etc.).
///
/// Why a separate process (vs. running in-app):
///   - claude's MCP loader supports `stdio` transports out of the box.
///   - A child-process model gives clean lifecycle: when claude exits,
///     this server exits too. No socket files to clean up, no port
///     collisions if two Mira instances run.
///   - We share state via the on-disk SQLite store and the user's
///     `~/.focusguardian/config.json`. Both are safe for concurrent
///     access (SQLite WAL + read-only config).
///
/// Wire format (MCP-2024-11-05, JSON-RPC 2.0):
///
///   Each request/response is a single line of JSON, terminated by `\n`.
///   That's it. No length prefix, no framing.
///
///   client → us:  `{"jsonrpc":"2.0","id":1,"method":"initialize",...}`
///   us → client:  `{"jsonrpc":"2.0","id":1,"result":{...}}`
///
/// Methods we implement (subset of MCP):
///   - `initialize`        — handshake, returns server capabilities
///   - `tools/list`        — enumerate our tools
///   - `tools/call`        — invoke one tool with named args
///   - `notifications/initialized` — client says "go ahead"
///   - `ping`              — keepalive
enum MCPStdioServer {

    /// Read JSON-RPC requests on stdin forever, write responses on stdout.
    /// Blocks until stdin EOFs (i.e. claude closes the pipe).
    static func runForever() {
        // Important: we MUST NOT print anything except JSON-RPC responses
        // on stdout. Logging goes to stderr instead.
        Self.logToStderr("[mcp] server starting, pid=\(getpid())")

        // Eagerly load config + create the Doubao vision client. It's
        // the most-called tool by far, and config-read latency pollutes
        // the first tool's wall-clock budget.
        let cfg = ConfigLoader.load()
        if cfg == nil {
            Self.logToStderr("[mcp] WARN: config load failed (no ~/.focusguardian/config.json?)")
        } else if cfg?.volc == nil {
            Self.logToStderr("[mcp] WARN: config has no `volc` block")
        } else if cfg?.volc?.vision == nil {
            Self.logToStderr("[mcp] WARN: config.volc has no `vision` block")
        }
        if let cfg = cfg, let vision = cfg.volc?.vision {
            sharedVision = VolcVisionClient(config: vision)
            Self.logToStderr("[mcp] vision client initialised model=\(vision.model)")
        }

        // Read line-delimited JSON-RPC from stdin.
        let stdin = FileHandle.standardInput
        var buffer = Data()
        while true {
            let chunk = stdin.availableData
            if chunk.isEmpty {
                Self.logToStderr("[mcp] stdin EOF, exiting")
                break
            }
            buffer.append(chunk)
            // Process whole-line frames.
            while let nl = buffer.firstIndex(of: 0x0A) {
                let lineData = buffer[buffer.startIndex..<nl]
                buffer.removeSubrange(buffer.startIndex...nl)
                if lineData.isEmpty { continue }
                handleLine(Data(lineData))
            }
        }
    }

    // MARK: - Tool runtime

    private static var _sharedVision: VolcVisionClient?
    /// Lazily initialised vision client. Constructed on first access
    /// so the main app process — which doesn't go through `runForever`
    /// — also has a working client when CUBridgeServer dispatches
    /// `ask_doubao_vision` to it.
    static var sharedVision: VolcVisionClient? {
        get {
            if let v = _sharedVision { return v }
            guard let cfg = ConfigLoader.load(), let vision = cfg.volc?.vision else {
                return nil
            }
            let v = VolcVisionClient(config: vision)
            _sharedVision = v
            return v
        }
        set { _sharedVision = newValue }
    }

    /// Handle one JSON-RPC line. Synchronous from claude's perspective —
    /// we may block on Doubao API calls before responding.
    private static func handleLine(_ data: Data) {
        guard let req = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            // Bad input; we can't even reply because we don't have an id.
            Self.logToStderr("[mcp] dropped non-JSON input")
            return
        }
        let id = req["id"]
        let method = req["method"] as? String ?? ""
        let params = req["params"] as? [String: Any] ?? [:]
        Self.logToStderr("[mcp] ← \(method) id=\(id ?? "(notification)")")

        switch method {
        case "initialize":
            respond(id: id, result: [
                "protocolVersion": "2024-11-05",
                "capabilities": [
                    "tools": [:] as [String: Any]
                ],
                "serverInfo": [
                    "name": "focus-guardian",
                    "version": "0.1.0"
                ]
            ])
        case "notifications/initialized":
            // No response for notifications.
            break
        case "ping":
            respond(id: id, result: [:] as [String: Any])
        case "tools/list":
            // The agent sees the pruned `exposedToAgent` list (one
            // memory-only set by default). Computer-use tools stay
            // available internally via `Tool.all`, but are exposed to
            // the agent only when FG_ENABLE_COMPUTER_USE_TOOLS=1.
            respond(id: id, result: [
                "tools": Tool.exposedToAgent.map { $0.descriptor }
            ])
        case "tools/call":
            let name = params["name"] as? String ?? ""
            let args = params["arguments"] as? [String: Any] ?? [:]
            handleToolCall(id: id, name: name, args: args)
        default:
            // We don't speak resources/prompts/etc. — return method-not-found.
            respondError(id: id, code: -32601, message: "method not found: \(method)")
        }
    }

    private static func handleToolCall(id: Any?, name: String, args: [String: Any]) {
        guard let tool = Tool.all.first(where: { $0.name == name }) else {
            respondError(id: id, code: -32601, message: "unknown tool: \(name)")
            return
        }
        // Tools may block (network, disk). We don't bother with async
        // dispatch — claude waits for our reply on this request before
        // sending another, and Mira only ever has one MCP
        // server child running at a time.
        do {
            // Computer-use tools touch ScreenCaptureKit / AX, which
            // require a Window-Server-connected GUI process. This MCP
            // child is NOT such a process (it's spawned by `claude`
            // CLI without an NSApplication), so direct execution would
            // SIGABRT inside SCContentFilter.
            //
            // Forward over the unix-socket IPC to the running Focus
            // Guardian app, which will dispatch onto its own main
            // thread and call the engines directly.
            //
            // Two-tier invoke: tool.invokeMulti (multi-content, e.g.
            // text + inline PNG image) takes precedence; otherwise fall
            // back to tool.invoke (legacy text-only String return).
            let blocks: [ToolContent]
            if RuntimeMode.isMCPChild && CUBridge.routedToolNames.contains(name) {
                Self.logToStderr("[mcp] forwarding tool '\(name)' to FG app via CUBridge")
                blocks = try CUBridgeClient.callMulti(tool: name, args: args)
            } else if let multi = tool.invokeMulti {
                blocks = try multi(args)
            } else {
                blocks = [.text(try tool.invoke(args))]
            }
            respond(id: id, result: [
                "content": blocks.map { $0.mcpDict }
            ])
        } catch {
            respond(id: id, result: [
                "isError": true,
                "content": [
                    [
                        "type": "text",
                        "text": "tool '\(name)' failed: \(error.localizedDescription)"
                    ]
                ]
            ])
        }
    }

    // MARK: - Wire helpers

    private static func respond(id: Any?, result: [String: Any]) {
        var msg: [String: Any] = [
            "jsonrpc": "2.0",
            "result": result
        ]
        if let id = id { msg["id"] = id }
        emit(msg)
    }

    private static func respondError(id: Any?, code: Int, message: String) {
        var msg: [String: Any] = [
            "jsonrpc": "2.0",
            "error": [
                "code": code,
                "message": message
            ]
        ]
        if let id = id { msg["id"] = id }
        emit(msg)
    }

    private static func emit(_ obj: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: obj, options: []) else {
            return
        }
        var line = data
        line.append(0x0A) // '\n'
        try? FileHandle.standardOutput.write(contentsOf: line)
    }

    private static func logToStderr(_ s: String) {
        if let data = (s + "\n").data(using: .utf8) {
            try? FileHandle.standardError.write(contentsOf: data)
        }
    }

    // MARK: - Tool result content blocks

    /// One block of a tool's response content. MCP supports a content
    /// array where each entry is either text or an inline image. We use
    /// the same shape for our internal IPC wire format (CUBridge) so a
    /// tool's output can flow main-app → MCP child → claude without
    /// re-encoding.
    enum ToolContent {
        case text(String)
        case image(pngData: Data)

        /// Wire dict — same shape for both MCP `tools/call` response
        /// and CUBridge IPC. Image data is base64-encoded.
        var mcpDict: [String: Any] {
            switch self {
            case .text(let s):
                return ["type": "text", "text": s]
            case .image(let data):
                return [
                    "type": "image",
                    "data": data.base64EncodedString(),
                    "mimeType": "image/png"
                ]
            }
        }

        /// Inverse of mcpDict — used by CUBridgeClient to reassemble
        /// content received over the IPC socket.
        static func parse(_ dict: [String: Any]) -> ToolContent? {
            let type = dict["type"] as? String ?? "text"
            switch type {
            case "image":
                guard let b64 = dict["data"] as? String,
                      let data = Data(base64Encoded: b64) else { return nil }
                return .image(pngData: data)
            case "text":
                guard let s = dict["text"] as? String else { return nil }
                return .text(s)
            default:
                return nil
            }
        }
    }

    // MARK: - Tools

    /// One MCP-callable tool. Synchronous: takes args, returns content.
    /// Errors thrown become tool-call errors that claude sees.
    ///
    /// Two invoke flavours:
    ///   • `invoke` — returns a single text String (the legacy / common case)
    ///   • `invokeMulti` — returns a list of `ToolContent` blocks; required
    ///                     when a tool wants to embed an inline image
    ///                     (e.g. `take_ui_snapshot` returning the
    ///                     annotated PNG so Opus can see it directly,
    ///                     instead of just a path string).
    /// `invokeMulti` takes precedence when both are present (it never
    /// is in practice — each Tool sets one or the other).
    struct Tool {
        let name: String
        let title: String
        let description: String
        /// JSON-Schema "object" describing inputs.
        let inputSchema: [String: Any]
        let invoke: (_ args: [String: Any]) throws -> String
        let invokeMulti: ((_ args: [String: Any]) throws -> [ToolContent])?

        init(name: String,
             title: String,
             description: String,
             inputSchema: [String: Any],
             invoke: @escaping (_ args: [String: Any]) throws -> String,
             invokeMulti: ((_ args: [String: Any]) throws -> [ToolContent])? = nil) {
            self.name = name
            self.title = title
            self.description = description
            self.inputSchema = inputSchema
            self.invoke = invoke
            self.invokeMulti = invokeMulti
        }

        var descriptor: [String: Any] {
            return [
                "name": name,
                "title": title,
                "description": description,
                "inputSchema": inputSchema
            ]
        }

        /// Every tool the system can dispatch — including ones we've
        /// retired from the agent-facing list (e.g. `capture_screen`,
        /// kept around so the evals runner can still call it over IPC).
        static let all: [Tool] = [
            askDoubaoVision,
            queryTimeline,
            queryMemory
        ]
        + ComputerUseTools.all              // legacy / coordinate-based (demo)
        + IndustrialComputerUseTools.all    // new: take_ui_snapshot + click_element

        /// The pruned subset shown to the agent via MCP `tools/list`.
        ///
        /// Default: expose non-computer-use context tools only. This keeps
        /// the Hermes/Claude agent from entering desktop-control loops during
        /// normal voice/hotkey use.
        ///
        /// Debug/eval opt-in: when FG_ENABLE_COMPUTER_USE_TOOLS=1, add the
        /// compact computer-use set (set-of-mark perception plus the action
        /// verbs used by the eval runner).
        ///
        /// Retired/overlapping tools remain in `all` so direct internal
        /// callers can still reach them without advertising them to the
        /// model.
        static let exposedToAgent: [Tool] = {
            let names = exposedToAgentToolNames()
            return all.filter { names.contains($0.name) }
        }()

        static func exposedToAgentToolNames(
            env: [String: String] = ProcessInfo.processInfo.environment
        ) -> Set<String> {
            var names = nonComputerUseAgentToolNames
            if computerUseToolsEnabled(env: env) {
                names.formUnion(computerUseAgentToolNames)
            }
            return names
        }

        static func computerUseToolsEnabled(
            env: [String: String] = ProcessInfo.processInfo.environment
        ) -> Bool {
            env["FG_ENABLE_COMPUTER_USE_TOOLS"] == "1"
        }

        private static let nonComputerUseAgentToolNames: Set<String> = [
            "query_timeline",
            "query_memory"
        ]

        private static let computerUseAgentToolNames: Set<String> = [
            // Core perception (returns image inline)
            "take_ui_snapshot",
            // Action verbs
            "click_element",     // AX-anchored click by ID
            "click",             // pixel-coordinate fallback for AX-poor apps
            "type_text",         // global keyboard input
            "key_press",         // shortcuts (Cmd+S, Cmd+Tab, ...)
            "scroll",            // wheel / trackpad scroll
            "wait_for_change"    // synchronisation primitive
        ]

        /// Ask Doubao Vision (Doubao-Seed-1.8) about an image. Used by
        /// claude when it needs strong screen understanding without
        /// paying its own vision tokens.
        static let askDoubaoVision = Tool(
            name: "ask_doubao_vision",
            title: "Ask Doubao Vision about an image",
            description: """
            Show one or more PNG/JPEG image files to Doubao-Seed-1.8 (a
            multimodal Chinese vision LLM) and ask it a free-form question.
            Useful when the user has aimed their cursor at something and
            you need to know what it is. The image_paths must be absolute
            paths to files Mira wrote (typically inside
            `~/.focusguardian/memory/anchors/` or the agent workspace).
            Question is in the user's language; reply text is whatever
            Doubao said.
            """,
            inputSchema: [
                "type": "object",
                "properties": [
                    "image_paths": [
                        "type": "array",
                        "items": ["type": "string"],
                        "description": "Absolute file paths of images to include."
                    ],
                    "question": [
                        "type": "string",
                        "description": "What you want Doubao to tell you about the images."
                    ]
                ],
                "required": ["image_paths", "question"]
            ],
            invoke: { args in
                guard let paths = args["image_paths"] as? [String], !paths.isEmpty else {
                    throw NSError(domain: "mcp", code: 1, userInfo: [NSLocalizedDescriptionKey: "image_paths required (non-empty array)"])
                }
                guard let question = args["question"] as? String, !question.isEmpty else {
                    throw NSError(domain: "mcp", code: 1, userInfo: [NSLocalizedDescriptionKey: "question required"])
                }
                guard let vision = sharedVision else {
                    throw NSError(domain: "mcp", code: 2, userInfo: [NSLocalizedDescriptionKey: "Doubao vision not configured (set volc.vision in ~/.focusguardian/config.json)"])
                }
                var images: [VolcVisionClient.Image] = []
                for p in paths {
                    guard let data = try? Data(contentsOf: URL(fileURLWithPath: p)) else {
                        throw NSError(domain: "mcp", code: 1, userInfo: [NSLocalizedDescriptionKey: "could not read file: \(p)"])
                    }
                    images.append(.init(pngData: data, label: nil))
                }
                let sema = DispatchSemaphore(value: 0)
                var resultText = ""
                var resultErr: Error?
                Task {
                    do {
                        let answer = try await vision.answer(
                            system: """
                            You are an image-understanding assistant. Look at the
                            image(s) carefully and answer the question concisely
                            in the user's language. Don't pad. Don't add
                            disclaimers. If you can't tell, say so plainly.
                            """,
                            userText: question,
                            images: images,
                            temperature: 0.3,
                            maxTokens: 800
                        )
                        resultText = answer.text
                    } catch {
                        resultErr = error
                    }
                    sema.signal()
                }
                sema.wait()
                if let e = resultErr { throw e }
                return resultText
            }
        )

        /// Query the recent timeline (focus blocks) from the SQLite store.
        /// Cheap and useful for "what was I just doing" type questions.
        static let queryTimeline = Tool(
            name: "query_timeline",
            title: "Query recent desktop activity timeline",
            description: """
            Read recent timeline blocks (windowed app focus activity)
            from Mira's local store. Useful when answering
            questions like "what was I working on" or "did I open
            Slack today". Each block has a window_start, app, window
            title, and a short summary.
            """,
            inputSchema: [
                "type": "object",
                "properties": [
                    "minutes_back": [
                        "type": "integer",
                        "description": "How many minutes back from now to look. Defaults to 60."
                    ],
                    "limit": [
                        "type": "integer",
                        "description": "Max number of blocks to return. Defaults to 50."
                    ]
                ]
            ],
            invoke: { args in
                let minutes = (args["minutes_back"] as? Int) ?? 60
                let limit = (args["limit"] as? Int) ?? 50
                let blocks = Store.shared.recentTimelineBlocks(limit: limit)
                // Each TimelineBlock has windowStart as an ISO-8601 string;
                // parse it and filter by minutes_back from now.
                let parser = ISO8601DateFormatter()
                parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
                let cutoff = Date().addingTimeInterval(-Double(minutes) * 60)
                var out: [String] = []
                for b in blocks {
                    let when = parser.date(from: b.windowStart) ?? Date.distantPast
                    if when < cutoff { continue }
                    let apps = b.apps.prefix(80)
                    let content = b.content.replacingOccurrences(of: "\n", with: " ").prefix(160)
                    out.append("- [\(b.windowStart)] apps=\(apps) · \(content)")
                    if out.count >= limit { break }
                }
                if out.isEmpty {
                    return "(no timeline entries in the last \(minutes) minutes)"
                }
                return out.joined(separator: "\n")
            }
        )

        /// Read the user's curated memory.md / USER.md / project files.
        /// Returns matching sections; the agent decides how to use them.
        static let queryMemory = Tool(
            name: "query_memory",
            title: "Search Mira's curated memory files",
            description: """
            Read the user's persistent memory files under
            `~/.focusguardian/memory/`. These include MEMORY.md (global
            facts agent has curated), USER.md (user profile), and any
            files under projects/. If `topic` is given, returns only
            sections whose heading or body contain it; otherwise
            returns the full set (capped).
            """,
            inputSchema: [
                "type": "object",
                "properties": [
                    "topic": [
                        "type": "string",
                        "description": "Optional substring filter — case-insensitive."
                    ],
                    "max_chars": [
                        "type": "integer",
                        "description": "Cap on response size. Defaults to 8000."
                    ]
                ]
            ],
            invoke: { args in
                let topic = (args["topic"] as? String)?.lowercased() ?? ""
                let cap = (args["max_chars"] as? Int) ?? 8000
                let memDir = ConfigLoader.dataRoot
                    .appendingPathComponent("memory", isDirectory: true)
                let candidates = [
                    memDir.appendingPathComponent("MEMORY.md"),
                    memDir.appendingPathComponent("USER.md")
                ]
                var sections: [(String, String)] = []
                for url in candidates where FileManager.default.fileExists(atPath: url.path) {
                    if let s = try? String(contentsOf: url, encoding: .utf8) {
                        sections.append((url.lastPathComponent, s))
                    }
                }
                // Also drag in projects/ and skills/ markdowns if they exist
                let extras = ["projects", "skills"]
                for sub in extras {
                    let d = memDir.appendingPathComponent(sub, isDirectory: true)
                    let files = (try? FileManager.default.contentsOfDirectory(at: d, includingPropertiesForKeys: nil)) ?? []
                    for f in files where f.pathExtension == "md" {
                        if let s = try? String(contentsOf: f, encoding: .utf8) {
                            sections.append(("\(sub)/\(f.lastPathComponent)", s))
                        }
                    }
                }
                if sections.isEmpty {
                    return "(no memory files yet — they're created by the agent over time)"
                }
                var out = ""
                for (name, body) in sections {
                    if !topic.isEmpty, !body.lowercased().contains(topic) { continue }
                    out += "## \(name)\n\(body)\n\n"
                    if out.count >= cap { break }
                }
                if out.isEmpty {
                    return "(no memory sections match topic '\(topic)')"
                }
                return String(out.prefix(cap))
            }
        )
    }
}
