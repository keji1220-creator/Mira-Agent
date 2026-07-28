import Cocoa
import SwiftUI

/// Floating bottom-center dock (Typeless-inspired).
///
/// Compact, single-line capsule with a live waveform on the left and
/// transcript text in the middle. Stays visible until the user taps the
/// hotkey again or hits ESC.
@MainActor
final class PointingHUDController: ObservableObject {

    enum HUDState: Equatable {
        case hidden
        case recording(partial: String, startedAt: Date)
        case thinking(question: String)
        case answer(question: String, answer: String, elapsedMs: Int)
        case error(message: String)
    }

    @Published var state: HUDState = .hidden
    /// Forces re-render every 100ms so the timer label and waveform tick.
    @Published var tick: Int = 0
    var onStopRequested: (() -> Void)?
    var onCancelRequested: (() -> Void)?

    private var panel: NSPanel?
    private var dismissWork: DispatchWorkItem?
    private var elapsedTimer: Timer?

    func show() {
        ensurePanel()
        panel?.alphaValue = 0
        panel?.orderFrontRegardless()
        NSAnimationContext.runAnimationGroup { ctx in
            ctx.duration = 0.20
            panel?.animator().alphaValue = 1
        }
    }

    func hide(after seconds: TimeInterval = 0) {
        dismissWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self, let p = self.panel else { return }
            NSAnimationContext.runAnimationGroup({ ctx in
                ctx.duration = 0.25
                p.animator().alphaValue = 0
            }, completionHandler: { [weak self] in
                p.orderOut(nil)
                Task { @MainActor in
                    self?.state = .hidden
                    self?.stopTickTimer()
                }
            })
        }
        dismissWork = work
        if seconds <= 0 {
            work.perform()
        } else {
            DispatchQueue.main.asyncAfter(deadline: .now() + seconds, execute: work)
        }
    }

    func setRecording(partial: String) {
        dismissWork?.cancel()
        let startedAt: Date
        if case .recording(_, let existing) = state {
            startedAt = existing
        } else {
            startedAt = Date()
            startTickTimer()
        }
        state = .recording(partial: partial, startedAt: startedAt)
        if panel?.isVisible != true { show() }
    }

    func setThinking(question: String) {
        stopTickTimer()
        state = .thinking(question: question)
        if panel?.isVisible != true { show() }
    }

    func setAnswer(question: String, answer: String, elapsedMs: Int, autoDismiss: TimeInterval = 12) {
        stopTickTimer()
        state = .answer(question: question, answer: answer, elapsedMs: elapsedMs)
        hide(after: autoDismiss)
    }

    func setError(_ message: String, autoDismiss: TimeInterval = 4) {
        stopTickTimer()
        state = .error(message: message)
        hide(after: autoDismiss)
    }

    func requestStop() {
        onStopRequested?()
    }

    func requestCancel() {
        onCancelRequested?()
    }

    private func startTickTimer() {
        elapsedTimer?.invalidate()
        tick = 0
        elapsedTimer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.tick &+= 1
            }
        }
    }

    private func stopTickTimer() {
        elapsedTimer?.invalidate()
        elapsedTimer = nil
    }

    private func ensurePanel() {
        if panel != nil { return }
        let p = FloatingPanel(
            contentRect: NSRect(x: 0, y: 0, width: 460, height: 56),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.isFloatingPanel = true
        p.level = .statusBar
        p.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle, .fullScreenAuxiliary]
        p.hasShadow = false       // we draw a custom soft shadow inside SwiftUI
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hidesOnDeactivate = false
        p.isMovableByWindowBackground = false
        let host = NSHostingController(rootView: PointingHUDView(controller: self))
        host.sizingOptions = [.preferredContentSize]
        p.contentViewController = host
        positionBottomCenter(p)
        panel = p
    }

    private func positionBottomCenter(_ p: NSPanel) {
        guard let screen = NSScreen.main else { return }
        let visible = screen.visibleFrame
        let w: CGFloat = 480
        let h: CGFloat = 76
        let x = visible.midX - w / 2
        let y = visible.minY + 48
        p.setFrame(NSRect(x: x, y: y, width: w, height: h), display: false)
    }
}

/// Click-through-friendly panel that never steals key focus.
private final class FloatingPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

// MARK: - View

struct PointingHUDView: View {
    @ObservedObject var controller: PointingHUDController

    var body: some View {
        Group {
            switch controller.state {
            case .hidden:
                EmptyView()
            case .recording(let partial, let startedAt):
                RecordingDock(
                    partial: partial,
                    startedAt: startedAt,
                    tick: controller.tick,
                    onStop: { controller.requestStop() },
                    onCancel: { controller.requestCancel() }
                )
            case .thinking(let q):
                ThinkingDock(question: q)
            case .answer(let q, let a, let elapsedMs):
                AnswerDock(question: q, answer: a, elapsedMs: elapsedMs)
            case .error(let msg):
                ErrorDock(message: msg)
            }
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 10)
        .frame(width: 480)
        .animation(.easeOut(duration: 0.18), value: stateKey)
    }

    private var stateKey: String {
        switch controller.state {
        case .hidden: return "hidden"
        case .recording: return "rec"
        case .thinking: return "think"
        case .answer: return "ans"
        case .error: return "err"
        }
    }
}

// MARK: - Reusable dock chrome

private struct DockBackground<Content: View>: View {
    let content: Content
    init(@ViewBuilder content: () -> Content) { self.content = content() }
    var body: some View {
        content
            .padding(.horizontal, 14)
            .padding(.vertical, 0)
            .frame(height: 56)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                ZStack {
                    // Soft frosted base
                    RoundedRectangle(cornerRadius: 14, style: .continuous)
                        .fill(Color(.sRGB, red: 252/255, green: 250/255, blue: 244/255, opacity: 0.97))
                    // Subtle inner stroke
                    RoundedRectangle(cornerRadius: 14, style: .continuous)
                        .strokeBorder(
                            LinearGradient(
                                colors: [
                                    Color.white.opacity(0.6),
                                    Theme.hairline.opacity(0.7)
                                ],
                                startPoint: .top, endPoint: .bottom),
                            lineWidth: 0.5)
                }
            )
            .compositingGroup()
            .shadow(color: Color.black.opacity(0.10), radius: 20, x: 0, y: 6)
            .shadow(color: Color.black.opacity(0.05), radius: 4, x: 0, y: 1)
    }
}

// MARK: - Recording dock

private struct RecordingDock: View {
    let partial: String
    let startedAt: Date
    let tick: Int
    let onStop: () -> Void
    let onCancel: () -> Void

    var body: some View {
        DockBackground {
            HStack(spacing: 12) {
                // Live waveform — the thing that says "I'm hearing audio"
                Waveform(tick: tick)
                    .frame(width: 36, height: 22)
                    .foregroundStyle(Theme.recDot)

                // Transcript fills the middle
                Text(partial.isEmpty ? "在听…" : partial)
                    .font(.system(size: 13.5))
                    .foregroundStyle(Theme.ink)
                    .lineLimit(1)
                    .truncationMode(.head)
                    .frame(maxWidth: .infinity, alignment: .leading)

                // Elapsed time + dismiss hint, right-aligned
                Text(formatDuration(Date().timeIntervalSince(startedAt)))
                    .font(.system(size: 12, weight: .regular, design: .monospaced))
                    .foregroundStyle(Theme.inkTertiary)
                    .monospacedDigit()
                Button(action: onStop) {
                    HStack(spacing: 4) {
                        Image(systemName: "stop.fill")
                            .font(.system(size: 9, weight: .semibold))
                        Text("停止")
                            .font(.system(size: 11, weight: .medium))
                    }
                    .foregroundStyle(Theme.ink)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 4)
                    .background(Capsule(style: .continuous).fill(Theme.surfaceHover))
                }
                .buttonStyle(.plain)
                .help("停止并发送")
                Button(action: onCancel) {
                    HStack(spacing: 4) {
                        Image(systemName: "xmark")
                            .font(.system(size: 9, weight: .semibold))
                        Text("取消")
                            .font(.system(size: 11, weight: .medium))
                    }
                    .foregroundStyle(Theme.inkSecondary)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 4)
                    .background(Capsule(style: .continuous).fill(Theme.surfaceHover))
                }
                .buttonStyle(.plain)
                .help("取消录音")
            }
        }
    }

    private func formatDuration(_ seconds: TimeInterval) -> String {
        let total = Int(seconds)
        let m = total / 60
        let s = total % 60
        return String(format: "%d:%02d", m, s)
    }
}

// MARK: - Thinking dock

private struct ThinkingDock: View {
    let question: String

    var body: some View {
        DockBackground {
            HStack(spacing: 12) {
                ThinkingDots()
                    .frame(width: 36, height: 22)
                Text(question)
                    .font(.system(size: 13.5))
                    .foregroundStyle(Theme.inkSecondary)
                    .lineLimit(1)
                    .truncationMode(.tail)
                    .frame(maxWidth: .infinity, alignment: .leading)
                Text("思考中")
                    .font(.system(size: 11))
                    .foregroundStyle(Theme.inkTertiary)
            }
        }
    }
}

// MARK: - Answer dock (auto-grows vertically)

private struct AnswerDock: View {
    let question: String
    let answer: String
    let elapsedMs: Int

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            content
                .padding(.horizontal, 14)
                .padding(.vertical, 12)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .background(
            ZStack {
                RoundedRectangle(cornerRadius: 14, style: .continuous)
                    .fill(Color(.sRGB, red: 252/255, green: 250/255, blue: 244/255, opacity: 0.97))
                RoundedRectangle(cornerRadius: 14, style: .continuous)
                    .strokeBorder(Theme.hairline, lineWidth: 0.5)
            }
        )
        .compositingGroup()
        .shadow(color: Color.black.opacity(0.10), radius: 20, x: 0, y: 6)
    }

    private var content: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Circle().fill(Theme.accent).frame(width: 5, height: 5)
                Text(question)
                    .font(.system(size: 11))
                    .foregroundStyle(Theme.inkTertiary)
                    .lineLimit(1)
                    .truncationMode(.tail)
                Spacer()
                if elapsedMs >= 0 {
                    Text("\(elapsedMs) ms")
                        .font(.system(size: 10, design: .monospaced))
                        .foregroundStyle(Theme.inkQuat)
                }
            }
            Text(answer)
                .font(.system(size: 13.5))
                .foregroundStyle(Theme.ink)
                .lineSpacing(4)
                .lineLimit(5)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
                .textSelection(.enabled)
        }
    }
}

// MARK: - Error dock

private struct ErrorDock: View {
    let message: String

    var body: some View {
        DockBackground {
            HStack(spacing: 10) {
                Circle().fill(Theme.drift).frame(width: 6, height: 6)
                Text(message)
                    .font(.system(size: 13))
                    .foregroundStyle(Theme.ink)
                    .lineLimit(2)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }
}

// MARK: - Waveform (live audio indicator)

/// 5-bar animated waveform. We don't have access to actual audio levels in
/// the HUD layer (would require a meter from SpeechCapturer); for now we
/// use a sinusoidal animation that *feels* like speech — varying heights
/// at offset phases. Good enough to communicate "audio is being captured".
private struct Waveform: View {
    let tick: Int

    var body: some View {
        HStack(alignment: .center, spacing: 3) {
            ForEach(0..<5) { i in
                Capsule()
                    .frame(width: 3, height: barHeight(i))
            }
        }
    }

    private func barHeight(_ i: Int) -> CGFloat {
        // Phase offset per bar; speeds vary so it looks organic.
        let t = Double(tick) * 0.1                   // tick ticks every 0.1s
        let phase = t * 4 + Double(i) * 0.7
        let raw = (sin(phase) + 1) / 2               // 0…1
        let curved = pow(raw, 1.4)                   // make peaks sharper
        return 6 + CGFloat(curved) * 14              // 6…20 px
    }
}

// MARK: - Thinking dots

private struct ThinkingDots: View {
    @State private var phase: Int = 0
    var body: some View {
        HStack(alignment: .center, spacing: 4) {
            ForEach(0..<3) { i in
                Circle()
                    .fill(Theme.accent)
                    .frame(width: 5, height: 5)
                    .opacity(phase == i ? 1 : 0.25)
                    .animation(.easeInOut(duration: 0.25), value: phase)
            }
        }
        .onAppear {
            Timer.scheduledTimer(withTimeInterval: 0.32, repeats: true) { _ in
                phase = (phase + 1) % 3
            }
        }
    }
}
