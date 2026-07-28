import Cocoa
import Carbon.HIToolbox

/// Tap-to-toggle hotkey for the "point + speak" interaction.
///
/// Default chord: a clean **single tap of the right ⌘ key** (press + release
/// within 350 ms, no other key in the middle).
///
///   - Tap once → start recording (HUD pops up, audio engine starts).
///   - Tap again → stop recording and submit.
///   - ESC during recording → cancel (no submit).
///
/// Tap-to-toggle leaves the user's hand free to point with the mouse and
/// provides an explicit recording state. Right ⌘ is used as a dedicated
/// chord that remains distinguishable from ordinary shortcuts.
///
/// Right ⌘ is naturally fired in chords (right ⌘ + C, etc). We disambiguate:
/// any other key pressed while right ⌘ is down voids the tap.
///
// MARK: - Background-safe global hotkey
//
// **Two layers** together implement the background-safe hotkey contract:
//
// **NSEvent global + local monitors** (NOT CGEvent.tap) keep the hotkey
// available when the app is backgrounded or has no open window.
//
//   `NSEvent.addGlobalMonitorForEvents` is Apple's official path for
//   menu-bar apps that need always-on global hotkeys. It's app-level
//   (not kernel-level): macOS delivers events via the regular cocoa
//   event dispatch pipeline that menu-bar apps stay subscribed to even
//   when window-less. Doesn't require Input Monitoring TCC (it uses
//   Accessibility instead, which FG already needs for AX tree reads).
//
//   The matching local monitor handles the foreground case (Cocoa
//   routes events to FG directly when it's foreground; global monitor
//   doesn't fire then). Both monitors call the same `handle(...)` so
//   the tap-detection state machine doesn't care which path delivered
//   the event.
//
// **NSProcessInfo activity token** held for the monitor's lifetime. When
//   FG has no visible window
//   the WHOLE process enters AppNap. AppNap aggressively coalesces /
//   defers cocoa event dispatch, so right ⌘ taps still arrive with
//   ~10s+ latency or get dropped. The activity token tells macOS
//   "I need to stay responsive even when window-less" and prevents
//   AppNap from kicking in.
//
// **Don't switch back to CGEvent.tap, don't drop the activity token,
// and don't remove the local monitor.** Each is load-bearing.
//
// Permission note: NSEvent global monitor for keyDown/flagsChanged
// requires **Accessibility** permission (System Settings → 隐私与安全性
// → 辅助功能). FG already requires Accessibility for AX tree reads,
// so users who can use FG's screen-trigger feature already have this
// granted. If voice hotkey stops working after a rebuild, check
// Accessibility (NOT Input Monitoring — that was the CGEvent.tap path).
//
final class PointingHotkey {
    nonisolated(unsafe) static let shared = PointingHotkey()

    /// Public state — `recording` mirrors whether we've notified the HUD
    /// that real audio is being captured.
    enum Phase {
        case idle
        case recording
    }

    /// Fired when a clean tap is detected and the toggle should flip.
    /// Coordinator inspects its own state to decide start/stop.
    var onToggle: (() -> Void)?
    /// Fired when ESC is pressed during recording.
    var onCancel: (() -> Void)?

    private(set) var attached = false

    /// NSEvent global monitor token. Fires for keyboard events
    /// when FG is NOT the foreground app (background / window-less /
    /// menu-bar only). Apple's documented mechanism for menu-bar app
    /// global hotkeys; uses app-level event dispatch, not kernel-level
    /// HID routing, so it survives backgrounding + window-less states
    /// that broke the prior CGEvent.tap implementation.
    private var globalMonitor: Any?
    /// NSEvent local monitor token. Fires for keyboard events
    /// when FG IS the foreground app (Cocoa routes events to us
    /// directly; global monitor doesn't fire then). Both monitors share
    /// the same `handle(...)` path so the tap-detection state machine
    /// doesn't care which delivered the event.
    private var localMonitor: Any?

    /// NSProcessInfo activity token held for the monitor's
    /// lifetime. Prevents macOS AppNap from coalescing / deferring
    /// cocoa event dispatch when FG has no visible window. Without
    /// this, NSEvent monitors still deliver but with ~10s+ latency or
    /// drops. See the file-header L1 note.
    private var activityToken: NSObjectProtocol?

    /// Public phase, set by the coordinator after it actually flips audio.
    var phase: Phase = .idle

    /// Tap-detection state.
    private var rightCmdPressedAt: Date? = nil
    /// True if any non-modifier key was pressed while right ⌘ was down.
    /// Voids the tap.
    private var rightCmdSawOtherKey: Bool = false
    /// Maximum time between press and release that still counts as a "tap".
    private let tapWindowMs: Int = 350

    /// Virtual keycodes.
    private let rightCommandKeycode: Int64 = Int64(kVK_RightCommand)
    private let leftCommandKeycode:  Int64 = Int64(kVK_Command)
    private let escapeKeycode:       Int64 = Int64(kVK_Escape)

    func start() {
        guard !attached else { return }

        globalMonitor = NSEvent.addGlobalMonitorForEvents(
            matching: [.flagsChanged, .keyDown]
        ) { [weak self] nsEvent in
            self?.dispatchNSEvent(nsEvent)
        }

        // NSEvent local monitor: fires when FG IS foreground.
        // Cocoa routes keyboard events to the active app directly; the
        // global monitor doesn't fire in that case. Returning `event`
        // unchanged means we don't consume the event — Cocoa continues
        // its normal dispatch (so the user's other shortcuts still work
        // when FG has focus, e.g. ⌘W to close window).
        localMonitor = NSEvent.addLocalMonitorForEvents(
            matching: [.flagsChanged, .keyDown]
        ) { [weak self] nsEvent in
            self?.dispatchNSEvent(nsEvent)
            return nsEvent
        }

        // Acquire a process-level activity token to prevent
        // AppNap when FG is window-less. Without this, NSEvent dispatch
        // gets coalesced / deferred (10s+ latency) for backgrounded
        // window-less apps, so right ⌘ taps would arrive but laggy.
        // `.userInitiated`              : high priority, prevents AppNap
        // `.latencyCritical`            : keeps event dispatch un-coalesced
        // `.automaticTerminationDisabled`: prevents macOS auto-killing
        //                                FG when window-less (would
        //                                un-register the monitors)
        activityToken = ProcessInfo.processInfo.beginActivity(
            options: [.userInitiated, .latencyCritical, .automaticTerminationDisabled],
            reason: "FocusGuardian voice hotkey global monitor (right ⌘)"
        )

        attached = true
        Log.i(Log.capture, "PointingHotkey attached (single-tap right ⌘ toggles recording, NSEvent global+local monitors + activity token held)")
    }

    func stop() {
        if let m = globalMonitor {
            NSEvent.removeMonitor(m)
            globalMonitor = nil
        }
        if let m = localMonitor {
            NSEvent.removeMonitor(m)
            localMonitor = nil
        }
        // Release the activity token. If `start()` is called
        // again later it will acquire a fresh one.
        if let token = activityToken {
            ProcessInfo.processInfo.endActivity(token)
            activityToken = nil
        }
        attached = false
    }

    /// Bridge from NSEvent (what monitors deliver) to the existing
    /// CGEvent-based `handle(...)` state machine. NSEvent.cgEvent gives
    /// us the same underlying CGEvent the kernel routed, so the
    /// tap-detection logic (rightCmdPressedAt, hasOtherModifier, etc.)
    /// works unchanged.
    private func dispatchNSEvent(_ nsEvent: NSEvent) {
        guard let cgEvent = nsEvent.cgEvent else { return }
        let cgType: CGEventType
        switch nsEvent.type {
        case .flagsChanged: cgType = .flagsChanged
        case .keyDown:      cgType = .keyDown
        default: return
        }
        handle(type: cgType, event: cgEvent)
    }

    private func handle(type: CGEventType, event: CGEvent) {
        let flags = event.flags
        let cmdMaskDown = flags.contains(.maskCommand)
        let keycode = event.getIntegerValueField(.keyboardEventKeycode)

        switch type {
        case .flagsChanged:
            if keycode == rightCommandKeycode {
                if cmdMaskDown {
                    // Right ⌘ pressed — start tap-detection window.
                    // Only consider it the start of a tap if no other
                    // modifier is already held (avoid right ⌘ + shift etc.)
                    if !hasOtherModifier(flags: flags) {
                        rightCmdPressedAt = Date()
                        rightCmdSawOtherKey = false
                    } else {
                        rightCmdPressedAt = nil
                    }
                } else {
                    // Right ⌘ released — was it a clean tap?
                    if let pressedAt = rightCmdPressedAt,
                       !rightCmdSawOtherKey,
                       Date().timeIntervalSince(pressedAt) * 1000 <= Double(tapWindowMs) {
                        // Clean tap. Fire toggle.
                        Log.i(Log.capture, "HOTKEY: right ⌘ tap detected, firing onToggle")
                        DispatchQueue.main.async { [weak self] in self?.onToggle?() }
                    } else if let pressedAt = rightCmdPressedAt {
                        let dur = Int(Date().timeIntervalSince(pressedAt) * 1000)
                        Log.i(Log.capture, "HOTKEY: right ⌘ release ignored (otherKey=\(rightCmdSawOtherKey) durMs=\(dur))")
                    }
                    rightCmdPressedAt = nil
                    rightCmdSawOtherKey = false
                }
            } else if rightCmdPressedAt != nil && keycode == leftCommandKeycode {
                // User pressed left ⌘ while right ⌘ is down → not a tap.
                rightCmdSawOtherKey = true
            }
        case .keyDown:
            // ESC during recording — cancel without submitting.
            if phase == .recording && keycode == escapeKeycode {
                DispatchQueue.main.async { [weak self] in self?.onCancel?() }
                return
            }
            // Any other key while right ⌘ is down → user is doing a chord
            // (right ⌘ + C etc). Void the tap so we don't toggle on release.
            if rightCmdPressedAt != nil {
                rightCmdSawOtherKey = true
            }
        default:
            break
        }
    }

    private func hasOtherModifier(flags: CGEventFlags) -> Bool {
        let interesting: CGEventFlags = [.maskShift, .maskControl, .maskAlternate,
                                         .maskSecondaryFn]
        return (interesting.rawValue & flags.rawValue) != 0
    }
}
