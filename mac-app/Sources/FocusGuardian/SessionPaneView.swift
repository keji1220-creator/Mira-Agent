import SwiftUI

struct SessionPaneView: View {
    @ObservedObject var session: FocusSession
    @ObservedObject var appState: AppState
    @State private var goalDrafts: [String] = [""]
    @FocusState private var focusedGoal: Int?

    var body: some View {
        // Read content takes full width but inner column caps at 820 and
        // centers — readable on small displays, never crushed, never stretched
        // on huge displays.
        ScrollView(showsIndicators: false) {
            HStack(spacing: 0) {
                Spacer(minLength: 0)
                VStack(alignment: .leading, spacing: 0) {
                    header.padding(.bottom, 22)
                    if session.isRunning {
                        runningContent
                    } else {
                        idleContent
                    }
                }
                .frame(maxWidth: 820, alignment: .leading)
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 32)
            .padding(.top, 36)
            .padding(.bottom, 40)
        }
    }

    // MARK: - Header

    private var header: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                Text(session.isRunning ? "本次会话" : "新会话")
                    .font(Theme.display())
                    .foregroundStyle(Theme.ink)
                Spacer()
                if session.isRunning, let start = session.sessionStart {
                    Text(elapsedString(from: start))
                        .font(Theme.mono(13))
                        .foregroundStyle(Theme.inkSecondary)
                        .monospacedDigit()
                }
            }
            if session.isRunning, !session.goals.isEmpty {
                goalChipFlow(goals: session.goals)
            } else if !session.isRunning {
                Text("告诉它你要做什么。它会在你漂走时温和提醒。")
                    .font(Theme.body())
                    .foregroundStyle(Theme.inkSecondary)
            }
        }
    }

    private func goalChipFlow(goals: [String]) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            ForEach(Array(goals.enumerated()), id: \.offset) { idx, g in
                HStack(spacing: 8) {
                    Text("\(idx + 1)")
                        .font(Theme.mono(10))
                        .foregroundStyle(Theme.inkTertiary)
                        .frame(width: 14, height: 14)
                        .background(
                            RoundedRectangle(cornerRadius: 3, style: .continuous)
                                .fill(Theme.surfaceHover)
                        )
                    Text(g)
                        .font(Theme.body())
                        .foregroundStyle(Theme.inkSecondary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                }
            }
        }
    }

    // MARK: - Idle (no session running)

    private var idleContent: some View {
        VStack(alignment: .leading, spacing: 24) {
            VStack(spacing: 8) {
                ForEach(Array(goalDrafts.indices), id: \.self) { idx in
                    goalRow(at: idx)
                }
                addGoalButton
                    .padding(.top, 4)
            }

            HStack(spacing: 12) {
                Button(action: startSession) {
                    HStack(spacing: 6) {
                        Text("开始守护")
                        Image(systemName: "arrow.right")
                            .font(.system(size: 11, weight: .semibold))
                    }
                    .font(Theme.bodyEmphasis())
                    .foregroundStyle(Color.white)
                    .padding(.horizontal, 16)
                    .padding(.vertical, 9)
                    .background(
                        RoundedRectangle(cornerRadius: 7, style: .continuous)
                            .fill(hasAnyValidGoal ? Theme.ink : Theme.inkQuat)
                    )
                }
                .buttonStyle(.plain)
                .disabled(!hasAnyValidGoal)
                .keyboardShortcut(.return, modifiers: [.command])

                Text("⌘↵")
                    .font(Theme.mono(11))
                    .foregroundStyle(Theme.inkTertiary)

                Spacer()
            }
            .padding(.top, 4)
        }
    }

    private var hasAnyValidGoal: Bool {
        goalDrafts.contains { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
    }

    @ViewBuilder
    private func goalRow(at idx: Int) -> some View {
        HStack(spacing: 12) {
            Text("\(idx + 1)")
                .font(Theme.mono(11))
                .foregroundStyle(Theme.inkTertiary)
                .frame(width: 18, height: 18)
                .background(
                    RoundedRectangle(cornerRadius: 4, style: .continuous)
                        .fill(Theme.surfaceHover)
                )
            TextField(
                idx == 0 ? "比如：调通后端鉴权流程" : "再加一条目标（可选）",
                text: Binding(
                    get: { goalDrafts.indices.contains(idx) ? goalDrafts[idx] : "" },
                    set: { newVal in
                        if goalDrafts.indices.contains(idx) { goalDrafts[idx] = newVal }
                    }
                )
            )
            .textFieldStyle(.plain)
            .focused($focusedGoal, equals: idx)
            .font(.system(size: 14))
            .foregroundStyle(Theme.ink)
            .padding(.vertical, 10)
            .padding(.horizontal, 14)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(Theme.canvas)
                    .overlay(
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .strokeBorder(focusedGoal == idx ? Theme.accent.opacity(0.6) : Theme.hairline,
                                          lineWidth: focusedGoal == idx ? 1.4 : 1)
                    )
            )
            .onSubmit { appendBlankGoalIfNeeded(after: idx) }

            if goalDrafts.count > 1 {
                Button {
                    removeGoal(at: idx)
                } label: {
                    Image(systemName: "minus.circle.fill")
                        .font(.system(size: 14))
                        .foregroundStyle(Theme.inkTertiary)
                }
                .buttonStyle(.plain)
                .help("删除")
            }
        }
    }

    private var addGoalButton: some View {
        Button {
            goalDrafts.append("")
            focusedGoal = goalDrafts.count - 1
        } label: {
            HStack(spacing: 5) {
                Image(systemName: "plus").font(.system(size: 10, weight: .medium))
                Text("再加一条").font(Theme.caption())
            }
            .foregroundStyle(Theme.inkSecondary)
            .padding(.vertical, 6)
            .padding(.horizontal, 11)
            .overlay(
                RoundedRectangle(cornerRadius: 6, style: .continuous)
                    .strokeBorder(Theme.hairline, lineWidth: 1)
            )
        }
        .buttonStyle(.plain)
    }

    private func appendBlankGoalIfNeeded(after idx: Int) {
        guard idx == goalDrafts.count - 1 else {
            focusedGoal = idx + 1
            return
        }
        if !goalDrafts[idx].trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            goalDrafts.append("")
            focusedGoal = goalDrafts.count - 1
        }
    }

    private func removeGoal(at idx: Int) {
        guard goalDrafts.indices.contains(idx) else { return }
        goalDrafts.remove(at: idx)
        if goalDrafts.isEmpty { goalDrafts = [""] }
    }

    // MARK: - Running

    private var runningContent: some View {
        VStack(alignment: .leading, spacing: 26) {
            statsStrip

            // Activity stream
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Text("实时活动").sectionLabel()
                    Spacer()
                    HStack(spacing: 5) {
                        Circle()
                            .fill(appState.axAttached ? Theme.onTrack : Theme.drift)
                            .frame(width: 5, height: 5)
                        Text(appState.axAttached ? "AX + 截图" : "AX 未挂载")
                            .font(Theme.mono(10))
                            .foregroundStyle(appState.axAttached ? Theme.inkTertiary : Theme.drift)
                    }
                    if !appState.axAttached {
                        Button("打开权限") { Permissions.openAccessibilityPane() }
                            .buttonStyle(InlineLinkButtonStyle())
                    }
                }
                LiveActivityList(activities: appState.liveActivities)
            }

            // Stop button at the bottom right
            HStack {
                Spacer()
                Button(action: { session.stop() }) {
                    Text("停止守护")
                        .font(Theme.body())
                        .foregroundStyle(Theme.inkSecondary)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 7)
                        .overlay(
                            RoundedRectangle(cornerRadius: 6, style: .continuous)
                                .strokeBorder(Theme.hairline, lineWidth: 1)
                        )
                }
                .buttonStyle(.plain)
            }
            .padding(.top, 6)
        }
    }

    /// 4 numbers in one tight row — Linear-style "key metric" line.
    private var statsStrip: some View {
        HStack(spacing: 26) {
            stat("Captures", "\(appState.captureCount)", Theme.inkTertiary)
            stat("截图", "\(appState.screenshotCount)", Theme.inkTertiary)
            if appState.typingRatePerMin > 0 {
                stat("打字/min", "\(appState.typingRatePerMin)", Theme.onTrack)
            }
            if appState.focusSwitchRatePerMin > 0 {
                stat("切窗/min", "\(appState.focusSwitchRatePerMin)",
                     appState.focusSwitchRatePerMin > 6 ? Theme.drift : Theme.inkTertiary)
            }
            Spacer()
        }
    }

    private func stat(_ label: String, _ value: String, _ color: Color) -> some View {
        HStack(spacing: 7) {
            Circle().fill(color).frame(width: 5, height: 5)
            Text(label)
                .font(Theme.caption())
                .foregroundStyle(Theme.inkSecondary)
            Text(value)
                .font(.system(size: 14, weight: .semibold))
                .foregroundStyle(Theme.ink)
                .monospacedDigit()
        }
    }

    private func startSession() {
        let cleaned = goalDrafts
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        guard !cleaned.isEmpty else { return }
        session.start(goals: cleaned)
    }

    private func elapsedString(from start: Date) -> String {
        let s = Int(Date().timeIntervalSince(start))
        let h = s / 3600
        let m = (s % 3600) / 60
        let sec = s % 60
        if h > 0 { return String(format: "%d:%02d:%02d", h, m, sec) }
        return String(format: "%d:%02d", m, sec)
    }
}

struct InlineLinkButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(Theme.caption())
            .foregroundStyle(Theme.accent)
            .underline(configuration.isPressed)
    }
}

// MARK: - Live activity list

struct LiveActivityList: View {
    let activities: [LiveActivity]

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if activities.isEmpty {
                Text("等待第一帧 — 切窗口、打字或点击后会立刻出现。")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkTertiary)
                    .padding(.vertical, 14)
            } else {
                ForEach(activities.prefix(15)) { a in
                    LiveActivityRow(activity: a)
                }
            }
        }
    }
}

struct LiveActivityRow: View {
    let activity: LiveActivity

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            leadingVisual
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 8) {
                    kindChip
                    Text(activity.app)
                        .font(Theme.bodyEmphasis())
                        .foregroundStyle(Theme.ink)
                        .lineLimit(1)
                    Text(activity.title)
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkSecondary)
                        .lineLimit(1)
                    Spacer()
                    Text(timeFmt(activity.ts))
                        .font(Theme.mono(10))
                        .foregroundStyle(Theme.inkTertiary)
                }
                metadataRow
                if let snippet = activity.webSnippet ?? activity.ocrSnippet, !snippet.isEmpty {
                    Text(snippet)
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkTertiary)
                        .lineLimit(2)
                }
                if let ws = activity.windowStructure, !ws.isEmpty {
                    Text(ws)
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkQuat)
                        .lineLimit(1)
                }
                if let ph = activity.placeholderText, !ph.isEmpty {
                    Text("占位：\(ph)")
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkQuat)
                        .lineLimit(1)
                }
                if let sel = activity.selectedText, !sel.isEmpty {
                    Text("选中：\(sel)")
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkQuat)
                        .lineLimit(1)
                }
            }
        }
        .padding(.vertical, 7)
        .overlay(alignment: .bottom) {
            Rectangle().fill(Theme.hairline).frame(height: 0.5)
        }
    }

    @ViewBuilder
    private var leadingVisual: some View {
        if activity.kind == .screenshot,
           let path = activity.screenshotPath,
           let nsImage = NSImage(contentsOfFile: path) {
            Image(nsImage: nsImage)
                .resizable()
                .aspectRatio(contentMode: .fill)
                .frame(width: 50, height: 32)
                .clipShape(RoundedRectangle(cornerRadius: 4, style: .continuous))
                .overlay(
                    RoundedRectangle(cornerRadius: 4, style: .continuous)
                        .strokeBorder(Theme.hairline, lineWidth: 0.5)
                )
        } else {
            ZStack {
                RoundedRectangle(cornerRadius: 4, style: .continuous)
                    .fill(kindTint.opacity(0.10))
                RoundedRectangle(cornerRadius: 4, style: .continuous)
                    .strokeBorder(kindTint.opacity(0.22), lineWidth: 0.5)
                Image(systemName: activity.kind.symbol)
                    .font(.system(size: 12, weight: .regular))
                    .foregroundStyle(kindTint)
            }
            .frame(width: 50, height: 32)
        }
    }

    private var kindChip: some View {
        Text(activity.kind.label)
            .font(.system(size: 9, weight: .semibold))
            .foregroundStyle(kindTint)
            .padding(.horizontal, 5)
            .padding(.vertical, 2)
            .background(
                RoundedRectangle(cornerRadius: 3, style: .continuous)
                    .fill(kindTint.opacity(0.10))
            )
    }

    @ViewBuilder
    private var metadataRow: some View {
        let chips: [(String, String)] = {
            var out: [(String, String)] = []
            if let url = activity.url, !url.isEmpty {
                out.append(("link", shorten(url, max: 50)))
            } else if let p = activity.documentPath, !p.isEmpty {
                out.append(("doc.text", (p as NSString).lastPathComponent))
            }
            if let line = activity.cursorLine {
                if let n = activity.charCount {
                    out.append(("text.cursor", "L\(line) · \(n) 字"))
                } else {
                    out.append(("text.cursor", "L\(line)"))
                }
            } else if let n = activity.charCount {
                out.append(("text.cursor", "\(n) 字"))
            }
            return out
        }()
        if !chips.isEmpty {
            HStack(spacing: 8) {
                ForEach(Array(chips.enumerated()), id: \.offset) { _, c in
                    HStack(spacing: 3) {
                        Image(systemName: c.0).font(.system(size: 9))
                        Text(c.1).font(Theme.mono(10))
                    }
                    .foregroundStyle(Theme.inkTertiary)
                }
            }
        }
    }

    private var kindTint: Color {
        switch activity.kind {
        case .screenshot: return Color(.sRGB, red: 0.40, green: 0.52, blue: 0.78, opacity: 1)
        case .axFocusWindow, .axMainWindowChanged: return Theme.onTrack
        case .axTitle, .axValueChanged: return Color(.sRGB, red: 0.78, green: 0.55, blue: 0.30, opacity: 1)
        case .axAppActivated, .axAppShown, .axDeminimized: return Color(.sRGB, red: 0.60, green: 0.45, blue: 0.70, opacity: 1)
        case .axAppDeactivated, .axAppHidden, .axMinimized: return Theme.drift
        case .axSelection, .axElementFocus: return Color(.sRGB, red: 0.40, green: 0.62, blue: 0.62, opacity: 1)
        case .axWindowMoved, .axWindowResized: return Theme.inkTertiary
        case .axMenuItemSelected, .axAnnouncement: return Color(.sRGB, red: 0.62, green: 0.50, blue: 0.30, opacity: 1)
        case .axOther: return Theme.inkTertiary
        }
    }

    private func shorten(_ s: String, max: Int) -> String {
        if s.count <= max { return s }
        return String(s.prefix(max - 1)) + "…"
    }

    private func timeFmt(_ d: Date) -> String {
        let f = DateFormatter()
        f.dateFormat = "HH:mm:ss"
        return f.string(from: d)
    }
}
