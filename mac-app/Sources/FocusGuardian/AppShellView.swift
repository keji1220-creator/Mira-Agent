import SwiftUI
import AppKit

/// Carries the AgentChatModel up to AppDelegate so PointingCoordinator can
/// push captured anchors into the chat. Set once when AgentChatPaneView
/// first appears.
final class AgentChatRegistry: ObservableObject {
    /// The currently-mounted chat model (nil until the user opens the Agent
    /// tab for the first time).
    @Published var current: AgentChatModel?
}

struct AppShellView: View {
    @ObservedObject var session: FocusSession
    @ObservedObject var onboarding: OnboardingState
    @ObservedObject var appState: AppState
    let chatRegistry: AgentChatRegistry

    var body: some View {
        ZStack {
            // Single canvas covers BOTH onboarding and the main shell.
            // No setFrame, no jitter, no abrupt theme switch.
            Theme.canvas.ignoresSafeArea()

            Group {
                if onboarding.didFinish {
                    MainShellView(session: session, appState: appState, onboarding: onboarding, chatRegistry: chatRegistry)
                } else {
                    OnboardingView(state: onboarding)
                }
            }
            .transition(.opacity)
        }
        // Anchor the whole hosting view to the window's content size — without
        // this, internal Spacer()s propagate "give me infinity" up to NSHosting
        // and macOS happily makes the window 2700px tall. maxHeight here means
        // "fit whatever the window gives you, no more no less."
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .animation(.easeInOut(duration: 0.32), value: onboarding.didFinish)
    }
}

enum SidebarTab: String, CaseIterable, Identifiable, Hashable {
    case today, hermes, automation, connectors, settings
    case session, agent, timeline, memory, trace

    var id: String { rawValue }
    var label: String {
        switch self {
        case .today: return "今日"
        // The `.hermes` route key is retained for runtime compatibility; the
        // user-facing label describes its function: "对话" — the canonical
        // chat entry, with a multi-session sidebar.
        case .hermes: return "对话"
        case .automation: return "定时任务"
        case .connectors: return "插件"
        // Legacy diagnostic routes are compiled but hidden by default.
        case .agent: return "对话 (旧)"
        case .session: return "会话 (旧)"
        case .timeline: return "时间线"
        case .memory: return "记忆"
        // Inline trace viewer (WKWebView → localhost:9711).
        case .trace: return "Trace"
        case .settings: return "设置"
        }
    }
    var systemImage: String {
        switch self {
        case .today: return "house"
        case .session: return "circle.dotted"
        case .agent: return "bubble.left.and.bubble.right"
        case .hermes: return "bubble.left.and.bubble.right"   // 升为主对话 → 用聊天图标
        case .automation: return "bolt.horizontal.circle"
        case .connectors: return "point.3.connected.trianglepath.dotted"
        case .timeline: return "clock.arrow.circlepath"
        case .memory: return "tray.full"
        case .trace: return "magnifyingglass"
        case .settings: return "slider.horizontal.3"
        }
    }

    /// Whether this tab is shown in the sidebar by default.
    /// Legacy and diagnostic tabs remain compiled and routable but are hidden
    /// from the default sidebar. Screen capture and local sensors operate
    /// independently of the focus-session route.
    /// Set FG_DEVELOPER_DIAGNOSTICS=1 (or legacy FG_LEGACY_TABS=1) to keep
    /// diagnostics / regression tabs visible.
    var visibleByDefault: Bool {
        switch self {
        case .today, .hermes, .automation, .connectors:
            return true
        case .settings, .agent, .session, .timeline, .memory, .trace:
            return Self.developerDiagnosticsEnabled
        }
    }

    private static var developerDiagnosticsEnabled: Bool {
        let env = ProcessInfo.processInfo.environment
        for key in ["FG_DEVELOPER_DIAGNOSTICS", "FG_LEGACY_TABS"] {
            if let value = env[key]?.lowercased(),
               ["1", "true", "yes", "on"].contains(value) {
                return true
            }
        }
        return false
    }

    static var defaultLanding: SidebarTab {
        if visibleTabs.contains(.today) {
            return .today
        }
        return visibleTabs.first ?? .hermes
    }

    static var visibleTabs: [SidebarTab] {
        let productTabs: [SidebarTab] = [.today, .hermes, .automation, .connectors]
        let diagnosticsTabs: [SidebarTab] = [.settings, .session, .agent, .timeline, .memory, .trace]
        let ordered = productTabs + diagnosticsTabs
        return ordered.filter { $0.visibleByDefault }
    }
}

private extension SidebarTab {
    var isDeveloperDiagnostic: Bool {
        switch self {
        case .settings, .session, .agent, .timeline, .memory, .trace:
            return true
        default:
            return false
        }
    }
}

struct MainShellView: View {
    @ObservedObject var session: FocusSession
    @ObservedObject var appState: AppState
    @ObservedObject var onboarding: OnboardingState
    let chatRegistry: AgentChatRegistry
    @State private var tab: SidebarTab = SidebarTab.defaultLanding
    @State private var selectedPrimaryTab: SidebarTab? = SidebarTab.defaultLanding
    @State private var hermesNavigation = HermesNavigationSlot()
    @StateObject private var hermesChatModel = HermesChatModel()
    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 0) {
                CustomSidebar(
                    tab: $tab,
                    session: session,
                    appState: appState,
                    onboarding: onboarding,
                    selectedPrimaryTab: $selectedPrimaryTab,
                    hermesNavigation: $hermesNavigation
                )
                VerticalDivider()
                DetailContent(
                    tab: tab,
                    session: session,
                    appState: appState,
                    onboarding: onboarding,
                    chatRegistry: chatRegistry,
                    hermesChatModel: hermesChatModel,
                    hermesNavigation: $hermesNavigation
                )
            }
        }
        .frame(minWidth: 960, minHeight: 680)
        // AppDelegate posts .fgSwitchSidebarTab when the user clicks
        // OPEN_CHAT on a KAIROS notification (we want to land on the Hermes
        // pane). Decoupled via NotificationCenter so AppDelegate doesn't
        // need a reference to this view.
        .onReceive(NotificationCenter.default.publisher(for: .fgSwitchSidebarTab)) { note in
            guard let raw = note.userInfo?["tab"] as? String,
                  let target = SidebarTab(rawValue: raw) else { return }
            withAnimation(.easeInOut(duration: 0.18)) {
                tab = target
                selectedPrimaryTab = target
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .fgOpenAgentSession)) { note in
            guard let sid = note.userInfo?["session_id"] as? String else { return }
            hermesNavigation.openSession(
                id: sid,
                storageRef: note.userInfo?["storage_ref"] as? String,
                resume: (note.userInfo?["resume"] as? Bool) ?? false
            )
            withAnimation(.easeInOut(duration: 0.18)) {
                tab = .hermes
                selectedPrimaryTab = nil
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .fgStartHermesNewChat)) { _ in
            hermesNavigation.requestNewChatDraft()
            withAnimation(.easeInOut(duration: 0.18)) {
                tab = .hermes
                selectedPrimaryTab = .hermes
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .fgStartHermesPrompt)) { note in
            guard let prompt = note.userInfo?["prompt"] as? String,
                  !prompt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
            let paths = note.userInfo?["attachment_paths"] as? [String] ?? []
            let labels = note.userInfo?["attachment_labels"] as? [String] ?? []
            let attachments = paths.enumerated().map { idx, rawPath in
                let label = idx < labels.count ? labels[idx] : nil
                return HermesPromptAttachment(path: rawPath, label: label)
            }
            hermesNavigation.requestPrompt(prompt, attachments: attachments)
            withAnimation(.easeInOut(duration: 0.18)) {
                tab = .hermes
                selectedPrimaryTab = .hermes
            }
        }
    }
}

private struct VerticalDivider: View {
    var body: some View {
        Rectangle().fill(Theme.separator.opacity(0.72)).frame(width: 0.5)
    }
}

// MARK: - Sidebar

private struct CustomSidebar: View {
    @Binding var tab: SidebarTab
    @ObservedObject var session: FocusSession
    @ObservedObject var appState: AppState
    @ObservedObject var onboarding: OnboardingState
    @Binding var selectedPrimaryTab: SidebarTab?
    @Binding var hermesNavigation: HermesNavigationSlot
    @StateObject private var sessionList = SessionListModel()

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            // Top — leave space for traffic lights, then brand
            Spacer().frame(height: 28)

            Text("Mira")
                .font(Theme.serifTitle(21))
                .foregroundStyle(Theme.ink)
                .padding(.leading, 8)
            .padding(.horizontal, 14)

            Spacer().frame(height: 22)

            VStack(spacing: 1) {
                ForEach(SidebarTab.visibleTabs) { t in
                    if t == .settings && SidebarTab.visibleTabs.contains(where: { $0.isDeveloperDiagnostic }) {
                        diagnosticsDivider
                    }
                    SidebarRow(tab: t, selected: selectedPrimaryTab == t) {
                        if t == .hermes {
                            sessionList.selected = nil
                            hermesNavigation.requestNewChatDraft()
                        }
                        withAnimation(.easeInOut(duration: 0.18)) {
                            tab = t
                            selectedPrimaryTab = t
                        }
                    }
                }
            }
            .padding(.horizontal, 8)

            conversationList
                .padding(.top, 10)

            Spacer(minLength: 12)
        }
        .frame(width: 246)
        .background(Theme.sidebar)
        .onAppear { sessionList.refresh() }
        .onReceive(NotificationCenter.default.publisher(for: .fgAgentSessionUpdated)) { _ in
            sessionList.refresh()
        }
    }

    private var diagnosticsDivider: some View {
        HStack(spacing: 8) {
            Rectangle().fill(Theme.hairline).frame(height: 0.5)
            Text("诊断")
                .font(Theme.tiny())
                .foregroundStyle(Theme.inkTertiary)
            Rectangle().fill(Theme.hairline).frame(height: 0.5)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 8)
    }

    private var conversationList: some View {
        VStack(spacing: 0) {
            SessionListView(
                model: sessionList,
                onSelect: { selected in
                    sessionList.selected = selected.sessionID
                    withAnimation(.easeInOut(duration: 0.18)) {
                        tab = .hermes
                        selectedPrimaryTab = nil
                    }
                    DispatchQueue.main.async {
                        var userInfo: [String: Any] = ["session_id": selected.sessionID]
                        if let storageRef = selected.storageRef {
                            userInfo["storage_ref"] = storageRef
                        }
                        NotificationCenter.default.post(
                            name: .fgOpenAgentSession,
                            object: nil,
                            userInfo: userInfo
                        )
                    }
                },
                onNewChat: {
                    sessionList.selected = nil
                    withAnimation(.easeInOut(duration: 0.18)) {
                        tab = .hermes
                        selectedPrimaryTab = .hermes
                    }
                    DispatchQueue.main.async {
                        NotificationCenter.default.post(name: .fgStartHermesNewChat, object: nil)
                    }
                    sessionList.refresh()
                },
                onDelete: { selected in
                    let deletingCurrent = sessionList.selected == selected.sessionID
                    sessionList.delete(selected)
                    if deletingCurrent {
                        withAnimation(.easeInOut(duration: 0.18)) {
                            tab = .hermes
                            selectedPrimaryTab = .hermes
                        }
                        DispatchQueue.main.async {
                            NotificationCenter.default.post(name: .fgStartHermesNewChat, object: nil)
                        }
                    }
                }
            )
        }
        .frame(minHeight: 0, maxHeight: .infinity)
    }

}

private struct SidebarRow: View {
    let tab: SidebarTab
    let selected: Bool
    let action: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            HStack(spacing: 10) {
                Image(systemName: tab.systemImage)
                    .font(.system(size: 14, weight: selected ? .semibold : .regular))
                    .foregroundStyle(selected ? Theme.ink : Theme.inkSecondary)
                    .frame(width: 22, height: 22, alignment: .center)
                Text(tab.label)
                    .font(.system(size: 13, weight: selected ? .medium : .regular))
                    .foregroundStyle(selected ? Theme.ink : Theme.inkSecondary)
                Spacer()
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 12)
            .padding(.vertical, 7)
            .background(
                RoundedRectangle(cornerRadius: Theme.radiusRow, style: .continuous)
                    .fill(selected ? Theme.selectedRow : (hovering ? Theme.surfaceHover : .clear))
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
    }
}

// MARK: - Detail content

private struct DetailContent: View {
    let tab: SidebarTab
    @ObservedObject var session: FocusSession
    @ObservedObject var appState: AppState
    @ObservedObject var onboarding: OnboardingState
    let chatRegistry: AgentChatRegistry
    let hermesChatModel: HermesChatModel
    @Binding var hermesNavigation: HermesNavigationSlot

    var body: some View {
        ZStack {
            Theme.panel.ignoresSafeArea()

            Group {
                switch tab {
                case .today: TodayPaneView()
                case .session: SessionPaneView(session: session, appState: appState)
                case .agent: AgentChatPaneView(appState: appState,
                                               registerModel: { [weak chatRegistry] m in
                                                   // m is non-nil when the pane appears,
                                                   // nil when it disappears (so the HUD
                                                   // built-in answer flow can resume).
                                                   chatRegistry?.current = m
                                               })
                case .hermes:
                    HermesChatPaneView(
                        model: hermesChatModel,
                        pendingNavigation: $hermesNavigation
                    )
                case .automation: AutomationPaneView()
                case .connectors: ConnectorsPaneView(onboarding: onboarding)
                case .timeline: TimelinePaneView(appState: appState)
                case .memory: MemoryPaneView(appState: appState)
                case .trace: TraceTabView()
                case .settings: SettingsPaneView(appState: appState, onboarding: onboarding)
                }
            }
            .transition(.opacity)
            .id(tab)
        }
        .animation(.easeInOut(duration: 0.18), value: tab)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

// MARK: - Visual effect background (kept for potential reuse)

struct VisualEffectBackground: NSViewRepresentable {
    var material: NSVisualEffectView.Material = .underWindowBackground
    var blendingMode: NSVisualEffectView.BlendingMode = .behindWindow

    func makeNSView(context: Context) -> NSVisualEffectView {
        let v = NSVisualEffectView()
        v.material = material
        v.blendingMode = blendingMode
        v.state = .active
        return v
    }

    func updateNSView(_ nsView: NSVisualEffectView, context: Context) {
        nsView.material = material
        nsView.blendingMode = blendingMode
    }
}
