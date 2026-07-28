import Cocoa
import CoreGraphics
import Vision
import ScreenCaptureKit
import CoreImage

struct Screenshot {
    let timestamp: Date
    let pngPath: URL
    let width: Int
    let height: Int
    let appName: String
    let bundleId: String?
    let windowTitle: String
}

/// Single-frame screenshot every N seconds via SCScreenshotManager (macOS 14+).
/// This is the correct silent path: no SCStream, no recording indicator,
/// no broadcasting warning. Each capture is a one-shot async call.
///
/// Drives the AX-fallback **OCR pipeline**: every shot is timestamp-named
/// under `~/.focusguardian/capture-buffer/`, OCR'd by Apple Vision, and
/// inserted as a CaptureRecord row in the timeline DB. Files are not
/// overwritten; cleanup runs on a separate timer (`cleanup(retainHours:)`).
///
/// SEE ALSO: `CaptureRingBuffer` — a separate, cyclical
/// buffer of recent shots written to `~/.focusguardian/capture_buffer/`
/// (underscore, distinct dir) and queried by `ScreenTriggerEngine` to
/// attach `screenshot_path` to outbound trigger envelopes. The two paths
/// are intentionally separate: different naming schemes, different
/// retention semantics, different consumer contracts. Don't merge them.
@available(macOS 14.0, *)
final class StreamCapturer {
    private let saveQueue = DispatchQueue(label: "ai.proactive.focusguardian.shot", qos: .utility)
    private var timer: DispatchSourceTimer?
    private let intervalSec: TimeInterval = 5

    var onScreenshot: ((Screenshot) -> Void)?
    var onError: ((Error) -> Void)?
    var onStateChange: ((Bool) -> Void)?

    private(set) var requested: Bool = false {
        didSet { onStateChange?(requested) }
    }
    var actuallyStreaming: Bool { requested && timer != nil }

    private static let ourPID: pid_t = ProcessInfo.processInfo.processIdentifier
    private static let systemOwners: Set<String> = [
        "Window Server", "Dock", "WindowManager", "Control Center",
        "Notification Center", "SystemUIServer", "loginwindow"
    ]

    func start() async {
        await MainActor.run {
            self.requested = true
            self.startTimer()
            Log.i(Log.capture, "Screenshotter started (SCScreenshotManager path)")
        }
    }

    func stop() {
        DispatchQueue.main.async {
            self.requested = false
            self.timer?.cancel()
            self.timer = nil
            Log.i(Log.capture, "Screenshotter stopped")
        }
    }

    func reshowPicker() {}
    func refocusToFrontmost() {}

    private func startTimer() {
        timer?.cancel()
        let t = DispatchSource.makeTimerSource(queue: saveQueue)
        t.schedule(deadline: .now() + 1, repeating: intervalSec)
        t.setEventHandler { [weak self] in
            Task { await self?.captureOnce() }
        }
        t.resume()
        timer = t
    }

    private func captureOnce() async {
        // Hard gate: if screen recording isn't granted, calling SCShareableContent
        // pops a system prompt every single tick. Bail out silently — the
        // permission UI / settings panel will tell the user how to enable it.
        if !Permissions.screenRecordingGranted() {
            ScreenCaptureHealth.markPermissionDenied(
                pipeline: "stream_capturer",
                message: "Screen Recording permission is not granted or was revoked."
            )
            return
        }
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)

            // Find frontmost non-FG, non-system window
            let target = content.windows.first { w in
                guard w.isOnScreen, w.windowLayer == 0 else { return false }
                guard let app = w.owningApplication else { return false }
                if app.processID == Self.ourPID { return false }
                if Self.systemOwners.contains(app.applicationName) { return false }
                if (w.title ?? "").isEmpty && (app.applicationName.isEmpty) { return false }
                return true
            }

            guard let win = target else {
                Log.i(Log.capture, "screenshot: no eligible window (windows=\(content.windows.count))")
                return
            }

            let cfg = SCStreamConfiguration()
            cfg.width = max(640, Int(win.frame.width))
            cfg.height = max(400, Int(win.frame.height))
            cfg.showsCursor = true
            cfg.scalesToFit = true
            cfg.pixelFormat = kCVPixelFormatType_32BGRA

            let filter = SCContentFilter(desktopIndependentWindow: win)
            let cgImage = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)

            let now = Date()
            let pngURL = pngPath(for: now)
            guard saveAsPNG(cgImage, to: pngURL) else { return }
            Permissions.markScreenRecordingGrantedAfterCaptureSuccess()
            ScreenCaptureHealth.markCaptureOK(
                pipeline: "stream_capturer",
                screenshotPath: pngURL
            )

            let shot = Screenshot(
                timestamp: now,
                pngPath: pngURL,
                width: cgImage.width,
                height: cgImage.height,
                appName: win.owningApplication?.applicationName ?? "Unknown",
                bundleId: win.owningApplication?.bundleIdentifier,
                windowTitle: win.title ?? ""
            )
            DispatchQueue.main.async { [weak self] in
                self?.onScreenshot?(shot)
            }
        } catch {
            if ScreenCaptureHealth.isPermissionDenied(error) {
                Permissions.markScreenRecordingDeniedAfterCaptureFailure()
            }
            ScreenCaptureHealth.markCaptureError(
                pipeline: "stream_capturer",
                message: "ScreenCaptureKit failed to capture the frontmost window.",
                error: error
            )
            Log.e(Log.capture, "SCScreenshotManager.captureImage failed: \(error)")
        }
    }

    private func pngPath(for date: Date) -> URL {
        let f = DateFormatter()
        f.dateFormat = "yyyyMMdd-HHmmss-SSS"
        f.timeZone = .current
        return ConfigLoader.captureBuffer.appendingPathComponent("\(f.string(from: date)).png")
    }

    private func saveAsPNG(_ image: CGImage, to url: URL) -> Bool {
        let bitmap = NSBitmapImageRep(cgImage: image)
        guard let data = bitmap.representation(using: .png, properties: [.compressionFactor: 0.7]) else { return false }
        do { try data.write(to: url); return true }
        catch { Log.e(Log.capture, "saveAsPNG failed: \(error)"); return false }
    }

    func cleanup(retainHours: Double = 24) {
        saveQueue.async {
            let cutoff = Date().addingTimeInterval(-retainHours * 3600)
            guard let entries = try? FileManager.default.contentsOfDirectory(at: ConfigLoader.captureBuffer, includingPropertiesForKeys: [.contentModificationDateKey]) else { return }
            for url in entries where url.pathExtension == "png" {
                if let date = (try? url.resourceValues(forKeys: [.contentModificationDateKey]))?.contentModificationDate, date < cutoff {
                    try? FileManager.default.removeItem(at: url)
                }
            }
        }
    }
}

enum VisionOCR {
    static func extractText(from imagePath: URL) async -> String {
        await withCheckedContinuation { continuation in
            guard let cgImage = loadCGImage(from: imagePath) else {
                continuation.resume(returning: "")
                return
            }
            let request = VNRecognizeTextRequest { req, _ in
                guard let obs = req.results as? [VNRecognizedTextObservation] else {
                    continuation.resume(returning: "")
                    return
                }
                continuation.resume(returning: obs.compactMap { $0.topCandidates(1).first?.string }.joined(separator: "\n"))
            }
            request.recognitionLevel = .accurate
            request.usesLanguageCorrection = true
            request.recognitionLanguages = ["zh-Hans", "en-US"]
            do {
                try VNImageRequestHandler(cgImage: cgImage, options: [:]).perform([request])
            } catch {
                continuation.resume(returning: "")
            }
        }
    }

    private static func loadCGImage(from url: URL) -> CGImage? {
        if let data = try? Data(contentsOf: url),
           let provider = CGDataProvider(data: data as CFData),
           let img = CGImage(pngDataProviderSource: provider, decode: nil, shouldInterpolate: false, intent: .defaultIntent) {
            return img
        }
        if let img = NSImage(contentsOf: url) {
            var rect = NSRect(x: 0, y: 0, width: img.size.width, height: img.size.height)
            return img.cgImage(forProposedRect: &rect, context: nil, hints: nil)
        }
        return nil
    }
}
