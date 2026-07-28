import SwiftUI
import Foundation

struct AutomationPaneView: View {
    @State private var tasksRefreshID = UUID()

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            header
                .padding(.horizontal, 52)
                .padding(.top, 36)
            contentArea
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private var header: some View {
        HStack(alignment: .top, spacing: 20) {
            VStack(alignment: .leading, spacing: 6) {
                Text("定时任务")
                    .font(.system(size: 24, weight: .semibold))
                    .foregroundStyle(Theme.ink)
                Text("让我按计划替你跟进需要持续关注的事情。")
                    .font(Theme.body())
                    .foregroundStyle(Theme.inkSecondary)
            }

            Spacer(minLength: 20)

            HStack(spacing: 8) {
                Button(action: {
                    startPrompt("我想创建一个定时任务，请先问我任务内容和触发时间。")
                }) {
                    Text("手动新建")
                        .font(Theme.bodyEmphasis())
                        .foregroundStyle(Theme.ink)
                        .padding(.horizontal, 16)
                        .frame(height: 32)
                        .background(
                            RoundedRectangle(cornerRadius: 8, style: .continuous)
                                .fill(Theme.surfaceHover)
                        )
                }
                .buttonStyle(.plain)

                Button(action: {
                    openChat()
                }) {
                    Label("在对话中创建", systemImage: "plus.circle")
                        .font(Theme.bodyEmphasis())
                        .foregroundStyle(.white)
                        .padding(.horizontal, 16)
                        .frame(height: 32)
                        .background(
                            RoundedRectangle(cornerRadius: 8, style: .continuous)
                                .fill(Theme.accent)
                        )
                }
                .buttonStyle(.plain)
            }
        }
    }

    private var contentArea: some View {
        VStack(alignment: .leading, spacing: 28) {
            ScheduledTasksListSection(
                refreshID: tasksRefreshID,
                onCreateInChat: {
                    openChat()
                }
            )
            .padding(.top, 38)
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .center)
        }
        .padding(.horizontal, 52)
        .padding(.bottom, 44)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private func openChat() {
        NotificationCenter.default.post(name: .fgStartHermesNewChat, object: nil)
    }

    private func startPrompt(_ prompt: String) {
        NotificationCenter.default.post(
            name: .fgStartHermesPrompt,
            object: nil,
            userInfo: ["prompt": prompt]
        )
    }
}

private struct ScheduledTasksListSection: View {
    let refreshID: UUID
    let onCreateInChat: () -> Void

    @State private var jobs: [ScheduledTaskDTO] = []
    @State private var isLoading = false
    @State private var loadError: String?
    @State private var busyJobID: String?

    private var visibleScheduledJobs: [ScheduledTaskDTO] {
        jobs.filter(Self.isUserScheduledJob)
    }

    var body: some View {
        Group {
            if isLoading && jobs.isEmpty {
                quietEmptyStateFallback
            } else if loadError != nil, jobs.isEmpty {
                quietEmptyStateFallback
            } else if visibleScheduledJobs.isEmpty {
                centeredEmptyState
            } else {
                tasksList
            }
        }
        .task(id: refreshID) {
            await loadJobs()
        }
    }

    private var quietEmptyStateFallback: some View {
        centeredEmptyState
    }

    private var centeredEmptyState: some View {
        emptyState
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .center)
    }

    private var emptyState: some View {
        VStack(spacing: 12) {
            Image(systemName: "clock")
                .font(.system(size: 20, weight: .medium))
                .foregroundStyle(Theme.inkQuat)
                .frame(width: 36, height: 36)
                .background(
                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                        .fill(Theme.surfaceHover)
                )
            Text("尚未配置定时任务。")
                .font(Theme.bodyEmphasis())
                .foregroundStyle(Theme.ink)
            Text("你可以在对话里让我创建，例如“每天早上 9 点帮我整理 AI 进展日报”。")
                .font(Theme.caption())
                .foregroundStyle(Theme.inkTertiary)
                .multilineTextAlignment(.center)
                .lineSpacing(2)
                .fixedSize(horizontal: false, vertical: true)
            Button(action: onCreateInChat) {
                Text("在对话中创建")
                    .font(Theme.caption())
                    .foregroundStyle(.white)
                    .padding(.horizontal, 18)
                    .frame(height: 34)
                    .background(
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .fill(Theme.accent)
                    )
            }
            .buttonStyle(.plain)
        }
        .frame(maxWidth: 420, alignment: .center)
        .padding(.horizontal, 18)
        .padding(.vertical, 22)
    }

    private var tasksList: some View {
        ScrollView(showsIndicators: true) {
            listShell {
                ForEach(Array(visibleScheduledJobs.enumerated()), id: \.element.id) { index, job in
                    scheduledTaskRow(job)
                    if index < visibleScheduledJobs.count - 1 {
                        Divider().opacity(0.3)
                    }
                }
            }
        }
        .frame(maxWidth: 1080, alignment: .topLeading)
    }

    private func listShell<Content: View>(@ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            content()
        }
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(Theme.field)
                .overlay(
                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                        .strokeBorder(Theme.elevatedBorder, lineWidth: 0.75)
                )
        )
    }

    private func rowShell<Content: View>(@ViewBuilder content: () -> Content) -> some View {
        HStack(alignment: .center, spacing: 10) {
            content()
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
    }

    private func scheduledTaskRow(_ job: ScheduledTaskDTO) -> some View {
        HStack(alignment: .center, spacing: 10) {
            Circle()
                .fill(statusColor(for: job))
                .frame(width: 7, height: 7)

            VStack(alignment: .leading, spacing: 4) {
                Text(job.displayName)
                    .font(Theme.body())
                    .foregroundStyle(Theme.ink)
                    .lineLimit(1)
                Text(job.detailLine)
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkTertiary)
                    .lineLimit(2)
                if let lastLine = job.lastRunLine {
                    Text(lastLine)
                        .font(Theme.tiny())
                        .foregroundStyle(job.lastStatus == "error" ? Theme.borderline : Theme.inkTertiary)
                        .lineLimit(1)
                }
            }

            Spacer(minLength: 12)

            HStack(spacing: 8) {
                Button(action: {
                    runAction(job, action: job.enabled ? "pause" : "resume")
                }) {
                    Text(job.enabled ? "关闭" : "开启")
                        .font(Theme.tiny())
                        .foregroundStyle(busyJobID == job.id ? Theme.inkTertiary.opacity(0.45) : Theme.inkSecondary)
                        .padding(.horizontal, 9)
                        .frame(height: 24)
                        .background(Capsule(style: .continuous).fill(Theme.surfaceHover))
                }
                .buttonStyle(.plain)
                .disabled(busyJobID == job.id)
                .help(job.enabled ? "关闭" : "开启")
                iconButton("trash", help: "删除", disabled: busyJobID == job.id) {
                    runAction(job, action: "delete")
                }
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
    }

    private func iconButton(
        _ systemName: String,
        help: String,
        disabled: Bool,
        action: @escaping () -> Void
    ) -> some View {
        Button(action: action) {
            Image(systemName: systemName)
                .font(.system(size: 12, weight: .semibold))
                .frame(width: 26, height: 24)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .foregroundStyle(disabled ? Theme.inkTertiary.opacity(0.45) : Theme.inkSecondary)
        .help(help)
        .disabled(disabled)
    }

    private func statusColor(for job: ScheduledTaskDTO) -> Color {
        if !job.enabled {
            return Theme.inkTertiary
        }
        if job.lastStatus == "error" {
            return Theme.borderline
        }
        return Theme.onTrack
    }

    private func reload() {
        Task { await loadJobs() }
    }

    @MainActor
    private func loadJobs() async {
        isLoading = true
        loadError = nil
        do {
            var components = URLComponents(url: ScheduledTasksAPI.jobsURL, resolvingAgainstBaseURL: false)!
            components.queryItems = [URLQueryItem(name: "include_disabled", value: "true")]
            let (data, response) = try await URLSession.shared.data(from: components.url!)
            let http = response as? HTTPURLResponse
            guard http?.statusCode == 200 else {
                loadError = Self.errorMessage(from: data, statusCode: http?.statusCode)
                isLoading = false
                return
            }
            jobs = try JSONDecoder().decode(ScheduledTasksResponse.self, from: data).jobs
            isLoading = false
        } catch {
            loadError = error.localizedDescription
            isLoading = false
        }
    }

    private func runAction(_ job: ScheduledTaskDTO, action: String) {
        guard busyJobID == nil else { return }
        busyJobID = job.id
        Task { @MainActor in
            defer { busyJobID = nil }
            do {
                var req = URLRequest(url: ScheduledTasksAPI.actionURL(jobID: job.id, action: action))
                req.httpMethod = action == "delete" ? "DELETE" : "POST"
                req.setValue(ScheduledTasksAPI.csrfValue, forHTTPHeaderField: ScheduledTasksAPI.csrfHeader)
                let (_, response) = try await URLSession.shared.data(for: req)
                let http = response as? HTTPURLResponse
                guard (200..<300).contains(http?.statusCode ?? -1) else {
                    loadError = "操作失败（HTTP \(http?.statusCode ?? -1)）"
                    return
                }
                await loadJobs()
            } catch {
                loadError = error.localizedDescription
            }
        }
    }

    private static func isUserScheduledJob(_ job: ScheduledTaskDTO) -> Bool {
        let id = job.id.lowercased()
        let name = job.name.lowercased()
        let prompt = job.prompt.lowercased()
        let kind = (job.kind ?? "").lowercased()
        if kind == "skill_invocation" { return false }
        if id.hasPrefix("fg.") || id.hasPrefix("skill_") { return false }
        let systemFragments = [
            "heartbeat", "dream", "ingest", "screen_summary",
            "memory_session_promotion", "session_promotion", "l2_write",
            "l3_write", "system_cron",
        ]
        return !systemFragments.contains { fragment in
            id.contains(fragment) || name.contains(fragment) || prompt.contains(fragment)
        }
    }

    private static func errorMessage(from data: Data, statusCode: Int?) -> String {
        let code = statusCode.map { "HTTP \($0)" } ?? "HTTP -1"
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return code
        }
        if let detail = obj["detail"] as? String { return "\(code)：\(detail)" }
        if let error = obj["error"] as? String { return "\(code)：\(error)" }
        return code
    }
}

private enum ScheduledTasksAPI {
    static let jobsURL = URL(string: "http://localhost:9711/api/jobs")!
    static let csrfHeader = "X-Requested-With"
    static let csrfValue = "trace-platform"

    static func actionURL(jobID: String, action: String) -> URL {
        if action == "delete" {
            return jobsURL.appendingPathComponent(jobID)
        }
        return jobsURL.appendingPathComponent(jobID).appendingPathComponent(action)
    }
}

private struct ScheduledTasksResponse: Decodable {
    let jobs: [ScheduledTaskDTO]
}

private struct ScheduledTaskDTO: Decodable, Identifiable, Equatable {
    let id: String
    let name: String
    let kind: String?
    let prompt: String
    let scheduleDisplay: String?
    let enabled: Bool
    let state: String?
    let nextRunAt: String?
    let lastRunAt: String?
    let lastStatus: String?
    let lastError: String?

    enum CodingKeys: String, CodingKey {
        case id
        case name
        case kind
        case prompt
        case scheduleDisplay = "schedule_display"
        case enabled
        case state
        case nextRunAt = "next_run_at"
        case lastRunAt = "last_run_at"
        case lastStatus = "last_status"
        case lastError = "last_error"
    }

    var displayName: String {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? "未命名定时任务" : trimmed
    }

    var detailLine: String {
        if let schedule = friendlyScheduleLine {
            return schedule
        }
        if let next = Self.formatTaskTime(nextRunAt) {
            return "下次 \(next)"
        }
        return enabled ? "已启用" : "已暂停"
    }

    var lastRunLine: String? {
        let status = lastStatus?.trimmingCharacters(in: .whitespacesAndNewlines)
        let error = lastError?.trimmingCharacters(in: .whitespacesAndNewlines)
        if status == "error", let error, !error.isEmpty {
            return "上次失败 · \(Self.shortError(error))"
        }
        if let runAt = Self.formatTaskTime(lastRunAt), let status, !status.isEmpty {
            return "上次\(Self.formatTaskStatus(status)) · \(runAt)"
        }
        return nil
    }

    private var friendlyScheduleLine: String? {
        if let schedule = scheduleDisplay?.trimmingCharacters(in: .whitespacesAndNewlines),
           !schedule.isEmpty {
            if let onceDate = schedule.dropPrefix("once at ") {
                return "一次性 · \(Self.formatLooseTaskTime(String(onceDate)) ?? String(onceDate))"
            }
            if schedule == "0 9 * * *" {
                return "每天 09:00"
            }
            if let daily = Self.dailyCronTime(schedule) {
                return "每天 \(daily)"
            }
            if let weekly = Self.weeklyCronTime(schedule) {
                return weekly
            }
            if let next = Self.formatTaskTime(nextRunAt) {
                return "下次 \(next)"
            }
            return "按计划运行"
        }
        return nil
    }

    private static func formatTaskStatus(_ status: String) -> String {
        switch status.lowercased() {
        case "ok", "success", "completed":
            return "成功"
        case "error", "failed":
            return "失败"
        default:
            return status
        }
    }

    private static func formatTaskTime(_ raw: String?) -> String? {
        guard let raw = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else {
            return nil
        }
        if let date = isoDate(raw) {
            return shortDateFormatter.string(from: date)
        }
        return formatLooseTaskTime(raw)
    }

    private static func formatLooseTaskTime(_ raw: String) -> String? {
        for formatter in looseDateFormatters {
            if let date = formatter.date(from: raw) {
                return shortDateFormatter.string(from: date)
            }
        }
        return nil
    }

    private static func isoDate(_ raw: String) -> Date? {
        if let date = isoWithFractional.date(from: raw) {
            return date
        }
        return isoBasic.date(from: raw)
    }

    private static func dailyCronTime(_ schedule: String) -> String? {
        let parts = schedule.split(separator: " ")
        guard parts.count >= 5,
              let minute = Int(parts[0]),
              let hour = Int(parts[1]),
              parts[2] == "*",
              parts[3] == "*",
              parts[4] == "*" else {
            return nil
        }
        return String(format: "%02d:%02d", hour, minute)
    }

    private static func weeklyCronTime(_ schedule: String) -> String? {
        let parts = schedule.split(separator: " ")
        guard parts.count >= 5,
              let minute = Int(parts[0]),
              let hour = Int(parts[1]),
              parts[2] == "*",
              parts[3] == "*",
              let day = Int(parts[4]) else {
            return nil
        }
        let weekday: String
        switch day {
        case 0, 7:
            weekday = "日"
        case 1:
            weekday = "一"
        case 2:
            weekday = "二"
        case 3:
            weekday = "三"
        case 4:
            weekday = "四"
        case 5:
            weekday = "五"
        case 6:
            weekday = "六"
        default:
            return nil
        }
        let time = String(format: "%02d:%02d", hour, minute)
        return "每周\(weekday) \(time)"
    }

    private static func shortError(_ error: String) -> String {
        let trimmed = error.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.count <= 80 {
            return trimmed
        }
        return String(trimmed.prefix(77)) + "..."
    }

    private static let isoWithFractional: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()

    private static let isoBasic: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter
    }()

    private static let shortDateFormatter: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "zh_CN")
        formatter.dateFormat = "MM-dd HH:mm"
        return formatter
    }()

    private static let looseDateFormatters: [DateFormatter] = {
        let patterns = [
            "yyyy-MM-dd HH:mm",
            "yyyy-MM-dd HH:mm:ss",
        ]
        return patterns.map { pattern in
            let formatter = DateFormatter()
            formatter.locale = Locale(identifier: "en_US_POSIX")
            formatter.dateFormat = pattern
            return formatter
        }
    }()
}

private extension String {
    func dropPrefix(_ prefix: String) -> Substring? {
        hasPrefix(prefix) ? dropFirst(prefix.count) : nil
    }
}
