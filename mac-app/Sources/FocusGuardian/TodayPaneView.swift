import SwiftUI
import Foundation
import AppKit

struct TodayPaneView: View {
    @State private var actions: [TodayActionDTO] = []
    @State private var hiddenIDs: Set<String> = []
    @State private var isLoading = false
    @State private var loadError: String?
    @State private var draft = ""
    @State private var composerNotice: String?
    @State private var pendingAttachments: [HomePendingAttachment] = []

    private var visibleActions: [TodayActionDTO] {
        actions.filter { !hiddenIDs.contains($0.id) }
    }

    var body: some View {
        ZStack(alignment: .bottom) {
            ScrollView(showsIndicators: true) {
                VStack(alignment: .leading, spacing: 26) {
                    header
                    attentionSection
                }
                .padding(.horizontal, 46)
                .padding(.top, 42)
                .padding(.bottom, 140)
                .frame(maxWidth: 860, alignment: .leading)
                .frame(maxWidth: .infinity, alignment: .center)
            }
            homeComposer
                .padding(.horizontal, 46)
                .padding(.bottom, 22)
        }
        .background(Theme.canvas)
        .onAppear { reload() }
    }

    private var header: some View {
        HStack(alignment: .top, spacing: 18) {
            VStack(alignment: .leading, spacing: 7) {
                Text("今日")
                    .font(Theme.display())
                    .foregroundStyle(Theme.ink)
                Text("我会把需要你看见的主动结果放在这里。没有明确事项时，我会保持安静。")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkSecondary)
            }

            Spacer(minLength: 16)

            HStack(spacing: 8) {
                statusPill
                Button(action: { reload() }) {
                    Image(systemName: "arrow.clockwise")
                        .font(.system(size: 13, weight: .semibold))
                        .frame(width: 28, height: 28)
                        .background(
                            RoundedRectangle(cornerRadius: 7, style: .continuous)
                                .fill(Theme.surfaceHover)
                        )
                }
                .buttonStyle(.plain)
                .foregroundStyle(Theme.inkSecondary)
                .help("刷新")
                .disabled(isLoading)
            }
        }
    }

    @ViewBuilder
    private var attentionSection: some View {
        VStack(alignment: .leading, spacing: 16) {
            if isLoading && visibleActions.isEmpty {
                quietState(
                    icon: "circle.dotted",
                    title: "正在同步",
                    subtitle: "我正在读取主动结果。"
                )
            } else if let loadError, visibleActions.isEmpty {
                quietState(
                    icon: "exclamationmark.circle",
                    title: loadError,
                    subtitle: "主动结果暂时没有同步。你仍然可以直接发起一次检查。"
                )
            } else if visibleActions.isEmpty {
                quietState(
                    icon: "checkmark.circle",
                    title: "今天暂时安静",
                    subtitle: "还没有需要你处理的事项。"
                )
            } else {
                VStack(spacing: 8) {
                    ForEach(visibleActions) { action in
                        actionRow(action)
                    }
                }
            }
        }
    }

    private var statusPill: some View {
        HStack(spacing: 7) {
            Circle()
                .fill(loadError == nil ? Theme.onTrack : Theme.borderline)
                .frame(width: 5, height: 5)
            Text(syncLabel)
                .font(Theme.tiny())
                .foregroundStyle(Theme.inkSecondary)
        }
        .padding(.horizontal, 10)
        .frame(height: 28)
        .background(
            Capsule(style: .continuous)
                .fill(Theme.elevated)
                .overlay(Capsule(style: .continuous).strokeBorder(Theme.hairline, lineWidth: 0.6))
        )
    }

    private var syncLabel: String {
        if isLoading { return "正在同步" }
        if loadError != nil { return "同步失败" }
        return visibleActions.isEmpty ? "刚刚检查" : "已同步"
    }

    private func quietState(icon: String, title: String, subtitle: String) -> some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(alignment: .top, spacing: 12) {
                Image(systemName: icon)
                    .font(.system(size: 18, weight: .medium))
                    .foregroundStyle(loadError == nil ? Theme.inkSecondary : Theme.borderline)
                    .frame(width: 26, height: 26)
                    .background(Circle().fill(Theme.surfaceHover))

                VStack(alignment: .leading, spacing: 5) {
                    Text(title)
                        .font(Theme.bodyEmphasis())
                        .foregroundStyle(Theme.ink)
                    Text(subtitle)
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkSecondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer()
            }

            HStack(spacing: 8) {
                promptChip("总结我今天到现在在做什么")
                promptChip("检查有没有遗漏的承诺")
                promptChip("查看我的定时任务")
            }
        }
        .frame(maxWidth: .infinity, minHeight: 166, alignment: .leading)
        .padding(.horizontal, 20)
        .padding(.vertical, 20)
        .background(
            RoundedRectangle(cornerRadius: Theme.radiusPanel, style: .continuous)
                .fill(Theme.elevated)
                .overlay(
                    RoundedRectangle(cornerRadius: Theme.radiusPanel, style: .continuous)
                        .strokeBorder(Theme.elevatedBorder.opacity(0.72), lineWidth: 0.8)
                )
        )
    }

    private func promptChip(_ prompt: String) -> some View {
        Button(action: {
            draft = prompt
            composerNotice = nil
        }) {
            Text(prompt)
                .font(Theme.tiny())
                .foregroundStyle(Theme.inkSecondary)
                .lineLimit(1)
                .padding(.horizontal, 10)
                .frame(height: 26)
                .background(
                    Capsule(style: .continuous)
                        .fill(Theme.field)
                        .overlay(Capsule(style: .continuous).strokeBorder(Theme.hairline, lineWidth: 0.6))
                )
        }
        .buttonStyle(.plain)
        .help("填入输入框")
    }

    private func actionRow(_ action: TodayActionDTO) -> some View {
        let lines = actionPreviewLines(action)
        return HStack(alignment: .top, spacing: 16) {
            VStack(alignment: .leading, spacing: 9) {
                ForEach(Array(lines.enumerated()), id: \.offset) { index, line in
                    Text(line)
                        .font(index == 0 ? Theme.bodyEmphasis() : Theme.caption())
                        .foregroundStyle(index == 0 ? Theme.ink : (index == 1 ? Theme.inkSecondary : Theme.inkTertiary))
                        .lineLimit(index == 0 ? 2 : 1)
                }
            }

            Spacer(minLength: 16)

            Button(action: { openSession(action) }) {
                Label("打开对话", systemImage: "arrow.up.forward.square")
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkSecondary)
                    .labelStyle(.titleAndIcon)
                    .padding(.horizontal, 10)
                    .frame(height: 28)
                    .background(
                        Capsule(style: .continuous)
                            .fill(Theme.surfaceHover)
                    )
            }
            .buttonStyle(.plain)
            .help("打开对话")
        }
        .padding(.horizontal, 15)
        .padding(.vertical, 15)
        .background(
            RoundedRectangle(cornerRadius: Theme.radiusPanel, style: .continuous)
                .fill(Theme.elevated)
                .overlay(
                    RoundedRectangle(cornerRadius: Theme.radiusPanel, style: .continuous)
                        .strokeBorder(Theme.hairline.opacity(0.85), lineWidth: 0.7)
                )
        )
        .contentShape(Rectangle())
        .onTapGesture {
            openSession(action)
        }
    }

    private func actionPreviewLines(_ action: TodayActionDTO) -> [String] {
        var seen: Set<String> = []
        let candidates = [
            action.title,
            action.subtitle ?? "",
            action.why ?? "",
            action.evidence.first ?? "",
            action.agentCanDo.first ?? "",
        ]
        return candidates.compactMap { raw in
            let line = raw
                .replacingOccurrences(of: "\n", with: " ")
                .trimmingCharacters(in: .whitespacesAndNewlines)
            guard !line.isEmpty, !seen.contains(line) else { return nil }
            seen.insert(line)
            return line
        }
        .prefix(3)
        .map { $0 }
    }

    private func openSession(_ action: TodayActionDTO) {
        guard let sessionID = action.sessionID?.trimmingCharacters(in: .whitespacesAndNewlines),
              !sessionID.isEmpty else {
            composerNotice = "暂无可打开的对话"
            return
        }
        var userInfo: [String: Any] = ["session_id": sessionID]
        if let storageRef = action.storageRef?.trimmingCharacters(in: .whitespacesAndNewlines),
           !storageRef.isEmpty {
            userInfo["storage_ref"] = storageRef
        }
        NotificationCenter.default.post(
            name: .fgOpenAgentSession,
            object: nil,
            userInfo: userInfo
        )
        composerNotice = "已打开对话"
    }

    private var homeComposer: some View {
        VStack(alignment: .leading, spacing: 8) {
            if !pendingAttachments.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(pendingAttachments) { attachment in
                            homeAttachmentChip(attachment)
                        }
                    }
                }
                .frame(maxWidth: 820)
            }
            MiraComposerBar(
                text: $draft,
                placeholder: "让 Mira 检查今天的一件事...",
                notice: composerNotice,
                canSubmit: !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                showsVoiceButton: false,
                plusHelp: "附件",
                voiceHelp: "语音输入",
                style: .floating,
                onPlus: openHomeAttachmentPanel,
                onVoice: {},
                onSubmit: submitHomePrompt
            )
        }
        .frame(maxWidth: 820)
        .frame(maxWidth: .infinity, alignment: .center)
    }

    private func submitHomePrompt() {
        let prompt = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !prompt.isEmpty else { return }
        let attachments = pendingAttachments
        draft = ""
        pendingAttachments = []
        composerNotice = nil
        NotificationCenter.default.post(
            name: .fgStartHermesPrompt,
            object: nil,
            userInfo: [
                "prompt": prompt,
                "attachment_paths": attachments.map { $0.url.path },
                "attachment_labels": attachments.map { $0.label },
            ]
        )
    }

    private func openHomeAttachmentPanel() {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = true
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.resolvesAliases = true
        panel.begin { response in
            guard response == .OK else { return }
            pendingAttachments.append(contentsOf: panel.urls.map { HomePendingAttachment(url: $0) })
            composerNotice = nil
        }
    }

    private func homeAttachmentChip(_ attachment: HomePendingAttachment) -> some View {
        HStack(spacing: 6) {
            Image(systemName: attachment.systemImage)
                .font(.system(size: 11, weight: .medium))
            Text(attachment.label)
                .font(Theme.tiny())
                .lineLimit(1)
            Button(action: {
                pendingAttachments.removeAll { $0.id == attachment.id }
            }) {
                Image(systemName: "xmark")
                    .font(.system(size: 9, weight: .bold))
            }
            .buttonStyle(.plain)
        }
        .foregroundStyle(Theme.inkSecondary)
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(Capsule().fill(Theme.surfaceHover))
    }

    private func reload() {
        reloadActions()
    }

    private func reloadActions() {
        isLoading = true
        loadError = nil
        Task { @MainActor in
            do {
                let url = URL(string: "http://localhost:9711/api/today/actions")!
                let (data, response) = try await URLSession.shared.data(from: url)
                guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                    actions = []
                    loadError = "无法同步"
                    isLoading = false
                    return
                }
                let decoded = try JSONDecoder().decode(TodayActionsResponse.self, from: data)
                actions = decoded.actions
                hiddenIDs = hiddenIDs.intersection(Set(decoded.actions.map(\.id)))
                isLoading = false
            } catch {
                actions = []
                loadError = "无法同步"
                isLoading = false
            }
        }
    }

}

private struct HomePendingAttachment: Identifiable, Equatable {
    let id = UUID()
    let url: URL

    var label: String { url.lastPathComponent }

    var systemImage: String {
        switch AgentAttachment.inferred(fileURL: url).kind {
        case .imageFile: return "photo"
        case .audioFile: return "waveform"
        case .documentFile: return "doc"
        }
    }
}

struct TodayActionDTO: Codable, Identifiable, Equatable {
    let id: String
    let title: String
    let subtitle: String?
    let status: String?
    let priority: String?
    let source: String?
    let sourceKind: String?
    let sourceRef: String?
    let sessionID: String?
    let storageRef: String?
    let dueAt: String?
    let why: String?
    let evidence: [String]
    let agentCanDo: [String]
    let confidence: Double?
    let createdAt: String?
    let updatedAt: String?
    let lastRefreshedAt: String?

    enum CodingKeys: String, CodingKey {
        case id
        case title
        case subtitle
        case status
        case priority
        case source
        case sourceKind = "source_kind"
        case sourceRef = "source_ref"
        case sessionID = "session_id"
        case storageRef = "storage_ref"
        case dueAt = "due_at"
        case why
        case evidence
        case agentCanDo = "agent_can_do"
        case confidence
        case createdAt = "created_at"
        case updatedAt = "updated_at"
        case lastRefreshedAt = "last_refreshed_at"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        title = try container.decode(String.self, forKey: .title)
        subtitle = try container.decodeIfPresent(String.self, forKey: .subtitle)
        status = try container.decodeIfPresent(String.self, forKey: .status)
        priority = try container.decodeIfPresent(String.self, forKey: .priority)
        source = try container.decodeIfPresent(String.self, forKey: .source)
        sourceKind = try container.decodeIfPresent(String.self, forKey: .sourceKind)
        sourceRef = try container.decodeIfPresent(String.self, forKey: .sourceRef)
        sessionID = try container.decodeIfPresent(String.self, forKey: .sessionID)
        storageRef = try container.decodeIfPresent(String.self, forKey: .storageRef)
        dueAt = try container.decodeIfPresent(String.self, forKey: .dueAt)
        why = try container.decodeIfPresent(String.self, forKey: .why)
        evidence = Self.decodeLabels(container, key: .evidence)
        agentCanDo = Self.decodeLabels(container, key: .agentCanDo)
        confidence = try container.decodeIfPresent(Double.self, forKey: .confidence)
        createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt)
        updatedAt = try container.decodeIfPresent(String.self, forKey: .updatedAt)
        lastRefreshedAt = try container.decodeIfPresent(String.self, forKey: .lastRefreshedAt)
    }

    init(
        id: String,
        title: String,
        subtitle: String? = nil,
        status: String? = nil,
        priority: String? = nil,
        source: String? = nil,
        sourceKind: String? = nil,
        sourceRef: String? = nil,
        sessionID: String? = nil,
        storageRef: String? = nil,
        dueAt: String? = nil,
        why: String? = nil,
        evidence: [String] = [],
        agentCanDo: [String] = [],
        confidence: Double? = nil,
        createdAt: String? = nil,
        updatedAt: String? = nil,
        lastRefreshedAt: String? = nil
    ) {
        self.id = id
        self.title = title
        self.subtitle = subtitle
        self.status = status
        self.priority = priority
        self.source = source
        self.sourceKind = sourceKind
        self.sourceRef = sourceRef
        self.sessionID = sessionID
        self.storageRef = storageRef
        self.dueAt = dueAt
        self.why = why
        self.evidence = evidence
        self.agentCanDo = agentCanDo
        self.confidence = confidence
        self.createdAt = createdAt
        self.updatedAt = updatedAt
        self.lastRefreshedAt = lastRefreshedAt
    }

    private static func decodeLabels(
        _ container: KeyedDecodingContainer<CodingKeys>,
        key: CodingKeys
    ) -> [String] {
        if let strings = try? container.decode([String].self, forKey: key) {
            return strings
        }
        if let objects = try? container.decode([[String: String]].self, forKey: key) {
            return objects.compactMap { obj in
                obj["label"] ?? obj["title"] ?? obj["ref"] ?? obj["prompt"]
            }
        }
        return []
    }
}

private struct TodayActionsResponse: Decodable {
    let actions: [TodayActionDTO]

    enum CodingKeys: String, CodingKey {
        case actions
        case items
        case data
    }

    init(from decoder: Decoder) throws {
        if let value = try? decoder.singleValueContainer().decode([TodayActionDTO].self) {
            actions = value
            return
        }

        let container = try decoder.container(keyedBy: CodingKeys.self)
        if let value = try container.decodeIfPresent([TodayActionDTO].self, forKey: .actions) {
            actions = value
        } else if let value = try container.decodeIfPresent([TodayActionDTO].self, forKey: .items) {
            actions = value
        } else if let value = try container.decodeIfPresent([TodayActionDTO].self, forKey: .data) {
            actions = value
        } else {
            actions = []
        }
    }
}

struct TodayComingUpResponse: Codable, Equatable {
    var status: String
    var items: [TodayComingUpItem]
    var message: String?
    var remediation: String?

    static let idle = TodayComingUpResponse(status: "needs_sync", items: [], message: nil, remediation: nil)

    var messageOrDefault: String {
        if let message, !message.isEmpty { return message }
        switch status {
        case "empty": return "暂无即将开始的日程"
        case "needs_permission": return "需要打开日历权限"
        default: return "日历还没有同步"
        }
    }
}

struct TodayComingUpItem: Codable, Identifiable, Equatable {
    let id: String
    let title: String
    let source: String
    let sourceKind: String
    let sourceRef: String?
    let calendarName: String
    let location: String
    let startAt: String?
    let endAt: String?

    enum CodingKeys: String, CodingKey {
        case id
        case title
        case source
        case sourceKind = "source_kind"
        case sourceRef = "source_ref"
        case calendarName = "calendar_name"
        case location
        case startAt = "start_at"
        case endAt = "end_at"
    }

    var displayTime: String {
        guard let startAt, !startAt.isEmpty else { return "即将开始" }
        if let date = Self.parseDate(startAt) {
            let formatter = DateFormatter()
            formatter.locale = Locale(identifier: "zh_CN")
            formatter.dateFormat = "HH:mm"
            return formatter.string(from: date)
        }
        if let time = startAt.split(separator: "T").last?.prefix(5), time.contains(":") {
            return String(time)
        }
        return "即将开始"
    }

    private static func parseDate(_ value: String) -> Date? {
        let iso = ISO8601DateFormatter()
        iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = iso.date(from: value) { return date }
        iso.formatOptions = [.withInternetDateTime]
        if let date = iso.date(from: value) { return date }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        return formatter.date(from: value)
    }
}
