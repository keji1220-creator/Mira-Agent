import Foundation

enum SessionVisibilityPolicy {
    private static let internalKinds: Set<String> = [
        "memory_ingest",
        "session_promotion",
        "screen_summary",
        "hourly_dream",
        "daily_dream",
        "dream_hourly",
        "dream_daily",
        "l2",
        "l2_write",
        "l3",
        "l3_write",
        "system_cron",
        "system_cron_ingest",
        "connector_ingest",
        "skill_notion_ingest",
        "skill_obsidian_ingest",
    ]
    private static let visibleKinds: Set<String> = [
        "chat",
        "chat_voice",
        "hotkey_voice",
        "user_cron",
        "user_trigger",
        "trigger",
    ]

    static func isNoopOrSuppressedOutcome(_ outcome: String?) -> Bool {
        let normalizedOutcome = normalized(outcome)
        return normalizedOutcome == "heartbeat_ok"
            || normalizedOutcome == "[silent]"
            || normalizedOutcome == "suppressed"
            || normalizedOutcome == "silent"
            || normalizedOutcome == "prompt_only"
            || normalizedOutcome == "failed"
            || normalizedOutcome == "error"
    }

    static func isVisible(
        explicitVisibility: String?,
        sessionKind: String?,
        sessionType: String?,
        outcome: String?
    ) -> Bool {
        if normalized(explicitVisibility) == "hidden" {
            return false
        }

        let kind = normalized(sessionKind)
        let type = normalized(sessionType)
        let role = canonicalRole(kind: kind, type: type)
        if internalKinds.contains(kind) || internalKinds.contains(type) || internalKinds.contains(role) {
            return false
        }
        if role == "heartbeat" {
            if isNoopOrSuppressedOutcome(outcome) {
                return false
            }
            return true
        }
        return visibleKinds.contains(role)
    }

    private static func canonicalRole(kind: String, type: String) -> String {
        if !kind.isEmpty { return kind }
        switch type {
        case "macapp_chat", "claude_dialog":
            return "chat"
        case "claude_voice":
            return "hotkey_voice"
        case "cron.fg_heartbeat":
            return "heartbeat"
        case "cron.fg_dream_hourly":
            return "hourly_dream"
        case "cron.fg_dream_daily":
            return "daily_dream"
        default:
            if type.hasPrefix("cron.") {
                let job = String(type.dropFirst("cron.".count))
                if internalKinds.contains(job) { return job }
                if job.hasPrefix("fg.") { return "system_cron" }
                if isLegacyConnectorIngestJob(job) { return "connector_ingest" }
                if isSystemIngestJob(job) { return "system_cron_ingest" }
                return "user_cron"
            }
            return type
        }
    }

    private static func isLegacyConnectorIngestJob(_ job: String) -> Bool {
        let normalizedJob = normalized(job)
        return normalizedJob.hasPrefix("skill_notion")
            || normalizedJob.hasPrefix("skill_skill_notion")
            || normalizedJob.hasPrefix("skill_obsidian")
            || normalizedJob.hasPrefix("skill_skill_obsidian")
            || normalizedJob.hasPrefix("skill_feishu")
            || normalizedJob.hasPrefix("skill_skill_feishu")
            || normalizedJob.hasPrefix("skill_macos_pim")
            || normalizedJob.hasPrefix("skill_skill_macos_pim")
            || normalizedJob.hasPrefix("skill_screen")
            || normalizedJob.hasPrefix("skill_skill_screen")
            || normalizedJob.hasPrefix("skill_memory")
            || normalizedJob.hasPrefix("skill_skill_memory")
            || normalizedJob.contains("_notion_ingest")
            || normalizedJob.contains("_obsidian_ingest")
            || normalizedJob.contains("_feishu_ingest")
            || normalizedJob.contains("_macos_pim_ingest")
            || normalizedJob.contains("_screen_ingest")
            || normalizedJob.contains("_memory_ingest")
            || normalizedJob.contains("pull_pages")
            || normalizedJob.contains("pull_vault")
    }

    private static func isSystemIngestJob(_ job: String) -> Bool {
        let normalizedJob = normalized(job)
        return normalizedJob.hasPrefix("macos_pim_ingest")
            || normalizedJob.hasPrefix("feishu_ingest")
            || normalizedJob.hasPrefix("screen_ingest")
            || normalizedJob.hasPrefix("memory_session")
            || normalizedJob.contains("_session_promotion")
            || normalizedJob.contains("_summary")
            || normalizedJob.contains("_dream")
            || normalizedJob.contains("heartbeat")
    }

    private static func normalized(_ value: String?) -> String {
        (value ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
    }
}
