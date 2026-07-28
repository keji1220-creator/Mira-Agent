import SwiftUI
import AppKit

struct ConnectorsPaneView: View {
    @ObservedObject var onboarding: OnboardingState

    var body: some View {
        ScrollView(showsIndicators: true) {
            VStack(alignment: .leading, spacing: 28) {
                header
                ConnectorsPermissionSection(onboarding: onboarding, includeMicrophone: false)
            }
            .padding(.horizontal, 44)
            .padding(.top, 32)
            .padding(.bottom, 40)
            .frame(maxWidth: 820, alignment: .leading)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("插件")
                .font(Theme.display())
                .foregroundStyle(Theme.ink)
        }
    }

}

private enum ConnectorsAPI {
    static let baseURL = URL(string: "http://localhost:9711")!
    static let csrfHeader = "X-Requested-With"
    static let csrfValue = "trace-platform"
}

struct ConnectorsPermissionSection: View {
    @ObservedObject var onboarding: OnboardingState
    let includeMicrophone: Bool
    @State private var connectors: [ConnectorDTO] = []
    @State private var loadError: String?
    @State private var isLoading = false
    @State private var notice: String?
    @State private var pendingFeishuAuth: FeishuAuthPending?
    @State private var isAuthorizingFeishu = false
    @State private var feishuAuthPollTask: Task<Void, Never>?

    init(onboarding: OnboardingState, includeMicrophone: Bool = true) {
        self.onboarding = onboarding
        self.includeMicrophone = includeMicrophone
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            VStack(alignment: .leading, spacing: 0) {
                if isLoading && connectors.isEmpty {
                    rowLine {
                        Text("读取中")
                            .font(Theme.caption())
                            .foregroundStyle(Theme.inkTertiary)
                    }
                } else if let loadError, connectors.isEmpty {
                    rowLine {
                        Text("无法连接 daemon：\(loadError)")
                            .font(Theme.caption())
                            .foregroundStyle(Theme.borderline)
                    }
                } else {
                    connectorRows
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
                if let notice {
                    Text(notice)
                        .font(Theme.tiny())
                        .foregroundStyle(Theme.inkTertiary)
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
        .onAppear {
            reload()
            startFeishuAuthorizationPollingIfNeeded()
        }
        .onDisappear {
            stopFeishuAuthorizationPolling()
        }
        .onReceive(NotificationCenter.default.publisher(
            for: NSApplication.didBecomeActiveNotification
        )) { _ in
            refreshPermissionStatusAndReload(poll: true)
            reconcileFeishuPendingState()
            if pendingFeishuAuth != nil || FeishuAuthFlow.loadPending() != nil {
                completeFeishuAuthorization(silent: true)
            }
        }
    }

    @ViewBuilder
    private var connectorRows: some View {
        if let feishu = connectorByID("feishu") {
            serviceConnectorRow(feishu)
            Divider().opacity(0.3)
        }
        permissionConnectorRow(
            "screen",
            name: "屏幕录制",
            summary: "屏幕截图与屏幕记忆",
            granted: effectivePermissionGranted("screen", fallback: onboarding.screenRecordingGranted),
            action: { requestScreenRecordingFromConnector() }
        )
        Divider().opacity(0.3)
        permissionConnectorRow(
            "calendar",
            name: "日历",
            summary: "只读读取未来日程",
            granted: effectivePermissionGranted("calendar", fallback: onboarding.calendarGranted),
            action: { requestCalendarFromConnector() }
        )
        Divider().opacity(0.3)
        permissionConnectorRow(
            "reminders",
            name: "提醒事项",
            summary: "只读读取未完成提醒事项",
            granted: effectivePermissionGranted("reminders", fallback: onboarding.remindersGranted),
            action: { requestRemindersFromConnector() }
        )
        if includeMicrophone {
            Divider().opacity(0.3)
            permissionConnectorRow(
                "microphone",
                name: "麦克风",
                summary: "右 Command 语音唤醒与语音输入",
                granted: effectivePermissionGranted("microphone", fallback: onboarding.microphoneGranted),
                action: {
                    onboarding.requestMicrophone { granted in
                        Task { @MainActor in
                            try? await persistConnectorPermissionStatus("microphone", granted: granted)
                            refreshPermissionStatusAndReload(poll: true)
                        }
                    }
                }
            )
        }
    }

    private func permissionConnectorRow(
        _ connectorID: String,
        name: String,
        summary: String,
        granted: Bool,
        action: @escaping () -> Void
    ) -> some View {
        ConnectorPermissionRow(
            name: name,
            summary: permissionDisplaySummary(connectorID, fallback: summary),
            granted: granted,
            action: action
        )
    }

    private func permissionDisplaySummary(_ connectorID: String, fallback: String) -> String {
        guard let connector = connectorByID(connectorID) else { return fallback }
        if !connector.enabled { return "已暂停" }
        switch (connector.permissionStatus ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased() {
        case "granted":
            if ["offline", "needs_attention"].contains(connector.status),
               !connector.summary.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                return connector.summary
            }
            return "已授权"
        case "denied":
            return "需要授权"
        default:
            break
        }
        if ["offline", "needs_attention"].contains(connector.status),
           !connector.summary.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return connector.summary
        }
        return fallback
    }

    private func effectivePermissionGranted(_ connectorID: String, fallback: Bool) -> Bool {
        guard let connector = connectorByID(connectorID) else { return fallback }
        switch (connector.permissionStatus ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased() {
        case "granted", "not_required":
            return true
        case "denied":
            return false
        default:
            break
        }
        switch connector.status.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "active", "configured":
            return true
        default:
            return fallback
        }
    }

    private func serviceConnectorRow(_ connector: ConnectorDTO) -> some View {
        let authorized = isConnectorAuthorized(connector)
        return HStack(alignment: .center, spacing: 10) {
            Circle()
                .fill(statusColor(for: connector.status, authorized: authorized))
                .frame(width: 7, height: 7)
            VStack(alignment: .leading, spacing: 2) {
                Text(displayName(connector.name))
                    .font(Theme.body())
                    .foregroundStyle(Theme.ink)
                Text(connectorDisplaySummary(connector, authorized: authorized))
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkTertiary)
                    .lineLimit(2)
                if authorized, connector.status == "needs_attention",
                   connector.hasSyncDiagnostic {
                    Text(connector.syncDiagnosticLabel)
                        .font(Theme.tiny())
                        .foregroundStyle(Theme.inkTertiary)
                        .lineLimit(1)
                }
            }
            Spacer()
            ConnectorActionButton(
                title: connectorPrimaryActionTitle(connector, authorized: authorized),
                disabled: isAuthorizingFeishu
            ) {
                performConnectorPrimaryAction(connector, authorized: authorized)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
    }

    private func connectorPrimaryActionTitle(
        _ connector: ConnectorDTO,
        authorized: Bool
    ) -> String {
        if !connector.enabled { return "启用" }
        if connector.name == "feishu", !authorized, pendingFeishuAuth != nil {
            return "重新打开"
        }
        if authorized, connector.status == "needs_attention" {
            return "重新授权"
        }
        return authorized ? "已授权" : "授权"
    }

    private func performConnectorPrimaryAction(
        _ connector: ConnectorDTO,
        authorized: Bool
    ) {
        if !connector.enabled {
            setEnabled(connector, true)
            return
        }
        if connector.name == "feishu", pendingFeishuAuth != nil {
            if let url = pendingFeishuAuth?.openURL {
                NSWorkspace.shared.open(url)
            } else {
                startFeishuAuthorization()
            }
            return
        }
        if authorized, connector.status == "needs_attention" {
            startFeishuAuthorization()
            return
        }
        guard authorized else {
            startFeishuAuthorization()
            return
        }
        notice = "已授权"
        refreshPermissionStatusAndReload(poll: true)
    }

    @ViewBuilder
    private func rowLine<Content: View>(@ViewBuilder _ content: () -> Content) -> some View {
        HStack { content(); Spacer() }
            .padding(.horizontal, 14)
            .padding(.vertical, 11)
    }

    private func connectorByID(_ id: String) -> ConnectorDTO? {
        connectors.first { $0.id.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == id }
    }

    private func statusColor(for status: String, authorized: Bool) -> Color {
        if !authorized { return Theme.borderline }
        switch status {
        case "disabled": return Theme.inkTertiary
        case "offline": return Theme.borderline
        case "active", "configured", "needs_attention": return Theme.onTrack
        default: return Theme.inkTertiary
        }
    }

    private func displayName(_ raw: String) -> String {
        switch raw {
        case "screen": return "屏幕录制"
        case "feishu": return "飞书"
        case "calendar": return "日历"
        case "reminders": return "提醒事项"
        case "microphone": return "麦克风"
        case "macos_pim": return "日历与提醒"
        default: return raw
        }
    }

    private func connectorDisplaySummary(_ connector: ConnectorDTO, authorized: Bool) -> String {
        if connector.name == "feishu", !authorized, pendingFeishuAuth != nil {
            return "请在浏览器处理飞书登录，完成后会自动刷新"
        }
        guard authorized else { return "需要授权" }
        switch connector.name {
        case "feishu":
            let raw = (connector.authSummary ?? connector.summary)
                .trimmingCharacters(in: .whitespacesAndNewlines)
            let englishPrefix = "authenticated as "
            if raw.lowercased().hasPrefix(englishPrefix) {
                let name = String(raw.dropFirst(englishPrefix.count))
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                return name.isEmpty ? "已连接" : "已连接为 \(name)"
            }
            return raw.isEmpty ? "已连接" : raw
        case "screen":
            return connector.status == "active" ? "已授权" : "需要授权"
        case "macos_pim":
            return connector.status == "active" ? "已授权" : "需要授权"
        default:
            return connector.summary.isEmpty ? "已连接" : connector.summary
        }
    }

    private func reload() {
        isLoading = true
        loadError = nil
        Task { @MainActor in
            do {
                let url = ConnectorsAPI.baseURL.appendingPathComponent("api/connectors")
                let (data, response) = try await URLSession.shared.data(from: url)
                guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                    let code = (response as? HTTPURLResponse)?.statusCode ?? -1
                    self.loadError = "HTTP \(code)"
                    self.isLoading = false
                    return
                }
                self.connectors = try JSONDecoder().decode([ConnectorDTO].self, from: data)
                onboarding.feishuAuthorized = connectorByID("feishu").map(isConnectorAuthorized) ?? false
                reconcileFeishuPendingState()
                startFeishuAuthorizationPollingIfNeeded()
                onboarding.refreshPermissionStatus()
                self.isLoading = false
            } catch {
                self.loadError = error.localizedDescription
                self.isLoading = false
            }
        }
    }

    private func requestScreenRecordingFromConnector() {
        Permissions.requestScreenRecording()
        onboarding.refreshScreenRecordingDeep { granted in
            Task { @MainActor in
                try? await persistConnectorPermissionStatus("screen", granted: granted)
                if !granted {
                    Permissions.openScreenRecordingPane()
                }
                refreshPermissionStatusAndReload(deepScreen: true, poll: true)
            }
        }
    }

    private func requestCalendarFromConnector() {
        notice = "正在请求日历权限…"
        onboarding.requestCalendar { granted in
            Task { @MainActor in
                if granted {
                    try? await persistConnectorPermissionStatus("calendar", granted: true)
                    notice = "正在同步日历状态…"
                    refreshMacosPimIngestThenReload(poll: true)
                } else {
                    notice = "请在系统设置中允许 Mira 访问日历。"
                    refreshPermissionStatusAndReload(poll: true)
                }
            }
        }
    }

    private func requestRemindersFromConnector() {
        notice = "正在请求提醒事项权限…"
        onboarding.requestReminders { granted in
            Task { @MainActor in
                if granted {
                    try? await persistConnectorPermissionStatus("reminders", granted: true)
                    notice = "正在同步提醒事项状态…"
                    refreshMacosPimIngestThenReload(poll: true)
                } else {
                    notice = "请在系统设置中允许 Mira 访问提醒事项。"
                    refreshPermissionStatusAndReload(poll: true)
                }
            }
        }
    }

    private func refreshMacosPimIngestThenReload(poll: Bool = false) {
        onboarding.refreshPermissionStatus()
        Task { @MainActor in
            do {
                var req = URLRequest(url: ConnectorsAPI.baseURL
                    .appendingPathComponent("api/today/coming-up/refresh"))
                req.httpMethod = "POST"
                req.setValue(ConnectorsAPI.csrfValue, forHTTPHeaderField: ConnectorsAPI.csrfHeader)
                let (_, response) = try await URLSession.shared.data(for: req)
                guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
                    let code = (response as? HTTPURLResponse)?.statusCode ?? -1
                    notice = "已授权，等待 Mira 同步状态 (HTTP \(code))"
                    refreshPermissionStatusAndReload(poll: poll)
                    return
                }
                notice = nil
                refreshPermissionStatusAndReload(poll: poll)
            } catch {
                notice = "已授权，等待 Mira 同步状态"
                refreshPermissionStatusAndReload(poll: poll)
            }
        }
    }

    private func refreshPermissionStatusAndReload(deepScreen: Bool = false, poll: Bool = false) {
        if deepScreen {
            onboarding.refreshScreenRecordingDeep { _ in
                onboarding.refreshPermissionStatus()
                reload()
                if poll { schedulePermissionRefreshPolls(deepScreen: deepScreen) }
            }
        } else {
            onboarding.refreshPermissionStatus()
            reload()
            if poll { schedulePermissionRefreshPolls(deepScreen: deepScreen) }
        }
    }

    private func schedulePermissionRefreshPolls(deepScreen: Bool = false) {
        for delay in [350_000_000, 1_200_000_000, 2_500_000_000] as [UInt64] {
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: delay)
                if deepScreen {
                    onboarding.refreshScreenRecordingDeep { _ in
                        onboarding.refreshPermissionStatus()
                        reload()
                    }
                } else {
                    onboarding.refreshPermissionStatus()
                    reload()
                }
            }
        }
    }

    private func setEnabled(_ connector: ConnectorDTO, _ newValue: Bool) {
        if connector.id == "feishu", newValue, !isConnectorAuthorized(connector) {
            startFeishuAuthorization()
            return
        }
        guard let idx = connectors.firstIndex(where: { $0.id == connector.id }) else { return }
        let previous = connectors[idx].enabled
        connectors[idx].enabled = newValue
        notice = nil
        Task { @MainActor in
            do {
                try await persistConnectorEnabled(connector.id, newValue)
                reload()
            } catch {
                if let rollback = self.connectors.firstIndex(where: { $0.id == connector.id }) {
                    self.connectors[rollback].enabled = previous
                }
                self.notice = "切换失败: \(error.localizedDescription)"
            }
        }
    }

    private func persistConnectorEnabled(_ connectorID: String, _ newValue: Bool) async throws {
        var req = URLRequest(url: ConnectorsAPI.baseURL
            .appendingPathComponent("api/connectors/\(connectorID)/enabled"))
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue(ConnectorsAPI.csrfValue, forHTTPHeaderField: ConnectorsAPI.csrfHeader)
        req.httpBody = try JSONSerialization.data(
            withJSONObject: ["enabled": newValue], options: []
        )
        let (_, response) = try await URLSession.shared.data(for: req)
        guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
            let code = (response as? HTTPURLResponse)?.statusCode ?? -1
            throw FeishuAuthFlow.AuthError.commandFailed("切换失败 (HTTP \(code))")
        }
    }

    private func persistConnectorPermissionStatus(_ connectorID: String, granted: Bool) async throws {
        var req = URLRequest(url: ConnectorsAPI.baseURL
            .appendingPathComponent("api/connectors/\(connectorID)/permission"))
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue(ConnectorsAPI.csrfValue, forHTTPHeaderField: ConnectorsAPI.csrfHeader)
        req.httpBody = try JSONSerialization.data(
            withJSONObject: ["permission_status": granted ? "granted" : "denied"],
            options: []
        )
        let (_, response) = try await URLSession.shared.data(for: req)
        guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
            let code = (response as? HTTPURLResponse)?.statusCode ?? -1
            throw FeishuAuthFlow.AuthError.commandFailed("权限状态回写失败 (HTTP \(code))")
        }
    }

    private func startFeishuAuthorization() {
        notice = nil
        isAuthorizingFeishu = true
        Task { @MainActor in
            do {
                let pending = try await FeishuAuthFlow.start()
                pendingFeishuAuth = pending
                startFeishuAuthorizationPolling()
                if let url = pending.openURL {
                    NSWorkspace.shared.open(url)
                }
                if let userCode = pending.userCode, !userCode.isEmpty {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(userCode, forType: .string)
                    notice = "已打开飞书授权页，验证码已复制。完成后会自动刷新。"
                } else {
                    notice = "已打开飞书授权页。完成后会自动刷新。"
                }
            } catch {
                notice = "无法启动飞书授权: \(error.localizedDescription)"
            }
            isAuthorizingFeishu = false
        }
    }

    private func completeFeishuAuthorization(silent: Bool = false) {
        guard let pending = pendingFeishuAuth ?? FeishuAuthFlow.loadPending() else {
            if !silent {
                startFeishuAuthorization()
            }
            return
        }
        guard !isAuthorizingFeishu else { return }
        if !silent {
            notice = nil
        }
        isAuthorizingFeishu = true
        Task { @MainActor in
            do {
                try await FeishuAuthFlow.complete(pending)
                guard FeishuAuthFlow.verifyConfiguredUser(changedSince: pending.configFingerprintAtStart) else {
                    throw FeishuAuthFlow.AuthError.notVerified
                }
                try await persistConnectorEnabled("feishu", true)
                FeishuAuthFlow.clearPending()
                pendingFeishuAuth = nil
                onboarding.feishuAuthorized = true
                stopFeishuAuthorizationPolling()
                notice = "飞书授权已完成。"
                reload()
            } catch {
                if !silent {
                    notice = "飞书授权尚未完成: \(error.localizedDescription)"
                }
            }
            isAuthorizingFeishu = false
        }
    }

    private func startFeishuAuthorizationPollingIfNeeded() {
        reconcileFeishuPendingState()
        if pendingFeishuAuth != nil || FeishuAuthFlow.loadPending() != nil {
            startFeishuAuthorizationPolling()
        }
    }

    private func startFeishuAuthorizationPolling() {
        guard feishuAuthPollTask == nil else { return }
        feishuAuthPollTask = Task { @MainActor in
            defer { feishuAuthPollTask = nil }
            let deadline = Date().addingTimeInterval(180)
            while !Task.isCancelled && Date() < deadline {
                try? await Task.sleep(nanoseconds: 2_000_000_000)
                guard !Task.isCancelled else { break }
                guard pendingFeishuAuth != nil || FeishuAuthFlow.loadPending() != nil else {
                    break
                }
                reconcileFeishuPendingState()
                guard pendingFeishuAuth != nil || FeishuAuthFlow.loadPending() != nil else {
                    break
                }
                completeFeishuAuthorization(silent: true)
            }
        }
    }

    private func stopFeishuAuthorizationPolling() {
        feishuAuthPollTask?.cancel()
        feishuAuthPollTask = nil
    }

    private func reconcileFeishuPendingState(authorized: Bool? = nil) {
        let isAuthorized = authorized ?? connectorByID("feishu").map(isConnectorAuthorized) ?? false
        if isAuthorized {
            FeishuAuthFlow.clearPending()
            pendingFeishuAuth = nil
            stopFeishuAuthorizationPolling()
            clearFeishuAuthorizationNoticeIfNeeded()
            return
        }
        pendingFeishuAuth = FeishuAuthFlow.loadPending()
    }

    private func clearFeishuAuthorizationNoticeIfNeeded() {
        guard let notice else { return }
        let authNoticeFragments = [
            "飞书授权",
            "飞书登录",
            "授权页",
            "验证码",
        ]
        if authNoticeFragments.contains(where: { notice.contains($0) }) {
            self.notice = nil
        }
    }

    private func isConnectorAuthorized(_ connector: ConnectorDTO) -> Bool {
        connector.authConfigured ?? ["configured", "active", "needs_attention"].contains(connector.status)
    }
}

private extension ConnectorDTO {
    var hasSyncDiagnostic: Bool {
        guard status == "needs_attention" else { return false }
        return !(diagnosticSummary ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            || !(lastErrorKind ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    var syncDiagnosticLabel: String {
        let domain = (lastErrorDomain ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let kind = (lastErrorKind ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if !domain.isEmpty && !kind.isEmpty {
            return "同步诊断需处理：\(domain) · \(kind)"
        }
        if let diagnostic = diagnosticSummary?.trimmingCharacters(in: .whitespacesAndNewlines),
           !diagnostic.isEmpty {
            return "同步诊断需处理：\(diagnostic)"
        }
        return "同步诊断需处理"
    }
}

private struct FeishuAuthPending: Codable, Equatable {
    let deviceCode: String
    let userCode: String?
    let verificationURL: String?
    let authorizationURL: String?
    let startedAt: Date
    let configFingerprintAtStart: String?

    var openURL: URL? {
        for raw in [authorizationURL, verificationURL] {
            guard let raw, let url = URL(string: raw) else { continue }
            return url
        }
        return nil
    }
}

private enum FeishuAuthFlow {
    /// PATH for the `lark-cli` subprocess. Reuses the daemon's user-agnostic
    /// builder so `~/.npm-global/bin` is derived from NSHomeDirectory().
    private static let pathEnv = FgDaemonLaunchAgent.defaultDaemonPATH()

    static var pendingURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".focusguardian", isDirectory: true)
            .appendingPathComponent("connectors", isDirectory: true)
            .appendingPathComponent("feishu_auth_pending.json")
    }

    static func loadPending() -> FeishuAuthPending? {
        do {
            let data = try Data(contentsOf: pendingURL)
            return try JSONDecoder().decode(FeishuAuthPending.self, from: data)
        } catch {
            return nil
        }
    }

    static func clearPending() {
        try? FileManager.default.removeItem(at: pendingURL)
    }

    static func start() async throws -> FeishuAuthPending {
        let text = try await runLarkCLI(["auth", "login", "--recommend", "--no-wait", "--json"])
        let payload = try parseJSONObject(from: text)
        guard let deviceCode = lookupString(in: payload, keys: ["device_code", "deviceCode"]),
              !deviceCode.isEmpty else {
            throw AuthError.invalidResponse("missing device_code")
        }
        let pending = FeishuAuthPending(
            deviceCode: deviceCode,
            userCode: lookupString(in: payload, keys: ["user_code", "userCode"]),
            verificationURL: lookupString(in: payload, keys: [
                "verification_uri", "verification_url", "verificationURL", "url",
            ]),
            authorizationURL: lookupString(in: payload, keys: [
                "verification_uri_complete", "verification_url_complete",
                "authorization_url", "auth_url",
            ]),
            startedAt: Date(),
            configFingerprintAtStart: configFingerprint()
        )
        try savePending(pending)
        return pending
    }

    static func complete(_ pending: FeishuAuthPending) async throws {
        _ = try await runLarkCLI(["auth", "login", "--device-code", pending.deviceCode, "--json"])
    }

    static func verifyConfiguredUser(changedSince initialFingerprint: String? = nil) -> Bool {
        guard hasConfiguredUser() else { return false }
        guard let initialFingerprint, !initialFingerprint.isEmpty else {
            return true
        }
        return configFingerprint() != initialFingerprint
    }

    private static func hasConfiguredUser() -> Bool {
        let configURL = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".lark-cli", isDirectory: true)
            .appendingPathComponent("config.json")
        guard let data = try? Data(contentsOf: configURL),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let apps = obj["apps"] as? [[String: Any]] else {
            return false
        }
        for app in apps {
            guard let users = app["users"] as? [[String: Any]] else { continue }
            if users.contains(where: { user in
                let userName = (user["userName"] as? String)?
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                let openID = (user["userOpenId"] as? String)?
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                return !(userName ?? "").isEmpty || !(openID ?? "").isEmpty
            }) {
                return true
            }
        }
        return false
    }

    private static func configFingerprint() -> String {
        let configURL = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".lark-cli", isDirectory: true)
            .appendingPathComponent("config.json")
        guard let data = try? Data(contentsOf: configURL) else {
            return "missing"
        }
        let attrs = (try? FileManager.default.attributesOfItem(
            atPath: configURL.path
        )) ?? [:]
        let modified = (attrs[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
        return "\(data.count):\(modified):\(configuredUsersSignature(from: data))"
    }

    private static func configuredUsersSignature(from data: Data) -> String {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let apps = obj["apps"] as? [[String: Any]] else {
            return "no-users"
        }
        var parts: [String] = []
        for app in apps {
            let appID = (app["appId"] as? String) ?? ""
            guard let users = app["users"] as? [[String: Any]] else { continue }
            for user in users {
                let userName = (user["userName"] as? String) ?? ""
                let openID = (user["userOpenId"] as? String) ?? ""
                parts.append("\(appID):\(userName):\(openID)")
            }
        }
        return parts.sorted().joined(separator: "|")
    }

    private static func savePending(_ pending: FeishuAuthPending) throws {
        try FileManager.default.createDirectory(
            at: pendingURL.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        let data = try encoder.encode(pending)
        try data.write(to: pendingURL, options: .atomic)
    }

    private static func runLarkCLI(_ arguments: [String]) async throws -> String {
        try await Task.detached(priority: .userInitiated) {
            let process = Process()
            process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
            process.arguments = ["lark-cli"] + arguments
            var env = ProcessInfo.processInfo.environment
            env["PATH"] = pathEnv + ":" + (env["PATH"] ?? "")
            process.environment = env
            let stdout = Pipe()
            let stderr = Pipe()
            process.standardOutput = stdout
            process.standardError = stderr
            try process.run()
            process.waitUntilExit()

            let outData = stdout.fileHandleForReading.readDataToEndOfFile()
            let errData = stderr.fileHandleForReading.readDataToEndOfFile()
            let output = String(decoding: outData, as: UTF8.self)
            let errorOutput = String(decoding: errData, as: UTF8.self)
            guard process.terminationStatus == 0 else {
                throw AuthError.commandFailed(cleanError(errorOutput.isEmpty ? output : errorOutput))
            }
            return output
        }.value
    }

    private static func parseJSONObject(from text: String) throws -> [String: Any] {
        let candidates = text
            .split(separator: "\n", omittingEmptySubsequences: true)
            .map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { $0.hasPrefix("{") && $0.hasSuffix("}") }
        for candidate in candidates.reversed() {
            if let data = candidate.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                if let nested = obj["data"] as? [String: Any] {
                    return nested
                }
                return obj
            }
        }
        throw AuthError.invalidResponse("missing JSON output")
    }

    private static func lookupString(in payload: [String: Any], keys: [String]) -> String? {
        for key in keys {
            if let value = payload[key] as? String, !value.isEmpty {
                return value
            }
        }
        for value in payload.values {
            if let nested = value as? [String: Any],
               let found = lookupString(in: nested, keys: keys) {
                return found
            }
        }
        return nil
    }

    private static func cleanError(_ raw: String) -> String {
        raw
            .split(separator: "\n")
            .prefix(3)
            .joined(separator: "\n")
            .replacingOccurrences(of: #"sk-[A-Za-z0-9_\-]+"#, with: "sk-***", options: .regularExpression)
    }

    enum AuthError: LocalizedError {
        case commandFailed(String)
        case invalidResponse(String)
        case notVerified

        var errorDescription: String? {
            switch self {
            case .commandFailed(let text):
                return text.isEmpty ? "lark-cli authorization command failed" : text
            case .invalidResponse(let text):
                return "lark-cli authorization response invalid: \(text)"
            case .notVerified:
                return "飞书还没有写入登录用户，请先在浏览器完成登录后重试。"
            }
        }
    }
}

struct MacPimConnectorPermissionsSection: View {
    @ObservedObject var onboarding: OnboardingState

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                Text("Mac 权限")
                    .font(Theme.title())
                    .foregroundStyle(Theme.ink)
            }
            VStack(spacing: 10) {
                PermRow(
                    name: "屏幕录制",
                    granted: onboarding.screenRecordingGranted,
                    action: { Permissions.requestScreenRecording() }
                )
                PermRow(
                    name: "日历",
                    granted: onboarding.calendarGranted,
                    action: { onboarding.requestCalendar() }
                )
                PermRow(
                    name: "提醒事项",
                    granted: onboarding.remindersGranted,
                    action: { onboarding.requestReminders() }
                )
                PermRow(
                    name: "麦克风",
                    granted: onboarding.microphoneGranted,
                    action: { onboarding.requestMicrophone() }
                )
            }
        }
        .onAppear {
            onboarding.refreshPermissionStatus()
        }
    }
}
