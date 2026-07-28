import Foundation
import Combine

// ============================================================
// KAIROS proactive notify — Swift-side data model + registry
// ============================================================
//
// The hermes daemon's TriggerRunner emits a `notify_active` stdio
// event each time KAIROS decides to surface a candidate message to
// the user. The mac-app surfaces this as:
//
//   1. UN notification (DriftNotifier.notifyKAIROS) with action buttons
//      OPEN_CHAT / LATER / DISMISS.
//   2. On OPEN_CHAT: switch the sidebar to the Hermes tab and inject the
//      candidate message into HermesChatModel as a synthetic assistant
//      turn ("🌙 KAIROS — <message>"). The user can then respond
//      naturally and the main hermes session takes over.
//
// Wiring (decoupled via NotificationCenter so HermesBackend, DriftNotifier,
// AppDelegate, HermesChatPaneView don't import each other):
//
//     HermesBackend.handleEvent("notify_active")
//        ↓ post(.fgKAIROSPing, userInfo: payload)
//        ↓
//     AppDelegate observer
//        ↓ DriftNotifier.notifyKAIROS(...)            // shows UN banner
//        ↓
//     User clicks OPEN_CHAT
//        ↓ DriftNotifier delegate post(.fgKAIROSOpenChat, userInfo: payload)
//        ↓
//     AppDelegate observer
//        ↓ KAIROSPipe.shared.inject(payload)          // queue or deliver
//        ↓ post(.fgSwitchSidebarTab, userInfo: ["tab": .hermes])
//        ↓
//     HermesChatPaneView observes pipe / appears → model.injectKAIROS(...)
//
// Why a pipe (not a direct method call):
//   - The HermesChatModel may not be mounted when KAIROS fires (user hasn't
//     opened the Hermes tab yet). The pipe queues pending injections and
//     drains them on the next register() call.
//   - HermesChatPaneView uses @StateObject which scopes the model to the
//     view lifecycle; we can't keep a strong ref outside.
//
// MARK: - Notification names

extension Notification.Name {
    /// Fired by HermesBackend when the daemon emits a `notify_active` stdio
    /// event. userInfo carries `KAIROSNotifyPayload.userInfo` keys.
    static let fgKAIROSPing = Notification.Name("fg.kairos.ping")

    /// Fired by DriftNotifier when the user clicks the OPEN_CHAT action on
    /// a KAIROS UN notification. userInfo carries the same payload as
    /// `fgKAIROSPing` (re-derived from UNNotification.request.content.userInfo).
    static let fgKAIROSOpenChat = Notification.Name("fg.kairos.openChat")

    /// Fired when something wants the sidebar to switch to a different tab
    /// programmatically. userInfo: `["tab": <SidebarTab.rawValue: String>]`
    /// (we ship the raw value since NSDictionary carries Foundation types
    /// cleanly across thread/observer boundaries; AppShellView decodes
    /// back to a SidebarTab via `SidebarTab(rawValue:)`).
    static let fgSwitchSidebarTab = Notification.Name("fg.sidebar.switchTab")

    /// Fired by HermesBackend when the daemon emits a `session_updated`
    /// stdio event (a row in agent_sessions was created or a turn was
    /// appended). SessionListView subscribes and re-runs its query against
    /// AgentSessionAdapter to refresh the sidebar.
    /// userInfo: `["session_id": String, "session_type": String, "turn_count": Int]`
    static let fgAgentSessionUpdated = Notification.Name("fg.agent.sessionUpdated")

    /// Fired by SessionListView (or AppDelegate after a KAIROS notification
    /// click) to ask the Hermes pane to switch to a specific session_id.
    /// userInfo: `["session_id": String]`
    static let fgOpenAgentSession = Notification.Name("fg.agent.openSession")

    /// Fired by the app sidebar's conversation list when the user starts a
    /// fresh Hermes conversation from the left rail.
    static let fgStartHermesNewChat = Notification.Name("fg.agent.startNewChat")

    /// Fired by Home/Today when the user submits the bottom input. The shell
    /// switches to the chat workspace, opens a fresh Hermes session, and sends
    /// the prompt as the first user turn only after this explicit submit.
    /// userInfo: `["prompt": String]`
    static let fgStartHermesPrompt = Notification.Name("fg.agent.startPrompt")

    /// Source-agnostic trigger event. Fired by HermesBackend when
    /// the daemon emits a `trigger_result` envelope (any source: screen /
    /// feishu / notion / slack / ...) OR a cron `service_notice` carrying
    /// a SessionStore session_id. DriftNotifier delivers a UN notification
    /// branded by source; tapping it routes through `fgOpenAgentSession`
    /// with the SessionStore-allocated session_id, which the chat model
    /// uses as `resume_session_id` on the next chat envelope to continue
    /// the cron- / trigger-spawned session via SessionStore.switch_session.
    /// userInfo:
    /// ``["source": String, "rule_id": String, "decision": String,
    ///   "surface_type": String, "session_id": String,
    ///   "final_response": String]``
    ///
    /// Source=screen rules flow through this generic name with
    /// ``source: "screen"``. See ARCHITECTURE.md.
    static let fgTriggerFired = Notification.Name("fg.trigger.fired")
}

// MARK: - Payload

/// Mac-side mirror of the daemon's `notify_active` event. Carried via
/// NotificationCenter userInfo (so it has to be NSDictionary-compatible —
/// hence `userInfo: [String: Any]` round-trips).
struct KAIROSNotifyPayload {
    let reflectionID: String?
    let message: String
    let triggerType: String?         // commitment_due / state_change / importance_accum / pattern_match / external_event
    let urgency: String?             // low / normal / high; free-form runtime value
    let relatedCommitment: String?
    let receivedAt: Date
    /// Agent session row id for this KAIROS evaluation. mac-app's
    /// SessionList uses this to deep-link to the specific session row in
    /// the sidebar when the user clicks OPEN_CHAT.
    let kairosSessionID: String?

    var userInfo: [String: Any] {
        var d: [String: Any] = [
            "message": message,
            "received_at": receivedAt.timeIntervalSince1970,
        ]
        if let v = reflectionID { d["reflection_id"] = v }
        if let v = triggerType { d["trigger_type"] = v }
        if let v = urgency { d["urgency"] = v }
        if let v = relatedCommitment { d["related_commitment"] = v }
        if let v = kairosSessionID { d["kairos_session_id"] = v }
        return d
    }

    static func fromUserInfo(_ info: [AnyHashable: Any]?) -> KAIROSNotifyPayload? {
        guard let info = info else { return nil }
        guard let message = info["message"] as? String, !message.isEmpty else { return nil }
        let ts = info["received_at"] as? TimeInterval
        return KAIROSNotifyPayload(
            reflectionID: info["reflection_id"] as? String,
            message: message,
            triggerType: info["trigger_type"] as? String,
            urgency: info["urgency"] as? String,
            relatedCommitment: info["related_commitment"] as? String,
            receivedAt: ts.map { Date(timeIntervalSince1970: $0) } ?? Date(),
            kairosSessionID: info["kairos_session_id"] as? String
        )
    }
}

// MARK: - Pipe (model registry + pending injection queue)

/// MainActor-isolated registry that bridges KAIROS payloads to whichever
/// HermesChatModel is currently mounted (if any).
///
/// Thread-safety: every read/write happens on the main actor. The pipe is
/// invoked from AppDelegate observers (main thread) and from
/// HermesChatPaneView's `.onAppear` / `.onDisappear` (also main).
@MainActor
final class KAIROSPipe {

    static let shared = KAIROSPipe()

    private weak var model: HermesChatModel?

    /// Payloads that arrived while no model was registered. FIFO; drained on
    /// the next `register()` call. Capped at 10 to avoid unbounded growth
    /// if the user just never opens the pane.
    private var pendingInjections: [KAIROSNotifyPayload] = []
    private static let maxPending = 10

    private init() {}

    // MARK: Producer side (AppDelegate / DriftNotifier callback)

    /// Inject a KAIROS payload into the chat. If the model is mounted now,
    /// the message appears immediately as a synthetic assistant turn. Else
    /// it is queued and replayed when the pane next appears.
    func inject(_ payload: KAIROSNotifyPayload) {
        if let model = model {
            model.injectKAIROS(payload: payload)
        } else {
            pendingInjections.append(payload)
            if pendingInjections.count > Self.maxPending {
                let drop = pendingInjections.count - Self.maxPending
                pendingInjections.removeFirst(drop)
            }
        }
    }

    // MARK: Consumer side (HermesChatPaneView lifecycle)

    /// Called by HermesChatPaneView in `.onAppear`. Drains any pending
    /// injections that arrived while the pane was offscreen.
    func register(model: HermesChatModel) {
        self.model = model
        let drained = pendingInjections
        pendingInjections.removeAll()
        for payload in drained {
            model.injectKAIROS(payload: payload)
        }
    }

    /// Called by HermesChatPaneView in `.onDisappear`. New injections are
    /// queued until the next register().
    func deregister(model: HermesChatModel) {
        // Only clear if we're deregistering the same model we have. The
        // pane can disappear+reappear with a fresh @StateObject in some
        // navigation paths; we don't want to clobber a register() that
        // happened in between.
        if self.model === model {
            self.model = nil
        }
    }

    // MARK: Diagnostics

    /// For debugging — total payloads currently queued.
    var pendingCount: Int { pendingInjections.count }

    /// True iff a HermesChatModel is currently mounted and reachable.
    var isModelLive: Bool { model != nil }
}
