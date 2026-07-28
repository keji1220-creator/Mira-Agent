import SwiftUI
import AppKit

struct SettingsPaneView: View {
    @ObservedObject var appState: AppState
    @ObservedObject var onboarding: OnboardingState
    @ObservedObject var toggles = FeatureToggles.shared

    var body: some View {
        ScrollView(showsIndicators: true) {
            VStack(alignment: .leading, spacing: 32) {
                header
                LLMRuntimeSettingsSection(
                    appState: appState,
                    showDiagnostics: settingsDeveloperDiagnosticsEnabled
                )
                if settingsDeveloperDiagnosticsEnabled {
                    BetaDoctorSection()
                    dataSection
                }
            }
            .padding(.horizontal, 44)
            .padding(.top, 32)
            .padding(.bottom, 40)
            .frame(maxWidth: 760, alignment: .leading)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("设置")
                .font(Theme.display())
                .foregroundStyle(Theme.ink)
        }
    }

    private var settingsDeveloperDiagnosticsEnabled: Bool {
        let env = ProcessInfo.processInfo.environment
        for key in ["FG_DEVELOPER_DIAGNOSTICS", "FG_LEGACY_TABS"] {
            if let raw = env[key]?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
               ["1", "true", "yes", "on"].contains(raw) {
                return true
            }
        }
        return false
    }

    private var dataSection: some View {
        section(title: "Memory 数据位置") {
            VStack(alignment: .leading, spacing: 8) {
                row("Data root", ConfigLoader.dataRoot.path)
                row("L1 / L2", ConfigLoader.dataRoot.appendingPathComponent("memory").path)
                row("MEMORY.md", ConfigLoader.dataRoot.appendingPathComponent("memory/MEMORY.md").path)
                row("USER.md", ConfigLoader.dataRoot.appendingPathComponent("memory/USER.md").path)
                row("SOUL.md", ConfigLoader.dataRoot.appendingPathComponent("memory/SOUL.md").path)
                Button("打开数据目录") { NSWorkspace.shared.open(ConfigLoader.dataRoot) }
                    .buttonStyle(.plain)
                    .font(Theme.caption())
                    .foregroundStyle(Theme.accent)
                    .padding(.top, 4)
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 12)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(Theme.canvas)
                    .overlay(
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .strokeBorder(Theme.hairline, lineWidth: 0.5)
                    )
            )
        }
    }

    private func row(_ k: String, _ v: String) -> some View {
        HStack {
            Text(k).font(Theme.mono(11)).foregroundStyle(Theme.inkSecondary)
            Spacer()
            Text(v).font(Theme.caption()).foregroundStyle(Theme.inkTertiary)
        }
    }

    @ViewBuilder
    private func section<Content: View>(
        title: String,
        subtitle: String? = nil,
        @ViewBuilder content: () -> Content
    ) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                Text(title)
                    .font(Theme.title())
                    .foregroundStyle(Theme.ink)
                if let s = subtitle {
                    Text(s)
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkSecondary)
                }
            }
            content()
        }
    }
}

struct LLMRuntimeSettingsSection: View {
    @ObservedObject var appState: AppState
    let showDiagnostics: Bool

    @State private var keyInput: String = ""
    @State private var hasKeychainKey: Bool = false
    @State private var provider: String = ConfigManager.kimiProductProvider
    @State private var model: String = ConfigManager.kimiProductModel
    @State private var baseURL: String = ConfigManager.kimiProductBaseURL
    @State private var message: String?
    @State private var messageIsError: Bool = false
    @State private var isRestarting = false

    private let keychainService = "MiraKimiAPIKey"

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                Text("模型运行时")
                    .font(Theme.title())
                    .foregroundStyle(Theme.ink)
            }

            VStack(alignment: .leading, spacing: 14) {
                HStack(spacing: 8) {
                    Circle()
                        .fill(runtimeDot)
                        .frame(width: 7, height: 7)
                    Text(appState.llmReady ? "Mira 可用" : "Mira 未就绪")
                        .font(Theme.body())
                        .foregroundStyle(Theme.ink)
                    Spacer()
                    Text(hasKeychainKey ? "Keychain 已保存" : "Keychain 未保存")
                        .font(Theme.tiny())
                        .foregroundStyle(hasKeychainKey ? Theme.onTrack : Theme.inkTertiary)
                }

                if showDiagnostics {
                    debugRuntimeDetails
                    Divider().opacity(0.35)
                }

                VStack(alignment: .leading, spacing: 8) {
                    SecureField("粘贴 Kimi 开放平台 key，形如 sk-…；不要填 sk-kimi-…", text: $keyInput)
                        .textFieldStyle(.plain)
                        .font(Theme.mono(12))
                        .padding(.horizontal, 10)
                        .padding(.vertical, 8)
                        .background(
                            RoundedRectangle(cornerRadius: 7, style: .continuous)
                                .fill(Theme.panel)
                                .overlay(
                                    RoundedRectangle(cornerRadius: 7, style: .continuous)
                                        .strokeBorder(Theme.hairline, lineWidth: 0.5)
                                )
                        )

                    HStack(spacing: 12) {
                        Button(action: saveKey) {
                            Label("保存 Key", systemImage: "key")
                        }
                        .buttonStyle(.plain)
                        .font(Theme.caption())
                        .foregroundStyle(Theme.accent)

                        if showDiagnostics {
                            debugRuntimeActions
                        }

                        Button(action: clearKey) {
                            Label("清除 Key", systemImage: "xmark.circle")
                        }
                        .buttonStyle(.plain)
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkTertiary)

                        Spacer()

                        if showDiagnostics {
                            Button("打开 config.json") {
                                NSWorkspace.shared.activateFileViewerSelecting([ConfigLoader.configURL])
                            }
                            .buttonStyle(.plain)
                            .font(Theme.caption())
                            .foregroundStyle(Theme.inkSecondary)
                        }
                    }
                }

                if let message {
                    Text(message)
                        .font(Theme.caption())
                        .foregroundStyle(messageIsError ? Theme.borderline : Theme.inkSecondary)
                        .lineSpacing(3)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 13)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(Theme.canvas)
                    .overlay(
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .strokeBorder(Theme.hairline, lineWidth: 0.5)
                    )
            )
        }
        .onAppear(perform: refresh)
    }

    private var runtimeDot: Color {
        if appState.llmReady { return Theme.onTrack }
        if hasKeychainKey { return Theme.inkTertiary }
        return Theme.borderline
    }

    private var debugRuntimeDetails: some View {
        VStack(spacing: 6) {
            kv("provider", provider)
            kv("model", model)
            kv("base_url", baseURL)
            kv("key_service", keychainService)
        }
    }

    @ViewBuilder
    private var debugRuntimeActions: some View {
        Button(action: { syncRuntimeConfig() }) {
            Label("同步配置", systemImage: "arrow.triangle.2.circlepath")
        }
        .buttonStyle(.plain)
        .font(Theme.caption())
        .foregroundStyle(Theme.inkSecondary)

        Button(action: restartHermes) {
            Label(isRestarting ? "重启中" : "重启 Mira",
                  systemImage: "bolt.horizontal")
        }
        .buttonStyle(.plain)
        .font(Theme.caption())
        .foregroundStyle(Theme.inkSecondary)
        .disabled(isRestarting)
    }

    private func kv(_ key: String, _ value: String) -> some View {
        HStack(alignment: .top) {
            Text(key)
                .font(Theme.mono(11))
                .foregroundStyle(Theme.inkSecondary)
                .frame(width: 78, alignment: .leading)
            Text(value.isEmpty ? "未配置" : value)
                .font(Theme.mono(11))
                .foregroundStyle(Theme.inkTertiary)
                .lineLimit(2)
                .textSelection(.enabled)
            Spacer(minLength: 0)
        }
    }

    private func refresh() {
        let snapshot = ConfigManager.shared.snapshot()
        let hermes = snapshot["hermes"] as? [String: Any]
        provider = (hermes?["provider"] as? String) ?? ConfigManager.kimiProductProvider
        model = (hermes?["model"] as? String) ?? ConfigManager.kimiProductModel
        baseURL = (hermes?["base_url"] as? String) ?? ConfigManager.kimiProductBaseURL
        let llm = snapshot["llm"] as? [String: Any]
        let configured = (hermes?["api_key"] as? String) ?? (llm?["api_key"] as? String) ?? ""
        hasKeychainKey = !configured.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private func saveKey() {
        let key = keyInput.trimmingCharacters(in: .whitespacesAndNewlines)
        guard ConfigManager.isKimiOpenPlatformKey(key) else {
            messageIsError = true
            message = key.lowercased().hasPrefix("sk-kimi-")
                ? "这是 Kimi Code/Coding Plan key，不适合产品内 API。请填 Kimi 开放平台 sk-… key。"
                : "Key 格式不对。Kimi 开放平台 key 应以 sk- 开头，且不是 sk-kimi-。"
            return
        }
        guard KeychainSecretStore.setPassword(key, service: keychainService) else {
            messageIsError = true
            message = "Keychain 写入失败。请检查系统钥匙串权限后重试。"
            return
        }
        guard ConfigManager.shared.syncPrimaryLLMConfig(apiKey: key) else {
            _ = KeychainSecretStore.deletePassword(service: keychainService)
            messageIsError = true
            message = "运行时配置写入失败。请确认 ~/.focusguardian/config.json 可写且格式正确。"
            return
        }
        keyInput = ""
        hasKeychainKey = true
        messageIsError = false
        message = showDiagnostics
            ? "已保存到 Keychain，并同步到权限为 0600 的运行时配置。点击「重启 Mira」即可重新加载。"
            : "已保存到 Keychain，并同步到仅当前用户可读的运行时配置。"
    }

    private func clearKey() {
        guard KeychainSecretStore.deletePassword(service: keychainService) else {
            messageIsError = true
            message = "Keychain 删除失败。"
            return
        }
        guard ConfigManager.shared.clearPrimaryLLMConfig() else {
            messageIsError = true
            message = "Keychain 已清除，但运行时配置清理失败。请检查 config.json。"
            return
        }
        hasKeychainKey = false
        keyInput = ""
        messageIsError = false
        message = "已清除 Keychain 中的 Kimi key。"
    }

    private func syncRuntimeConfig(showSuccess: Bool = true) {
        let ok = ConfigManager.shared.syncHermesRuntimeModelConfig(
            provider: ConfigManager.kimiProductProvider,
            model: ConfigManager.kimiProductModel,
            baseURL: ConfigManager.kimiProductBaseURL
        )
        refresh()
        if showSuccess {
            messageIsError = !ok
            message = ok
                ? "已同步非 secret 运行时配置到 config.json。"
                : "同步失败：config.json 可能不可读或格式异常。"
        }
    }

    private func restartHermes() {
        guard let hermes = BackendRegistry.shared.active as? HermesBackend else {
            messageIsError = true
            message = "Mira runtime 当前不可构建。请先保存有效 API key，再重试。"
            return
        }
        isRestarting = true
        messageIsError = false
        message = "正在重启 Mira 服务…"
        Task {
            do {
                try await hermes.restartDaemonAsync()
                await MainActor.run {
                    messageIsError = false
                    message = "Mira 服务已重启。现在可以重新发送一条对话或语音请求验证。"
                }
            } catch {
                await MainActor.run {
                    messageIsError = true
                    message = "Mira 服务重启失败：\(error.localizedDescription)"
                }
            }
            await MainActor.run {
                isRestarting = false
            }
        }
    }
}

struct BetaDoctorSection: View {
    @State private var report: BetaDoctorReport?
    @State private var loadError: String?
    @State private var isLoading = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                Text("诊断")
                    .font(Theme.title())
                    .foregroundStyle(Theme.ink)
            }

            VStack(alignment: .leading, spacing: 0) {
                headerRow
                Divider().opacity(0.35)
                if let report {
                    ForEach(report.checks) { check in
                        doctorRow(check)
                        if check.id != report.checks.last?.id {
                            Divider().opacity(0.22)
                        }
                    }
                } else if let loadError {
                    messageRow("无法连接 daemon", loadError, isError: true)
                } else {
                    messageRow("读取中", "正在读取 /api/beta/doctor", isError: false)
                }
                HStack {
                    Button(action: { reload() }) {
                        Image(systemName: "arrow.clockwise")
                    }
                    .buttonStyle(.plain)
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.accent)
                    .disabled(isLoading)
                    Spacer()
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 9)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(Theme.canvas)
                    .overlay(
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .strokeBorder(Theme.hairline, lineWidth: 0.5)
                    )
            )
        }
        .onAppear { reload() }
    }

    private var headerRow: some View {
        HStack(spacing: 8) {
            Circle()
                .fill(statusColor(report?.status ?? "WARN"))
                .frame(width: 7, height: 7)
            Text(report?.status ?? (isLoading ? "读取中" : "WARN"))
                .font(Theme.body())
                .foregroundStyle(Theme.ink)
            Spacer()
            if let count = report?.checks.count {
                Text("\(count) checks")
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkTertiary)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
    }

    private func doctorRow(_ check: BetaDoctorCheck) -> some View {
        HStack(alignment: .top, spacing: 10) {
            Circle()
                .fill(statusColor(check.status))
                .frame(width: 7, height: 7)
                .padding(.top, 5)
            VStack(alignment: .leading, spacing: 2) {
                Text(displayName(check.id))
                    .font(Theme.caption())
                    .foregroundStyle(Theme.ink)
                Text(check.summary)
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkTertiary)
                    .lineLimit(2)
            }
            Spacer(minLength: 8)
            Text(check.status)
                .font(Theme.mono(10))
                .foregroundStyle(statusColor(check.status))
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 9)
    }

    private func messageRow(_ title: String, _ detail: String, isError: Bool) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(title)
                .font(Theme.caption())
                .foregroundStyle(isError ? Theme.borderline : Theme.inkSecondary)
            Text(detail)
                .font(Theme.tiny())
                .foregroundStyle(Theme.inkTertiary)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
    }

    private func statusColor(_ status: String) -> Color {
        switch status {
        case "OK": return Theme.onTrack
        case "ACTION_REQUIRED": return Theme.borderline
        case "BLOCKED": return Theme.borderline
        case "WARN": return Theme.inkTertiary
        default: return Theme.inkTertiary
        }
    }

    private func displayName(_ raw: String) -> String {
        switch raw {
        case "model": return "Model"
        case "launch_agent": return "LaunchAgent"
        case "daemon": return "Daemon"
        case "permission_screen": return "Screen"
        case "permission_calendar": return "Calendar"
        case "permission_reminders": return "Reminders"
        case "permission_microphone": return "Mic"
        case "feishu": return "Feishu"
        case "latest_trace": return "Trace"
        case "surface_events": return "Surface events"
        case "trigger_runtime": return "Trigger runtime"
        default: return raw
        }
    }

    private func reload() {
        isLoading = true
        loadError = nil
        Task { @MainActor in
            do {
                let url = SettingsAPI.baseURL.appendingPathComponent("api/beta/doctor")
                let (data, response) = try await URLSession.shared.data(from: url)
                guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                    let code = (response as? HTTPURLResponse)?.statusCode ?? -1
                    self.loadError = "HTTP \(code)"
                    self.report = nil
                    self.isLoading = false
                    return
                }
                self.report = try JSONDecoder().decode(BetaDoctorReport.self, from: data)
                self.isLoading = false
            } catch {
                self.loadError = error.localizedDescription
                self.report = nil
                self.isLoading = false
            }
        }
    }
}

struct BetaDoctorReport: Codable {
    let status: String
    let checks: [BetaDoctorCheck]
}

struct BetaDoctorCheck: Codable, Identifiable {
    let id: String
    let status: String
    let summary: String
}

// =============================================================================
// Triggers + Connectors sections
//
// These sections talk to the daemon's localhost:9711 management API:
//   GET  /api/triggers                  → flat list of rules
//   POST /api/triggers/<id>/enabled     → flip one rule's enabled bit
//   GET  /api/connectors                → external connectors + Mac permissions
//
// The handlers live in `agent-runtime/observability/editor.py` (companion
// commit). When the daemon isn't reachable (e.g. on first launch, or
// after a kickstart), both views show a small inline error + retry hint
// rather than going blank.
//
// Design choices:
//   - Lift to file-scope structs (TriggersListSection / ConnectorsListSection)
//     so SettingsPaneView's body keeps reading top-down.
//   - Use plain Foundation `URLSession.shared.data(for:)` with `Task`. No
//     dependency on the daemon socket client — the management API is HTTP
//     and the trace viewer already runs on 127.0.0.1:9711.
//   - Toggle uses optimistic UI: flip locally first, POST in background,
//     roll back + surface error on failure.
// =============================================================================

/// One rule entry off the daemon's /api/triggers response. Decodable, kept
/// resilient — every new field server-side is purely additive; missing
/// fields decode to nil here.
struct TriggerRuleDTO: Codable, Identifiable, Equatable {
    let id: String
    let source: String
    var enabled: Bool
    let prompt: String?
    let cooldownSeconds: Int?
    let surfaceType: String?
    let backend: String?

    enum CodingKeys: String, CodingKey {
        case id
        case source
        case enabled
        case prompt
        case cooldownSeconds = "cooldown_seconds"
        case surfaceType = "surface_type"
        case backend
    }
}

struct ConnectorDTO: Codable, Identifiable, Equatable {
    var id: String { name }
    let name: String
    let status: String
    let summary: String
    var enabled: Bool = true
    let authConfigured: Bool?
    let authSummary: String?
    let authRequired: Bool?
    let authMethod: String?
    let permissionStatus: String?
    let remediation: String?
    let diagnosticSummary: String?
    let lastErrorDomain: String?
    let lastErrorKind: String?
    let lastError: String?

    enum CodingKeys: String, CodingKey {
        case name
        case status
        case summary
        case enabled
        case authConfigured = "auth_configured"
        case authSummary = "auth_summary"
        case authRequired = "auth_required"
        case authMethod = "auth_method"
        case permissionStatus = "permission_status"
        case remediation
        case diagnosticSummary = "diagnostic_summary"
        case lastErrorDomain = "last_error_domain"
        case lastErrorKind = "last_error_kind"
        case lastError = "last_error"
    }

    init(
        name: String,
        status: String,
        summary: String,
        enabled: Bool = true,
        authConfigured: Bool? = nil,
        authSummary: String? = nil,
        authRequired: Bool? = nil,
        authMethod: String? = nil,
        permissionStatus: String? = nil,
        remediation: String? = nil,
        diagnosticSummary: String? = nil,
        lastErrorDomain: String? = nil,
        lastErrorKind: String? = nil,
        lastError: String? = nil
    ) {
        self.name = name
        self.status = status
        self.summary = summary
        self.enabled = enabled
        self.authConfigured = authConfigured
        self.authSummary = authSummary
        self.authRequired = authRequired
        self.authMethod = authMethod
        self.permissionStatus = permissionStatus
        self.remediation = remediation
        self.diagnosticSummary = diagnosticSummary
        self.lastErrorDomain = lastErrorDomain
        self.lastErrorKind = lastErrorKind
        self.lastError = lastError
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        name = try container.decode(String.self, forKey: .name)
        status = try container.decode(String.self, forKey: .status)
        summary = try container.decode(String.self, forKey: .summary)
        enabled = try container.decodeIfPresent(Bool.self, forKey: .enabled) ?? true
        authConfigured = try container.decodeIfPresent(Bool.self, forKey: .authConfigured)
        authSummary = try container.decodeIfPresent(String.self, forKey: .authSummary)
        authRequired = try container.decodeIfPresent(Bool.self, forKey: .authRequired)
        authMethod = try container.decodeIfPresent(String.self, forKey: .authMethod)
        permissionStatus = try container.decodeIfPresent(String.self, forKey: .permissionStatus)
        remediation = try container.decodeIfPresent(String.self, forKey: .remediation)
        diagnosticSummary = try container.decodeIfPresent(String.self, forKey: .diagnosticSummary)
        lastErrorDomain = try container.decodeIfPresent(String.self, forKey: .lastErrorDomain)
        lastErrorKind = try container.decodeIfPresent(String.self, forKey: .lastErrorKind)
        lastError = try container.decodeIfPresent(String.self, forKey: .lastError)
    }
}

private enum SettingsAPI {
    static let baseURL = URL(string: "http://localhost:9711")!
    static let csrfHeader = "X-Requested-With"
    static let csrfValue = "trace-platform"
}

/// Lists rules from the live `triggers.yaml`. Each row toggles the
/// rule's enabled bit via the daemon API. No add / delete from here —
/// the trace viewer (`localhost:9711/editor/trigger`) owns those flows,
/// and we surface a one-liner pointing the user there.
struct TriggersListSection: View {
    @State private var rules: [TriggerRuleDTO] = []
    @State private var loadError: String?
    @State private var isLoading: Bool = false
    @State private var lastToggleError: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                Text("规则")
                    .font(Theme.title())
                    .foregroundStyle(Theme.ink)
            }
            cardBody
        }
        .onAppear { reload() }
    }

    @ViewBuilder
    private var cardBody: some View {
        VStack(alignment: .leading, spacing: 0) {
            if isLoading && rules.isEmpty {
                rowLine {
                    Text("读取中")
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkTertiary)
                }
            } else if let err = loadError, rules.isEmpty {
                rowLine {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("无法连接 daemon")
                            .font(Theme.caption())
                            .foregroundStyle(Theme.borderline)
                        Text(err)
                            .font(Theme.tiny())
                            .foregroundStyle(Theme.inkTertiary)
                    }
                }
            } else if rules.isEmpty {
                rowLine {
                    Text("暂无规则")
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkSecondary)
                }
            } else {
                ForEach(rules) { rule in
                    ruleRow(rule)
                    if rule.id != rules.last?.id {
                        Divider().opacity(0.3)
                    }
                }
            }
            HStack(spacing: 12) {
                Button(action: { reload() }) {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.plain)
                .font(Theme.tiny())
                .foregroundStyle(Theme.accent)
                Spacer()
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 9)
            if let toggleErr = lastToggleError {
                Text(toggleErr)
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.borderline)
                    .padding(.horizontal, 14)
                    .padding(.bottom, 9)
            }
        }
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(Theme.canvas)
                .overlay(
                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                        .strokeBorder(Theme.hairline, lineWidth: 0.5)
                )
        )
    }

    @ViewBuilder
    private func ruleRow(_ rule: TriggerRuleDTO) -> some View {
        HStack(alignment: .center, spacing: 12) {
            Toggle("", isOn: Binding(
                get: { rule.enabled },
                set: { newValue in setEnabled(rule, newValue) }
            ))
            .toggleStyle(.switch)
            .controlSize(.small)
            .labelsHidden()
            VStack(alignment: .leading, spacing: 2) {
                Text(rule.id)
                    .font(Theme.mono(12))
                    .foregroundStyle(Theme.ink)
                if let p = rule.prompt, !p.isEmpty {
                    Text(p)
                        .font(Theme.tiny())
                        .foregroundStyle(Theme.inkTertiary)
                        .lineLimit(1)
                }
            }
            Spacer(minLength: 8)
            Text(rule.source)
                .font(Theme.caption())
                .foregroundStyle(Theme.inkSecondary)
            Button(role: .destructive, action: { deleteRule(rule) }) {
                Image(systemName: "trash")
            }
            .buttonStyle(.plain)
            .font(Theme.caption())
            .foregroundStyle(Theme.inkTertiary)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 9)
    }

    @ViewBuilder
    private func rowLine<Content: View>(@ViewBuilder _ content: () -> Content) -> some View {
        HStack { content(); Spacer() }
            .padding(.horizontal, 14)
            .padding(.vertical, 11)
    }

    // ─── Data flow ────────────────────────────────────────────────────────────

    private func reload() {
        isLoading = true
        loadError = nil
        Task { @MainActor in
            do {
                let url = SettingsAPI.baseURL.appendingPathComponent("api/triggers")
                let (data, response) = try await URLSession.shared.data(from: url)
                guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                    let code = (response as? HTTPURLResponse)?.statusCode ?? -1
                    self.loadError = "HTTP \(code)"
                    self.isLoading = false
                    return
                }
                let decoded = try JSONDecoder().decode([TriggerRuleDTO].self, from: data)
                self.rules = decoded
                self.isLoading = false
            } catch {
                self.loadError = error.localizedDescription
                self.isLoading = false
            }
        }
    }

    /// Optimistic toggle: flip the local row first so the UI is snappy,
    /// then POST in the background. On HTTP failure roll back the local
    /// row and surface a one-line error.
    private func setEnabled(_ rule: TriggerRuleDTO, _ newValue: Bool) {
        guard let idx = rules.firstIndex(where: { $0.id == rule.id }) else { return }
        let prev = rules[idx].enabled
        rules[idx].enabled = newValue
        lastToggleError = nil
        Task { @MainActor in
            do {
                var req = URLRequest(url: SettingsAPI.baseURL
                    .appendingPathComponent("api/triggers/\(rule.id)/enabled"))
                req.httpMethod = "POST"
                req.setValue("application/json", forHTTPHeaderField: "Content-Type")
                req.setValue(SettingsAPI.csrfValue, forHTTPHeaderField: SettingsAPI.csrfHeader)
                req.httpBody = try JSONSerialization.data(
                    withJSONObject: ["enabled": newValue], options: []
                )
                let (_, response) = try await URLSession.shared.data(for: req)
                guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                    let code = (response as? HTTPURLResponse)?.statusCode ?? -1
                    // Roll back optimistic flip
                    if let i2 = self.rules.firstIndex(where: { $0.id == rule.id }) {
                        self.rules[i2].enabled = prev
                    }
                    self.lastToggleError = "切换失败 (HTTP \(code))"
                    return
                }
            } catch {
                if let i2 = self.rules.firstIndex(where: { $0.id == rule.id }) {
                    self.rules[i2].enabled = prev
                }
                self.lastToggleError = "切换失败: \(error.localizedDescription)"
            }
        }
    }

    private func deleteRule(_ rule: TriggerRuleDTO) {
        let previous = rules
        rules.removeAll { $0.id == rule.id }
        lastToggleError = nil
        Task { @MainActor in
            do {
                var req = URLRequest(url: SettingsAPI.baseURL
                    .appendingPathComponent("api/triggers/\(rule.id)/delete"))
                req.httpMethod = "POST"
                req.setValue("application/json", forHTTPHeaderField: "Content-Type")
                req.setValue(SettingsAPI.csrfValue, forHTTPHeaderField: SettingsAPI.csrfHeader)
                req.httpBody = try JSONSerialization.data(withJSONObject: [:], options: [])
                let (_, response) = try await URLSession.shared.data(for: req)
                guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                    let code = (response as? HTTPURLResponse)?.statusCode ?? -1
                    self.rules = previous
                    self.lastToggleError = "删除失败 (HTTP \(code))"
                    return
                }
            } catch {
                self.rules = previous
                self.lastToggleError = "删除失败: \(error.localizedDescription)"
            }
        }
    }
}

struct ConnectorsListSection: View {
    @ObservedObject var onboarding: OnboardingState
    @State private var connectors: [ConnectorDTO] = []
    @State private var loadError: String?
    @State private var isLoading: Bool = false
    @State private var lastToggleError: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                Text("已连接")
                    .font(Theme.title())
                    .foregroundStyle(Theme.ink)
            }
            cardBody
        }
        .onAppear { reload() }
    }

    @ViewBuilder
    private var cardBody: some View {
        VStack(alignment: .leading, spacing: 0) {
            if isLoading && connectors.isEmpty {
                rowLine {
                    Text("读取中")
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkTertiary)
                }
            } else if let err = loadError, connectors.isEmpty {
                rowLine {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("无法连接 daemon")
                            .font(Theme.caption())
                            .foregroundStyle(Theme.borderline)
                        Text(err)
                            .font(Theme.tiny())
                            .foregroundStyle(Theme.inkTertiary)
                    }
                }
            } else {
                if connectors.isEmpty && isLoading {
                    rowLine {
                        Text("读取中")
                            .font(Theme.caption())
                            .foregroundStyle(Theme.inkSecondary)
                    }
                } else {
                    connectorRows
                }
            }
            HStack(spacing: 12) {
                Button(action: { reload() }) {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.plain)
                .font(Theme.tiny())
                .foregroundStyle(Theme.accent)
                Spacer()
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 9)
            if let lastToggleError {
                Text(lastToggleError)
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.borderline)
                    .padding(.horizontal, 14)
                    .padding(.bottom, 9)
            }
        }
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(Theme.canvas)
                .overlay(
                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                        .strokeBorder(Theme.hairline, lineWidth: 0.5)
                )
        )
    }

    @ViewBuilder
    private var connectorRows: some View {
        if let feishu = connectorByID("feishu") {
            connectorServiceRow(feishu)
            Divider().opacity(0.3)
        }
        ConnectorPermissionRow(
            name: "屏幕录制",
            summary: connectorByID("screen")?.summary ?? "当前屏幕截图与 screen summary",
            granted: onboarding.screenRecordingGranted,
            action: { Permissions.requestScreenRecording() }
        )
        Divider().opacity(0.3)
        ConnectorPermissionRow(
            name: "日历",
            summary: "只读读取未来日程",
            granted: onboarding.calendarGranted,
            action: { onboarding.requestCalendar() }
        )
        Divider().opacity(0.3)
        ConnectorPermissionRow(
            name: "提醒事项",
            summary: "只读读取未完成提醒事项",
            granted: onboarding.remindersGranted,
            action: { onboarding.requestReminders() }
        )
        Divider().opacity(0.3)
        ConnectorPermissionRow(
            name: "麦克风",
            summary: "语音唤醒与 Chat 语音输入",
            granted: onboarding.microphoneGranted,
            action: { onboarding.requestMicrophone() }
        )
    }

    @ViewBuilder
    private func connectorServiceRow(_ c: ConnectorDTO) -> some View {
        HStack(alignment: .center, spacing: 10) {
            Circle()
                .fill(statusColor(for: c.status))
                .frame(width: 7, height: 7)
            VStack(alignment: .leading, spacing: 2) {
                Text(displayName(c.name))
                    .font(Theme.body())
                    .foregroundStyle(Theme.ink)
                Text(c.summary)
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkTertiary)
                    .lineLimit(2)
            }
            Spacer()
            Toggle("", isOn: Binding(
                get: { c.enabled },
                set: { setEnabled(c, $0) }
            ))
            .labelsHidden()
            .toggleStyle(.switch)
            .controlSize(.small)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
    }

    private func connectorByID(_ id: String) -> ConnectorDTO? {
        connectors.first { $0.id.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == id }
    }

    private func setScreenEnabled(_ newValue: Bool) {
        if newValue && !onboarding.screenRecordingGranted {
            Permissions.requestScreenRecording()
        }
        if let screen = connectorByID("screen") {
            setEnabled(screen, newValue)
        }
    }

    private func permissionEnabledBinding(
        _ connectorID: String,
        granted: Bool,
        action: @escaping () -> Void
    ) -> Binding<Bool> {
        Binding(
            get: { connectorByID(connectorID)?.enabled ?? true },
            set: { newValue in
                guard let connector = connectorByID(connectorID) else {
                    if newValue && !granted {
                        action()
                    }
                    return
                }
                setEnabled(connector, newValue)
            }
        )
    }

    @ViewBuilder
    private func rowLine<Content: View>(@ViewBuilder _ content: () -> Content) -> some View {
        HStack { content(); Spacer() }
            .padding(.horizontal, 14)
            .padding(.vertical, 11)
    }

    private func statusColor(for status: String) -> Color {
        switch status {
        case "active":         return Theme.onTrack
        case "configured":     return Theme.onTrack
        case "offline":        return Theme.borderline
        case "not_configured": return Theme.borderline
        case "disabled":       return Theme.inkTertiary
        default:               return Theme.inkTertiary // idle / unknown
        }
    }

    private func displayName(_ raw: String) -> String {
        switch raw {
        case "screen": return "屏幕"
        case "feishu": return "飞书"
        case "macos_pim": return "日历与提醒"
        default: return raw
        }
    }

    private func reload() {
        isLoading = true
        loadError = nil
        Task { @MainActor in
            do {
                let url = SettingsAPI.baseURL.appendingPathComponent("api/connectors")
                let (data, response) = try await URLSession.shared.data(from: url)
                guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                    let code = (response as? HTTPURLResponse)?.statusCode ?? -1
                    self.loadError = "HTTP \(code)"
                    self.isLoading = false
                    return
                }
                let decoded = try JSONDecoder().decode([ConnectorDTO].self, from: data)
                self.connectors = decoded
                onboarding.refreshPermissionStatus()
                self.isLoading = false
            } catch {
                self.loadError = error.localizedDescription
                self.isLoading = false
            }
        }
    }

    private func setEnabled(_ connector: ConnectorDTO, _ newValue: Bool) {
        guard let idx = connectors.firstIndex(where: { $0.id == connector.id }) else { return }
        let prev = connectors[idx].enabled
        connectors[idx].enabled = newValue
        lastToggleError = nil
        Task { @MainActor in
            do {
                var req = URLRequest(url: SettingsAPI.baseURL
                    .appendingPathComponent("api/connectors/\(connector.id)/enabled"))
                req.httpMethod = "POST"
                req.setValue("application/json", forHTTPHeaderField: "Content-Type")
                req.setValue(SettingsAPI.csrfValue, forHTTPHeaderField: SettingsAPI.csrfHeader)
                req.httpBody = try JSONSerialization.data(
                    withJSONObject: ["enabled": newValue], options: []
                )
                let (_, response) = try await URLSession.shared.data(for: req)
                guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                    let code = (response as? HTTPURLResponse)?.statusCode ?? -1
                    if let rollback = self.connectors.firstIndex(where: { $0.id == connector.id }) {
                        self.connectors[rollback].enabled = prev
                    }
                    self.lastToggleError = "切换失败 (HTTP \(code))"
                    return
                }
                reload()
            } catch {
                if let rollback = self.connectors.firstIndex(where: { $0.id == connector.id }) {
                    self.connectors[rollback].enabled = prev
                }
                self.lastToggleError = "切换失败: \(error.localizedDescription)"
            }
        }
    }
}

struct ConnectorPermissionRow: View {
    let name: String
    let summary: String
    let granted: Bool
    let action: () -> Void

    var body: some View {
        HStack(alignment: .center, spacing: 10) {
            Circle()
                .fill(granted ? Theme.onTrack : Theme.borderline)
                .frame(width: 7, height: 7)
            VStack(alignment: .leading, spacing: 2) {
                Text(name)
                    .font(Theme.body())
                    .foregroundStyle(Theme.ink)
                Text(granted ? summary : "需要授权")
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkTertiary)
                    .lineLimit(2)
            }
            Spacer()
            let title = granted ? "已授权" : "授权"
            ConnectorActionButton(title: title, disabled: granted) {
                if !granted {
                    action()
                }
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
    }
}

struct ConnectorActionButton: View {
    let title: String
    var disabled: Bool = false
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            Text(title)
                .font(Theme.caption())
                .foregroundStyle(disabled ? Theme.inkQuat : Theme.ink)
                .padding(.horizontal, 12)
                .padding(.vertical, 7)
                .background(
                    Capsule(style: .continuous)
                        .fill(Theme.panel)
                        .overlay(
                            Capsule(style: .continuous)
                                .strokeBorder(Theme.hairline, lineWidth: 0.7)
                        )
                )
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .disabled(disabled)
    }
}

struct PermRow: View {
    let name: String
    let sub: String?
    let granted: Bool
    let action: () -> Void

    init(name: String, sub: String? = nil, granted: Bool, action: @escaping () -> Void) {
        self.name = name
        self.sub = sub
        self.granted = granted
        self.action = action
    }

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Circle()
                .fill(granted ? Theme.onTrack : Theme.borderline)
                .frame(width: 6, height: 6)
                .padding(.top, 7)
            VStack(alignment: .leading, spacing: 3) {
                Text(name)
                    .font(Theme.body())
                    .foregroundStyle(Theme.ink)
                if let sub = sub {
                    Text(sub)
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkSecondary)
                        .lineSpacing(3)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: 8)
            if granted {
                Text("已开启")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkSecondary)
                    .padding(.top, 4)
            } else {
                Button("前往开启", action: action)
                    .buttonStyle(.plain)
                    .font(Theme.caption())
                    .foregroundStyle(Theme.accent)
                    .padding(.top, 4)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 11)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(Theme.canvas)
                .overlay(
                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                        .strokeBorder(Theme.hairline, lineWidth: 0.5)
                )
        )
    }
}
