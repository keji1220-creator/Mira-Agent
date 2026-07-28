import Foundation
import CryptoKit

final class EventDispatcher {
    private let store = Store.shared
    private let config: AppConfig
    private var lastCaptureAt: Date = .distantPast
    private var lastContentHash: String = ""
    private var lastWindowFingerprint: (key: String, at: Date) = ("", .distantPast)
    private let lock = NSLock()
    private let meter = ActivityMeter()

    var onCapture: ((CaptureRecord, Int64) -> Void)?

    func currentRates() -> (typing: Int, selection: Int, focusSwitch: Int) {
        return meter.snapshot()
    }

    init(config: AppConfig) {
        self.config = config
    }

    func ingest(_ event: AXEvent) {
        // Drop garbage events at the door:
        //   - ValueChanged on AXImage / AXProgressIndicator: app icon animation,
        //     sync spinners, badge counts. Not user activity.
        //   - ValueChanged on AXSlider / AXScrollBar without focus: same.
        if event.eventType.contains("ValueChanged"),
           let role = event.focusedRole,
           role == "AXImage" || role == "AXProgressIndicator" || role == "AXBusyIndicator" {
            return
        }

        // Always feed the meter regardless of dedup so rate counts are honest.
        meter.record(eventType: event.eventType, at: event.timestamp)

        let now = event.timestamp
        let minGap = config.capture.minCaptureGapSeconds
        let sameWindowDedup = config.capture.sameWindowDedupSeconds

        // Some notifications are inherently high-signal and should bypass the
        // same-window dedup (they're rare and meaningful even when the window
        // didn't change).
        let isHighSignal = event.eventType.contains("Hidden")
            || event.eventType.contains("Shown")
            || event.eventType.contains("Miniaturized")
            || event.eventType.contains("Deminiaturized")
            || event.eventType.contains("MenuItemSelected")
            || event.eventType.contains("Announcement")

        lock.lock()
        if !isHighSignal, now.timeIntervalSince(lastCaptureAt) < minGap {
            lock.unlock()
            return
        }
        let windowKey = "\(event.bundleId)|\(event.windowTitle)"
        let isFocusChange = event.eventType.contains("FocusedWindowChanged") || event.eventType.contains("ApplicationActivated")
        if !isHighSignal, !isFocusChange, windowKey == lastWindowFingerprint.key,
           now.timeIntervalSince(lastWindowFingerprint.at) < sameWindowDedup {
            lock.unlock()
            return
        }
        lock.unlock()

        // Hash captures more dimensions now — includes selection, cursor line,
        // doc path, web text fingerprint. Selection/cursor changes alone are
        // valuable signal, so we mix them into the dedup key.
        let webFingerprint = (event.webText ?? "").prefix(200)
        let contentHash = makeHash([
            event.bundleId,
            event.windowTitle,
            event.focusedValue ?? "",
            event.url ?? "",
            event.documentPath ?? "",
            String(event.cursorLine ?? -1),
            String(event.selectionRange?.location ?? -1),
            String(event.selectionRange?.length ?? -1),
            String(webFingerprint)
        ].joined(separator: "|"))
        if !isHighSignal, contentHash == lastContentHash { return }

        var record = CaptureRecord(
            timestamp: ISO8601.from(now),
            appName: event.appName,
            bundleId: event.bundleId,
            windowTitle: event.windowTitle,
            eventType: event.eventType,
            focusedRole: event.focusedRole,
            focusedValue: event.focusedValue,
            url: event.url,
            contentHash: contentHash,
            jsonPath: nil
        )
        record.focusedSubrole = event.focusedSubrole
        record.charCount = event.charCount
        record.cursorLine = event.cursorLine
        record.selectedText = event.selectedText
        record.selectionLoc = event.selectionRange?.location
        record.selectionLen = event.selectionRange?.length
        record.documentPath = event.documentPath
        record.webText = event.webText
        record.windowFrame = event.windowFrame
        record.isMinimized = event.isMinimized
        record.isFullscreen = event.isFullscreen
        record.isFrontmost = event.isFrontmost
        record.isHidden = event.isHidden
        record.appWindowTitles = event.appWindowTitles
        record.placeholderText = event.placeholderText
        record.helpText = event.helpText
        record.windowStructure = event.windowStructure
        record.visibleLoc = event.visibleRange?.location
        record.visibleLen = event.visibleRange?.length
        // Stamp current 60s rates onto every capture so downstream queries see
        // intensity without joining anything.
        let rates = meter.snapshot(at: now)
        record.typingRatePerMin = rates.typing
        record.selectionRatePerMin = rates.selection
        record.focusSwitchRatePerMin = rates.focusSwitch

        lock.lock()
        lastCaptureAt = now
        lastContentHash = contentHash
        lastWindowFingerprint = (windowKey, now)
        lock.unlock()

        let captureId = store.insertCapture(record)
        onCapture?(record, captureId)
    }

    private func makeHash(_ s: String) -> String {
        let data = Data(s.utf8)
        let digest = SHA256.hash(data: data)
        return digest.map { String(format: "%02x", $0) }.joined()
    }
}
