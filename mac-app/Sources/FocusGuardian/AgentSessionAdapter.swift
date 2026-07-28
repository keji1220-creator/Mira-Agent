import Foundation

// ============================================================
// AgentSessionAdapter — filesystem-only session list reader
// ============================================================
// The mac-app sidebar merges two filesystem stores:
//
//   1. ``~/.focusguardian/sessions/*.json`` — hermes-native session JSON
//      files (top-level user chat + cron sessions: fg.heartbeat /
//      fg.dream_hourly / fg.dream_daily). Written by the daemon's
//      AIAgent + cron tick handlers.
//
//   2. ``~/.focusguardian/memory/sessions/<date>/*.jsonl`` — legacy
//      ConversationStore JSONLs (Pointing voice flow + the original
//      Claude-CLI dialog tab). Each line is a Turn.
//
// Both are append-only so concurrent reads from the mac-app and
// writes from the daemon don't conflict.
//
// AgentSessionAdapter is intentionally NOT @MainActor: every method
// does pure file I/O (JSON file read, JSONL line scan) and publishes
// nothing. Callers MUST run it from a background queue and hop to
// MainActor only when assigning the result to @Published view state.
// Calling listSessions on main can block the runloop during bursts of
// session_updated events.
// See SessionListModel.refresh() in HermesChatPaneView.

enum ProductChatTextSanitizer {
    private static let internalTagRegex = try? NSRegularExpression(
        pattern: #"(?i)\s*\[(pointing|backend|model|trace|trace_id|input_modality|session_kind)[^\]]*\]"#
    )

    static func clean(_ raw: String) -> String {
        var text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        text = dropLeadingDiagnosticLines(text)
        let lines = text.components(separatedBy: .newlines)
        text = lines.compactMap { cleanProductMessageLine($0) }
            .joined(separator: "\n")
        text = stripInternalBracketTags(text)
        return text.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private static func cleanProductMessageLine(_ raw: String) -> String? {
        var line = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !line.isEmpty else { return "" }
        if isDiagnosticLine(line) {
            return nil
        }
        line = stripPointingPrefixes(line)
        line = stripLeadingBracketLabels(line)
        if line.isEmpty || isDiagnosticLine(line) {
            return nil
        }
        return line
    }

    private static func stripPointingPrefixes(_ raw: String) -> String {
        var text = raw
        let prefixes = [
            "🖱 [pointing] ",
            "🎙 [pointing] ",
            "🎤 [pointing] ",
            "🎧 [pointing] ",
            "[pointing] ",
        ]
        var changed = true
        while changed {
            changed = false
            for prefix in prefixes where text.hasPrefix(prefix) {
                text = String(text.dropFirst(prefix.count))
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                changed = true
            }
        }
        return text
    }

    private static func dropLeadingDiagnosticLines(_ raw: String) -> String {
        var lines = raw.components(separatedBy: .newlines)
        while let first = lines.first {
            let trimmed = first.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty || isDiagnosticLine(trimmed) {
                lines.removeFirst()
            } else {
                break
            }
        }
        return lines.joined(separator: "\n")
    }

    private static func isDiagnosticLine(_ line: String) -> Bool {
        let lower = line.lowercased()
        let prefixes = [
            "[backend",
            "[model",
            "[trace",
            "[input_modality",
            "[session_kind",
            "backend:",
            "backend=",
            "model:",
            "model=",
            "trace:",
            "trace=",
            "input_modality:",
            "input_modality=",
            "session_kind:",
            "session_kind=",
            "trace_id:",
            "trace_id=",
        ]
        return prefixes.contains { lower.hasPrefix($0) }
    }

    private static func stripLeadingBracketLabels(_ raw: String) -> String {
        var text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        var changed = true
        while changed {
            changed = false
            guard text.hasPrefix("["),
                  let close = text.firstIndex(of: "]") else {
                break
            }
            let label = text[text.index(after: text.startIndex)..<close]
                .trimmingCharacters(in: .whitespacesAndNewlines)
                .lowercased()
            let internalLabels = [
                "pointing",
                "backend",
                "model",
                "trace",
                "input_modality",
                "session_kind",
            ]
            if internalLabels.contains(where: { label.hasPrefix($0) }) {
                text = String(text[text.index(after: close)...])
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                changed = true
            }
        }
        return text
    }

    private static func stripInternalBracketTags(_ raw: String) -> String {
        guard let regex = internalTagRegex else {
            return raw
        }
        let range = NSRange(location: 0, length: raw.utf16.count)
        return regex.stringByReplacingMatches(in: raw, options: [], range: range, withTemplate: "")
    }
}

final class AgentSessionAdapter: @unchecked Sendable {

    // MARK: - Models

    /// Sidebar-row summary. Lightweight; no full transcript body.
    struct SessionSummary: Identifiable, Equatable {
        let sessionID: String
        let sessionType: String           // see hermesJSONType / parseLegacyJSONLHead
        let createdAt: Date
        let lastActiveAt: Date
        let durationMs: Int?
        let model: String?
        let outcome: String               // completed / suppressed / error
        let surface: Bool
        let title: String?
        /// Exact backing file for rows produced by listSessions. This lets
        /// sidebar clicks open the already-listed file directly instead of
        /// scanning thousands of historical sessions when filename and
        /// embedded session_id differ.
        let storageRef: String?

        var id: String { sessionID }

        /// User-visible label for the type, for the sidebar row.
        var displayKind: DisplayKind {
            switch sessionType {
            // Hermes-native cron sessions (~/.focusguardian/sessions/*.json).
            case "cron.fg_heartbeat":     return .heartbeat
            case "cron.fg_dream_hourly":  return .dreamHourly
            case "cron.fg_dream_daily":   return .dreamDaily
            // Top-level user chat sessions recorded by hermes.
            case "macapp_chat":           return .userDialog
            // Legacy ConversationStore JSONLs.
            case "claude_voice":          return .voiceHotkey
            case "claude_dialog":         return .userDialog
            default:
                // Unrecognized cron jobs — surface verbatim so they at
                // least show in the sidebar instead of being dropped.
                if sessionType.hasPrefix("cron.") {
                    return .cronOther(String(sessionType.dropFirst(5)))
                }
                return .other(sessionType)
            }
        }

        enum DisplayKind: Equatable {
            case userDialog
            case heartbeat
            case dreamHourly
            case dreamDaily
            case voiceHotkey
            case cronOther(String)
            case other(String)

            var symbolName: String {
                switch self {
                case .userDialog:   return "bubble.left"
                case .heartbeat:    return "sparkle.magnifyingglass"
                case .dreamHourly:  return "moon"
                case .dreamDaily:   return "book.closed"
                case .voiceHotkey:  return "waveform"
                case .cronOther:    return "clock"
                case .other:        return "circle"
                }
            }
            var label: String {
                switch self {
                case .userDialog:       return "对话"
                case .heartbeat:        return "主动检查"
                case .dreamHourly:      return "小时记忆"
                case .dreamDaily:       return "每日记忆"
                case .voiceHotkey:      return "语音"
                case .cronOther(let t): return t
                case .other(let t):     return t
                }
            }
        }
    }

    /// Detail row including the full messages thread.
    struct SessionDetail: Equatable {
        let summary: SessionSummary
        /// {role: user|assistant, content: ...}
        let messages: [Message]
        let response: String?

        struct Message: Equatable, Identifiable {
            let id: UUID = UUID()
            let role: String
            let content: String
            let attachments: [Attachment]
            let turnID: String?
            let isStreaming: Bool

            struct Attachment: Equatable {
                let kind: String
                let path: String?
                let url: String?
                let label: String

                init(
                    kind: String,
                    path: String? = nil,
                    url: String? = nil,
                    label: String? = nil
                ) {
                    self.kind = kind
                    self.path = path
                    self.url = url
                    self.label = label
                        ?? Self.defaultLabel(path: path, url: url, fallback: kind)
                }

                private static func defaultLabel(
                    path: String?,
                    url: String?,
                    fallback: String
                ) -> String {
                    if let path, !path.isEmpty {
                        return URL(fileURLWithPath: NSString(string: path).expandingTildeInPath).lastPathComponent
                    }
                    if let url, !url.isEmpty, let parsed = URL(string: url), !parsed.lastPathComponent.isEmpty {
                        return parsed.lastPathComponent
                    }
                    return fallback
                }
            }

            init(
                role: String,
                content: String,
                attachments: [Attachment] = [],
                turnID: String? = nil,
                isStreaming: Bool = false
            ) {
                self.role = role
                self.content = content
                self.attachments = attachments
                self.turnID = turnID
                self.isStreaming = isStreaming
            }
        }
    }

    private let sessionsDirURL: URL
    private let legacyJSONLRootURL: URL

    init(dataRoot: URL = ConfigLoader.dataRoot) {
        self.sessionsDirURL = dataRoot.appendingPathComponent("sessions")
        self.legacyJSONLRootURL = dataRoot
            .appendingPathComponent("memory")
            .appendingPathComponent("sessions")
    }

    // MARK: - Query API

    /// List sessions for the sidebar.
    ///
    /// Reads from two filesystem stores and unions by ``session_id``.
    /// Daemon JSON is the richer canonical transcript, but local UUID
    /// user-dialog JSONL remains the append target. If both stores contain
    /// the same UUID chat, keep the JSONL ``storageRef`` so future sends do
    /// not silently switch into a remote-only path when the user clicks a
    /// recent-conversation row.
    ///
    /// ``surfaceOnly`` hides daemon/system sessions whose JSON metadata marks
    /// ``visibility = hidden``. User chat and user-created cron sessions stay
    /// visible.
    func listSessions(
        surfaceOnly: Bool = true,
        sinceMs: Int64? = nil,
        limit: Int = 200
    ) -> (rows: [SessionSummary], hiddenCount: Int) {
        assertOffMain()
        let jsonResult = listFromJSONDirectory(
            surfaceOnly: surfaceOnly, sinceMs: sinceMs, limit: limit,
        )
        let jsonlResult = listFromLegacyJSONLDirectory(
            surfaceOnly: surfaceOnly, sinceMs: sinceMs, limit: limit,
        )

        // Merge with priority:
        // - daemon JSON wins for cron/system/non-user sessions;
        // - local JSONL wins the storageRef for appendable UUID user chats,
        //   while daemon JSON can still contribute fresher metadata.
        var byID: [String: SessionSummary] = [:]
        for r in jsonResult.rows { byID[r.sessionID] = r }
        for r in jsonlResult.rows {
            if shouldKeepLocalAppendTarget(local: r, daemon: byID[r.sessionID]) {
                byID[r.sessionID] = mergedUserDialogSummary(local: r, daemon: byID[r.sessionID])
            } else if byID[r.sessionID] == nil {
                byID[r.sessionID] = r
            }
        }

        let merged = byID.values
            .sorted { $0.lastActiveAt > $1.lastActiveAt }
            .prefix(limit)

        return (Array(merged), jsonResult.hiddenCount + jsonlResult.hiddenCount)
    }

    private func shouldKeepLocalAppendTarget(
        local: SessionSummary,
        daemon: SessionSummary?
    ) -> Bool {
        guard daemon != nil else { return true }
        return isAppendableLocalUserDialog(local)
    }

    private func isAppendableLocalUserDialog(_ summary: SessionSummary) -> Bool {
        UUID(uuidString: summary.sessionID) != nil
            && summary.displayKind == .userDialog
            && isLegacyJSONLStorageRef(summary.storageRef)
    }

    private func isLegacyJSONLStorageRef(_ storageRef: String?) -> Bool {
        guard let storageRef else { return false }
        return URL(fileURLWithPath: storageRef).pathExtension.lowercased() == "jsonl"
    }

    private func mergedUserDialogSummary(
        local: SessionSummary,
        daemon: SessionSummary?
    ) -> SessionSummary {
        guard let daemon else { return local }
        let createdAt = min(local.createdAt, daemon.createdAt)
        let lastActiveAt = max(local.lastActiveAt, daemon.lastActiveAt)
        let durationMs: Int? = {
            if let localMs = local.durationMs, let daemonMs = daemon.durationMs {
                return max(localMs, daemonMs)
            }
            return local.durationMs ?? daemon.durationMs
        }()
        let outcome = daemon.outcome == "completed" ? daemon.outcome : local.outcome
        return SessionSummary(
            sessionID: local.sessionID,
            sessionType: local.sessionType,
            createdAt: createdAt,
            lastActiveAt: lastActiveAt,
            durationMs: durationMs,
            model: daemon.model ?? local.model,
            outcome: outcome,
            surface: local.surface || daemon.surface,
            title: local.title ?? daemon.title,
            storageRef: local.storageRef
        )
    }

    /// Fetch one session by id, including the full messages thread.
    /// Returns nil if no matching file is found.
    ///
    /// Tries hermes JSON first (richest transcript), then legacy JSONL.
    func getSession(id sessionID: String, storageRef: String? = nil) -> SessionDetail? {
        assertOffMain()
        if let storageRef,
           let detail = readSessionDetail(storageRef: storageRef, expectedID: sessionID) {
            return detail
        }
        if let jsonDetail = readJSONSessionDetail(id: sessionID) {
            return jsonDetail
        }
        if let jsonlDetail = readLegacyJSONLSessionDetail(id: sessionID) {
            return jsonlDetail
        }
        return nil
    }

    /// Permanently remove a session from its backing store. The sidebar
    /// passes ``storageRef`` from the listed row so duplicate or stale
    /// filenames cannot cause the wrong file to be deleted.
    func deleteSession(id sessionID: String, storageRef: String? = nil) -> Bool {
        assertOffMain()
        if let storageRef {
            return deleteStorageRef(storageRef, expectedID: sessionID)
        }

        var deleted = false
        if let jsonURL = jsonSessionURL(id: sessionID) {
            deleted = deleteJSONSession(at: jsonURL, expectedID: sessionID) || deleted
        }
        if let jsonlURL = legacyJSONLSessionURL(id: sessionID) {
            deleted = deleteLegacyJSONLSession(at: jsonlURL, expectedID: sessionID) || deleted
        }
        return deleted
    }

    // MARK: - JSON sessions directory reader

    /// Path to the hermes native sessions directory.
    /// Daemon's serve_stdio + cron writer dump session_<id>.json files here.
    static let sessionsDirURL: URL = ConfigLoader.dataRoot
        .appendingPathComponent("sessions")

    /// List session JSON files under ``sessionsDirURL``. Returns
    /// summaries decoded just from the small head fields (session_id,
    /// session_start, last_updated, model, platform, message_count).
    /// We do NOT parse the full ``messages`` array here — that's deferred
    /// to ``getSession(id:)`` for performance.
    ///
    /// Failures (missing dir, unparseable file, etc.) are swallowed —
    /// the sidebar must remain functional even if the daemon hasn't
    /// produced any session yet, or one file is corrupted. Errors go to
    /// console.
    func listFromJSONDirectory(
        surfaceOnly: Bool,
        sinceMs: Int64?,
        limit: Int
    ) -> (rows: [SessionSummary], hiddenCount: Int) {
        assertOffMain()
        let dir = sessionsDirURL
        let fm = FileManager.default
        guard fm.fileExists(atPath: dir.path) else { return ([], 0) }

        let urls: [URL]
        do {
            urls = try fm.contentsOfDirectory(
                at: dir,
                includingPropertiesForKeys: [.contentModificationDateKey],
                options: [.skipsHiddenFiles]
            ).filter { $0.pathExtension == "json" && $0.lastPathComponent.hasPrefix("session_") }
        } catch {
            NSLog("[FG] sessions dir scan failed: \(error.localizedDescription)")
            return ([], 0)
        }

        // Sort by mtime DESC so newest are first; cap before parsing to
        // bound work even if the directory has thousands of historical
        // files. ``limit*2`` to leave room for surfaceOnly filtering.
        let cap = max(1, limit) * 2
        let sortedURLs = urls
            .map { url -> (URL, Date) in
                let mtime = (try? url.resourceValues(forKeys: [.contentModificationDateKey])
                    .contentModificationDate) ?? Date.distantPast
                return (url, mtime)
            }
            .sorted { $0.1 > $1.1 }
            .prefix(cap)
            .map { $0.0 }

        var out: [SessionSummary] = []
        var hiddenCount = 0
        for u in sortedURLs {
            guard let s = parseJSONSessionHead(at: u) else { continue }
            if isStaleJSONAlias(url: u, embeddedSessionID: s.sessionID) {
                hiddenCount += 1
                continue
            }
            // sinceMs filter
            if let since = sinceMs, Int64(s.lastActiveAt.timeIntervalSince1970 * 1000) < since {
                continue
            }
            if surfaceOnly && !s.surface {
                hiddenCount += 1
                continue
            }
            out.append(s)
        }
        return (out, hiddenCount)
    }

    /// Parse just the metadata head of a session JSON file. Cheap —
    /// reads only what's needed for the sidebar row.
    private func parseJSONSessionHead(at url: URL) -> SessionSummary? {
        guard let data = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: data),
              let dict = obj as? [String: Any] else {
            return nil
        }
        guard let sid = dict["session_id"] as? String else { return nil }

        let startStr = (dict["session_start"] as? String) ?? ""
        let updatedStr = (dict["last_updated"] as? String) ?? startStr
        let createdAt = parseISO8601(startStr) ?? Date()
        let lastActiveAt = parseISO8601(updatedStr) ?? createdAt
        let durationMs: Int? = {
            let ms = Int(lastActiveAt.timeIntervalSince(createdAt) * 1000)
            return ms > 0 ? ms : nil
        }()

        let model = dict["model"] as? String
        let platform = (dict["platform"] as? String) ?? ""
        let messageCount = (dict["message_count"] as? Int) ?? 0
        let sessionType = hermesJSONType(sessionID: sid, platform: platform)
        let outcome = inferOutcome(dict: dict, sessionType: sessionType, messageCount: messageCount)
        let sessionKind = dict["session_kind"] as? String
        let messages = dict["messages"] as? [[String: Any]]
        let title = displayTitle(
            firstUserMessage: firstUserText(in: messages),
            sessionTitle: firstStringValue(in: dict, keys: ["title", "session_title", "name"])
        )

        return SessionSummary(
            sessionID: sid,
            sessionType: sessionType,
            createdAt: createdAt,
            lastActiveAt: lastActiveAt,
            durationMs: durationMs,
            model: model,
            outcome: outcome,
            surface: SessionVisibilityPolicy.isVisible(
                explicitVisibility: dict["visibility"] as? String,
                sessionKind: sessionKind,
                sessionType: sessionType,
                outcome: outcome
            ),
            title: title,
            storageRef: url.path
        )
    }

    /// Read a single hermes session JSON file in full and return as
    /// ``SessionDetail``. Returns nil if file is missing or malformed.
    private func readJSONSessionDetail(id sessionID: String) -> SessionDetail? {
        guard let url = jsonSessionURL(id: sessionID) else {
            return nil
        }
        return readJSONSessionDetail(at: url, expectedID: sessionID)
    }

    private func readExactCanonicalJSONSessionDetail(id sessionID: String) -> SessionDetail? {
        let url = canonicalJSONSessionURL(for: sessionID)
        guard FileManager.default.fileExists(atPath: url.path) else {
            return nil
        }
        return readJSONSessionDetail(at: url, expectedID: sessionID)
    }

    private func readSessionDetail(storageRef: String, expectedID: String) -> SessionDetail? {
        let trimmed = storageRef.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let url = URL(fileURLWithPath: trimmed)
        guard isAllowedStorageURL(url) else { return nil }
        switch url.pathExtension.lowercased() {
        case "json":
            if isStaleJSONAlias(url: url, embeddedSessionID: expectedID) {
                return readJSONSessionDetail(id: expectedID)
            }
            return readJSONSessionDetail(at: url, expectedID: expectedID)
        case "jsonl":
            guard url.deletingPathExtension().lastPathComponent == expectedID else { return nil }
            guard let local = parseLegacyJSONLDetail(at: url) else { return nil }
            return reconcileLocalUserDialogDetail(local)
        default:
            return nil
        }
    }

    private func deleteStorageRef(_ storageRef: String, expectedID: String) -> Bool {
        let trimmed = storageRef.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return false }
        let url = URL(fileURLWithPath: trimmed)
        guard isAllowedStorageURL(url) else { return false }
        switch url.pathExtension.lowercased() {
        case "json":
            return deleteJSONSession(at: url, expectedID: expectedID)
        case "jsonl":
            return deleteLegacyJSONLSession(at: url, expectedID: expectedID)
        default:
            return false
        }
    }

    private func deleteJSONSession(at url: URL, expectedID: String) -> Bool {
        guard FileManager.default.fileExists(atPath: url.path),
              let summary = parseJSONSessionHead(at: url),
              summary.sessionID == expectedID else {
            return false
        }
        do {
            try FileManager.default.removeItem(at: url)
            return true
        } catch {
            NSLog("[FG] delete JSON session failed: \(error.localizedDescription)")
            return false
        }
    }

    private func deleteLegacyJSONLSession(at url: URL, expectedID: String) -> Bool {
        guard FileManager.default.fileExists(atPath: url.path),
              url.deletingPathExtension().lastPathComponent == expectedID else {
            return false
        }
        do {
            try FileManager.default.removeItem(at: url)
            return true
        } catch {
            NSLog("[FG] delete legacy JSONL session failed: \(error.localizedDescription)")
            return false
        }
    }

    private func isAllowedStorageURL(_ url: URL) -> Bool {
        let path = url.standardizedFileURL.path
        let jsonRoot = sessionsDirURL.standardizedFileURL.path
        let jsonlRoot = legacyJSONLRootURL.standardizedFileURL.path
        return path.hasPrefix(jsonRoot + "/") || path.hasPrefix(jsonlRoot + "/")
    }

    private func jsonSessionFileID(from url: URL) -> String? {
        let name = url.deletingPathExtension().lastPathComponent
        guard name.hasPrefix("session_") else { return nil }
        return String(name.dropFirst("session_".count))
    }

    private func canonicalJSONSessionURL(for sessionID: String) -> URL {
        sessionsDirURL.appendingPathComponent("session_\(sessionID).json")
    }

    /// True when a JSON file is only an old filename alias for a session whose
    /// canonical ``session_<embedded id>.json`` file also exists.
    private func isStaleJSONAlias(url: URL, embeddedSessionID: String) -> Bool {
        guard let fileID = jsonSessionFileID(from: url),
              fileID != embeddedSessionID else {
            return false
        }
        return FileManager.default.fileExists(
            atPath: canonicalJSONSessionURL(for: embeddedSessionID).path
        )
    }

    private func readJSONSessionDetail(at url: URL, expectedID sessionID: String) -> SessionDetail? {
        guard FileManager.default.fileExists(atPath: url.path),
              let summary = parseJSONSessionHead(at: url),
              summary.sessionID == sessionID,
              !isStaleJSONAlias(url: url, embeddedSessionID: sessionID),
              let data = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: data),
              let dict = obj as? [String: Any] else {
            return nil
        }

        // Decode messages array — content can be a string or a list of
        // multimodal blocks; flatten to text-only for the sidebar viewer.
        var messages: [SessionDetail.Message] = []
        if let msgs = dict["messages"] as? [[String: Any]] {
            messages = msgs.compactMap { m in
                guard let role = m["role"] as? String else { return nil }
                let turnID = firstStringValue(in: m, keys: ["id", "turn_id", "turnID"])
                let isStreaming = boolValue(in: m, keys: ["isStreaming", "is_streaming"])
                let parsed = parseMessageContentAndAttachments(from: m)
                let cleaned = cleanProductMessageText(parsed.content)
                guard !cleaned.isEmpty || !parsed.attachments.isEmpty || isStreaming else { return nil }
                return SessionDetail.Message(
                    role: role,
                    content: cleaned,
                    attachments: parsed.attachments,
                    turnID: turnID,
                    isStreaming: isStreaming
                )
            }
        }

        let lastAssistant = messages.reversed().first { $0.role == "assistant" }
        return SessionDetail(
            summary: summary,
            messages: messages,
            response: lastAssistant?.content
        )
    }

    private func parseMessageContentAndAttachments(
        from message: [String: Any]
    ) -> (content: String, attachments: [SessionDetail.Message.Attachment]) {
        var textParts: [String] = []
        var attachments: [SessionDetail.Message.Attachment] = []

        if let s = message["content"] as? String {
            textParts.append(s)
        } else if let blocks = message["content"] as? [[String: Any]] {
            for block in blocks {
                let type = (block["type"] as? String)?.lowercased() ?? ""
                switch type {
                case "text":
                    if let text = block["text"] as? String {
                        textParts.append(text)
                    }
                case "image_path":
                    if let path = firstStringValue(in: block, keys: ["path", "image_path", "source"]) {
                        attachments.append(.init(kind: "image_file", path: path))
                    }
                case "image_url", "input_image":
                    if let imageURL = imageURLString(from: block) {
                        attachments.append(.init(kind: "remote_image", url: imageURL, label: "image"))
                    }
                case "file", "attachment":
                    if let path = firstStringValue(in: block, keys: ["path", "file_path"]) {
                        attachments.append(.init(
                            kind: (block["kind"] as? String) ?? "document_file",
                            path: path,
                            label: firstStringValue(in: block, keys: ["label", "name", "filename"])
                        ))
                    }
                default:
                    break
                }
            }
        } else if (message["content"] as? NSNull) != nil || message["content"] == nil {
            if let tc = message["tool_calls"] as? [[String: Any]], !tc.isEmpty {
                // Tool-call assistant turns are trace, not user-facing chat.
            }
        }

        attachments.append(contentsOf: attachmentsFromSidecar(message["attachments"]))
        attachments.append(contentsOf: attachmentsFromPathFields(message))
        return (textParts.joined(separator: " "), deduplicateAttachments(attachments))
    }

    private func imageURLString(from block: [String: Any]) -> String? {
        if let direct = firstStringValue(in: block, keys: ["url", "image_url", "source"]) {
            return direct
        }
        if let imageURL = block["image_url"] as? [String: Any] {
            return firstStringValue(in: imageURL, keys: ["url", "path"])
        }
        return nil
    }

    private func attachmentsFromSidecar(_ raw: Any?) -> [SessionDetail.Message.Attachment] {
        guard let items = raw as? [[String: Any]] else { return [] }
        return items.compactMap { item in
            let kind = (item["kind"] as? String) ?? (item["type"] as? String) ?? "document_file"
            let label = firstStringValue(in: item, keys: ["label", "name", "filename"])
            if let path = firstStringValue(in: item, keys: ["path", "file_path"]) {
                return .init(kind: kind, path: path, label: label)
            }
            if let url = firstStringValue(in: item, keys: ["url", "image_url"]) {
                return .init(kind: kind, url: url, label: label)
            }
            return nil
        }
    }

    private func attachmentsFromPathFields(
        _ message: [String: Any]
    ) -> [SessionDetail.Message.Attachment] {
        var attachments: [SessionDetail.Message.Attachment] = []
        for key in ["image_path", "imagePath", "path"] {
            if let path = message[key] as? String, !path.isEmpty {
                attachments.append(.init(kind: "image_file", path: path))
            }
        }
        for key in ["image_paths", "imagePaths", "attachment_paths", "attachmentPaths"] {
            if let paths = message[key] as? [String] {
                attachments.append(contentsOf: paths.map { .init(kind: "document_file", path: $0) })
            }
        }
        return attachments
    }

    private func deduplicateAttachments(
        _ attachments: [SessionDetail.Message.Attachment]
    ) -> [SessionDetail.Message.Attachment] {
        var seen: Set<String> = []
        var result: [SessionDetail.Message.Attachment] = []
        for attachment in attachments {
            let key = [
                attachment.kind,
                attachment.path ?? "",
                attachment.url ?? "",
                attachment.label,
            ].joined(separator: "\u{1F}")
            guard !seen.contains(key) else { continue }
            seen.insert(key)
            result.append(attachment)
        }
        return result
    }

    private func jsonSessionURL(id sessionID: String) -> URL? {
        let exact = canonicalJSONSessionURL(for: sessionID)
        if FileManager.default.fileExists(atPath: exact.path) {
            return exact
        }
        guard let urls = try? FileManager.default.contentsOfDirectory(
            at: sessionsDirURL,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        ) else {
            return nil
        }
        for url in urls where url.pathExtension == "json" && url.lastPathComponent.hasPrefix("session_") {
            guard let summary = parseJSONSessionHead(at: url) else { continue }
            if summary.sessionID == sessionID && !isStaleJSONAlias(url: url, embeddedSessionID: sessionID) {
                return url
            }
        }
        return nil
    }

    /// Map hermes session ID + platform to our ``sessionType`` string
    /// so the existing displayKind switch picks the right icon/label.
    ///
    /// ID conventions (set by hermes / FG cron jobs):
    ///   "cron_fg.heartbeat_<ts>"     → "cron.fg_heartbeat"
    ///   "cron_fg.dream_hourly_<ts>"  → "cron.fg_dream_hourly"
    ///   "cron_fg.dream_daily_<ts>"   → "cron.fg_dream_daily"
    ///   "macapp_*"                   → "macapp_chat"
    ///   anything else with platform="cron" → "cron.<id_after_prefix>"
    ///   default                      → platform value (or "unknown")
    private func hermesJSONType(sessionID: String, platform: String) -> String {
        if sessionID.hasPrefix("cron_fg.heartbeat_") {
            return "cron.fg_heartbeat"
        }
        if sessionID.hasPrefix("cron_fg.dream_hourly_") {
            return "cron.fg_dream_hourly"
        }
        if sessionID.hasPrefix("cron_fg.dream_daily_") {
            return "cron.fg_dream_daily"
        }
        if sessionID.hasPrefix("macapp") {
            return "macapp_chat"
        }
        if platform == "cron" {
            // Generic cron — strip "cron_" prefix + trailing timestamp.
            let stripped = sessionID.replacingOccurrences(of: "cron_", with: "")
            return "cron.\(stripped)"
        }
        return platform.isEmpty ? "unknown" : platform
    }

    /// Coarse outcome heuristic for sidebar display. Hermes JSON doesn't
    /// have an explicit outcome field; we infer from the last assistant
    /// turn so the sidebar's per-row outcome badge means something.
    ///
    /// Heartbeat/dream conventions:
    ///   final assistant content == "[SILENT]" → "suppressed"
    ///   final assistant content empty / errored → "error"
    ///   anything else → "completed" (i.e. message was delivered)
    private func inferOutcome(dict: [String: Any], sessionType: String, messageCount: Int) -> String {
        guard let messages = dict["messages"] as? [[String: Any]] else {
            return "completed"
        }
        guard let lastAssistant = messages.reversed().first(where: {
            ($0["role"] as? String) == "assistant"
        }) else {
            return "prompt_only"
        }
        let content = (lastAssistant["content"] as? String) ?? ""
        let trimmed = content.trimmingCharacters(in: .whitespacesAndNewlines)
        if isHeartbeatNoopContent(trimmed, sessionType: sessionType) { return "heartbeat_ok" }
        if isHeartbeatSilentContent(trimmed, sessionType: sessionType) { return "suppressed" }
        if trimmed.isEmpty { return "error" }
        return "completed"
    }

    private func isHeartbeatNoopContent(_ trimmed: String, sessionType: String) -> Bool {
        guard sessionType == "cron.fg_heartbeat" else { return false }
        let lower = trimmed.lowercased()
        if lower == "heartbeat_ok" { return true }
        return terminalNonEmptyLine(in: trimmed).lowercased() == "heartbeat_ok"
    }

    private func isHeartbeatSilentContent(_ trimmed: String, sessionType: String) -> Bool {
        guard sessionType == "cron.fg_heartbeat" else { return false }
        if trimmed == "[SILENT]" { return true }
        return terminalNonEmptyLine(in: trimmed) == "[SILENT]"
    }

    private func terminalNonEmptyLine(in text: String) -> String {
        text.components(separatedBy: .newlines)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .last { !$0.isEmpty } ?? ""
    }

    private func displayTitle(firstUserMessage: String?, sessionTitle: String?) -> String? {
        normalizedTitle(cleanProductMessageText(firstUserMessage ?? ""))
            ?? normalizedTitle(cleanProductMessageText(sessionTitle ?? ""))
    }

    private func firstUserText(in messages: [[String: Any]]?) -> String? {
        guard let messages else { return nil }
        for message in messages where (message["role"] as? String) == "user" {
            if let text = textValue(from: message["content"]) {
                return text
            }
        }
        return nil
    }

    private func firstStringValue(in dict: [String: Any], keys: [String]) -> String? {
        for key in keys {
            if let text = textValue(from: dict[key]) {
                return text
            }
        }
        return nil
    }

    private func boolValue(in dict: [String: Any], keys: [String]) -> Bool {
        for key in keys {
            if let value = dict[key] as? Bool {
                return value
            }
            if let value = dict[key] as? String {
                let normalized = value.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                if ["true", "1", "yes"].contains(normalized) {
                    return true
                }
                if ["false", "0", "no"].contains(normalized) {
                    return false
                }
            }
        }
        return false
    }

    private func textValue(from raw: Any?) -> String? {
        if let text = raw as? String {
            return text
        }
        if let blocks = raw as? [[String: Any]] {
            let text = blocks.compactMap { block -> String? in
                guard (block["type"] as? String) == "text" else { return nil }
                return block["text"] as? String
            }.joined(separator: " ")
            return text.isEmpty ? nil : text
        }
        return nil
    }

    private func normalizedTitle(_ raw: String?) -> String? {
        let compact = (raw ?? "")
            .components(separatedBy: .whitespacesAndNewlines)
            .filter { !$0.isEmpty }
            .joined(separator: " ")
        guard !compact.isEmpty else { return nil }
        let maxLength = 160
        if compact.count > maxLength {
            return String(compact.prefix(maxLength))
        }
        return compact
    }

    private func cleanProductMessageText(_ raw: String) -> String {
        ProductChatTextSanitizer.clean(raw)
    }

    // MARK: - Legacy ConversationStore JSONL reader

    /// Path to the legacy ConversationStore JSONL root.
    /// Layout: ``<root>/<YYYY-MM-DD>/<UUID>.jsonl``. One file = one
    /// session. Each line is a Turn (see ConversationStore.swift).
    /// Pointing voice flow + the original Claude-CLI dialog tab both
    /// write here.
    static let legacyJSONLRootURL: URL = ConfigLoader.dataRoot
        .appendingPathComponent("memory")
        .appendingPathComponent("sessions")

    /// Walk ``legacyJSONLRootURL/<date>/<uuid>.jsonl``, return one
    /// summary per file. Reads only the first + last lines to derive
    /// createdAt / lastActiveAt without slurping the whole file —
    /// keeps the sidebar fast even with months of voice history.
    func listFromLegacyJSONLDirectory(
        surfaceOnly: Bool,
        sinceMs: Int64?,
        limit: Int
    ) -> (rows: [SessionSummary], hiddenCount: Int) {
        assertOffMain()
        let root = legacyJSONLRootURL
        let fm = FileManager.default
        guard fm.fileExists(atPath: root.path) else { return ([], 0) }

        // Each subdir is a YYYY-MM-DD bucket. Walk newest dates first
        // and stop once we've collected `limit*2` candidates (leaves
        // headroom for sinceMs filtering before final sort+cap).
        let dateDirs: [URL]
        do {
            dateDirs = try fm.contentsOfDirectory(
                at: root,
                includingPropertiesForKeys: [.contentModificationDateKey],
                options: [.skipsHiddenFiles]
            ).filter {
                (try? $0.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) ?? false
            }.sorted {
                ($0.lastPathComponent) > ($1.lastPathComponent)   // YYYY-MM-DD lexical = chronological
            }
        } catch {
            NSLog("[FG] legacy jsonl date scan failed: \(error.localizedDescription)")
            return ([], 0)
        }

        let cap = max(1, limit) * 2
        var jsonlURLs: [URL] = []
        for dir in dateDirs {
            if jsonlURLs.count >= cap { break }
            guard let files = try? fm.contentsOfDirectory(
                at: dir,
                includingPropertiesForKeys: [.contentModificationDateKey],
                options: [.skipsHiddenFiles]
            ).filter({ $0.pathExtension == "jsonl" }) else { continue }

            // Sort within day by mtime DESC.
            let sorted = files.map { url -> (URL, Date) in
                let m = (try? url.resourceValues(forKeys: [.contentModificationDateKey])
                    .contentModificationDate) ?? Date.distantPast
                return (url, m)
            }.sorted { $0.1 > $1.1 }.map { $0.0 }
            jsonlURLs.append(contentsOf: sorted.prefix(cap - jsonlURLs.count))
        }

        var out: [SessionSummary] = []
        var hiddenCount = 0
        for u in jsonlURLs {
            guard let s = parseLegacyJSONLHead(at: u) else { continue }
            if let since = sinceMs,
               Int64(s.lastActiveAt.timeIntervalSince1970 * 1000) < since {
                continue
            }
            if surfaceOnly && !s.surface {
                hiddenCount += 1
                continue
            }
            out.append(s)
        }
        return (out, hiddenCount)
    }

    /// Cheap metadata parse — read only first + last line to get
    /// createdAt / lastActiveAt and infer kind from the `via` + `model`
    /// fields. Doesn't decode the full transcript.
    private func parseLegacyJSONLHead(at url: URL) -> SessionSummary? {
        guard let content = try? String(contentsOf: url, encoding: .utf8) else {
            return nil
        }
        // Each line is one Turn JSON. Take first non-empty + last non-empty.
        let lines = content.split(whereSeparator: { $0.isNewline })
            .map(String.init)
            .filter { !$0.isEmpty }
        guard !lines.isEmpty else { return nil }

        let objects: [[String: Any]] = lines.compactMap {
            (try? JSONSerialization.jsonObject(with: Data($0.utf8))) as? [String: Any]
        }
        let firstObj = objects.first
        let lastObj = objects.last

        let sid = url.deletingPathExtension().lastPathComponent
        guard !isReservedLegacyJSONLSessionID(sid) else {
            return nil
        }

        let firstTs = (firstObj?["ts"] as? String).flatMap { parseISO8601($0) } ?? Date.distantPast
        let lastTs = (lastObj?["ts"] as? String).flatMap { parseISO8601($0) } ?? firstTs
        let durationMs: Int? = {
            let ms = Int(lastTs.timeIntervalSince(firstTs) * 1000)
            return ms > 0 ? ms : nil
        }()

        // Find any `model` field across the lines we already parsed.
        let model = (lastObj?["model"] as? String) ?? (firstObj?["model"] as? String)

        // Classify kind by the `via` field. ConversationStore Turn.Via:
        //   .hotkey  → Pointing voice flow
        //   .dialog  → typed in Claude dialog tab
        //   .system  → system-injected (rare)
        // Sessions usually have a mix; we tag by the FIRST user turn's via.
        let firstUserObj = objects.first { ($0["role"] as? String) == "user" }
        let firstUserVia = firstUserObj?["via"] as? String
        let sessionType: String
        switch firstUserVia {
        case "hotkey":  sessionType = "claude_voice"
        case "dialog":  sessionType = "claude_dialog"
        default:
            let firstVia = (firstObj?["via"] as? String) ?? ""
            sessionType = firstVia == "system" ? "system" : "unknown"
        }
        let sessionKind: String? = {
            switch firstUserVia {
            case "hotkey": return "hotkey_voice"
            case "dialog": return "chat"
            default: return firstObj?["session_kind"] as? String
        }
        }()
        let title = displayTitle(
            firstUserMessage: firstUserObj.flatMap { textValue(from: $0["text"]) },
            sessionTitle: firstStringValue(in: firstObj ?? [:], keys: ["title", "session_title", "name"])
                ?? firstStringValue(in: lastObj ?? [:], keys: ["title", "session_title", "name"])
        )

        return SessionSummary(
            sessionID: sid,
            sessionType: sessionType,
            createdAt: firstTs,
            lastActiveAt: lastTs,
            durationMs: durationMs,
            model: model,
            outcome: "completed",
            surface: SessionVisibilityPolicy.isVisible(
                explicitVisibility: (firstObj?["visibility"] as? String) ?? (lastObj?["visibility"] as? String),
                sessionKind: sessionKind,
                sessionType: sessionType,
                outcome: "completed"
            ),
            title: title,
            storageRef: url.path
        )
    }

    private func isReservedLegacyJSONLSessionID(_ sid: String) -> Bool {
        let lowered = sid.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return lowered.hasPrefix("cron_")
            || lowered.hasPrefix("cron.")
            || lowered.hasPrefix("fg.")
            || lowered.hasPrefix("fg_")
            || lowered.hasPrefix("skill_")
            || lowered.contains("_ingest")
            || lowered.contains("_dream")
    }

    /// Read a single legacy JSONL file in full. Used by ``getSession``
    /// when the id matches a UUID in the JSONL tree.
    private func readLegacyJSONLSessionDetail(id sessionID: String) -> SessionDetail? {
        guard let url = legacyJSONLSessionURL(id: sessionID) else { return nil }
        guard let local = parseLegacyJSONLDetail(at: url) else { return nil }
        return reconcileLocalUserDialogDetail(local)
    }

    private func legacyJSONLSessionURL(id sessionID: String) -> URL? {
        // Search recent date-buckets for a matching UUID. We don't know
        // which day it's in, so walk dirs newest-first; typical lookup
        // hits in the first 1-2 days.
        let root = legacyJSONLRootURL
        let fm = FileManager.default
        guard fm.fileExists(atPath: root.path) else { return nil }

        let dateDirs = (try? fm.contentsOfDirectory(
            at: root, includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        )) ?? []
        // Newest first by name (YYYY-MM-DD lexical sort)
        let sortedDirs = dateDirs.sorted { $0.lastPathComponent > $1.lastPathComponent }

        for dir in sortedDirs {
            let candidate = dir.appendingPathComponent("\(sessionID).jsonl")
            if fm.fileExists(atPath: candidate.path) {
                return candidate
            }
        }
        return nil
    }

    private func parseLegacyJSONLDetail(at url: URL) -> SessionDetail? {
        guard let summary = parseLegacyJSONLHead(at: url),
              let content = try? String(contentsOf: url, encoding: .utf8) else {
            return nil
        }

        var messages: [SessionDetail.Message] = []
        for line in content.split(whereSeparator: { $0.isNewline }) {
            let trimmed = String(line).trimmingCharacters(in: .whitespaces)
            if trimmed.isEmpty { continue }
            guard let obj = try? JSONSerialization.jsonObject(with: Data(trimmed.utf8))
                  as? [String: Any] else { continue }
            let role = (obj["role"] as? String) ?? "user"
            let text = (obj["text"] as? String) ?? ""
            let turnID = firstStringValue(in: obj, keys: ["id", "turn_id", "turnID"])
            let isStreaming = boolValue(in: obj, keys: ["isStreaming", "is_streaming"])
            let attachments = deduplicateAttachments(
                attachmentsFromSidecar(obj["attachments"]) +
                    legacyAnchorAttachments(from: obj) +
                    attachmentsFromPathFields(obj)
            )
            let cleaned = cleanProductMessageText(text)
            if cleaned.isEmpty && attachments.isEmpty && !isStreaming { continue }
            messages.append(SessionDetail.Message(
                role: role,
                content: cleaned,
                attachments: attachments,
                turnID: turnID,
                isStreaming: isStreaming
            ))
        }

        let lastAssistant = messages.reversed().first { $0.role == "assistant" }
        return SessionDetail(
            summary: summary,
            messages: messages,
            response: lastAssistant?.content
        )
    }

    private func legacyAnchorAttachments(
        from turn: [String: Any]
    ) -> [SessionDetail.Message.Attachment] {
        guard let anchor = turn["anchor"] as? [String: Any] else { return [] }
        let keys = [
            "cursorCropPath",
            "cursor_crop_path",
            "fullScreenThumbPath",
            "full_screen_thumb_path",
            "screenshotPath",
            "screenshot_path",
        ]
        return keys.compactMap { key in
            guard let path = anchor[key] as? String, !path.isEmpty else { return nil }
            return SessionDetail.Message.Attachment(kind: "image_file", path: path)
        }
    }

    private func reconcileLocalUserDialogDetail(_ local: SessionDetail) -> SessionDetail {
        guard isAppendableLocalUserDialog(local.summary),
              let remote = readExactCanonicalJSONSessionDetail(id: local.summary.sessionID),
              shouldPreferRemoteCanonicalDetail(remote, over: local) else {
            return local
        }
        let mergedSummary = mergedUserDialogSummary(
            local: local.summary,
            daemon: remote.summary
        )
        let remoteResponse = remote.messages.reversed()
            .first { $0.role == "assistant" && !$0.content.isEmpty }?
            .content
        return SessionDetail(
            summary: mergedSummary,
            messages: remote.messages,
            response: remoteResponse ?? remote.response
        )
    }

    private func shouldPreferRemoteCanonicalDetail(
        _ remote: SessionDetail,
        over local: SessionDetail
    ) -> Bool {
        guard visibleUserMessageCount(remote.messages) >= visibleUserMessageCount(local.messages),
              hasCompletedAssistant(remote.messages) else {
            return false
        }
        if containsDaemonRestartPlaceholder(local.messages) {
            return true
        }
        if containsStreamingAssistant(local.messages) && !containsStreamingAssistant(remote.messages) {
            return true
        }
        return remote.messages.count >= local.messages.count
            && remote.summary.lastActiveAt >= local.summary.lastActiveAt
    }

    private func visibleUserMessageCount(_ messages: [SessionDetail.Message]) -> Int {
        messages.filter { $0.role == "user" && !$0.content.isEmpty }.count
    }

    private func hasCompletedAssistant(_ messages: [SessionDetail.Message]) -> Bool {
        messages.contains {
            $0.role == "assistant"
                && !$0.content.isEmpty
                && !$0.isStreaming
                && !isDaemonRestartText($0.content)
        }
    }

    private func containsStreamingAssistant(_ messages: [SessionDetail.Message]) -> Bool {
        messages.contains { $0.role == "assistant" && $0.isStreaming }
    }

    private func containsDaemonRestartPlaceholder(_ messages: [SessionDetail.Message]) -> Bool {
        messages.contains { $0.role == "assistant" && isDaemonRestartText($0.content) }
    }

    private func isDaemonRestartText(_ text: String) -> Bool {
        let lower = text.lowercased()
        return lower.contains("hermes daemon exited")
            || lower.contains("daemon exited with code 0")
    }

    /// Tolerant ISO8601 parser for timestamps with microsecond precision
    /// and no timezone.
    /// Foundation's ISO8601DateFormatter doesn't accept fractional
    /// seconds without ``withFractionalSeconds``, and the lack of a
    /// timezone trips it; do a tolerant scan instead.
    private func parseISO8601(_ s: String) -> Date? {
        if s.isEmpty { return nil }
        // Try with fractional seconds first.
        let f1 = ISO8601DateFormatter()
        f1.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = f1.date(from: s) { return d }
        // Fall back without fractional seconds.
        let f2 = ISO8601DateFormatter()
        f2.formatOptions = [.withInternetDateTime]
        if let d = f2.date(from: s) { return d }
        // A timestamp without 'Z' or offset is parsed as local time.
        let df = DateFormatter()
        df.locale = Locale(identifier: "en_US_POSIX")
        df.dateFormat = "yyyy-MM-dd'T'HH:mm:ss.SSSSSS"
        if let d = df.date(from: s) { return d }
        df.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        return df.date(from: s)
    }

}
