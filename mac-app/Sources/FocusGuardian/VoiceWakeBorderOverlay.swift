import Cocoa
import SwiftUI

/// Apple Intelligence-style screen-edge gradient that lights up the four
/// edges of the main display while the voice hot-key flow is alive.
///
/// Visual model: a multicolour `AngularGradient` (pink → purple → blue →
/// cyan → yellow) rotates slowly around the screen, drawn as a thick
/// stroked border on the inside of an invisible, click-through NSPanel
/// that covers the entire main display. The user sees the gradient
/// hugging the four edges; the centre of the screen is fully transparent
/// and untouched.
///
/// Lifecycle:
///   IDLE → right ⌘ tap → `start(state: .listening)`
///                        gradient fades in, rotates at normal speed
///   ASR finalize       → `transition(to: .thinking)`
///                        rotation speeds up, soft breathing scale pulse
///   first TTS chunk    → `transition(to: .speaking)`
///                        rotation eases back, gentle breathing
///   TTS done / cancel  → `dismiss()`  → fade out + tear panel down
///
/// A separate NSPanel gives the full-screen border an independent lifecycle
/// from the compact PointingHUD. `TimelineView(.animation)` drives the native
/// SwiftUI gradient without retaining audio data.
///
/// Permissions: this overlay is just a transparent borderless window. It
/// needs NO TCC class — no screen recording, no AX, no input monitoring.
/// `canBecomeKey = false` + `ignoresMouseEvents = true` keep it from
/// stealing focus or blocking clicks.
///
/// Feature flag: set `FG_VOICE_BORDER_DISABLED=1` in the environment to
/// disable the overlay entirely. PointingCoordinator checks this on every
/// `start()` so the flag takes effect on app relaunch.
@MainActor
final class VoiceWakeBorderOverlay {

    /// Lifecycle states. Each maps to a distinct visual treatment so the
    /// user can tell at a glance whether the agent is hearing them,
    /// thinking, or speaking back.
    enum State: Equatable {
        /// User is speaking — ASR is buffering audio. Slow, vivid rotation,
        /// no breathing. Says: "the system is listening attentively."
        case listening
        /// ASR finalized, agent + LLM are running. Faster rotation +
        /// subtle pulse. Says: "the system is working on it."
        case thinking
        /// TTS is reading the answer back. Gentle breathing, eased
        /// rotation. Says: "the system is speaking."
        ///
        /// Uses a fixed sinusoidal breath without retaining an audio
        /// amplitude probe.
        case speaking
    }

    /// Environment kill-switch. Read once at init time so toggling at
    /// runtime doesn't leave us in an inconsistent state.
    private let disabled: Bool

    private var panel: NSPanel?
    private var hosting: NSHostingController<VoiceWakeBorderView>?
    private let model = BorderAnimationModel()

    init() {
        self.disabled = ProcessInfo.processInfo
            .environment["FG_VOICE_BORDER_DISABLED"] == "1"
        if disabled {
            Log.i(Log.ui, "VoiceWakeBorderOverlay: disabled by FG_VOICE_BORDER_DISABLED=1")
        }
    }

    // MARK: - Public API

    /// Show the overlay in the given state. Safe to call when already
    /// visible — it will just transition. The panel is lazily built on
    /// first call.
    func start(state: State) {
        guard !disabled else { return }
        ensurePanel()
        model.state = state
        model.visible = true
        guard let panel else { return }
        panel.orderFrontRegardless()
        NSAnimationContext.runAnimationGroup { ctx in
            ctx.duration = 0.30
            ctx.allowsImplicitAnimation = true
            panel.animator().alphaValue = 1
        }
        Log.i(Log.ui, "VoiceWakeBorderOverlay: start state=\(state)")
    }

    /// Transition between live states without rebuilding the panel.
    /// No-op if the overlay is currently dismissed.
    func transition(to state: State) {
        guard !disabled else { return }
        guard panel != nil, model.visible else { return }
        guard model.state != state else { return }
        model.state = state
        Log.i(Log.ui, "VoiceWakeBorderOverlay: transition -> \(state)")
    }

    /// Fade out and tear the panel down. Safe to call when already
    /// dismissed (no-op).
    func dismiss() {
        guard !disabled else { return }
        guard let panel else { return }
        model.visible = false
        NSAnimationContext.runAnimationGroup({ ctx in
            ctx.duration = 0.25
            ctx.allowsImplicitAnimation = true
            panel.animator().alphaValue = 0
        }, completionHandler: { [weak self] in
            // NSAnimationContext fires the completion handler on the
            // main queue but the closure is marked Sendable; hop back
            // through MainActor explicitly so the compiler is happy
            // and our state mutation is unambiguously main-isolated.
            Task { @MainActor [weak self] in
                guard let self else { return }
                // Important: orderOut + drop the panel so the next
                // start() rebuilds against whichever screen is .main
                // at that moment (display-reconfig safety — user may
                // have plugged in a new monitor while we were dismissed).
                self.panel?.orderOut(nil)
                self.panel = nil
                self.hosting = nil
            }
        })
        Log.i(Log.ui, "VoiceWakeBorderOverlay: dismiss")
    }

    // MARK: - Panel construction

    private func ensurePanel() {
        if panel != nil { return }
        guard let screen = NSScreen.main else { return }
        // Use the full screen frame (NOT visibleFrame): we want the
        // gradient to hug the absolute edges including under the menu
        // bar and the dock area. Since the overlay is click-through and
        // ignores mouse events, this doesn't cost the user any
        // interactivity.
        let frame = screen.frame

        let p = ClickThroughBorderPanel(
            contentRect: NSRect(origin: .zero, size: frame.size),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.isFloatingPanel = true
        // .screenSaver level: above .floating / .statusBar so the border
        // sits above the menu bar too, but BELOW the OS screen-saver +
        // lockscreen layers. This matches Apple Intelligence's visual
        // hierarchy (border is above app chrome but doesn't fight system
        // overlays).
        p.level = .screenSaver
        p.collectionBehavior = [
            .canJoinAllSpaces,      // follow the user to every space
            .stationary,            // don't animate during space switch
            .ignoresCycle,          // don't appear in cmd-tab
            .fullScreenAuxiliary,   // overlay full-screen apps too
        ]
        p.hasShadow = false
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hidesOnDeactivate = false
        p.isMovableByWindowBackground = false
        // Click-through: every mouse event passes through to whatever
        // app is underneath. Critical — the user must keep working
        // while we paint over their screen.
        p.ignoresMouseEvents = true
        p.alphaValue = 0

        let host = NSHostingController(
            rootView: VoiceWakeBorderView(model: model, screenFrame: frame)
        )
        host.sizingOptions = [.preferredContentSize]
        // Make the hosting view fully transparent at the AppKit layer so
        // the SwiftUI gradient is the ONLY thing visible (no white
        // background flash on first show).
        host.view.wantsLayer = true
        host.view.layer?.backgroundColor = NSColor.clear.cgColor

        p.contentViewController = host
        p.setFrame(frame, display: false)

        self.panel = p
        self.hosting = host
    }
}

/// Custom NSPanel that refuses key + main focus. Same pattern as
/// PointingHUD's FloatingPanel and Pet's PetPanel — necessary because
/// AppKit otherwise activates the borderless panel when it's the only
/// visible window, which would yank the user's keyboard focus mid-talk.
private final class ClickThroughBorderPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

// MARK: - Observable model

/// The animation model is `@MainActor`-isolated state shared between the
/// controller and the SwiftUI body. We use `@Published` rather than
/// passing `state` as a `Binding` so the controller can mutate it
/// outside the View's lifecycle without re-creating the panel.
@MainActor
final class BorderAnimationModel: ObservableObject {
    @Published var state: VoiceWakeBorderOverlay.State = .listening
    /// `visible` is mirrored to the SwiftUI fade so the gradient can
    /// hide its own pixels in addition to the panel's alphaValue.
    /// Belt-and-braces against a single-frame flash during dismiss.
    @Published var visible: Bool = false
}

// MARK: - SwiftUI rendering

/// A whisper-thin coloured stroke right at the screen edge. Apple
/// Intelligence vibe: 4pt visible stroke + a soft outer halo, faint
/// LinearGradient tint, completely still. The entire interior of the
/// panel is transparent and pass-through — nothing covers the user's
/// content except the ~4pt ribbon and a hint of glow.
///
/// Geometry:
///   - Full-screen NSPanel sized to the main display.
///   - We draw exactly ONE `RoundedRectangle.strokeBorder(lineWidth:
///     borderThickness)` flush against the screen edge. `strokeBorder`
///     puts the stroke entirely INSIDE the panel, so it sits 0..4pt
///     from the actual screen edge.
///   - Behind it sits a wider, more-blurred copy of the same stroke
///     for the halo (drop-shadow style, no separate shadow API to
///     avoid the rendering quirks of NSPanel + CALayer shadows).
///   - That's it. No mask, no blur material, no full-rect fill.
struct VoiceWakeBorderView: View {
    @ObservedObject var model: BorderAnimationModel
    let screenFrame: CGRect

    /// How far inward (pt) each edge's colour bleed extends before
    /// fading to fully transparent. ~220pt on a 16" MBP feels right —
    /// the glow reaches noticeably into the screen without ever
    /// announcing a "frame" boundary.
    private static let bleedDepth: CGFloat = 220

    var body: some View {
        // TimelineView ticks at display refresh rate so the shimmer
        // is smooth. Only `.opacity` is computed from the clock;
        // every geometry stays exactly still.
        TimelineView(.animation) { context in
            let t = context.date.timeIntervalSinceReferenceDate
            let breath = Self.breath(t: t, state: model.state)

            ZStack {
                // FOUR directional gradient bleeds — one from each edge,
                // fading from a coloured edge to fully clear at depth
                // `bleedDepth`. No mask, no stroke, no shape geometry.
                // `.plusLighter` blend at the corners makes the two
                // overlapping bleeds add together, giving the corners
                // a slightly brighter pool — exactly the Apple
                // Intelligence "colour spilling in from edges" look.
                edgeBleed(.top,      breath: breath)
                edgeBleed(.bottom,   breath: breath)
                edgeBleed(.leading,  breath: breath)
                edgeBleed(.trailing, breath: breath)
            }
            .compositingGroup()
            .frame(width: screenFrame.width, height: screenFrame.height)
            .opacity(model.visible ? 1.0 : 0.0)
            .allowsHitTesting(false)
            .animation(.easeInOut(duration: 0.45), value: model.state)
            .animation(.easeInOut(duration: 0.35), value: model.visible)
        }
    }

    /// Which edge of the screen a bleed gradient originates from.
    fileprivate enum Side { case top, bottom, leading, trailing }

    /// One directional gradient stripe pinned against the named edge,
    /// fading from a coloured stop at the edge to fully clear at
    /// `bleedDepth` inward. Returns a stripe-sized rectangle aligned
    /// to that edge — it occupies `bleedDepth` pt of the screen on
    /// that side, leaving the inner area completely transparent.
    @ViewBuilder
    private func edgeBleed(_ side: Side, breath: Double) -> some View {
        let depth = Self.bleedDepth
        let color = sideColor(side, state: model.state)
        // 0.55..0.85 amplitude — breath ∈ [0..1] maps to the
        // shimmer's high/low. Different state period via `breath`.
        let peakAlpha: Double = 0.55 + breath * 0.30

        Rectangle()
            .fill(
                LinearGradient(
                    stops: [
                        .init(color: color.opacity(peakAlpha),         location: 0.00),
                        .init(color: color.opacity(peakAlpha * 0.55),  location: 0.30),
                        .init(color: color.opacity(peakAlpha * 0.18),  location: 0.60),
                        .init(color: .clear,                            location: 1.00),
                    ],
                    startPoint: side.gradientStart,
                    endPoint: side.gradientEnd
                )
            )
            .frame(
                width: side.isVertical ? depth : nil,
                height: side.isVertical ? nil : depth
            )
            .frame(
                maxWidth: .infinity,
                maxHeight: .infinity,
                alignment: side.alignment
            )
            .blendMode(.plusLighter)
            .blur(radius: 8)   // a touch of feathering so even the
                                // coloured edge doesn't look like a
                                // sharp stripe — soft from pixel 1.
    }

    // MARK: - Live shimmer (single sine, drives `peakAlpha`)

    /// Returns a value in [0..1] cycling at the per-state period.
    /// Used to drive `peakAlpha` so the four edge bleeds breathe
    /// together (not opposed) — the screen seems to glow brighter
    /// then dimmer all at once.
    private static func breath(t: TimeInterval, state: VoiceWakeBorderOverlay.State) -> Double {
        let period: Double
        switch state {
        case .listening: period = 3.0
        case .thinking:  period = 1.6
        case .speaking:  period = 2.4
        }
        return (sin(t * 2 * .pi / period) + 1.0) / 2.0
    }

    /// Each edge gets its own colour for that Apple-Intelligence
    /// "rainbow spilling" effect. Different palette per state so the
    /// user can read listening / thinking / speaking by hue.
    private func sideColor(_ side: Side, state: VoiceWakeBorderOverlay.State) -> Color {
        switch state {
        case .listening:
            switch side {
            case .top:      return Color(.sRGB, red: 0.42, green: 0.71, blue: 1.00, opacity: 1) // soft blue
            case .trailing: return Color(.sRGB, red: 0.71, green: 0.50, blue: 1.00, opacity: 1) // purple
            case .bottom:   return Color(.sRGB, red: 0.36, green: 1.00, blue: 0.83, opacity: 1) // cyan
            case .leading:  return Color(.sRGB, red: 0.42, green: 0.71, blue: 1.00, opacity: 1) // blue
            }
        case .thinking:
            switch side {
            case .top:      return Color(.sRGB, red: 0.71, green: 0.50, blue: 1.00, opacity: 1) // purple
            case .trailing: return Color(.sRGB, red: 1.00, green: 0.42, blue: 0.62, opacity: 1) // pink
            case .bottom:   return Color(.sRGB, red: 0.71, green: 0.50, blue: 1.00, opacity: 1) // purple
            case .leading:  return Color(.sRGB, red: 0.42, green: 0.71, blue: 1.00, opacity: 1) // blue
            }
        case .speaking:
            switch side {
            case .top:      return Color(.sRGB, red: 1.00, green: 0.42, blue: 0.62, opacity: 1) // pink
            case .trailing: return Color(.sRGB, red: 1.00, green: 0.85, blue: 0.42, opacity: 1) // yellow
            case .bottom:   return Color(.sRGB, red: 1.00, green: 0.42, blue: 0.62, opacity: 1) // pink
            case .leading:  return Color(.sRGB, red: 0.71, green: 0.50, blue: 1.00, opacity: 1) // purple
            }
        }
    }

}

// MARK: - Side helpers for the 4 directional bleeds

fileprivate extension VoiceWakeBorderView.Side {
    /// Where the gradient starts (the COLOURED end). Located AT the
    /// screen edge this `Side` represents.
    var gradientStart: UnitPoint {
        switch self {
        case .top:      return .top
        case .bottom:   return .bottom
        case .leading:  return .leading
        case .trailing: return .trailing
        }
    }

    /// Where the gradient ends (the CLEAR end). Located inward from
    /// the edge — opposite point inside the stripe rectangle.
    var gradientEnd: UnitPoint {
        switch self {
        case .top:      return .bottom
        case .bottom:   return .top
        case .leading:  return .trailing
        case .trailing: return .leading
        }
    }

    /// Inside the containing screen-sized frame, which corner /
    /// edge to anchor the stripe to so it touches the named edge.
    var alignment: Alignment {
        switch self {
        case .top:      return .top
        case .bottom:   return .bottom
        case .leading:  return .leading
        case .trailing: return .trailing
        }
    }

    /// Vertical sides (.leading / .trailing) get a stripe with fixed
    /// width = bleedDepth, full height. Horizontal sides (.top /
    /// .bottom) get a stripe with fixed height = bleedDepth, full
    /// width. This flag drives the .frame call.
    var isVertical: Bool {
        switch self {
        case .leading, .trailing: return true
        case .top, .bottom:        return false
        }
    }
}
