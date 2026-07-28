import Foundation

final class SessionCutter {
    private let store = Store.shared
    private let config: AppConfig
    private var activeSessionId: Int64?
    private var lastEventAt: Date = Date()
    private var recentApps: [(app: String, at: Date)] = []
    private var sessionStart: Date?
    private let lock = NSLock()
    private var tickTimer: DispatchSourceTimer?

    var onSessionStart: ((Int64) -> Void)?
    var onSessionEnd: ((Int64, String) -> Void)?

    init(config: AppConfig) {
        self.config = config
    }

    func start(goal: String?) {
        lock.lock(); defer { lock.unlock() }
        if activeSessionId != nil { return }
        let now = Date()
        // Reuse an existing active row if one survived from a prior process.
        let id: Int64
        if let existing = store.currentActiveSession(),
           let started = ISO8601.parse(existing.startTs),
           now.timeIntervalSince(started) < 20 * 60 {
            id = existing.id
            sessionStart = started
            Log.i(Log.session, "reusing existing active session id=\(id)")
        } else {
            id = store.openSession(startTs: ISO8601.from(now), goal: goal)
            sessionStart = now
            Log.i(Log.session, "session start id=\(id)")
        }
        activeSessionId = id
        lastEventAt = now
        recentApps = []
        onSessionStart?(id)
        scheduleTick()
    }

    func stop() {
        lock.lock()
        guard let id = activeSessionId else { lock.unlock(); return }
        let primary = primaryAppLocked()
        lock.unlock()
        endSession(id: id, primaryApp: primary, reason: "manual_stop")
    }

    private func scheduleTick() {
        tickTimer?.cancel()
        let t = DispatchSource.makeTimerSource(queue: DispatchQueue(label: "fg.session.tick"))
        t.schedule(deadline: .now() + 30, repeating: 30)
        t.setEventHandler { [weak self] in self?.checkCuts() }
        t.resume()
        tickTimer = t
    }

    func recordEvent(app: String) {
        lock.lock(); defer { lock.unlock() }
        let now = Date()
        lastEventAt = now
        recentApps.append((app, now))
        recentApps = recentApps.filter { now.timeIntervalSince($0.at) < 120 }
    }

    private func primaryAppLocked() -> String {
        let counts = Dictionary(grouping: recentApps, by: { $0.app }).mapValues { $0.count }
        return counts.max(by: { $0.value < $1.value })?.key ?? ""
    }

    private func checkCuts() {
        lock.lock()
        guard let id = activeSessionId, let start = sessionStart else { lock.unlock(); return }
        let now = Date()
        let gapMin = TimeInterval(config.session.gapMinutes * 60)
        let maxSec = TimeInterval(config.session.maxSessionHours * 3600)

        // Hard cut: no events for gap_minutes
        if now.timeIntervalSince(lastEventAt) >= gapMin {
            let primary = primaryAppLocked()
            lock.unlock()
            endSession(id: id, primaryApp: primary, reason: "idle_gap")
            return
        }
        // Timeout
        if now.timeIntervalSince(start) >= maxSec {
            let primary = primaryAppLocked()
            lock.unlock()
            endSession(id: id, primaryApp: primary, reason: "timeout")
            return
        }
        lock.unlock()
    }

    private func endSession(id: Int64, primaryApp: String, reason: String) {
        let endTs = ISO8601.now()
        store.closeSession(id: id, endTs: endTs, primaryApp: primaryApp, cutReason: reason)
        lock.lock()
        activeSessionId = nil
        sessionStart = nil
        tickTimer?.cancel()
        tickTimer = nil
        lock.unlock()
        Log.i(Log.session, "session end id=\(id) reason=\(reason)")
        onSessionEnd?(id, reason)
    }

    var currentSessionId: Int64? {
        lock.lock(); defer { lock.unlock() }
        return activeSessionId
    }
}
