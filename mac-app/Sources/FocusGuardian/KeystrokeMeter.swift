import Cocoa
import CoreGraphics

/// Hardware-level keystroke + mouse activity meter via CGEventTap.
///
/// Privacy contract:
///   - We NEVER store key values (no keylogger).
///   - For each event we keep:
///     - timestamp
///     - bucketed key category {char, mod, backspace, arrow, shortcut}
///     - mouse click counter, mouse-moved-since flag, scroll wheel ticks
///   - Aggregated into 60s rolling counters mirroring ActivityMeter.
///
/// Requires Input Monitoring permission (separate TCC class). On first run
/// this triggers macOS's permission prompt for "FocusGuardian wants to
/// monitor input".
final class KeystrokeMeter {

    // MARK: - Public state

    nonisolated(unsafe) static let shared = KeystrokeMeter()

    /// Rolling 60s counts.
    private(set) var keystrokesPerMin: Int = 0
    private(set) var backspacesPerMin: Int = 0
    private(set) var shortcutsPerMin: Int = 0
    private(set) var mouseClicksPerMin: Int = 0
    private(set) var mouseMovesPerMin: Int = 0
    private(set) var scrollTicksPerMin: Int = 0
    /// Seconds since last keyboard or mouse activity. Use to detect "user
    /// stepped away from the keyboard".
    var idleSeconds: TimeInterval { Date().timeIntervalSince(lastActivityAt) }

    // MARK: - Internal

    private var tap: CFMachPort?
    private var runLoopSource: CFRunLoopSource?
    private let queueLock = NSLock()
    private var keyTimes: [Date] = []
    private var backTimes: [Date] = []
    private var shortcutTimes: [Date] = []
    private var clickTimes: [Date] = []
    private var moveTimes: [Date] = []
    private var scrollTimes: [Date] = []
    private var lastActivityAt: Date = Date()
    private let windowSec: TimeInterval = 60

    /// Has the user granted Input Monitoring? Detected by whether tapCreate
    /// succeeded.
    private(set) var attached = false

    // MARK: - Lifecycle

    func start() {
        guard !attached else { return }
        let mask: CGEventMask = (1 << CGEventType.keyDown.rawValue)
            | (1 << CGEventType.flagsChanged.rawValue)
            | (1 << CGEventType.leftMouseDown.rawValue)
            | (1 << CGEventType.rightMouseDown.rawValue)
            | (1 << CGEventType.scrollWheel.rawValue)
            | (1 << CGEventType.mouseMoved.rawValue)

        let info = Unmanaged.passUnretained(self).toOpaque()
        let cb: CGEventTapCallBack = { _, type, event, refcon in
            guard let refcon = refcon else { return Unmanaged.passUnretained(event) }
            let meter = Unmanaged<KeystrokeMeter>.fromOpaque(refcon).takeUnretainedValue()
            meter.handle(type: type, event: event)
            return Unmanaged.passUnretained(event)
        }

        guard let tap = CGEvent.tapCreate(
            tap: .cghidEventTap,
            place: .headInsertEventTap,
            options: .listenOnly,         // listen only — don't intercept
            eventsOfInterest: mask,
            callback: cb,
            userInfo: info
        ) else {
            Log.e(Log.capture, "KeystrokeMeter: CGEventTap.create failed (Input Monitoring not granted yet)")
            return
        }
        self.tap = tap
        let src = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, tap, 0)
        CFRunLoopAddSource(CFRunLoopGetMain(), src, .commonModes)
        CGEvent.tapEnable(tap: tap, enable: true)
        runLoopSource = src
        attached = true
        Log.i(Log.capture, "KeystrokeMeter attached")

        // Start a lightweight timer to recompute snapshot every 5s and trim
        // old entries. We expose plain Int fields so other code can read
        // without async overhead.
        DispatchQueue.main.asyncAfter(deadline: .now() + 5) { [weak self] in
            self?.scheduleSnapshotTimer()
        }
    }

    func stop() {
        if let tap = tap {
            CGEvent.tapEnable(tap: tap, enable: false)
        }
        if let src = runLoopSource {
            CFRunLoopRemoveSource(CFRunLoopGetMain(), src, .commonModes)
        }
        tap = nil
        runLoopSource = nil
        attached = false
    }

    // MARK: - Event handler

    private func handle(type: CGEventType, event: CGEvent) {
        let now = Date()
        queueLock.lock()
        defer { queueLock.unlock() }
        lastActivityAt = now

        switch type {
        case .keyDown:
            // Key categorization without reading the actual character.
            let keyCode = event.getIntegerValueField(.keyboardEventKeycode)
            let flags = event.flags
            // 0x33 = backspace
            if keyCode == 0x33 {
                backTimes.append(now)
                keyTimes.append(now)
                return
            }
            // shortcut = any cmd/ctrl/option modifier held
            if flags.contains(.maskCommand) || flags.contains(.maskControl) {
                shortcutTimes.append(now)
                return
            }
            keyTimes.append(now)
        case .flagsChanged:
            // We don't count modifier-only presses to avoid noise (every
            // shift / cmd lift triggers).
            break
        case .leftMouseDown, .rightMouseDown:
            clickTimes.append(now)
        case .mouseMoved:
            // Move events are spammy. Keep coarse: only mark if 200ms passed.
            if let last = moveTimes.last, now.timeIntervalSince(last) < 0.2 {
                return
            }
            moveTimes.append(now)
        case .scrollWheel:
            scrollTimes.append(now)
        default:
            break
        }
    }

    // MARK: - Snapshot timer

    private func scheduleSnapshotTimer() {
        Timer.scheduledTimer(withTimeInterval: 5.0, repeats: true) { [weak self] _ in
            self?.recomputeSnapshot()
        }
    }

    private func recomputeSnapshot() {
        let now = Date()
        let cutoff = now.addingTimeInterval(-windowSec)
        queueLock.lock()
        defer { queueLock.unlock() }
        keyTimes.removeAll { $0 < cutoff }
        backTimes.removeAll { $0 < cutoff }
        shortcutTimes.removeAll { $0 < cutoff }
        clickTimes.removeAll { $0 < cutoff }
        moveTimes.removeAll { $0 < cutoff }
        scrollTimes.removeAll { $0 < cutoff }
        keystrokesPerMin = keyTimes.count
        backspacesPerMin = backTimes.count
        shortcutsPerMin = shortcutTimes.count
        mouseClicksPerMin = clickTimes.count
        mouseMovesPerMin = moveTimes.count
        scrollTicksPerMin = scrollTimes.count
    }

    // MARK: - Compact summary for prompt

    func promptSummary() -> String {
        var parts: [String] = []
        if keystrokesPerMin > 0 {
            parts.append("击键 \(keystrokesPerMin)/min")
        }
        if backspacesPerMin > 5 {
            parts.append("退格 \(backspacesPerMin)")
        }
        if shortcutsPerMin > 5 {
            parts.append("快捷键 \(shortcutsPerMin)")
        }
        if mouseClicksPerMin > 0 {
            parts.append("点击 \(mouseClicksPerMin)")
        }
        if scrollTicksPerMin > 30 {
            parts.append("滚动多")
        }
        let idle = idleSeconds
        if idle > 60 {
            parts.append("已 \(Int(idle))s 没动键鼠")
        }
        return parts.joined(separator: " · ")
    }
}
