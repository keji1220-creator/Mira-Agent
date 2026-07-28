import Foundation

enum ConversationSessionIdentity {
    enum ContinuationTarget: Equatable {
        case fresh
        case local(sessionID: String)
        case remote(sessionID: String, storageRef: String?)
    }

    /// Returns the local appendable conversation id encoded by a JSONL storage
    /// ref. Daemon/Hermes session ids are useful for backend resume, but the
    /// visible macOS chat should append user turns to the local JSONL file when
    /// a row already has one.
    nonisolated static func localAppendSessionID(from storageRef: String?) -> String? {
        guard let storageRef else { return nil }
        let trimmed = storageRef.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }

        let expanded = (trimmed as NSString).expandingTildeInPath
        let url = URL(fileURLWithPath: expanded)
        guard url.pathExtension.lowercased() == "jsonl" else { return nil }

        let candidate = url.deletingPathExtension().lastPathComponent
        guard UUID(uuidString: candidate) != nil else { return nil }
        return candidate
    }

    nonisolated static func isLocalAppendSessionID(_ sessionID: String) -> Bool {
        let cleanID = sessionID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleanID.isEmpty else { return false }
        return UUID(uuidString: cleanID) != nil
    }

    /// Decides where the next user turn should be appended.
    ///
    /// Local JSONL conversations are appendable by the mac app. Daemon JSON
    /// sessions must stay daemon-backed: forking them into a new local UUID
    /// session loses the selected conversation identity and makes the sidebar
    /// look like messages are "串台".
    nonisolated static func continuationTarget(
        currentSessionID: String,
        storageRef: String?
    ) -> ContinuationTarget {
        if let localID = localAppendSessionID(from: storageRef) {
            return .local(sessionID: localID)
        }

        let cleanID = currentSessionID.trimmingCharacters(in: .whitespacesAndNewlines)
        if cleanID.isEmpty || cleanID == "default" {
            return .fresh
        }

        if isLocalAppendSessionID(cleanID) {
            return .local(sessionID: cleanID)
        }

        return .remote(sessionID: cleanID, storageRef: storageRef)
    }

    nonisolated static func appendSessionIDForLoadedSession(
        sessionID: String,
        storageRef: String?
    ) -> String {
        localAppendSessionID(from: storageRef) ?? sessionID
    }
}
