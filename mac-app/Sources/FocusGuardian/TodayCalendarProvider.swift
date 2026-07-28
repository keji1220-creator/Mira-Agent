import Foundation
import EventKit

enum TodayCalendarProvider {
    static func load(days: Int = 3) async -> TodayComingUpResponse {
        await Task.detached(priority: .userInitiated) {
            loadSync(days: days)
        }.value
    }

    private static func loadSync(days: Int) -> TodayComingUpResponse {
        let status = EKEventStore.authorizationStatus(for: .event)
        let authorized: Bool
        if #available(macOS 14.0, *) {
            authorized = status == .fullAccess
        } else {
            authorized = status == .authorized
        }
        guard authorized else {
            return TodayComingUpResponse(
                status: "needs_permission",
                items: [],
                message: "需要打开日历权限",
                remediation: "请在连接器页打开日历权限。"
            )
        }

        let store = EKEventStore()
        let now = Date()
        let horizon = Calendar.current.date(byAdding: .day, value: max(1, days), to: now)
            ?? now.addingTimeInterval(TimeInterval(max(1, days)) * 86_400)
        let predicate = store.predicateForEvents(withStart: now, end: horizon, calendars: nil)
        let events = store.events(matching: predicate)
            .filter { !$0.isDetached && !$0.title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
            .sorted { lhs, rhs in
                if lhs.startDate == rhs.startDate {
                    return lhs.title.localizedCompare(rhs.title) == .orderedAscending
                }
                return lhs.startDate < rhs.startDate
            }
            .prefix(20)

        let items = events.map { event in
            TodayComingUpItem(
                id: "local-\(event.eventIdentifier ?? event.calendarItemIdentifier)",
                title: event.title,
                source: "macos_pim",
                sourceKind: "calendar_event",
                sourceRef: event.eventIdentifier ?? event.calendarItemIdentifier,
                calendarName: event.calendar.title,
                location: event.location ?? "",
                startAt: isoString(event.startDate),
                endAt: isoString(event.endDate)
            )
        }

        return TodayComingUpResponse(
            status: items.isEmpty ? "empty" : "ok",
            items: Array(items),
            message: items.isEmpty ? "暂无即将开始的日程" : "",
            remediation: nil
        )
    }

    private static func isoString(_ date: Date?) -> String? {
        guard let date else { return nil }
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter.string(from: date)
    }
}
