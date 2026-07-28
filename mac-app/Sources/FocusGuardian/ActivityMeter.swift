import Foundation

/// 60-second rolling counters for behavioral intensity:
///   - typingRatePerMin: AXValueChanged events
///   - selectionRatePerMin: AXSelectedTextChanged events
///   - focusSwitchRatePerMin: AXFocusedWindowChanged + AXApplicationActivated
///
/// Cheap: a deque per metric, trimmed on every push. Thread-safe via the lock
/// that EventDispatcher already holds when calling.
final class ActivityMeter {
    private let lock = NSLock()
    private var typingTimes: [Date] = []
    private var selectionTimes: [Date] = []
    private var focusSwitchTimes: [Date] = []
    private let windowSec: TimeInterval = 60

    func record(eventType: String, at now: Date = Date()) {
        lock.lock(); defer { lock.unlock() }
        if eventType.contains("ValueChanged") {
            typingTimes.append(now)
        } else if eventType.contains("SelectedTextChanged") {
            selectionTimes.append(now)
        } else if eventType.contains("FocusedWindowChanged") || eventType.contains("ApplicationActivated") {
            focusSwitchTimes.append(now)
        }
        trim(now)
    }

    func snapshot(at now: Date = Date()) -> (typing: Int, selection: Int, focusSwitch: Int) {
        lock.lock(); defer { lock.unlock() }
        trim(now)
        return (typingTimes.count, selectionTimes.count, focusSwitchTimes.count)
    }

    private func trim(_ now: Date) {
        let cutoff = now.addingTimeInterval(-windowSec)
        typingTimes.removeAll { $0 < cutoff }
        selectionTimes.removeAll { $0 < cutoff }
        focusSwitchTimes.removeAll { $0 < cutoff }
    }
}
