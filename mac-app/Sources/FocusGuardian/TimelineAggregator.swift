import Foundation
import CoreGraphics

/// Aggregates raw `captures` rows into:
///   - `HeatBin`: one per minute since session start, with verdict color
///   - `AppSegment`: continuous (bundle, windowTitle) spans, durations,
///     dominant content, derived activity intensity
///
/// All processing happens in-memory — at typical rates (~500 captures / hour)
/// this is < 5 ms. No new SQL needed.
enum TimelineAggregator {

    // MARK: - Output types

    enum Verdict {
        case onTrack
        case borderline
        case drift
        case sparse   // not enough data this minute (idle)
    }

    /// One minute bin in the session heat strip.
    struct HeatBin: Identifiable {
        let id: Int
        let minuteIndex: Int   // minutes since session start
        let windowStart: Date
        let windowEnd: Date
        let verdict: Verdict
        let captureCount: Int
        let typingEvents: Int
        let switchCount: Int
        let dominantApp: String?
    }

    /// One contiguous chunk where the user stayed in the same (bundle, title).
    struct AppSegment: Identifiable {
        let id: String
        let startTs: Date
        let endTs: Date
        let app: String
        let bundleId: String?
        let windowTitle: String
        let url: String?
        let documentName: String?
        let captureCount: Int
        let screenshotCount: Int
        let axEventCount: Int
        let typingEvents: Int
        let dominantWebText: String?
        let dominantOcr: String?
        let verdict: Verdict
        let captures: [CaptureRecord]   // raw captures in this segment, capped 30

        var duration: TimeInterval { endTs.timeIntervalSince(startTs) }
    }

    // MARK: - Heat strip

    /// Build minute-bins from sessionStart up to (now or sessionEnd).
    /// Each bin classified by:
    ///   - typing rate inside that minute
    ///   - focus switches inside that minute
    ///   - app diversity inside that minute
    static func buildHeatStrip(
        sessionStart: Date,
        sessionEnd: Date,
        captures: [CaptureRecord]
    ) -> [HeatBin] {
        let totalMinutes = max(1, Int(sessionEnd.timeIntervalSince(sessionStart) / 60))
        var bins: [HeatBin] = []
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]

        // Group captures by minute index
        var byMinute: [Int: [CaptureRecord]] = [:]
        for c in captures {
            guard let ts = parser.date(from: c.timestamp) else { continue }
            let mIdx = Int(ts.timeIntervalSince(sessionStart) / 60)
            if mIdx < 0 || mIdx > totalMinutes { continue }
            byMinute[mIdx, default: []].append(c)
        }

        for m in 0..<totalMinutes {
            let bucket = byMinute[m] ?? []
            let winStart = sessionStart.addingTimeInterval(Double(m) * 60)
            let winEnd = winStart.addingTimeInterval(60)

            if bucket.isEmpty {
                bins.append(HeatBin(
                    id: m, minuteIndex: m,
                    windowStart: winStart, windowEnd: winEnd,
                    verdict: .sparse, captureCount: 0, typingEvents: 0,
                    switchCount: 0, dominantApp: nil
                ))
                continue
            }

            let typing = bucket.filter { $0.eventType.contains("ValueChanged") }.count
            let switches = bucket.filter {
                $0.eventType.contains("FocusedWindowChanged")
                    || $0.eventType.contains("ApplicationActivated")
            }.count
            let appCounts = Dictionary(grouping: bucket, by: { $0.appName }).mapValues { $0.count }
            let dominantApp = appCounts.max(by: { $0.value < $1.value })?.key
            let appCount = appCounts.count

            // Heuristics. Tuned for "is this minute focused work or distracted scroll?"
            let verdict: Verdict
            if isKnownDistractor(bundleId: bucket.first?.bundleId, app: dominantApp ?? "") && typing < 5 {
                verdict = .drift
            } else if switches >= 6 || appCount >= 4 {
                verdict = .drift
            } else if typing >= 30 && switches <= 2 {
                verdict = .onTrack
            } else if switches >= 3 || (typing < 5 && bucket.count < 4) {
                verdict = .borderline
            } else {
                verdict = .onTrack
            }

            bins.append(HeatBin(
                id: m, minuteIndex: m,
                windowStart: winStart, windowEnd: winEnd,
                verdict: verdict, captureCount: bucket.count,
                typingEvents: typing, switchCount: switches,
                dominantApp: dominantApp
            ))
        }
        return bins
    }

    // MARK: - App segments

    /// Continuous span of same (bundle, title). Gaps > 30s split.
    /// Single-capture segments < 5s are dropped (transient flickers).
    static func buildSegments(
        captures: [CaptureRecord],
        gapThreshold: TimeInterval = 30
    ) -> [AppSegment] {
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        guard !captures.isEmpty else { return [] }

        let sorted = captures.compactMap { c -> (Date, CaptureRecord)? in
            guard let d = parser.date(from: c.timestamp) else { return nil }
            return (d, c)
        }.sorted { $0.0 < $1.0 }

        var segments: [AppSegment] = []
        var bucket: [(Date, CaptureRecord)] = []

        func flush() {
            guard !bucket.isEmpty else { return }
            let first = bucket.first!
            let last = bucket.last!
            let duration = last.0.timeIntervalSince(first.0)
            if duration < 3 && bucket.count < 3 { bucket.removeAll(); return }

            let allCaps = bucket.map { $0.1 }
            let key = "\(first.1.bundleId ?? "")|\(first.1.windowTitle)|\(ISO8601.from(first.0))"

            // Pick the most informative URL / document / web / ocr
            let url = allCaps.compactMap { ($0.url?.isEmpty == false) ? $0.url : nil }.first
            let doc = allCaps.compactMap { ($0.documentPath?.isEmpty == false) ? $0.documentPath : nil }.first
            let webText = pickLongest(allCaps.compactMap { $0.webText })
            let ocrText = pickLongest(allCaps.compactMap { $0.ocrText })

            let typing = allCaps.filter { $0.eventType.contains("ValueChanged") }.count
            let screenshots = allCaps.filter { $0.eventType == "screenshot_tick" }.count
            let axEvents = allCaps.count - screenshots

            // Verdict for this segment — does it look like focused work?
            let isDistractor = isKnownDistractor(bundleId: first.1.bundleId, app: first.1.appName)
            let verdict: Verdict
            if isDistractor { verdict = .drift }
            else if typing >= max(8, Int(duration / 30)) { verdict = .onTrack }
            else if duration < 60 { verdict = .borderline }
            else { verdict = .onTrack }

            let seg = AppSegment(
                id: key,
                startTs: first.0,
                endTs: last.0,
                app: first.1.appName,
                bundleId: first.1.bundleId,
                windowTitle: first.1.windowTitle,
                url: url,
                documentName: doc.map { ($0 as NSString).lastPathComponent },
                captureCount: allCaps.count,
                screenshotCount: screenshots,
                axEventCount: axEvents,
                typingEvents: typing,
                dominantWebText: webText,
                dominantOcr: ocrText,
                verdict: verdict,
                captures: Array(allCaps.suffix(30))
            )
            segments.append(seg)
            bucket.removeAll()
        }

        for (d, c) in sorted {
            if let last = bucket.last {
                let sameKey = (c.bundleId == last.1.bundleId)
                    && (c.windowTitle == last.1.windowTitle)
                let withinGap = d.timeIntervalSince(last.0) <= gapThreshold
                if sameKey && withinGap {
                    bucket.append((d, c))
                    continue
                }
                flush()
            }
            bucket.append((d, c))
        }
        flush()
        return segments
    }

    // MARK: - Helpers

    private static func pickLongest(_ strings: [String]) -> String? {
        strings.filter { !$0.isEmpty }
            .max(by: { $0.count < $1.count })
    }

    /// Apps / domains we treat as known distraction signal. These are quick
    /// hints, not absolute — agent decides nudges, this is just for the heat
    /// strip color and segment verdict.
    private static let distractorBundles: Set<String> = [
        "com.google.Chrome",  // only when title clearly = social
        "com.apple.Safari"
    ]
    private static let distractorAppKeywords = ["Twitter", "X", "抖音", "TikTok", "Bilibili", "B 站", "Reddit", "YouTube", "Instagram"]

    private static func isKnownDistractor(bundleId: String?, app: String) -> Bool {
        // App-level direct match
        if distractorAppKeywords.contains(where: { app.localizedCaseInsensitiveContains($0) }) {
            return true
        }
        return false
    }
}
