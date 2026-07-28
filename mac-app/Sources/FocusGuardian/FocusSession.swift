import Foundation
import Combine

final class FocusSession: ObservableObject {
    /// Joined form (newline separated) — what goes into DB rows and agent prompts.
    /// Keep this as a single string so existing capture/agent/timeline pipelines
    /// don't have to change shape.
    @Published var goal: String?
    /// Multi-goal list. UI works on this; `goal` is derived as joined form.
    @Published var goals: [String] = []
    @Published var isRunning: Bool = false
    @Published private(set) var sessionStart: Date?

    var onStateChange: (() -> Void)?

    func start(goals: [String]) {
        let cleaned = goals
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        guard !cleaned.isEmpty else { return }
        self.goals = cleaned
        self.goal = cleaned.joined(separator: "\n")
        self.isRunning = true
        self.sessionStart = Date()
        onStateChange?()
    }

    /// Restore in-memory state from a still-active session row in the DB.
    func resumeFromDB(goal: String, startTs: Date) {
        // Split the stored goal blob back into separate goal lines so the UI
        // can render them as chips. DB only knows the joined form.
        let lines = goal
            .split(separator: "\n", omittingEmptySubsequences: true)
            .map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        self.goals = lines.isEmpty ? [goal] : lines
        self.goal = self.goals.joined(separator: "\n")
        self.isRunning = true
        self.sessionStart = startTs
        onStateChange?()
    }

    func stop() {
        self.isRunning = false
        onStateChange?()
    }
}
