import Cocoa
import CoreGraphics
import ScreenCaptureKit

// =============================================================================
// CaptureRingBuffer — bounded screen-capture buffer
// =============================================================================
//
// Purpose:
//   Maintain a rolling buffer of recent screen snapshots that the screen
//   trigger engine can attach to outbound envelopes as `screenshot_path`,
//   so the daemon-side agent loop can "see" what was on screen at the
//   moment a rule fired.
//
//   Distinct from `StreamCapturer` (Screenshotter.swift):
//   - StreamCapturer drives the AX-fallback OCR pipeline (5s screenshots
//     written to ~/.focusguardian/capture-buffer/<timestamp>.png, fed into
//     VisionOCR + Store.insertCapture for the always-on timeline).
//   - CaptureRingBuffer drives the trigger-envelope perception pipeline
//     (5s screenshots written to ~/.focusguardian/capture_buffer/capture_<N>.png
//     with cyclical naming, queried by ScreenTriggerEngine when fire happens).
//
//   Two reasons for a separate module instead of folding into StreamCapturer:
//
//   1. Different naming scheme. StreamCapturer wants timestamp-named files
//      because every shot becomes a permanent timeline row whose path is
//      stored in SQLite. CaptureRingBuffer wants sequence-numbered files
//      because the contents are transient and we want bounded disk usage
//      via overwrite-in-place, not via append-then-prune.
//
//   2. Different consumer contract. StreamCapturer is `onScreenshot`
//      callback-driven (caller subscribes). CaptureRingBuffer is poll-driven
//      (caller asks "what's the latest path?" at trigger-fire time).
//
// Buffer characteristics:
//   - 10 slots, rotated by sequence number (0..9 → wraps)
//   - 5s capture interval (DispatchSourceTimer-driven on ioQueue)
//   - 24h retention via mtime check (files older than 24h deleted hourly)
//   - Format: PNG, resized to 800x500 (matches PointingCoordinator anchor
//     thumb — vision LLMs answer well on this resolution and ~100KB/file is
//     ≤ ~1MB resident for the whole buffer)
//   - File naming: capture_<sequence>.png (0..9, overwritten cyclically)
//
// Privacy:
//   - Reads ~/.focusguardian/screenshot_blocklist.yaml on each capture;
//     if frontmost app's bundle_id is in blocklist, skip capture (leave
//     existing file untouched, don't advance sequence).
//   - Default blocklist hard-coded if file missing:
//       com.apple.keychainaccess, com.1password.1password,
//       com.apple.MobileSMS
//
// Threading:
//   - All capture / fs work runs on `ioQueue` (background, .utility).
//   - `latestCapturePath()` and `recentCapturePaths(...)` are safe to call
//     from any thread; they take a short lock around `sequence` and the
//     `lastCaptureAt` Date.
//   - `start()` / `stop()` are idempotent and may be called from any thread.

final class CaptureRingBuffer: @unchecked Sendable {

    static let shared = CaptureRingBuffer()

    // MARK: - Tunables

    private let bufferSize: Int = 10
    private let intervalSec: TimeInterval = 5.0
    /// Target output size for each captured frame. Matches the full-screen
    /// thumb size used by PointingCoordinator's anchor capture (~100KB PNG).
    private let outputSize: NSSize = NSSize(width: 800, height: 500)
    /// Stale threshold: latestCapturePath() returns nil if the most recent
    /// successful capture is older than this. Two intervals + a small margin.
    private let staleAfterSec: TimeInterval = 60.0
    /// Retention horizon for files in the buffer dir. Anything older than
    /// this is deleted by `purgeOldFiles()` (called hourly from the timer).
    private let retentionSec: TimeInterval = 24 * 3600

    // MARK: - Paths

    /// ~/.focusguardian/capture_buffer/
    /// NOTE: this is intentionally a DIFFERENT directory than
    /// `ConfigLoader.captureBuffer` (which uses the dashed
    /// `capture-buffer` and is owned by StreamCapturer's OCR pipeline).
    /// Don't merge them — different naming schemes, different retention
    /// semantics. See file header.
    static let bufferDir: URL = {
        ConfigLoader.dataRoot.appendingPathComponent("capture_buffer")
    }()

    /// ~/.focusguardian/screenshot_blocklist.yaml — user-editable list of
    /// bundle ids whose frontmost windows should never be captured.
    private static let blocklistURL: URL = {
        ConfigLoader.dataRoot.appendingPathComponent("screenshot_blocklist.yaml")
    }()

    /// Fallback blocklist used when the file is missing or fails to parse.
    /// Conservative defaults — apps where a screenshot would expose
    /// secrets at rest (Keychain, password managers, SMS / iMessage).
    private static let defaultBlocklist: Set<String> = [
        "com.apple.keychainaccess",
        "com.1password.1password",
        "com.apple.MobileSMS",
    ]

    /// Parse the screenshot blocklist file. Accepts either a YAML-style
    /// list (``- com.foo.bar`` per line) or one bundle ID per line.
    /// ``#``-prefixed lines and blank lines are ignored. Optional
    /// surrounding quotes are stripped. No yaml dependency — the format
    /// is a flat list of strings, parsed line-by-line.
    static func parseBlocklistText(_ text: String) -> Set<String> {
        var out: Set<String> = []
        for rawLine in text.components(separatedBy: .newlines) {
            var line = rawLine.trimmingCharacters(in: .whitespaces)
            if line.isEmpty || line.hasPrefix("#") { continue }
            if line.hasPrefix("- ") {
                line = String(line.dropFirst(2)).trimmingCharacters(in: .whitespaces)
            }
            if (line.hasPrefix("\"") && line.hasSuffix("\"") && line.count >= 2) ||
               (line.hasPrefix("'")  && line.hasSuffix("'")  && line.count >= 2) {
                line = String(line.dropFirst().dropLast())
            }
            if !line.isEmpty {
                out.insert(line)
            }
        }
        return out
    }

    // MARK: - State

    private let ioQueue = DispatchQueue(
        label: "ai.proactive.focusguardian.capturering",
        qos: .utility
    )
    private let lock = NSLock()
    private var timer: DispatchSourceTimer?
    private(set) var started: Bool = false

    /// Next slot index to write into (0..bufferSize-1).
    private var sequence: Int = 0
    /// Timestamp of the last *successful* capture write. Used by
    /// latestCapturePath() to enforce the stale gate.
    private var lastCaptureAt: Date? = nil
    /// Sequence index of the most recent successful write.
    /// nil means buffer is empty (cold start, no captures yet OR every
    /// recent attempt was blocked).
    private var lastWrittenSequence: Int? = nil

    /// Cached blocklist + mtime so we don't re-read + parse yaml on every
    /// 5s tick. Reload only when the file's mtime changes.
    private var cachedBlocklist: Set<String> = CaptureRingBuffer.defaultBlocklist
    private var cachedBlocklistMTime: Date? = nil

    /// Last time we ran purge. Throttle to once per hour.
    private var lastPurgeAt: Date = .distantPast

    // MARK: - Lifecycle

    init() {
        try? FileManager.default.createDirectory(
            at: Self.bufferDir, withIntermediateDirectories: true
        )
    }

    /// Start the periodic capture timer. Idempotent. Safe to call before
    /// screen recording permission is granted: `captureAndSave()` gates on
    /// `Permissions.screenRecordingGranted()` and silently no-ops, so the
    /// buffer simply stays empty until the user grants permission, then
    /// fills on the next tick.
    func start() {
        lock.lock()
        defer { lock.unlock() }
        if started { return }
        started = true
        let t = DispatchSource.makeTimerSource(queue: ioQueue)
        // First capture deferred 2s so AppDelegate finishes wiring; then
        // 5s repeating. Hour-aligned purge piggybacks every tick (cheap
        // gate inside).
        t.schedule(deadline: .now() + 2, repeating: intervalSec)
        t.setEventHandler { [weak self] in
            guard let self else { return }
            Task { await self.captureAndSave() }
            self.purgeOldFilesIfDue()
        }
        t.resume()
        timer = t
        Log.i(Log.capture, "CaptureRingBuffer started (interval=\(intervalSec)s, size=\(bufferSize), dir=\(Self.bufferDir.path))")
    }

    func stop() {
        lock.lock()
        defer { lock.unlock() }
        if !started { return }
        started = false
        timer?.cancel()
        timer = nil
        Log.i(Log.capture, "CaptureRingBuffer stopped")
    }

    // MARK: - Public queries

    /// Path of the most recent capture, or nil if:
    ///   - buffer is empty (cold start, no successful capture yet), OR
    ///   - the most recent successful capture is older than `staleAfterSec`
    ///     (caller treats as "no fresh visual context").
    /// The file is NOT guaranteed to still exist at the moment the caller
    /// reads it — the next ioQueue tick can overwrite it ~5s later. Callers
    /// should pass the path to whatever consumer needs it immediately (the
    /// daemon transmits it as an envelope field, but the daemon also re-reads
    /// the file at base64 time, so the race window is roughly seconds).
    func latestCapturePath() -> URL? {
        lock.lock()
        let seq = lastWrittenSequence
        let at = lastCaptureAt
        lock.unlock()
        guard let seq, let at else { return nil }
        if Date().timeIntervalSince(at) > staleAfterSec { return nil }
        return Self.fileURL(forSequence: seq)
    }

    /// Paths of recent captures (newest first), capped to `bufferSize` and
    /// filtered to those younger than `maxAge`.
    func recentCapturePaths(maxAge seconds: TimeInterval = 60) -> [URL] {
        let cutoff = Date().addingTimeInterval(-seconds)
        let fm = FileManager.default
        guard let entries = try? fm.contentsOfDirectory(
            at: Self.bufferDir,
            includingPropertiesForKeys: [.contentModificationDateKey]
        ) else {
            return []
        }
        let pngs: [(URL, Date)] = entries.compactMap { url in
            guard url.pathExtension == "png",
                  url.lastPathComponent.hasPrefix("capture_") else { return nil }
            let mtime = (try? url.resourceValues(forKeys: [.contentModificationDateKey]))?
                .contentModificationDate
            guard let mtime, mtime >= cutoff else { return nil }
            return (url, mtime)
        }
        return pngs.sorted { $0.1 > $1.1 }.map { $0.0 }
    }

    // MARK: - Capture path

    /// Per-tick capture. ioQueue.
    private func captureAndSave() async {
        if !Permissions.screenRecordingGranted() {
            ScreenCaptureHealth.markPermissionDenied(
                pipeline: "capture_ring_buffer",
                message: "Screen Recording permission is not granted or was revoked."
            )
            return
        }

        // Privacy gate: is the frontmost app blocklisted? Reload blocklist
        // lazily (mtime-checked) before each capture so user edits take
        // effect within one tick.
        let blocklist = self.loadBlocklistIfChanged()
        if let bundleId = Self.frontmostBundleID(), blocklist.contains(bundleId) {
            Log.i(Log.capture, "CaptureRingBuffer: blocked by blocklist (bundle=\(bundleId))")
            return
        }

        guard let cgImage = await captureMainDisplay() else {
            return
        }
        guard let pngData = resizeAndEncodePNG(cgImage, target: outputSize) else {
            Log.e(Log.capture, "CaptureRingBuffer: resize+png failed")
            return
        }

        // Reserve sequence slot under lock, then write the file outside
        // the lock (Data.write blocks).
        lock.lock()
        let slot = sequence
        sequence = (sequence + 1) % bufferSize
        lock.unlock()

        let url = Self.fileURL(forSequence: slot)
        do {
            // .atomic so a half-write can't be observed by latestCapturePath()
            // when ScreenTriggerEngine reads it during the same tick.
            try pngData.write(to: url, options: .atomic)
            lock.lock()
            lastWrittenSequence = slot
            lastCaptureAt = Date()
            lock.unlock()
            Permissions.markScreenRecordingGrantedAfterCaptureSuccess()
            ScreenCaptureHealth.markCaptureOK(
                pipeline: "capture_ring_buffer",
                screenshotPath: url
            )
        } catch {
            Log.e(Log.capture, "CaptureRingBuffer: write failed slot=\(slot) err=\(error)")
        }
    }

    /// Captures the main display via SCScreenshotManager. Same approach as
    /// `PointingAnchor.captureMainDisplayCG` — excludes our own windows so we
    /// don't see our HUD / status menu in the captures.
    private func captureMainDisplay() async -> CGImage? {
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(
                true, onScreenWindowsOnly: true
            )
            guard let display = content.displays.first else { return nil }
            let cfg = SCStreamConfiguration()
            // Capture at native display size; the resize+encode step downsamples
            // to outputSize. This gives Vision OCR / downstream LLM the best
            // possible source pixels.
            cfg.width = display.width
            cfg.height = display.height
            cfg.showsCursor = true
            cfg.scalesToFit = true
            cfg.pixelFormat = kCVPixelFormatType_32BGRA
            let ourPID = ProcessInfo.processInfo.processIdentifier
            let ourWindows = content.windows.filter {
                $0.owningApplication?.processID == ourPID
            }
            let filter = SCContentFilter(display: display, excludingWindows: ourWindows)
            return try await SCScreenshotManager.captureImage(
                contentFilter: filter, configuration: cfg
            )
        } catch {
            if ScreenCaptureHealth.isPermissionDenied(error) {
                Permissions.markScreenRecordingDeniedAfterCaptureFailure()
            }
            ScreenCaptureHealth.markCaptureError(
                pipeline: "capture_ring_buffer",
                message: "ScreenCaptureKit failed to capture the main display.",
                error: error
            )
            Log.e(Log.capture, "CaptureRingBuffer SC capture failed: \(error)")
            return nil
        }
    }

    /// Resize the given CGImage to ~`target.width × target.height`
    /// (preserving aspect ratio inside the box) and encode as PNG.
    /// Returns nil on any failure.
    private func resizeAndEncodePNG(_ image: CGImage, target: NSSize) -> Data? {
        let srcW = CGFloat(image.width)
        let srcH = CGFloat(image.height)
        guard srcW > 0, srcH > 0 else { return nil }
        let scale = min(target.width / srcW, target.height / srcH)
        // Don't UPscale — if source is smaller (rare on Retina, never on
        // typical 1440p+ desktop), just keep source size.
        let outW = scale < 1 ? Int(srcW * scale) : Int(srcW)
        let outH = scale < 1 ? Int(srcH * scale) : Int(srcH)
        guard outW > 0, outH > 0 else { return nil }

        let colorSpace = CGColorSpaceCreateDeviceRGB()
        guard let ctx = CGContext(
            data: nil,
            width: outW,
            height: outH,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: colorSpace,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else { return nil }
        ctx.interpolationQuality = .high
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: outW, height: outH))
        guard let scaled = ctx.makeImage() else { return nil }
        let bitmap = NSBitmapImageRep(cgImage: scaled)
        return bitmap.representation(using: .png, properties: [.compressionFactor: 0.7])
    }

    // MARK: - Blocklist

    /// Returns the current blocklist, reloading from yaml if its mtime
    /// changed since the last read. Called on every captureAndSave() tick
    /// (5s); the fast-path is a single stat + Date compare (~microseconds).
    private func loadBlocklistIfChanged() -> Set<String> {
        let fm = FileManager.default
        guard fm.fileExists(atPath: Self.blocklistURL.path) else {
            // File missing → revert to defaults (don't keep a stale
            // user-loaded list around if user just deleted the file).
            lock.lock()
            cachedBlocklist = Self.defaultBlocklist
            cachedBlocklistMTime = nil
            let snap = cachedBlocklist
            lock.unlock()
            return snap
        }
        let attrs = (try? fm.attributesOfItem(atPath: Self.blocklistURL.path)) ?? [:]
        let mtime = (attrs[.modificationDate] as? Date) ?? .distantPast
        lock.lock()
        if cachedBlocklistMTime == mtime {
            let snap = cachedBlocklist
            lock.unlock()
            return snap
        }
        lock.unlock()

        // Reload + parse (outside the lock — file IO + line split).
        let parsed: Set<String> = {
            do {
                let text = try String(contentsOf: Self.blocklistURL, encoding: .utf8)
                return Self.parseBlocklistText(text)
            } catch {
                Log.e(Log.capture, "CaptureRingBuffer: blocklist read failed: \(error.localizedDescription); falling back to defaults")
                return Self.defaultBlocklist
            }
        }()
        // Union with defaults: user yaml ADDS to the safe-by-default set,
        // never removes one. If a user genuinely wants to capture (e.g.)
        // Keychain Access — they can't via this knob. That's intentional;
        // those defaults exist for high-confidence safety.
        let unioned = parsed.union(Self.defaultBlocklist)
        lock.lock()
        cachedBlocklist = unioned
        cachedBlocklistMTime = mtime
        let snap = cachedBlocklist
        lock.unlock()
        Log.i(Log.capture, "CaptureRingBuffer: blocklist reloaded (\(unioned.count) entries)")
        return snap
    }

    /// Bundle id of the currently frontmost application, or nil.
    /// Called from ioQueue; NSWorkspace.frontmostApplication is documented
    /// to be safe from any thread.
    private static func frontmostBundleID() -> String? {
        NSWorkspace.shared.frontmostApplication?.bundleIdentifier
    }

    // MARK: - Purge

    /// Deletes capture_*.png files in bufferDir older than `retentionSec`.
    /// Runs at most once per hour (cheap stat call gates).
    private func purgeOldFilesIfDue() {
        let now = Date()
        lock.lock()
        let due = now.timeIntervalSince(lastPurgeAt) >= 3600
        if due { lastPurgeAt = now }
        lock.unlock()
        guard due else { return }
        let fm = FileManager.default
        let cutoff = now.addingTimeInterval(-retentionSec)
        guard let entries = try? fm.contentsOfDirectory(
            at: Self.bufferDir,
            includingPropertiesForKeys: [.contentModificationDateKey]
        ) else { return }
        var removed = 0
        for url in entries where url.pathExtension == "png"
            && url.lastPathComponent.hasPrefix("capture_") {
            let mtime = (try? url.resourceValues(forKeys: [.contentModificationDateKey]))?
                .contentModificationDate
            if let mtime, mtime < cutoff {
                try? fm.removeItem(at: url)
                removed += 1
            }
        }
        if removed > 0 {
            Log.i(Log.capture, "CaptureRingBuffer: purged \(removed) file(s) older than \(Int(retentionSec/3600))h")
        }
    }

    // MARK: - Helpers

    private static func fileURL(forSequence seq: Int) -> URL {
        bufferDir.appendingPathComponent("capture_\(seq).png")
    }
}
