import Cocoa
import SwiftUI
import Combine

/// Desktop pet — a small always-on-top floating buddy.
///
/// It's a borderless `NSPanel` rendered with SwiftUI. The pet has a small
/// number of mood states it cycles through based on what the agent is
/// doing right now:
///
///   .idle        — nothing is happening; gentle breathing
///   .listening   — user is holding the hot-key, ASR is running
///   .thinking    — claude is generating a response (but no text yet)
///   .speaking    — assistant text is streaming in
///   .toolUsing   — claude is in the middle of a tool call
///   .happy       — momentary celebration (e.g. user said thanks); auto-decays
///
/// Wiring is one-way: PointingHUDController + ConversationStore are the
/// truth, the pet just observes. We don't try to be the source of state.
///
/// User interaction:
///   - Click pet → bring main window to front + switch to "对话" tab
///   - Right-click pet → context menu (hide, reset position, exit)
///   - Drag pet → re-position freely (panel is movable by background)
@MainActor
final class PetController: ObservableObject {
    enum Mood: Equatable {
        case idle
        case listening
        case thinking
        case speaking
        case toolUsing(name: String)
        case happy

        var equatableTag: String {
            switch self {
            case .idle: return "idle"
            case .listening: return "listening"
            case .thinking: return "thinking"
            case .speaking: return "speaking"
            case .toolUsing(let n): return "tool:\(n)"
            case .happy: return "happy"
            }
        }
    }

    @Published var mood: Mood = .idle

    /// What the pet says next to it right now (side bubble). Empty =
    /// no bubble. We surface things like the latest tool's friendly name
    /// or a 1-line tail of what the assistant is saying.
    @Published var caption: String = ""

    /// Which side the speech bubble pops out to. Recomputed whenever the
    /// pet moves: if the cat is near the right edge of the screen, the
    /// bubble goes to the left, otherwise to the right.
    @Published var bubbleSide: BubbleSide = .right

    /// Position is persisted so users don't have to re-place it every launch.
    private static let posKey = "fg.pet.origin"
    private static let hiddenKey = "fg.pet.hidden"

    /// Panel size: cat occupies the right (or left) half; the bubble
    /// floats next to it. We give enough horizontal room for the longest
    /// expected caption (~140 px) plus the cat (~84 px) plus padding.
    private static let panelSize = NSSize(width: 240, height: 110)
    private static let catBoxWidth: CGFloat = 84

    private var panel: NSPanel?
    private var cancellables = Set<AnyCancellable>()
    private var hudController: PointingHUDController?
    private var clickHandler: (() -> Void)?
    private var happyDecayTimer: Timer?

    init() {}

    /// Mount the pet onto the desktop. Idempotent.
    func start(
        hud: PointingHUDController,
        onClickToFocus: @escaping () -> Void
    ) {
        self.hudController = hud
        self.clickHandler = onClickToFocus

        if UserDefaults.standard.bool(forKey: Self.hiddenKey) {
            // User hid the pet last session; respect that.
            return
        }

        ensurePanel()
        observeSources()
    }

    func setHidden(_ hidden: Bool) {
        UserDefaults.standard.set(hidden, forKey: Self.hiddenKey)
        if hidden {
            panel?.orderOut(nil)
            panel = nil
            cancellables.removeAll()
        } else {
            ensurePanel()
            observeSources()
        }
    }

    var isHidden: Bool { UserDefaults.standard.bool(forKey: Self.hiddenKey) }

    func resetPosition() {
        UserDefaults.standard.removeObject(forKey: Self.posKey)
        guard let p = panel, let screen = NSScreen.main else { return }
        let visible = screen.visibleFrame
        // Default: bottom-right with a generous margin so it doesn't
        // collide with the dock or the HUD. The cat sits in the panel's
        // right half; we offset by `catBoxWidth + margin` so the cat
        // (not the empty bubble area) ends up in the corner.
        let size = p.frame.size
        let x = visible.maxX - Self.catBoxWidth - 30
        let y = visible.minY + 120
        p.setFrame(NSRect(x: x, y: y, width: size.width, height: size.height), display: true, animate: true)
        recomputeBubbleSide()
    }

    /// Decide which side the caption bubble should appear on. Rule:
    /// pop out to whichever side has more room, biasing toward "outward
    /// from the screen edge the cat is closest to". When the cat is at
    /// the right side of the screen (the default position), the bubble
    /// goes to the LEFT so it doesn't get clipped off-screen.
    private func recomputeBubbleSide() {
        guard let p = panel, let screen = NSScreen.main else {
            bubbleSide = .right
            return
        }
        let visible = screen.visibleFrame
        // Cat's actual on-screen x is roughly the right end of the
        // panel for `bubbleSide == .left` and the left end for `.right`.
        // We just look at panel center vs. screen midpoint.
        let panelCenterX = p.frame.origin.x + p.frame.width / 2
        let screenMidX = visible.midX
        let newSide: BubbleSide = panelCenterX > screenMidX ? .left : .right
        if newSide != bubbleSide {
            bubbleSide = newSide
        }
    }

    // MARK: - Private

    private func ensurePanel() {
        if panel != nil { return }
        let size = Self.panelSize
        let p = PetPanel(
            contentRect: NSRect(origin: .zero, size: size),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.isFloatingPanel = true
        p.level = .floating
        p.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle, .fullScreenAuxiliary]
        p.hasShadow = false
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hidesOnDeactivate = false
        p.isMovableByWindowBackground = true

        let host = NSHostingController(
            rootView: PetView(
                controller: self,
                onClick: { [weak self] in self?.handleClick() },
                onContextMenu: { [weak self] in self?.showMenu() }
            )
        )
        host.sizingOptions = [.preferredContentSize]
        p.contentViewController = host

        // Restore saved origin or fall back to the bottom-right corner.
        // Note: when restoring from defaults, we DON'T claw back the
        // pre-redesign 96-px origin if it would push the (now wider)
        // panel off-screen — clamp into visible frame.
        if let saved = UserDefaults.standard.string(forKey: Self.posKey),
           let screen = NSScreen.main {
            let parts = saved.split(separator: ",").compactMap { Double($0) }
            if parts.count == 2 {
                let v = screen.visibleFrame
                let clampedX = min(max(parts[0], v.minX), v.maxX - size.width)
                let clampedY = min(max(parts[1], v.minY), v.maxY - size.height)
                p.setFrameOrigin(NSPoint(x: clampedX, y: clampedY))
            }
        } else if let screen = NSScreen.main {
            let v = screen.visibleFrame
            // Place the cat (right-half of panel) ~30 px from the screen edge.
            p.setFrameOrigin(NSPoint(x: v.maxX - Self.catBoxWidth - 30,
                                     y: v.minY + 120))
        }

        // Persist origin on every move + recompute bubble side.
        let posKey = Self.posKey
        NotificationCenter.default.addObserver(
            forName: NSWindow.didMoveNotification,
            object: p,
            queue: .main
        ) { [weak self] note in
            if let win = note.object as? NSPanel {
                let o = win.frame.origin
                UserDefaults.standard.set("\(o.x),\(o.y)", forKey: posKey)
            }
            Task { @MainActor in self?.recomputeBubbleSide() }
        }

        p.orderFrontRegardless()
        panel = p
        // Initial bubble-side decision.
        recomputeBubbleSide()
    }

    private func observeSources() {
        cancellables.removeAll()
        // 1. Hot-key HUD state → mood
        if let hud = hudController {
            hud.$state
                .removeDuplicates()
                .sink { [weak self] s in
                    self?.applyHUDState(s)
                }
                .store(in: &cancellables)
        }
        // 2. ConversationStore — assistant turn started / token streamed /
        //    tool started / completed → mood + caption
        ConversationStore.shared.$turns
            .sink { [weak self] turns in
                self?.applyTurns(turns)
            }
            .store(in: &cancellables)
    }

    private func applyHUDState(_ s: PointingHUDController.HUDState) {
        switch s {
        case .recording:
            setMood(.listening, caption: "在听…")
        case .thinking:
            // Don't let HUD's thinking override an active "speaking" mood
            // if conversation store says assistant is already streaming.
            if !isAssistantStreaming { setMood(.thinking, caption: "想一想") }
        case .answer, .error, .hidden:
            // HUD finished — defer to conversation store
            break
        }
    }

    private var isAssistantStreaming: Bool {
        guard let last = ConversationStore.shared.liveTurns.last else { return false }
        return last.role == .assistant && last.isStreaming
    }

    private func applyTurns(_ turns: [ConversationStore.Turn]) {
        guard let last = turns.last else {
            setMood(.idle, caption: "")
            return
        }
        // Tool call in progress = a tool with no resultPreview yet.
        let runningTool = last.tools.first(where: { $0.resultPreview == nil })
        if let t = runningTool {
            setMood(.toolUsing(name: t.name),
                    caption: Self.friendlyToolName(t.name))
            return
        }
        if last.role == .assistant && last.isStreaming {
            // Last 1-line of tail, capped
            let tail = String(last.text.suffix(40))
                .replacingOccurrences(of: "\n", with: " ")
            setMood(.speaking, caption: tail.isEmpty ? "说点什么…" : tail)
            return
        }
        if last.role == .user {
            // User just sent something but assistant hasn't started yet.
            setMood(.thinking, caption: "想一想")
            return
        }
        // Finished assistant turn — happy for a moment, then idle.
        if last.role == .assistant && !last.isStreaming {
            setMood(.happy, caption: "")
            scheduleHappyDecay()
            return
        }
        setMood(.idle, caption: "")
    }

    private func setMood(_ m: Mood, caption: String) {
        if mood.equatableTag != m.equatableTag {
            mood = m
        }
        if self.caption != caption {
            self.caption = caption
        }
    }

    private func scheduleHappyDecay() {
        happyDecayTimer?.invalidate()
        happyDecayTimer = Timer.scheduledTimer(withTimeInterval: 2.5, repeats: false) { [weak self] _ in
            Task { @MainActor in self?.setMood(.idle, caption: "") }
        }
    }

    private func handleClick() {
        clickHandler?()
    }

    private func showMenu() {
        let menu = NSMenu()
        menu.addItem(withTitle: "打开对话",
                     action: #selector(menuOpenChat),
                     keyEquivalent: "")
        menu.items.last?.target = self

        menu.addItem(.separator())

        menu.addItem(withTitle: "重置位置",
                     action: #selector(menuResetPosition),
                     keyEquivalent: "")
        menu.items.last?.target = self

        menu.addItem(withTitle: "暂时隐藏",
                     action: #selector(menuHide),
                     keyEquivalent: "")
        menu.items.last?.target = self

        menu.addItem(.separator())

        menu.addItem(withTitle: "退出 Mira",
                     action: #selector(NSApplication.terminate(_:)),
                     keyEquivalent: "")

        // Show at the cursor.
        let p = NSEvent.mouseLocation
        if let panel {
            let local = panel.convertPoint(fromScreen: p)
            menu.popUp(positioning: nil, at: local, in: panel.contentView)
        }
    }

    @objc private func menuOpenChat() {
        clickHandler?()
    }
    @objc private func menuResetPosition() {
        resetPosition()
    }
    @objc private func menuHide() {
        setHidden(true)
    }

    /// Map raw tool names (`ask_doubao_vision`, `screen_capture`, …) to a
    /// short Chinese label for the caption bubble. Mirrors the friendlier
    /// labels used inside the dialog UI's tool cards.
    static func friendlyToolName(_ name: String) -> String {
        switch name {
        case "ask_doubao_vision": return "看屏幕中…"
        case "query_timeline":    return "查时间线"
        case "query_memory":      return "翻记忆"
        case "screen_capture":    return "截屏"
        case "list_windows":      return "看窗口"
        case "list_ax_elements":  return "读界面"
        case "click":             return "点击"
        case "type_text":         return "输入"
        case "scroll":            return "滚动"
        case "key_press":         return "按键"
        case "move_mouse":        return "移光标"
        case "Read":              return "读文件"
        case "Bash":              return "运行命令"
        case "Edit", "Write":     return "改文件"
        default:                  return name
        }
    }
}

/// Borderless panel that doesn't steal focus and doesn't intercept
/// keystrokes for windows behind it.
private final class PetPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}
