import Foundation
import EventKit

/// Lightweight wrapper around EventKit. Pulls the user's calendar for a
/// rolling [-1h, +6h] window so the agent always knows:
///   - What meeting / block they're currently in
///   - What's coming up next
final class CalendarSensor {
    private let store = EKEventStore()
    private(set) var authorized: Bool = false
    private(set) var lastEvents: [EKEvent] = []

    /// Sync the `authorized` flag with the current TCC status WITHOUT
    /// triggering a prompt. Use this on boot — the explicit request flow
    /// (`requestAccess`) is only invoked when the user clicks a button
    /// in onboarding/settings.
    func syncAuthorizationStatus() {
        let granted: Bool
        if #available(macOS 14.0, *) {
            granted = EKEventStore.authorizationStatus(for: .event) == .fullAccess
        } else {
            granted = EKEventStore.authorizationStatus(for: .event) == .authorized
        }
        if granted != authorized { authorized = granted }
    }

    func requestAccess(completion: @escaping (Bool) -> Void) {
        if #available(macOS 14.0, *) {
            store.requestFullAccessToEvents { [weak self] granted, _ in
                self?.authorized = granted
                if granted { self?.refresh() }
                DispatchQueue.main.async { completion(granted) }
            }
        } else {
            store.requestAccess(to: .event) { [weak self] granted, _ in
                self?.authorized = granted
                if granted { self?.refresh() }
                DispatchQueue.main.async { completion(granted) }
            }
        }
    }

    func refresh() {
        // Always re-sync authorization at refresh time so a permission
        // toggle in System Settings takes effect on the next tick.
        syncAuthorizationStatus()
        guard authorized else { return }
        let now = Date()
        let from = now.addingTimeInterval(-3600)        // 1h ago
        let to = now.addingTimeInterval(6 * 3600)       // +6h
        let calendars = store.calendars(for: .event)
        let predicate = store.predicateForEvents(withStart: from, end: to, calendars: calendars)
        lastEvents = store.events(matching: predicate)
            .sorted { $0.startDate < $1.startDate }
    }

    /// Calendar context for agent prompt. Empty string if not authorized.
    func promptSummary() -> String {
        guard authorized, !lastEvents.isEmpty else { return "" }
        let now = Date()
        let f = DateFormatter(); f.dateFormat = "HH:mm"
        let lines = lastEvents.prefix(6).map { ev -> String in
            let s = f.string(from: ev.startDate)
            let e = f.string(from: ev.endDate)
            let title = (ev.title ?? "").trimmingCharacters(in: .whitespaces)
            let inProgress = (ev.startDate <= now && ev.endDate > now)
            let prefix = inProgress ? "▶ 进行中 " : "  "
            return "\(prefix)\(s)–\(e) \(title)"
        }
        return "[今日日程]\n" + lines.joined(separator: "\n")
    }

    /// Currently active event (now ∈ [start, end)). Used to auto-propose goals.
    func currentEvent() -> EKEvent? {
        let now = Date()
        return lastEvents.first { $0.startDate <= now && $0.endDate > now }
    }
}
