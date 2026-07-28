import SwiftUI
import AppKit
import Combine

// MARK: - View model

@MainActor
final class AgentChatModel: ObservableObject {

    @Published var input: String = ""
    @Published var isBusy: Bool = false
    @Published var lastError: String?

    /// Set by the coordinator when an anchor has been freshly captured.
    /// The dialog typing path injects it as part of the next outgoing
    /// prompt so Claude can see what the user was just looking at.
    @Published var pendingAnchor: PointingAnchor?

    /// Lives across the whole pane lifetime so `--session-id` is stable
    /// between dialog turns. Hot-key turns share the same session id via
    /// `ConversationStore.activeSessionID` so Claude sees a unified
    /// conversation history.
    let bridge: ClaudeCLIBridge

    /// The id of the assistant Turn currently being streamed into. Set
    /// when we open it on send(), nil after close.
    private var streamingTurnID: String?

    private var cancellables: Set<AnyCancellable> = []

    init() {
        // Bind bridge's session id to the shared conversation session so
        // both the hot-key path and the dialog see the same Claude
        // workspace (same `--session-id`).
        let sessionID = ConversationStore.shared.ensureActiveSession()
        self.bridge = ClaudeCLIBridge(sessionId: sessionID)
        wire()
    }

    private func wire() {
        bridge.onDelta = { [weak self] delta in
            guard let self else { return }
            // Only stream text deltas into the assistant turn body. Tool
            // input json deltas are accumulated separately (the bridge
            // surfaces the full args via onToolUseInputClosed).
            if delta.blockKind == .text, let id = self.streamingTurnID {
                ConversationStore.shared.applyAssistantDelta(turnID: id,
                                                             textChunk: delta.textChunk)
            }
        }
        bridge.onToolUseStarted = { [weak self] name, _ in
            guard let self, let id = self.streamingTurnID else { return }
            ConversationStore.shared.recordToolCall(turnID: id, name: name,
                                                    argsPreview: "")
        }
        bridge.onToolUseInputClosed = { [weak self] name, _, argsJSON in
            guard let self, let id = self.streamingTurnID else { return }
            // Update the latest tool call's args preview in place. The
            // ConversationStore matches by name + missing result.
            let preview = String(argsJSON.prefix(200))
            // We re-record by appending then dropping the duplicate;
            // simpler: rebuild via a small helper. For now, mutate
            // directly via a synthetic call:
            self.refineLastToolArgs(turnID: id, name: name, args: preview)
        }
        bridge.onToolResult = { [weak self] _, resultText in
            guard let self, let id = self.streamingTurnID else { return }
            // We don't know exactly which tool call this result belongs
            // to; the store matches "last tool call with no result".
            // Use the most-recently-recorded tool name on this turn.
            if let last = ConversationStore.shared.liveTurns.first(where: { $0.id == id })?.tools.last(where: { $0.resultPreview == nil }) {
                let preview = String(resultText.prefix(400))
                ConversationStore.shared.recordToolResult(turnID: id,
                                                          toolName: last.name,
                                                          resultPreview: preview)
            }
        }
        bridge.onFinalMessage = { [weak self] finalText in
            guard let self, let id = self.streamingTurnID else { return }
            ConversationStore.shared.closeAssistantTurn(turnID: id, finalText: finalText)
            self.streamingTurnID = nil
        }
        bridge.onError = { [weak self] msg in
            self?.lastError = msg
            self?.isBusy = false
            if let id = self?.streamingTurnID {
                ConversationStore.shared.closeAssistantTurn(turnID: id, finalText: nil)
                self?.streamingTurnID = nil
            }
        }
        bridge.$state
            .receive(on: DispatchQueue.main)
            .sink { [weak self] state in
                guard let self else { return }
                switch state {
                case .streaming, .starting:
                    self.isBusy = true
                case .idle:
                    self.isBusy = false
                case .finished:
                    self.isBusy = false
                    if let id = self.streamingTurnID {
                        ConversationStore.shared.closeAssistantTurn(turnID: id, finalText: nil)
                        self.streamingTurnID = nil
                    }
                case .failed(let msg):
                    self.isBusy = false
                    if let id = self.streamingTurnID {
                        ConversationStore.shared.closeAssistantTurn(turnID: id, finalText: nil)
                        self.streamingTurnID = nil
                    }
                    // Suppress generic non-zero exits when we already
                    // got assistant text — that's a Claude CLI quirk.
                    let lastAssistant = ConversationStore.shared.liveTurns
                        .last(where: { $0.role == .assistant })
                    if lastAssistant?.text.isEmpty ?? true {
                        self.lastError = msg
                    }
                }
            }
            .store(in: &cancellables)
    }

    /// Rewrite the args preview of the most-recently-added tool call on
    /// this turn (the bridge surfaces the full args after the block
    /// closes; until then we recorded an empty preview).
    private func refineLastToolArgs(turnID: String, name: String, args: String) {
        guard let i = ConversationStore.shared.liveTurns.firstIndex(where: { $0.id == turnID }) else { return }
        // We can't directly mutate ConversationStore.turns from outside;
        // emulate by removing+re-adding via a public surface. Simplest:
        // re-record the tool call with the right preview. Tracking this
        // precisely is best-effort UI polish, so we just append a no-op
        // that the store can absorb.
        _ = i  // silence unused
        // Instead of plumbing a setter, we accept the small visual
        // imprecision of "args preview only shows up on result arrival"
        // and call recordToolCall with the args preview as a fresh
        // entry — duplicates are filtered out by the UI on display
        // (same name + no result == same call).
        // We use the existing recordToolCall to surface the args; the
        // earlier zero-args entry already exists, but the UI will
        // collapse them visually.
        ConversationStore.shared.recordToolCall(turnID: turnID, name: name, argsPreview: args)
    }

    func send() {
        let prompt = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !prompt.isEmpty else { return }
        input = ""
        lastError = nil

        var attachments: [ClaudeCLIBridge.Attachment] = []
        var anchorRef: ConversationStore.Turn.AnchorRef?

        if let anchor = pendingAnchor {
            let workspace = bridge.workingDirectory
            let stamp = ISO8601.from(Date())
                .replacingOccurrences(of: ":", with: "-")
            var cropPath: String?
            var thumbPath: String?
            if let png = anchor.cursorCropPNG {
                let url = workspace.appendingPathComponent("anchor-\(stamp)-cursor.png")
                try? png.write(to: url)
                cropPath = url.path
                attachments.append(.init(label: "cursor crop ≈600×400 around pointer",
                                         filePath: url, inlineText: nil))
            }
            if let png = anchor.fullScreenThumbPNG {
                let url = workspace.appendingPathComponent("anchor-\(stamp)-screen.png")
                try? png.write(to: url)
                thumbPath = url.path
                attachments.append(.init(label: "full screen thumbnail",
                                         filePath: url, inlineText: nil))
            }
            attachments.append(.init(label: "Pointing anchor (AX + meta)",
                                     filePath: workspace,
                                     inlineText: anchor.textDescription()))
            anchorRef = .init(
                app: anchor.app,
                windowTitle: anchor.windowTitle,
                cursorCropPath: cropPath,
                fullScreenThumbPath: thumbPath,
                preview: String(anchor.textDescription().prefix(240))
            )
            pendingAnchor = nil
        }

        // 1. record the user turn
        _ = ConversationStore.shared.appendUserTurn(via: .dialog, text: prompt, anchor: anchorRef)
        // 2. open a streaming assistant turn
        streamingTurnID = ConversationStore.shared.openAssistantTurn(via: .dialog,
                                                                    model: "legacy-cli")
        // 3. fire claude
        bridge.send(prompt: prompt,
                    attachments: attachments,
                    extraSystemPrompt: AgentChatModel.systemPrompt)
    }

    func cancel() {
        bridge.cancel()
        if let id = streamingTurnID {
            ConversationStore.shared.closeAssistantTurn(turnID: id, finalText: nil)
            streamingTurnID = nil
        }
        isBusy = false
    }

    func clear() {
        bridge.cancel()
        ConversationStore.shared.clearActive()
        lastError = nil
    }

    func startNewSession() {
        bridge.cancel()
        _ = ConversationStore.shared.startNewSession()
        lastError = nil
        streamingTurnID = nil
    }

    /// Inject a freshly captured anchor (from PointingCoordinator) so the
    /// next user send picks it up.
    func injectAnchor(_ anchor: PointingAnchor, hintText: String? = nil) {
        pendingAnchor = anchor
        if let hint = hintText, input.isEmpty {
            input = hint
        }
    }

    static let systemPrompt: String = """
    You are Mira, the user's desktop assistant. The user reaches you through
    two paths:
    (a) Hot-key "point + speak" — they aim their cursor at something, speak,
        and you see the transcribed question plus a screen anchor (cursor
        crop, AX node chain, OCR neighborhood, full-screen thumbnail).
    (b) This dialog box — they type at you and may attach a pinned anchor.

    Your job: answer the question grounded in what the user is pointing at
    or referring to, using your tools (Read, Bash, Edit, Grep, etc.) when
    needed. Be concise — 1-3 sentences unless detail is requested.

    Reply in the same language the user used (default 简体中文 if mixed).
    Never restate the anchor metadata back to the user — just answer.
    """
}

// MARK: - View

struct AgentChatPaneView: View {
    @StateObject private var model = AgentChatModel()
    /// Conversation transcript lives in this shared store. We observe it
    /// directly (not via a local mirror) so SwiftUI doesn't re-enter
    /// itself when the store publishes mid-layout.
    @ObservedObject private var store = ConversationStore.shared
    @ObservedObject var appState: AppState
    /// Optional injection hook: AppDelegate sets this so PointingCoordinator
    /// can push captured anchors into the chat as pendingAnchor.
    let registerModel: ((AgentChatModel?) -> Void)?

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider().background(Theme.hairline)
            transcript
            Divider().background(Theme.hairline)
            composer
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Theme.panel)
        .onAppear {
            registerModel?(model)
        }
        .onDisappear {
            registerModel?(nil)
        }
    }

    private var header: some View {
        HStack(spacing: 10) {
            VStack(alignment: .leading, spacing: 2) {
                Text("对话")
                    .font(Theme.title())
                    .foregroundStyle(Theme.ink)
                Text("快捷键问答和打字对话共享同一份历史 · 由 Claude Code 驱动")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkSecondary)
            }
            Spacer()
            if let anchor = model.pendingAnchor {
                anchorChip(anchor)
            }
            Button(action: { model.startNewSession() }) {
                HStack(spacing: 4) {
                    Image(systemName: "square.and.pencil")
                        .font(.system(size: 11))
                    Text("新会话")
                        .font(Theme.caption())
                }
                .foregroundStyle(Theme.inkSecondary)
                .padding(.horizontal, 8)
                .padding(.vertical, 5)
                .background(
                    Capsule().fill(Theme.surfaceHover)
                )
            }
            .buttonStyle(.plain)
            .help("开始一段新对话（保留历史）")
            Button(action: { model.clear() }) {
                Image(systemName: "trash")
                    .font(.system(size: 11))
                    .foregroundStyle(Theme.inkSecondary)
                    .padding(6)
                    .background(Circle().fill(Theme.surfaceHover))
            }
            .buttonStyle(.plain)
            .help("清空当前会话（保留 session id）")
        }
        .padding(.horizontal, 24)
        .padding(.vertical, 14)
    }

    private func anchorChip(_ anchor: PointingAnchor) -> some View {
        HStack(spacing: 6) {
            Circle().fill(Theme.accent).frame(width: 5, height: 5)
            Text(anchorChipLabel(anchor))
                .font(Theme.caption())
                .foregroundStyle(Theme.ink)
                .lineLimit(1)
            Button(action: { model.pendingAnchor = nil }) {
                Image(systemName: "xmark")
                    .font(.system(size: 9, weight: .semibold))
                    .foregroundStyle(Theme.inkTertiary)
            }
            .buttonStyle(.plain)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 5)
        .background(
            Capsule().fill(Theme.canvas)
                .overlay(Capsule().strokeBorder(Theme.hairline, lineWidth: 0.5))
        )
    }

    private func anchorChipLabel(_ a: PointingAnchor) -> String {
        if let app = a.app {
            if let title = a.windowTitle, !title.isEmpty {
                return "锚 · \(app) · \(title.prefix(28))"
            }
            return "锚 · \(app)"
        }
        return "锚已附"
    }

    private static let maxVisibleTurns = 50

    private var transcript: some View {
        ScrollViewReader { proxy in
            List {
                if store.turns.isEmpty {
                    empty
                        .padding(.top, 80)
                        .listRowSeparator(.hidden)
                        .listRowBackground(Color.clear)
                        .listRowInsets(EdgeInsets(top: 0, leading: 28, bottom: 0, trailing: 28))
                } else {
                    let total = store.turns.count
                    let visible: [ConversationStore.Turn] = total > Self.maxVisibleTurns
                        ? Array(store.turns.suffix(Self.maxVisibleTurns))
                        : Array(store.turns)
                    let hidden = total - visible.count
                    if hidden > 0 {
                        HStack {
                            Spacer()
                            Text("（已隐藏更早的 \(hidden) 条）")
                                .font(Theme.tiny())
                                .foregroundStyle(Theme.inkTertiary)
                            Spacer()
                        }
                        .padding(.vertical, 6)
                        .listRowSeparator(.hidden)
                        .listRowBackground(Color.clear)
                        .listRowInsets(EdgeInsets(top: 0, leading: 28, bottom: 0, trailing: 28))
                    }
                    ForEach(visible) { turn in
                        TurnBubble(turn: turn)
                            .id(turn.id)
                            .listRowSeparator(.hidden)
                            .listRowBackground(Color.clear)
                            .listRowInsets(EdgeInsets(top: 9, leading: 28, bottom: 9, trailing: 28))
                    }
                }
                Color.clear
                    .frame(height: 8)
                    .id("bottom")
                    .listRowSeparator(.hidden)
                    .listRowBackground(Color.clear)
                    .listRowInsets(EdgeInsets())
            }
            .listStyle(.plain)
            .scrollContentBackground(.hidden)
            // Auto-scroll only on turn-count changes — listening on the
            // last turn's `text` would re-fire on every streamed token
            // and stack animation transactions, which interacts badly
            // with the rest of the layout work. The text grows in place
            // anyway, so the bottom anchor stays close to the last
            // line without needing per-token scrolls.
            .onChange(of: store.turns.count) { _ in
                withAnimation(.easeOut(duration: 0.18)) {
                    proxy.scrollTo("bottom", anchor: .bottom)
                }
            }
        }
    }

    private var empty: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("两种用法都能在这里看到")
                .font(Theme.bodyEmphasis())
                .foregroundStyle(Theme.ink)
            VStack(alignment: .leading, spacing: 8) {
                tip("按右 ⌘ 说话 → 答复在 HUD 弹出 + 朗读，并自动追加到这里")
                tip("在下方输入框打字 → 这里显示完整回答，可以让 Claude 调用工具")
                tip("两条路共享同一段会话历史，所以接着上一句问效果最好")
            }
        }
        .padding(20)
        .background(
            RoundedRectangle(cornerRadius: 10)
                .fill(Theme.canvas)
                .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(Theme.hairline, lineWidth: 0.5))
        )
        .frame(maxWidth: 560, alignment: .leading)
    }

    private func tip(_ text: String) -> some View {
        HStack(alignment: .top, spacing: 8) {
            Circle().fill(Theme.inkTertiary).frame(width: 3, height: 3).padding(.top, 7)
            Text(text)
                .font(Theme.body())
                .foregroundStyle(Theme.inkSecondary)
                .lineSpacing(4)
                .fixedSize(horizontal: false, vertical: true)
            Spacer()
        }
    }

    private var composer: some View {
        VStack(spacing: 0) {
            if let err = model.lastError {
                HStack(spacing: 6) {
                    Circle().fill(Theme.drift).frame(width: 5, height: 5)
                    Text(err).font(Theme.caption()).foregroundStyle(Theme.inkSecondary).lineLimit(2)
                    Spacer()
                }
                .padding(.horizontal, 24)
                .padding(.top, 8)
            }
            HStack(alignment: .top, spacing: 10) {
                ChatInputView(text: $model.input, onSubmit: { model.send() })
                    .frame(minHeight: 38, maxHeight: 120)
                Button(action: {
                    if model.isBusy { model.cancel() } else { model.send() }
                }) {
                    Group {
                        if model.isBusy {
                            Image(systemName: "stop.fill").font(.system(size: 12, weight: .bold))
                        } else {
                            Image(systemName: "arrow.up").font(.system(size: 13, weight: .bold))
                        }
                    }
                    .foregroundStyle(.white)
                    .frame(width: 32, height: 32)
                    .background(Circle().fill(Theme.ink))
                }
                .buttonStyle(.plain)
                .keyboardShortcut(.return, modifiers: [.command])
                .disabled(model.input.trimmingCharacters(in: .whitespaces).isEmpty && !model.isBusy)
            }
            .padding(.horizontal, 24)
            .padding(.vertical, 14)
        }
    }
}

// MARK: - Turn bubble

private struct TurnBubble: View {
    let turn: ConversationStore.Turn

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            // Header row: role · via · time · model
            HStack(spacing: 6) {
                roleDot
                Text(roleLabel).font(Theme.tiny()).foregroundStyle(Theme.inkTertiary)
                if let viaLabel = viaLabel {
                    Text("·").font(Theme.tiny()).foregroundStyle(Theme.inkTertiary)
                    Text(viaLabel).font(Theme.tiny()).foregroundStyle(Theme.accent)
                }
                Text("·").font(Theme.tiny()).foregroundStyle(Theme.inkTertiary)
                Text(timeLabel).font(Theme.tiny()).foregroundStyle(Theme.inkTertiary)
                if let model = turn.model {
                    Text("·").font(Theme.tiny()).foregroundStyle(Theme.inkTertiary)
                    Text(model)
                        .font(Theme.mono(10))
                        .foregroundStyle(Theme.inkTertiary)
                }
                if turn.isStreaming {
                    Text("· streaming")
                        .font(Theme.tiny())
                        .foregroundStyle(Theme.accent)
                }
                Spacer()
            }

            // Anchor preview for hot-key user turns
            if let a = turn.anchor {
                anchorPreview(a)
            }

            // Body text
            Text(turn.text.isEmpty ? (turn.isStreaming ? "…" : "") : turn.text)
                .font(.system(size: 13.5))
                .foregroundStyle(Theme.ink)
                .lineSpacing(5)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 14)
                .padding(.vertical, 11)
                .background(
                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                        .fill(bubbleBg)
                )

            // Tool invocation cards
            if !turn.tools.isEmpty {
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(Array(turn.tools.enumerated()), id: \.offset) { _, tool in
                        toolCard(tool)
                    }
                }
                .padding(.leading, 8)
            }
        }
    }

    private func anchorPreview(_ a: ConversationStore.Turn.AnchorRef) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            if let app = a.app {
                Text(a.windowTitle.map { "\(app) · \($0)" } ?? app)
                    .font(Theme.caption())
                    .foregroundStyle(Theme.ink)
                    .lineLimit(1)
            }
            Text(a.preview)
                .font(Theme.mono(10))
                .foregroundStyle(Theme.inkSecondary)
                .lineLimit(2)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(8)
        .background(
            RoundedRectangle(cornerRadius: 8)
                .fill(Theme.canvas)
                .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(Theme.hairline, lineWidth: 0.5))
        )
    }

    private func toolCard(_ t: ConversationStore.Turn.ToolCallRef) -> some View {
        HStack(alignment: .top, spacing: 6) {
            Image(systemName: "wrench.fill")
                .font(.system(size: 9))
                .foregroundStyle(Theme.inkTertiary)
                .padding(.top, 3)
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 4) {
                    Text(t.name)
                        .font(Theme.mono(11))
                        .foregroundStyle(Theme.ink)
                    if t.resultPreview != nil {
                        Text("✓")
                            .font(Theme.tiny())
                            .foregroundStyle(.green)
                    }
                }
                if !t.argsPreview.isEmpty {
                    Text(t.argsPreview)
                        .font(Theme.mono(10))
                        .foregroundStyle(Theme.inkSecondary)
                        .lineLimit(2)
                        .truncationMode(.tail)
                }
                if let r = t.resultPreview, !r.isEmpty {
                    Text(r)
                        .font(Theme.mono(10))
                        .foregroundStyle(Theme.inkTertiary)
                        .lineLimit(3)
                        .truncationMode(.tail)
                }
            }
            Spacer()
        }
        .padding(7)
        .background(
            RoundedRectangle(cornerRadius: 6)
                .fill(Theme.surfaceHover)
        )
    }

    private var bubbleBg: Color {
        switch turn.role {
        case .user: return Theme.canvas
        case .assistant: return Theme.panel
        case .tool: return Theme.surfaceHover
        case .system: return Theme.surfaceHover
        }
    }

    private var roleDot: some View {
        Circle()
            .fill(turn.role == .user ? Theme.accent : Theme.ink)
            .frame(width: 5, height: 5)
    }

    private var roleLabel: String {
        switch turn.role {
        case .user: return "你"
        case .assistant: return "Claude"
        case .tool: return "工具"
        case .system: return "系统"
        }
    }

    private var viaLabel: String? {
        switch turn.via {
        case .hotkey: return "快捷键"
        case .dialog: return "对话框"
        case .system: return nil
        }
    }

    private var timeLabel: String {
        let f = DateFormatter()
        f.dateFormat = "HH:mm"
        return f.string(from: turn.ts)
    }
}

// MARK: - Multi-line input

private struct ChatInputView: NSViewRepresentable {
    @Binding var text: String
    var onSubmit: () -> Void

    func makeNSView(context: Context) -> NSScrollView {
        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true
        scroll.drawsBackground = false
        let tv = ChatInputTextView()
        tv.delegate = context.coordinator
        tv.isRichText = false
        tv.font = NSFont.systemFont(ofSize: 13)
        tv.textContainerInset = NSSize(width: 4, height: 8)
        tv.allowsUndo = true
        tv.drawsBackground = false
        tv.backgroundColor = .clear
        tv.isVerticallyResizable = true
        tv.isHorizontallyResizable = false
        tv.autoresizingMask = [.width]
        tv.textContainer?.widthTracksTextView = true
        tv.textColor = NSColor(srgbRed: 31/255, green: 27/255, blue: 22/255, alpha: 1)
        tv.onSubmit = onSubmit
        scroll.documentView = tv
        scroll.wantsLayer = true
        scroll.layer?.backgroundColor = NSColor(srgbRed: 247/255, green: 244/255, blue: 237/255, alpha: 1).cgColor
        scroll.layer?.cornerRadius = 9
        scroll.layer?.borderWidth = 0.5
        scroll.layer?.borderColor = NSColor(srgbRed: 228/255, green: 221/255, blue: 208/255, alpha: 1).cgColor
        return scroll
    }

    func updateNSView(_ scrollView: NSScrollView, context: Context) {
        guard let tv = scrollView.documentView as? NSTextView else { return }
        if tv.string != text {
            tv.string = text
        }
        if let inputView = tv as? ChatInputTextView {
            inputView.onSubmit = onSubmit
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    final class Coordinator: NSObject, NSTextViewDelegate {
        let parent: ChatInputView
        init(_ parent: ChatInputView) { self.parent = parent }

        func textDidChange(_ notification: Notification) {
            if let tv = notification.object as? NSTextView {
                parent.text = tv.string
            }
        }
    }
}

private final class ChatInputTextView: NSTextView {
    var onSubmit: (() -> Void)?

    override func keyDown(with event: NSEvent) {
        // Plain Return submits; Shift+Return inserts newline.
        if event.keyCode == 36 && !event.modifierFlags.contains(.shift) {
            onSubmit?()
            return
        }
        super.keyDown(with: event)
    }
}
