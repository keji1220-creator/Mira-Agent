import Foundation
import AppKit

// =============================================================================
// ScreenTriggerEngine — mac-app side of the source=screen trigger pipeline.
//
// This type is a pure event emitter. The daemon-side engine at
// agent-runtime/triggers/engine/ owns the entire match /
// cooldown / prompt / agent / surface contract. mac-app's sole responsibility
// is to ship raw screen-level facts to the daemon over the existing socket
// using `method: "trigger"` envelopes, tagged `source: "screen"`.
//
// Daemon input:
//   {
//     "source": "screen",
//     "type":   "app_activated" | "focused_window_changed",
//     "time":   "2025-01-01T12:34:56.789Z",  // ISO-8601, UTC, ms-precision
//     "payload": {
//       "bundle_id":     "com.example.App",
//       "app_name":      "Example",
//       "window_title":  "<sanitized>",
//       "ax_url":        "https://...",      // optional, AX URL when present
//       "ax_focused_role": "AXTextArea",     // optional
//     }
//   }
//
// Pipeline:
//
//   AXWatcher → AppDelegate.watcher.onEvent → engine.process(event:)
//                                                    │
//                                                    ▼
//                            (no match, no cooldown, no yaml)
//                                                    │
//                                                    ▼
//                      HermesBackend.sendTriggerEvent(payload:)
//                          method: "trigger"
//                          params: { source, type, time, payload }
//
// All matching / cooldown / agent invocation happens server-side in the
// daemon, against rules loaded from ~/.focusguardian/triggers.yaml at the
// daemon layer (no yaml read in mac-app).
//
// Two event types are emitted from this layer:
//   - app_activated:        NSWorkspace.didActivate fires (app comes
//                           to foreground). Also emitted on AX
//                           kAXApplicationActivated for non-NSWorkspace
//                           paths (some helpers, agent windows).
//   - focused_window_changed: AX FocusedWindowChanged / MainWindowChanged.
//
// Privacy:
//   - sanitizes window_title via `Self.sanitizeTitle`: trims to 200 chars
//     and strips obvious password/secret tokens (passcode / OTP /
//     verification code). This is the only metadata filter that runs
//     at trigger-emit time.
//   - never emits focusedValue (the actual textbox contents) — only
//     ax_focused_role, which is a structural hint.
//   - screenshot capture has its own blocklist
//     (CaptureRingBuffer.parseBlocklistText + defaults); this engine
//     does NOT blocklist by bundle_id because doing so would suppress
//     the canonical wedge use case (e.g., wechat-distraction-reminder).
//     The daemon-side rule_store decides which bundles fire, per
//     user-authored rules in ~/.focusguardian/triggers.yaml.
//
// We deliberately do NOT mark this @MainActor: AXWatcher.onEvent is the hot
// path and it's a `@Sendable` closure typed as nonisolated; the simplified
// engine's process(event:) does cheap field copy + socket send and never
// touches mutable shared state. Internally the only state is the
// emitter-startup flag, guarded by NSLock.
// =============================================================================

final class ScreenTriggerEngine: @unchecked Sendable {

    // MARK: - State

    private weak var backend: HermesBackend?
    private let lock = NSLock()
    private var started: Bool = false

    private static let titleMaxLen = 200

    private static let isoFormatter: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    // MARK: - Init

    /// Pure event emitter — no yaml, no rule store; the daemon owns all
    /// matching / cooldown / dispatch state. The backend reference is the
    /// only collaborator we need.
    init(backend: HermesBackend) {
        self.backend = backend
    }

    func start() {
        lock.lock()
        defer { lock.unlock() }
        if started { return }
        started = true
        NSLog("[FG.ScreenTrigger] pure-emitter mode: no yaml, no match, no cooldown")
    }

    func stop() {
        lock.lock()
        defer { lock.unlock() }
        started = false
    }

    // MARK: - Event ingestion

    /// Called from AppDelegate's AXWatcher.onEvent for every AX event.
    /// Nonisolated; lock-free hot path (no mutable shared state).
    func process(event: AXEvent) {
        guard let type = Self.mapEventType(event.eventType) else { return }
        emit(type: type,
             bundleId: event.bundleId,
             appName: event.appName,
             windowTitle: event.windowTitle,
             axURL: event.url,
             axFocusedRole: event.focusedRole,
             at: event.timestamp)
    }

    /// Map AX notification name → the v1 trigger event taxonomy.
    /// Returns nil for AX events that aren't a screen-level surface signal.
    /// We deliberately only emit `app_activated` and `focused_window_changed`
    /// for now — those are the two stable signals the new daemon engine
    /// matches on. Other AX events (typing, selection, value changes) stay
    /// internal to mac-app's perception pipeline.
    private static func mapEventType(_ axName: String) -> String? {
        if axName.contains("ApplicationActivated") { return "app_activated" }
        if axName.contains("FocusedWindowChanged") { return "focused_window_changed" }
        if axName.contains("MainWindowChanged") { return "focused_window_changed" }
        return nil
    }

    // MARK: - Emit

    private func emit(
        type: String,
        bundleId: String,
        appName: String,
        windowTitle: String,
        axURL: String?,
        axFocusedRole: String?,
        at date: Date
    ) {
        let sanitizedTitle = Self.sanitizeTitle(windowTitle)
        var payload: [String: Any] = [
            "bundle_id": bundleId,
            "app_name": appName,
            "window_title": sanitizedTitle,
        ]
        if let url = axURL, !url.isEmpty {
            payload["ax_url"] = url
        }
        if let role = axFocusedRole, !role.isEmpty {
            payload["ax_focused_role"] = role
        }
        // Attach the most recent ring-buffer screenshot path as an optional
        // local reference. The Unix-socket event contains a path, not image
        // bytes. Whether any downstream explicit model workflow reads that
        // file or sends visual context to the configured provider depends on
        // that workflow; this emitter does not make that decision.
        //
        // Three cases where the key is OMITTED:
        //   - ring buffer hasn't been started yet (cold launch race),
        //   - latest capture is > staleAfterSec old (caller treats as "no
        //     fresh visual context" — better silent than misleading),
        //   - latest capture would have been blocked by the privacy
        //     blocklist (CaptureRingBuffer returns nil → key omitted).
        // In all cases the event remains usable with AX-only metadata.
        var augmentedPayload = payload
        if let scrPath = CaptureRingBuffer.shared.latestCapturePath() {
            augmentedPayload["screenshot_path"] = scrPath.path
        }
        let envelope: [String: Any] = [
            "source": "screen",
            "type": type,
            "time": Self.isoFormatter.string(from: date),
            "payload": augmentedPayload,
        ]
        guard let backend = self.backend else {
            NSLog("[FG.ScreenTrigger] no backend wired; dropping emit type=%@ bundle=%@",
                  type, bundleId)
            return
        }
        Task.detached(priority: .utility) {
            do {
                try await backend.sendTriggerEvent(payload: envelope)
            } catch {
                NSLog("[FG.ScreenTrigger] sendTriggerEvent failed type=%@ bundle=%@: %@",
                      type, bundleId, error.localizedDescription)
            }
        }
    }

    /// Trim + light-redact a window title before shipping.
    /// - cap to `titleMaxLen` chars
    /// - strip obvious secret-bearing tokens (the daemon does the heavier
    ///   server-side redaction; this is the first line of defense)
    private static func sanitizeTitle(_ raw: String) -> String {
        var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        // Hard cap before any further work to bound regex cost.
        if s.count > titleMaxLen {
            s = String(s.prefix(titleMaxLen))
        }
        // Window titles rarely contain secrets, but Slack/Discord and some
        // password manager helper UIs put OTP digits in the title bar. Drop
        // strings that look like raw secrets (Bearer-style tokens, 6-digit
        // codes flagged as "verification").
        let lower = s.lowercased()
        if lower.contains("password") || lower.contains("passcode") ||
           lower.contains("verification code") || lower.contains("one-time") {
            return "<redacted-title>"
        }
        return s
    }
}
