import Foundation
import UserNotifications

final class DriftNotifier: NSObject, UNUserNotificationCenterDelegate {
    func requestAuthorization() {
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge]) { _, _ in }
    }

    // MARK: - KAIROS proactive notification

    /// Surface a KAIROS proactive message to the user via UN notification
    /// with action buttons:
    ///   - OPEN_CHAT: switch to Hermes pane and inject the message as a
    ///     synthetic assistant turn (the user can then respond naturally)
    ///   - LATER: snooze (handled silently for now; future: re-fire after N min)
    ///   - DISMISS: discard
    ///
    /// The full payload is round-tripped through `userInfo` so the action
    /// handler below can rebuild a `KAIROSNotifyPayload` and post
    /// `.fgKAIROSOpenChat` to the rest of the app.
    func notifyKAIROS(payload: KAIROSNotifyPayload) {
        let content = UNMutableNotificationContent()
        content.title = kairosTitle(for: payload)
        if let trigger = payload.triggerType, !trigger.isEmpty {
            content.subtitle = kairosSubtitle(for: trigger, urgency: payload.urgency)
        }
        // Body shows the actual KAIROS message — first 240 chars (UN truncates
        // long bodies anyway). Multi-line is fine; UN renders \n.
        let body = payload.message.count > 240
            ? String(payload.message.prefix(240)) + "…"
            : payload.message
        content.body = body
        content.sound = kairosSound(for: payload.urgency)
        content.categoryIdentifier = "FG_KAIROS"
        // Round-trip the full payload so the action handler can rebuild it.
        // Notification.userInfo is [AnyHashable: Any] — payload.userInfo is
        // already that shape (string keys, JSON-friendly values).
        content.userInfo = payload.userInfo

        let req = UNNotificationRequest(
            identifier: payload.reflectionID ?? UUID().uuidString,
            content: content,
            trigger: UNTimeIntervalNotificationTrigger(timeInterval: 0.5, repeats: false)
        )

        let openChat = UNNotificationAction(
            identifier: "OPEN_CHAT",
            title: "打开对话",
            options: [.foreground]
        )
        let later = UNNotificationAction(
            identifier: "LATER",
            title: "稍后",
            options: []
        )
        let dismiss = UNNotificationAction(
            identifier: "DISMISS",
            title: "忽略",
            options: [.destructive]
        )
        // .customDismissAction lets us also catch the X / system-dismiss as
        // an explicit signal (vs. the user just letting the banner fade).
        let cat = UNNotificationCategory(
            identifier: "FG_KAIROS",
            actions: [openChat, later, dismiss],
            intentIdentifiers: [],
            options: [.customDismissAction]
        )
        registerAllCategories(extra: [cat])
        UNUserNotificationCenter.current().add(req) { err in
            if let err = err {
                Log.e(Log.session, "DriftNotifier.notifyKAIROS UN add failed: \(err)")
            }
        }
    }

    private func kairosTitle(for payload: KAIROSNotifyPayload) -> String {
        // Use a distinctive emoji + label so the user can tell at a glance
        // this is a proactive ping, not a drift nudge.
        let urgencyDot = (payload.urgency?.lowercased() == "high") ? "🔴 " : ""
        return "\(urgencyDot)🌙 KAIROS"
    }

    private func kairosSubtitle(for trigger: String, urgency: String?) -> String {
        let triggerCN: String
        switch trigger {
        case "commitment_due":     triggerCN = "承诺到期"
        case "state_change":       triggerCN = "状态切换"
        case "importance_accum":   triggerCN = "信息累积"
        case "pattern_match":      triggerCN = "模式触发"
        case "external_event":     triggerCN = "外部事件"
        default:                   triggerCN = trigger
        }
        if let urg = urgency, !urg.isEmpty {
            return "\(triggerCN) · \(urg)"
        }
        return triggerCN
    }

    private func kairosSound(for urgency: String?) -> UNNotificationSound {
        // High-urgency gets a distinct sound. Low/normal stays default —
        // proactive pings should not feel alarmist most of the time.
        if (urgency?.lowercased() ?? "") == "high" {
            return .defaultCritical
        }
        return .default
    }

    // MARK: - Generic trigger / cron notification
    //
    // All trigger sources — screen, feishu, notion, slack, cron — flow
    // through ``notifyTriggerResult`` below, which brands the banner by
    // source and uses the unified ``FG_TRIGGER`` category.

    /// Source-agnostic notification surface. Fired for any non-screen
    /// trigger (feishu / notion / slack / memory / ...) AND for cron
    /// deliveries that carry a SessionStore session_id. The tap action
    /// posts `fgOpenAgentSession` with the session_id; the chat model
    /// treats that as the user wanting to RESUME that conversation, and
    /// stages it as `resume_session_id` on the next chat envelope. The
    /// daemon then calls `SessionStore.switch_session` so the mac-app's
    /// session key re-keys onto the cron-/trigger-spawned conversation.
    ///
    /// `source` drives the notification title + icon. `eventType` is the
    /// producer-stamped discriminator retained in notification metadata.
    /// Pass an empty string when no event type is available.
    func notifyTriggerResult(
        source: String,
        ruleID: String,
        body: String,
        sessionID: String,
        eventType: String = ""
    ) {
        guard !body.isEmpty else { return }
        guard !sessionID.isEmpty else {
            // No session_id to resume into → nothing to deep-link. Drop
            // silently rather than show a notification that does nothing
            // on tap.
            Log.i(Log.session, "DriftNotifier.notifyTriggerResult: dropped (no session_id) source=\(source) rule=\(ruleID)")
            return
        }
        let title: String
        let subtitle: String
        switch source.lowercased() {
        case "feishu":  title = "📨 飞书触发"
        case "cron":    title = "⏰ 定时任务"
        case "screen":  title = "📺 屏幕触发"
        case "notion":  title = "🗂 Notion 触发"
        case "slack":   title = "💬 Slack 触发"
        default:        title = "🔔 触发"
        }
        subtitle = ruleID
        let content = UNMutableNotificationContent()
        content.title = title
        content.subtitle = subtitle
        content.body = body.count > 240 ? String(body.prefix(240)) + "…" : body
        content.sound = .default
        content.categoryIdentifier = "FG_TRIGGER"
        content.userInfo = [
            "rule_id": ruleID,
            "source": source,
            "session_id": sessionID,
            "event_type": eventType,
        ]

        let req = UNNotificationRequest(
            identifier: sessionID,  // unique per session — UN dedups under same id
            content: content,
            trigger: UNTimeIntervalNotificationTrigger(timeInterval: 0.5, repeats: false)
        )
        let openSession = UNNotificationAction(
            identifier: "OPEN_SESSION",
            title: "继续对话",
            options: [.foreground]
        )
        let dismiss = UNNotificationAction(
            identifier: "DISMISS",
            title: "忽略",
            options: [.destructive]
        )
        let cat = UNNotificationCategory(
            identifier: "FG_TRIGGER",
            actions: [openSession, dismiss],
            intentIdentifiers: [],
            options: [.customDismissAction]
        )
        registerAllCategories(extra: [cat])
        UNUserNotificationCenter.current().add(req) { err in
            if let err = err {
                Log.e(Log.session, "DriftNotifier.notifyTriggerResult UN add failed: \(err)")
            }
        }
    }

    /// Register all categories the app uses in one go. UN's
    /// setNotificationCategories REPLACES the whole set, so we always
    /// re-register the union to avoid clobbering existing categories.
    private func registerAllCategories(extra: [UNNotificationCategory]) {
        UNUserNotificationCenter.current().getNotificationCategories { existing in
            // Merge by identifier — the new one wins (latest action set).
            var byID: [String: UNNotificationCategory] = [:]
            for c in existing { byID[c.identifier] = c }
            for c in extra { byID[c.identifier] = c }
            UNUserNotificationCenter.current().setNotificationCategories(Set(byID.values))
        }
    }

    // MARK: - UNUserNotificationCenterDelegate

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .sound])
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        defer { completionHandler() }
        let category = response.notification.request.content.categoryIdentifier
        let userInfo = response.notification.request.content.userInfo

        if category == "FG_KAIROS" {
            guard let payload = KAIROSNotifyPayload.fromUserInfo(userInfo) else {
                Log.e(Log.session, "DriftNotifier.didReceive FG_KAIROS payload missing/empty")
                return
            }
            switch response.actionIdentifier {
            case "OPEN_CHAT", UNNotificationDefaultActionIdentifier:
                NotificationCenter.default.post(
                    name: .fgKAIROSOpenChat,
                    object: nil,
                    userInfo: payload.userInfo
                )
            case "LATER":
                Log.i(Log.session, "KAIROS notification snoozed (LATER): \(payload.message.prefix(60))")
            case "DISMISS", UNNotificationDismissActionIdentifier:
                Log.i(Log.session, "KAIROS notification dismissed: \(payload.message.prefix(60))")
            default:
                Log.i(Log.session, "KAIROS notification unknown action: \(response.actionIdentifier)")
            }
            return
        }

        // Generic source-agnostic trigger notification. All
        // sources share the same tap → open → resume flow; userInfo
        // carries `source` and `event_type` for context and telemetry.
        if category == "FG_TRIGGER" {
            let sessionID = userInfo["session_id"] as? String ?? ""
            let source = userInfo["source"] as? String ?? ""
            let eventType = userInfo["event_type"] as? String ?? ""
            switch response.actionIdentifier {
            case "OPEN_SESSION", UNNotificationDefaultActionIdentifier:
                guard !sessionID.isEmpty else { return }
                NotificationCenter.default.post(
                    name: .fgOpenAgentSession,
                    object: nil,
                    userInfo: [
                        "session_id": sessionID,
                        "resume": true,
                        "source": source,
                        "event_type": eventType,
                    ]
                )
            case "DISMISS", UNNotificationDismissActionIdentifier:
                Log.i(Log.session, "trigger notification dismissed: source=\(source) event=\(eventType) rule=\(userInfo["rule_id"] ?? "")")
            default:
                Log.i(Log.session, "trigger notification unknown action: \(response.actionIdentifier)")
            }
            return
        }
    }
}
