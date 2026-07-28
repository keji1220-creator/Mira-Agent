import Foundation

/// Append-only conversation log on disk. One JSONL per session, organised
/// by date for easy archiving. Both the hot-key path and the dialog UI
/// write into the **same** session file so the user can see all their
/// turns regardless of which entry point produced them.
///
/// File layout:
///
///     ~/.focusguardian/memory/sessions/
///         YYYY-MM-DD/
///             session-001.jsonl
///         YYYY-MM-DD/
///             session-001.jsonl
///             session-002.jsonl
///
/// We reuse a single session per "active conversation window" — currently
/// this means "one calendar day, until the user explicitly hits New".
///
/// Each line is a `Turn` JSON object:
///
///     {"id":"...","ts":"2025-01-01T01:23:45Z","role":"user","via":"hotkey",
///      "text":"这是什么？","anchor":{...},"model":null,"tools":[]}
///
/// The shape is meant to be readable both by us (Swift) and by Claude Code
/// when we feed conversation context back to the CLI as a prompt prefix.
@MainActor
final class ConversationStore: ObservableObject {

    static let shared = ConversationStore()

    // MARK: - Types

    /// One turn in the conversation. Roles map to OpenAI/Anthropic
    /// conventions; `via` records which UI path produced this turn so
    /// we can render hot-key turns differently from typed turns.
    struct Turn: Codable, Identifiable {
        enum Role: String, Codable { case user, assistant, tool, system }
        enum Via: String, Codable { case hotkey, dialog, system }

        let id: String
        let ts: Date
        let role: Role
        let via: Via
        var text: String
        /// Optional pointer to assets we wrote to disk (cursor crop PNG,
        /// full-screen thumb PNG). Present on hot-key user turns.
        var anchor: AnchorRef?
        /// Optional user-supplied file attachments. Kept separate from
        /// `anchor`: anchors are system-captured context, while these are
        /// explicit files the user attached to a chat turn.
        var attachments: [AttachmentRef]?
        /// Which model produced this assistant turn (for transparency
        /// in the UI).
        var model: String?
        /// Tool invocations on this assistant turn — name + brief
        /// description, used for the dialog UI's collapsed tool cards.
        var tools: [ToolCallRef]
        /// `true` while the assistant is still streaming. Persisted so a
        /// crash/relaunch can re-stream-or-finalise sensibly.
        var isStreaming: Bool
        /// Provider-reported usage for this assistant turn when available.
        var usage: TokenUsage?

        struct AnchorRef: Codable {
            let app: String?
            let windowTitle: String?
            let cursorCropPath: String?
            let fullScreenThumbPath: String?
            /// Short local preview. Product hotkey voice keeps this free of
            /// AX/OCR text; screenshot files are request attachments, not
            /// long-lived session memory.
            let preview: String
        }

        struct AttachmentRef: Codable {
            let kind: String
            let path: String
            let label: String?

            static func from(agentAttachments: [AgentAttachment]) -> [AttachmentRef]? {
                let refs = agentAttachments.map { attachment in
                    AttachmentRef(
                        kind: attachment.kind.rawValue,
                        path: attachment.path.path,
                        label: attachment.label
                    )
                }
                return refs.isEmpty ? nil : refs
            }
        }

        struct ToolCallRef: Codable {
            let name: String
            let argsPreview: String   // first 200 chars of JSON args
            var resultPreview: String? // first 400 chars of result text
        }

        struct TokenUsage: Codable {
            let inputTokens: Int
            let outputTokens: Int
        }
    }

    /// Public, **throttled** view of the active session for SwiftUI.
    /// Updated at most ~10 Hz.
    @Published private(set) var turns: [Turn] = []
    @Published private(set) var activeSessionID: String = ""

    /// Hot path storage — written on every delta. Mirrored to `turns`
    /// (which actually publishes) only on coalescing intervals.
    private var internalTurns: [Turn] = []

    /// Live turns by local user session storage path.
    ///
    /// Disk writes are intentionally async. If the user sends a message,
    /// immediately switches to another session, then switches back before the
    /// JSONL append has landed, a pure disk reload would overwrite the freshly
    /// submitted user turn and its streaming assistant placeholder. Keep a
    /// small in-process cache for appendable UUID sessions so active runs stay
    /// coherent across navigation.
    private var sessionTurnCache: [String: [Turn]] = [:]
    private var activeSessionURL: URL?
    private var activeSessionCacheKey: String?
    private var sessionURLCache: [String: URL] = [:]

    /// Real-time, non-throttled view of the active session. Read from
    /// callbacks that need the most recent state (e.g. ClaudeCLIBridge
    /// `onToolResult` matching a result to the most recently-recorded
    /// tool call). UI code should keep using `turns` instead so the
    /// SwiftUI graph isn't whipsawed by every token.
    var liveTurns: [Turn] { internalTurns }
    var activeSessionStorageRef: String? { activeSessionURL?.path }
    /// True when a publish is already pending; avoids stacking dispatches.
    private var publishPending: Bool = false

    // MARK: - Paths

    /// `~/.focusguardian/memory/sessions/`
    private var sessionsRoot: URL {
        ConfigLoader.dataRoot
            .appendingPathComponent("memory", isDirectory: true)
            .appendingPathComponent("sessions", isDirectory: true)
    }

    /// `~/.focusguardian/memory/sessions/<YYYY-MM-DD>/`
    private var todayDir: URL {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd"
        return sessionsRoot.appendingPathComponent(f.string(from: Date()),
                                                   isDirectory: true)
    }

    private init() {
        // Resolve or create today's active session lazily on first append.
    }

    /// Serial background queue for ALL ConversationStore disk writes.
    ///
    /// Why: this class is `@MainActor` (so @Published mutations are
    /// race-free) but its `persist` / `rewriteWholeFile` / `clearActive`
    /// `FileHandle.write` and `Data.write(atomic:)` must not run inline on
    /// the calling actor because rapid Voice / Pointing turns would block
    /// the main thread.
    ///
    /// Now: state mutation stays on main (synchronously, so the function
    /// can return the freshly-built Turn), but the actual disk write is
    /// dispatched to this serial queue. Order is preserved because the
    /// queue is serial. Fire-and-forget: callers don't await completion;
    /// the next launch's `loadTurns` rebuilds from disk anyway.
    ///
    /// `qos: .utility` because conversation persistence is durability-
    /// nice-to-have, not user-blocking. Won't compete with the screen
    /// capture / OCR pipelines that run at .userInitiated.
    private static let ioQueue = DispatchQueue(
        label: "ai.proactive.focusguardian.conversation-io",
        qos: .utility
    )

    // MARK: - Session lifecycle

    /// Pick the latest session for today; if none exists, create one.
    /// Returns the session id (a stable UUID we also pass to Claude CLI's
    /// `--session-id`).
    func ensureActiveSession() -> String {
        if Self.isAppendableUserSessionID(activeSessionID) { return activeSessionID }

        try? FileManager.default.createDirectory(at: todayDir,
                                                 withIntermediateDirectories: true)
        let existing = (try? FileManager.default.contentsOfDirectory(at: todayDir,
                                                                     includingPropertiesForKeys: [.contentModificationDateKey]))
            ?? []
        let jsonl = existing.filter {
                $0.pathExtension == "jsonl"
                    && Self.isAppendableUserSessionID($0.deletingPathExtension().lastPathComponent)
            }
            .sorted { lhs, rhs in
                let l = (try? lhs.resourceValues(forKeys: [.contentModificationDateKey]))?.contentModificationDate ?? .distantPast
                let r = (try? rhs.resourceValues(forKeys: [.contentModificationDateKey]))?.contentModificationDate ?? .distantPast
                return l > r
            }

        let url: URL
        if let latest = jsonl.first {
            url = latest
        } else {
            let id = UUID().uuidString
            url = todayDir.appendingPathComponent("\(id).jsonl")
            FileManager.default.createFile(atPath: url.path, contents: nil)
        }

        let id = url.deletingPathExtension().lastPathComponent
        activateSession(id: id, url: url)
        if let key = activeSessionCacheKey,
           let cached = sessionTurnCache[key] {
            internalTurns = cached
            publishImmediately()
        } else {
            loadTurns(from: url)
        }
        return id
    }

    /// Force-start a fresh session — wipes the in-memory mirror, starts a
    /// brand-new file. Used by the dialog UI's "新会话" button and on
    /// long inactivity.
    func startNewSession() -> String {
        let id = UUID().uuidString
        try? FileManager.default.createDirectory(at: todayDir,
                                                 withIntermediateDirectories: true)
        let url = todayDir.appendingPathComponent("\(id).jsonl")
        FileManager.default.createFile(atPath: url.path, contents: nil)
        cacheActiveSessionTurns()
        activateSession(id: id, url: url)
        internalTurns = []
        cacheActiveSessionTurns()
        publishImmediately()
        return id
    }

    /// Switch the append target to a known session id. Used when the chat
    /// surface opens a row from the sidebar and the next user reply should
    /// continue that exact local conversation file instead of whichever
    /// recent file ``ensureActiveSession`` would pick.
    @discardableResult
    func switchToSession(_ id: String, storageRef: String? = nil) -> Bool {
        let cleanID = id.trimmingCharacters(in: .whitespacesAndNewlines)
        guard Self.isAppendableUserSessionID(cleanID) else { return false }
        cacheActiveSessionTurns()
        let url = resolveSessionURL(id: cleanID, storageRef: storageRef)
        try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(),
                                                 withIntermediateDirectories: true)
        if !FileManager.default.fileExists(atPath: url.path) {
            FileManager.default.createFile(atPath: url.path, contents: nil)
        }
        activateSession(id: cleanID, url: url)
        if let key = activeSessionCacheKey,
           let cached = sessionTurnCache[key] {
            internalTurns = cached
            publishImmediately()
        } else {
            loadTurns(from: url)
        }
        return true
    }

    /// Only user-created local conversation IDs are safe append targets.
    /// Cron/dream/ingest/heartbeat IDs are system records; adopting them here
    /// causes ordinary chat turns to be appended to hidden/system sessions and
    /// makes the recent conversation list look stale or polluted.
    nonisolated static func isAppendableUserSessionID(_ id: String) -> Bool {
        let cleanID = id.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleanID.isEmpty else { return false }
        return UUID(uuidString: cleanID) != nil
    }

    private func activateSession(id: String, url: URL) {
        let cleanID = id.trimmingCharacters(in: .whitespacesAndNewlines)
        activeSessionID = cleanID
        let standardized = url.standardizedFileURL
        activeSessionURL = standardized
        activeSessionCacheKey = cacheKey(for: standardized)
        sessionURLCache[cleanID] = standardized
    }

    private func resolveSessionURL(id: String, storageRef: String?) -> URL {
        if let storageRef,
           let url = validatedStorageRef(storageRef, expectedID: id) {
            return url
        }
        if let cached = sessionURLCache[id] {
            return cached
        }
        return todayDir.appendingPathComponent("\(id).jsonl")
            .standardizedFileURL
    }

    private func activeSessionStorageURL() -> URL? {
        guard Self.isAppendableUserSessionID(activeSessionID) else { return nil }
        if let activeSessionURL {
            return activeSessionURL
        }
        let url = resolveSessionURL(id: activeSessionID, storageRef: nil)
        activateSession(id: activeSessionID, url: url)
        return url
    }

    private func validatedStorageRef(_ storageRef: String, expectedID: String) -> URL? {
        let trimmed = storageRef.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let url = URL(fileURLWithPath: (trimmed as NSString).expandingTildeInPath)
            .standardizedFileURL
        guard url.pathExtension.lowercased() == "jsonl" else { return nil }
        guard url.deletingPathExtension().lastPathComponent == expectedID else { return nil }
        let path = url.path
        let root = sessionsRoot.standardizedFileURL.path
        guard path.hasPrefix(root + "/") else { return nil }
        return url
    }

    private func cacheKey(for url: URL) -> String {
        url.standardizedFileURL.path
    }

    // MARK: - Append / mutate

    func appendUserTurn(via: Turn.Via, text: String, anchor: Turn.AnchorRef?, attachments: [Turn.AttachmentRef]? = nil) -> Turn {
        _ = ensureActiveSession()
        let turn = Turn(id: UUID().uuidString,
                        ts: Date(),
                        role: .user,
                        via: via,
                        text: text,
                        anchor: anchor,
                        attachments: attachments,
                        model: nil,
                        tools: [],
                        isStreaming: false,
                        usage: nil)
        internalTurns.append(turn)
        cacheActiveSessionTurns()
        persist(turn)
        publishImmediately()
        return turn
    }

    /// Create a placeholder assistant turn to be filled in by streaming.
    /// Returns the turn id; subsequent `applyAssistantDelta` mutates it.
    func openAssistantTurn(via: Turn.Via, model: String?) -> String {
        _ = ensureActiveSession()
        let turn = Turn(id: UUID().uuidString,
                        ts: Date(),
                        role: .assistant,
                        via: via,
                        text: "",
                        anchor: nil,
                        attachments: nil,
                        model: model,
                        tools: [],
                        isStreaming: true,
                        usage: nil)
        internalTurns.append(turn)
        cacheActiveSessionTurns()
        persist(turn)
        publishImmediately()
        return turn.id
    }

    func applyAssistantDelta(turnID: String, textChunk: String) {
        guard let i = internalTurns.firstIndex(where: { $0.id == turnID }) else { return }
        internalTurns[i].text += textChunk
        cacheActiveSessionTurns()
        // Don't persist on every delta — the streaming text changes too fast.
        // We rewrite the whole file when the turn closes.
        scheduleThrottledPublish()
    }

    func applyAssistantDelta(sessionID: String, storageRef: String? = nil, turnID: String, textChunk: String) {
        if isActiveStorage(sessionID: sessionID, storageRef: storageRef) {
            applyAssistantDelta(turnID: turnID, textChunk: textChunk)
            return
        }
        mutateSessionTurn(sessionID: sessionID, storageRef: storageRef, turnID: turnID) { turn in
            turn.text += textChunk
        }
    }

    /// Record a tool call on the active assistant turn.
    func recordToolCall(turnID: String, name: String, argsPreview: String) {
        guard let i = internalTurns.firstIndex(where: { $0.id == turnID }) else { return }
        internalTurns[i].tools.append(.init(name: name, argsPreview: argsPreview, resultPreview: nil))
        cacheActiveSessionTurns()
        scheduleThrottledPublish()
    }

    func recordToolCall(sessionID: String, storageRef: String? = nil, turnID: String, name: String, argsPreview: String) {
        if isActiveStorage(sessionID: sessionID, storageRef: storageRef) {
            recordToolCall(turnID: turnID, name: name, argsPreview: argsPreview)
            return
        }
        mutateSessionTurn(sessionID: sessionID, storageRef: storageRef, turnID: turnID) { turn in
            turn.tools.append(.init(name: name, argsPreview: argsPreview, resultPreview: nil))
        }
    }

    func recordToolResult(turnID: String, toolName: String, resultPreview: String) {
        guard let i = internalTurns.firstIndex(where: { $0.id == turnID }) else { return }
        if let j = internalTurns[i].tools.lastIndex(where: { $0.name == toolName && $0.resultPreview == nil }) {
            internalTurns[i].tools[j].resultPreview = resultPreview
            cacheActiveSessionTurns()
            scheduleThrottledPublish()
        }
    }

    func recordToolResult(sessionID: String, storageRef: String? = nil, turnID: String, toolName: String, resultPreview: String) {
        if isActiveStorage(sessionID: sessionID, storageRef: storageRef) {
            recordToolResult(turnID: turnID, toolName: toolName, resultPreview: resultPreview)
            return
        }
        mutateSessionTurn(sessionID: sessionID, storageRef: storageRef, turnID: turnID) { turn in
            if let j = turn.tools.lastIndex(where: { $0.name == toolName && $0.resultPreview == nil }) {
                turn.tools[j].resultPreview = resultPreview
            }
        }
    }

    func recordUsage(turnID: String, inputTokens: Int, outputTokens: Int) {
        guard let i = internalTurns.firstIndex(where: { $0.id == turnID }) else { return }
        internalTurns[i].usage = .init(inputTokens: inputTokens, outputTokens: outputTokens)
        cacheActiveSessionTurns()
        scheduleThrottledPublish()
    }

    func recordUsage(sessionID: String, storageRef: String? = nil, turnID: String, inputTokens: Int, outputTokens: Int) {
        if isActiveStorage(sessionID: sessionID, storageRef: storageRef) {
            recordUsage(turnID: turnID, inputTokens: inputTokens, outputTokens: outputTokens)
            return
        }
        mutateSessionTurn(sessionID: sessionID, storageRef: storageRef, turnID: turnID) { turn in
            turn.usage = .init(inputTokens: inputTokens, outputTokens: outputTokens)
        }
    }

    func closeAssistantTurn(turnID: String, finalText: String?) {
        guard let i = internalTurns.firstIndex(where: { $0.id == turnID }) else { return }
        if let finalText, !finalText.isEmpty, finalText.count > internalTurns[i].text.count {
            internalTurns[i].text = finalText
        }
        internalTurns[i].isStreaming = false
        cacheActiveSessionTurns()
        rewriteWholeFile()
        publishImmediately()
    }

    func closeAssistantTurn(sessionID: String, storageRef: String? = nil, turnID: String, finalText: String?) {
        if isActiveStorage(sessionID: sessionID, storageRef: storageRef) {
            closeAssistantTurn(turnID: turnID, finalText: finalText)
            return
        }
        mutateSessionTurn(sessionID: sessionID, storageRef: storageRef, turnID: turnID) { turn in
            if let finalText, !finalText.isEmpty, finalText.count > turn.text.count {
                turn.text = finalText
            }
            turn.isStreaming = false
        }
    }

    /// Append a complete assistant turn produced by a non-streaming source
    /// (e.g. legacy quick-mode that resolved as a single PointingAgent
    /// answer). Used when we want to preserve the conversation log
    /// without going through the open/delta/close lifecycle.
    func appendAssistantTurnAtomic(via: Turn.Via, text: String, model: String?) -> Turn {
        _ = ensureActiveSession()
        let turn = Turn(id: UUID().uuidString,
                        ts: Date(),
                        role: .assistant,
                        via: via,
                        text: text,
                        anchor: nil,
                        attachments: nil,
                        model: model,
                        tools: [],
                        isStreaming: false,
                        usage: nil)
        internalTurns.append(turn)
        cacheActiveSessionTurns()
        persist(turn)
        publishImmediately()
        return turn
    }

    func clearActive() {
        // Keep the file but truncate it.
        guard !activeSessionID.isEmpty,
              let url = activeSessionStorageURL() else { return }
        let capturedSessionID = activeSessionID
        Self.ioQueue.async {
            assertOffMain()
            do {
                try Data().write(to: url)
                Self.postSessionListChanged(sessionID: capturedSessionID, turnCount: 0)
            } catch {
                NSLog("[FG] ConversationStore clear failed: \(error.localizedDescription)")
            }
        }
        internalTurns = []
        cacheActiveSessionTurns()
        publishImmediately()
    }

    // MARK: - Throttled publish

    /// Coalesce rapid mutations (mostly streaming text deltas) into a
    /// single SwiftUI update at ~10 Hz. The first delta in a quiet
    /// period publishes synchronously so users see the answer start
    /// immediately; subsequent deltas in the same 100 ms window are
    /// batched into one publish at the end of the window.
    private func scheduleThrottledPublish() {
        if publishPending { return }
        publishPending = true
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) { [weak self] in
            guard let self else { return }
            self.publishPending = false
            self.turns = self.internalTurns
        }
    }

    /// Force a publish right now — used for non-streaming events
    /// (turn open/close, user submit, session switch) where we want
    /// the UI to react immediately rather than wait for the next
    /// throttle window.
    private func publishImmediately() {
        publishPending = false
        turns = internalTurns
    }

    // MARK: - Persistence helpers

    private func loadTurns(from url: URL) {
        guard let data = try? Data(contentsOf: url) else {
            internalTurns = []
            cacheActiveSessionTurns()
            publishImmediately()
            return
        }
        var loaded: [Turn] = []
        let dec = JSONDecoder()
        dec.dateDecodingStrategy = .iso8601
        for raw in data.split(separator: 0x0A) where !raw.isEmpty {
            if let t = try? dec.decode(Turn.self, from: Data(raw)) {
                loaded.append(t)
            }
        }
        internalTurns = loaded
        cacheActiveSessionTurns()
        publishImmediately()
    }

    private func mutateSessionTurn(
        sessionID: String,
        storageRef: String? = nil,
        turnID: String,
        _ mutate: @escaping (inout Turn) -> Void
    ) {
        mutateCachedSessionTurn(sessionID: sessionID, storageRef: storageRef, turnID: turnID, mutate)
    }

    private func mutateCachedSessionTurn(
        sessionID: String,
        storageRef: String? = nil,
        turnID: String,
        _ mutate: @escaping (inout Turn) -> Void
    ) {
        let cleanID = sessionID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard Self.isAppendableUserSessionID(cleanID) else { return }
        let url = resolveSessionURL(id: cleanID, storageRef: storageRef)
        let key = cacheKey(for: url)

        if var cached = sessionTurnCache[key],
           let index = cached.firstIndex(where: { $0.id == turnID }) {
            mutate(&cached[index])
            sessionTurnCache[key] = cached
            if cleanID == activeSessionID && key == activeSessionCacheKey {
                internalTurns = cached
                scheduleThrottledPublish()
            }
            let capturedSessionID = cleanID
            let capturedTurnCount = cached.count
            let capturedURL = url
            let cachedForDisk = cached
            Self.ioQueue.async {
                assertOffMain()
                let cached = cachedForDisk
                Self.writeTurnsToDisk(cached, url: capturedURL)
                Self.postSessionListChanged(sessionID: capturedSessionID, turnCount: capturedTurnCount)
            }
            return
        }

        Self.ioQueue.async {
            assertOffMain()
            var turns = Self.readTurnsFromDisk(url)
            guard let index = turns.firstIndex(where: { $0.id == turnID }) else { return }
            mutate(&turns[index])
            Self.writeTurnsToDisk(turns, url: url)
            Self.postSessionListChanged(sessionID: cleanID, turnCount: turns.count)
        }
    }

    private func cacheActiveSessionTurns() {
        guard Self.isAppendableUserSessionID(activeSessionID) else { return }
        guard let key = activeSessionCacheKey else { return }
        sessionTurnCache[key] = internalTurns
    }

    private func isActiveStorage(sessionID: String, storageRef: String?) -> Bool {
        let cleanID = sessionID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard cleanID == activeSessionID else { return false }
        guard let storageRef,
              let url = validatedStorageRef(storageRef, expectedID: cleanID) else {
            return true
        }
        return cacheKey(for: url) == activeSessionCacheKey
    }

    nonisolated private static func readTurnsFromDisk(_ url: URL) -> [Turn] {
        guard let data = try? Data(contentsOf: url) else { return [] }
        var turns: [Turn] = []
        let dec = JSONDecoder()
        dec.dateDecodingStrategy = .iso8601
        for raw in data.split(separator: 0x0A) where !raw.isEmpty {
            if let turn = try? dec.decode(Turn.self, from: Data(raw)) {
                turns.append(turn)
            }
        }
        return turns
    }

    nonisolated private static func writeTurnsToDisk(_ turns: [Turn], url: URL) {
        let enc = JSONEncoder()
        enc.dateEncodingStrategy = .iso8601
        var out = Data()
        for turn in turns {
            guard let line = try? enc.encode(turn) else { continue }
            out.append(line)
            out.append(0x0A)
        }
        do {
            try FileManager.default.createDirectory(
                at: url.deletingLastPathComponent(),
                withIntermediateDirectories: true
            )
            try out.write(to: url, options: .atomic)
        } catch {
            NSLog("[FG] ConversationStore session rewrite failed: \(error.localizedDescription)")
        }
    }

    private func persist(_ turn: Turn) {
        guard !activeSessionID.isEmpty,
              let url = activeSessionStorageURL() else { return }
        let capturedSessionID = activeSessionID
        let capturedTurnCount = internalTurns.count
        // Build payload on the calling thread (cheap — single-turn JSON
        // encode is microseconds, no IO involved). Then dispatch the
        // actual file write to the background queue.
        let enc = JSONEncoder()
        enc.dateEncodingStrategy = .iso8601
        guard let line = try? enc.encode(turn) else { return }
        var data = line
        data.append(0x0A)
        let captured = data         // Sendable
        let capturedURL = url       // Sendable
        Self.ioQueue.async {
            assertOffMain()
            var didWrite = false
            if let h = try? FileHandle(forWritingTo: capturedURL) {
                do {
                    try h.seekToEnd()
                    try h.write(contentsOf: captured)
                    try h.close()
                    didWrite = true
                } catch {
                    try? h.close()
                    NSLog("[FG] ConversationStore append failed: \(error.localizedDescription)")
                }
            } else {
                // File didn't exist for some reason — recreate.
                do {
                    try captured.write(to: capturedURL)
                    didWrite = true
                } catch {
                    NSLog("[FG] ConversationStore recreate failed: \(error.localizedDescription)")
                }
            }
            if didWrite {
                Self.postSessionListChanged(sessionID: capturedSessionID, turnCount: capturedTurnCount)
            }
        }
    }

    /// Rewrite the whole jsonl from `internalTurns`. Cheap (file is small) and
    /// makes us robust against partial-line writes during streaming.
    /// Now off-main via ``ioQueue`` — encoding happens here (still
    /// microseconds for typical session sizes) but `Data.write(atomic:)`
    /// (which calls fsync internally and can be 10-50ms on busy disks)
    /// is the real culprit, dispatched to background.
    private func rewriteWholeFile() {
        guard !activeSessionID.isEmpty,
              let url = activeSessionStorageURL() else { return }
        cacheActiveSessionTurns()
        let capturedSessionID = activeSessionID
        let capturedTurnCount = internalTurns.count
        let enc = JSONEncoder()
        enc.dateEncodingStrategy = .iso8601
        var out = Data()
        for t in internalTurns {
            guard let line = try? enc.encode(t) else { continue }
            out.append(line)
            out.append(0x0A)
        }
        let captured = out
        let capturedURL = url
        Self.ioQueue.async {
            assertOffMain()
            do {
                try captured.write(to: capturedURL, options: .atomic)
                Self.postSessionListChanged(sessionID: capturedSessionID, turnCount: capturedTurnCount)
            } catch {
                NSLog("[FG] ConversationStore rewrite failed: \(error.localizedDescription)")
            }
        }
    }

    /// Notify sidebar/session-list readers only after the backing JSONL has
    /// been updated. Posting before the async disk write completes makes the
    /// sidebar rescan too early, which is why newly-created local chat rows
    /// could be missing until a later restart or unrelated daemon event.
    nonisolated private static func postSessionListChanged(sessionID: String, turnCount: Int) {
        DispatchQueue.main.async {
            NotificationCenter.default.post(
                name: .fgAgentSessionUpdated,
                object: nil,
                userInfo: [
                    "session_id": sessionID,
                    "session_type": "macapp_conversation",
                    "turn_count": turnCount,
                ]
            )
        }
    }

    // MARK: - Helpers

    /// Materialise the conversation as a Claude-CLI-friendly prompt prefix
    /// — used when handing dialog-mode requests to the CLI subprocess. We
    /// don't replay it as `--resume` because Claude Code already persists
    /// its own session state under `--session-id`, but if the CLI ever
    /// loses state we can fall back to embedding our log directly.
    func recentTranscript(maxTurns: Int = 30) -> String {
        let slice = internalTurns.suffix(maxTurns)
        var lines: [String] = []
        let f = DateFormatter()
        f.dateFormat = "HH:mm"
        for t in slice {
            let when = f.string(from: t.ts)
            let who: String
            switch (t.role, t.via) {
            case (.user, .hotkey): who = "User (via hotkey)"
            case (.user, .dialog): who = "User (via dialog)"
            case (.user, _):       who = "User"
            case (.assistant, _):  who = "Assistant" + (t.model.map { " [\($0)]" } ?? "")
            case (.tool, _):       who = "Tool"
            case (.system, _):     who = "System"
            }
            lines.append("[\(when)] \(who): \(t.text)")
        }
        return lines.joined(separator: "\n")
    }
}
