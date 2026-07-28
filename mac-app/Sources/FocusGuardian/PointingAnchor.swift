import Cocoa
import ApplicationServices
import ScreenCaptureKit
import CoreGraphics
import Vision

/// Snapshot of "what the user is pointing at" — captured the moment they
/// press the talk key. This is the bridge between **gesture (cursor)** and
/// **language (speech)** — the LLM sees both, and resolves "this thing"
/// against the user's actual screen instead of guessing.
///
/// The capture keeps several independent sources, ranked by structure:
///   1. AX chain  → most structured (role, value, parent path 3 levels)
///   2. OCR neighborhood → fallback text around cursor when AX is incomplete
///   3. Cursor crop screenshot (~600×400) → vision model can see colors,
///      icons, layout, syntax highlighting, etc.
///   4. Full-screen thumbnail (~1280×800) → spatial context: what else is on
///      the user's screen, where the cursor sits relative to it
///
/// Legacy ClaudeCLI can receive the text dump plus image files. Hermes
/// voice/hotkey turns receive only a single submit-time screenshot attachment.
struct PointingAnchor {
    let timestamp: Date
    let cursor: NSPoint                 // screen-space, top-left origin (AX style)
    let cursorScreenSpace: NSPoint      // bottom-left origin (NSEvent style — for redrawing)

    // App context
    let app: String?
    let bundleId: String?
    let windowTitle: String?
    let url: String?
    let documentPath: String?

    // AX ladder — closest first. Up to 3 levels.
    let axChain: [AXNode]

    // Neighborhood text (OCR'd from the cursor crop, when AX is sparse).
    let ocrNeighborhood: String?

    // PNG bytes — cursor crop and (optional) full screen thumb.
    let cursorCropPNG: Data?
    let fullScreenThumbPNG: Data?

    // Cropping geometry (so the LLM can tell where the crop sits in the screen).
    let cursorCropRect: CGRect?         // top-left origin
    let screenSize: CGSize?

    struct AXNode {
        let role: String?
        let subrole: String?
        let value: String?              // capped to 400 chars
        let title: String?
        let url: String?
        let help: String?
        let identifier: String?
    }

    /// Compact dump for prompt injection. Plain text — LLM friendly.
    /// Legacy ClaudeCLI path still uses this (含 AX chain)。
    func textDescription() -> String {
        var lines: [String] = []
        lines.append("[Pointing anchor @ \(ISO8601.from(timestamp))]")
        if let app = app { lines.append("app: \(app)\(bundleId.map { " (\($0))" } ?? "")") }
        if let win = windowTitle, !win.isEmpty { lines.append("window: \(win)") }
        if let url = url { lines.append("url: \(url)") }
        if let doc = documentPath { lines.append("document: \(doc)") }
        let sz = screenSize.map { " in screen \(Int($0.width))×\(Int($0.height))" } ?? ""
        lines.append("cursor: (\(Int(cursor.x)), \(Int(cursor.y)))\(sz)")

        if !axChain.isEmpty {
            lines.append("ax_chain (closest → outer):")
            for (i, n) in axChain.enumerated() {
                var bits: [String] = []
                if let r = n.role { bits.append("role=\(r)") }
                if let s = n.subrole, !s.isEmpty { bits.append("subrole=\(s)") }
                if let t = n.title, !t.isEmpty { bits.append("title=\(short(t, 80))") }
                if let v = n.value, !v.isEmpty { bits.append("value=\(short(v, 200))") }
                if let u = n.url, !u.isEmpty { bits.append("url=\(short(u, 120))") }
                if let h = n.help, !h.isEmpty { bits.append("help=\(short(h, 80))") }
                lines.append("  [\(i)] " + bits.joined(separator: " · "))
            }
        }
        if let ocr = ocrNeighborhood, !ocr.isEmpty {
            lines.append("ocr_neighborhood (≈ 600×400 around cursor):")
            lines.append(short(ocr, 800))
        }
        var imgs: [String] = []
        if cursorCropPNG != nil { imgs.append("cursor_crop_png") }
        if fullScreenThumbPNG != nil { imgs.append("full_screen_thumb_png") }
        if !imgs.isEmpty {
            lines.append("attached_images: " + imgs.joined(separator: ", "))
        }
        return lines.joined(separator: "\n")
    }

    private func short(_ s: String, _ n: Int) -> String {
        if s.count <= n { return s }
        let i = s.index(s.startIndex, offsetBy: n)
        return s[s.startIndex..<i] + "…"
    }
}

/// Captures a `PointingAnchor` for the current cursor.
@available(macOS 14.0, *)
enum PointingAnchorCapturer {

    /// Build an anchor for the **current** cursor position, **right now**.
    /// Heavy work runs on background queues; the call is async and short.
    static func capture(includeAX: Bool = true,
                        includeCursorCrop: Bool = true,
                        includeFullScreenThumb: Bool = true,
                        includeOCR: Bool = true) async -> PointingAnchor {
        let now = Date()
        // Capture cursor synchronously on main. AX/window metadata is optional:
        // Hermes product hotkey turns use screenshot-only context.
        let mouseBL = NSEvent.mouseLocation             // y from bottom
        let screen = NSScreen.screens.first
        let screenSize = screen?.frame.size ?? .zero
        let mouseTL = NSPoint(x: mouseBL.x, y: screenSize.height - mouseBL.y)

        let frontApp = includeAX ? NSWorkspace.shared.frontmostApplication : nil
        let appName = frontApp?.localizedName
        let bundleId = frontApp?.bundleIdentifier
        let (winTitle, urlFromAX, docPath): (String?, String?, String?) = includeAX
            ? frontWindowMeta(pid: frontApp?.processIdentifier)
            : (nil, nil, nil)

        let chain = includeAX ? axChainAt(positionTL: mouseTL, maxLevels: 3) : []

        // Heavy work: screenshots + OCR. Product hotkey voice can opt out of
        // cursor crops and OCR so Hermes receives one clean screenshot only.
        async let thumbOut: Data? = includeFullScreenThumb
            ? captureFullScreenThumb()
            : nil
        let cropPNG: Data?
        let cropRect: CGRect?
        if includeCursorCrop {
            let cropOut = await captureCursorCrop(centerTL: mouseTL,
                                                  screenSize: screenSize)
            cropPNG = cropOut.0
            cropRect = cropOut.1
        } else {
            cropPNG = nil
            cropRect = nil
        }
        let thumbPNG = await thumbOut

        // OCR runs on the crop only (small, fast). ~50-200ms typical.
        let ocrText: String?
        if includeOCR, let png = cropPNG, let cg = pngToCGImage(png) {
            ocrText = await ocrCGImage(cg)
        } else {
            ocrText = nil
        }

        // Resolve URL: AX URL on chain wins over the per-window URL.
        var anchorURL: String? = urlFromAX
        for n in chain {
            if let u = n.url, !u.isEmpty { anchorURL = u; break }
        }

        return PointingAnchor(
            timestamp: now,
            cursor: mouseTL,
            cursorScreenSpace: mouseBL,
            app: appName,
            bundleId: bundleId,
            windowTitle: winTitle,
            url: anchorURL,
            documentPath: docPath,
            axChain: chain,
            ocrNeighborhood: ocrText,
            cursorCropPNG: cropPNG,
            fullScreenThumbPNG: thumbPNG,
            cursorCropRect: cropRect,
            screenSize: screenSize
        )
    }

    // MARK: - AX

    private static let systemWide = AXUIElementCreateSystemWide()

    /// Walk up from the AX element under cursor, capturing up to `maxLevels`
    /// nodes. Index 0 = closest (most specific) element.
    private static func axChainAt(positionTL p: NSPoint, maxLevels: Int) -> [PointingAnchor.AXNode] {
        var out: [PointingAnchor.AXNode] = []
        var ref: AXUIElement?
        let err = AXUIElementCopyElementAtPosition(systemWide,
                                                   Float(p.x), Float(p.y),
                                                   &ref)
        guard err == .success, var current = ref else { return out }

        for _ in 0..<maxLevels {
            out.append(makeNode(current))
            // Walk up
            var parentRef: CFTypeRef?
            let pErr = AXUIElementCopyAttributeValue(current,
                                                     kAXParentAttribute as CFString,
                                                     &parentRef)
            if pErr == .success, let parent = parentRef {
                // CFGetTypeID check + cast
                if CFGetTypeID(parent) == AXUIElementGetTypeID() {
                    current = (parent as! AXUIElement)
                    continue
                }
            }
            break
        }
        return out
    }

    private static func makeNode(_ el: AXUIElement) -> PointingAnchor.AXNode {
        return PointingAnchor.AXNode(
            role: axStr(el, kAXRoleAttribute as String),
            subrole: axStr(el, kAXSubroleAttribute as String),
            value: axStr(el, kAXValueAttribute as String).map { String($0.prefix(400)) },
            title: axStr(el, kAXTitleAttribute as String),
            url: axStr(el, "AXURL") ?? axStr(el, kAXURLAttribute as String),
            help: axStr(el, kAXHelpAttribute as String),
            identifier: axStr(el, "AXIdentifier")
        )
    }

    private static func axStr(_ el: AXUIElement, _ attr: String) -> String? {
        var ref: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(el, attr as CFString, &ref)
        guard err == .success, let v = ref else { return nil }
        if let s = v as? String { return s }
        if let u = v as? URL { return u.absoluteString }
        return nil
    }

    /// Pull window title + URL + document path off the frontmost app's
    /// focused window via AX (separate from the per-cursor element).
    private static func frontWindowMeta(pid: pid_t?) -> (String?, String?, String?) {
        guard let pid = pid else { return (nil, nil, nil) }
        let app = AXUIElementCreateApplication(pid)
        var winRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(app, kAXFocusedWindowAttribute as CFString, &winRef) != .success {
            return (nil, nil, nil)
        }
        guard let any = winRef, CFGetTypeID(any) == AXUIElementGetTypeID() else { return (nil, nil, nil) }
        let win = any as! AXUIElement
        let title = axStr(win, kAXTitleAttribute as String)
        let url = axStr(win, "AXURL") ?? axStr(win, kAXURLAttribute as String)
        let doc = axStr(win, kAXDocumentAttribute as String)
        return (title, url, doc)
    }

    // MARK: - Screenshots

    /// Capture a ~600×400 crop centered on the cursor, with a clear visual
    /// marker drawn at the exact cursor location.
    ///
    /// We draw a red crosshair + dot on the cropped image so the vision
    /// model can see "the user is pointing here, **at this exact pixel**".
    /// Without this marker the model tends to describe the whole crop or
    /// even the whole screen instead of the precise reference target.
    @available(macOS 14.0, *)
    private static func captureCursorCrop(centerTL: NSPoint,
                                          screenSize: CGSize) async -> (Data?, CGRect?) {
        // We grab the full display, then crop in pixel space — simpler than
        // fiddling with SCContentFilter.contentRect.
        guard let cg = await captureMainDisplayCG() else { return (nil, nil) }
        let imgW = CGFloat(cg.width)
        let imgH = CGFloat(cg.height)
        // Map AX/screen coords → image pixels (account for HiDPI).
        let sx = imgW / max(1, screenSize.width)
        let sy = imgH / max(1, screenSize.height)
        let cx = centerTL.x * sx
        let cy = centerTL.y * sy

        let cropW: CGFloat = 600 * sx
        let cropH: CGFloat = 400 * sy
        let x = max(0, min(imgW - cropW, cx - cropW / 2))
        let y = max(0, min(imgH - cropH, cy - cropH / 2))
        let rect = CGRect(x: x, y: y, width: cropW, height: cropH)

        guard let cropped = cg.cropping(to: rect) else {
            return (cgToPNG(cg), nil)
        }
        // Cursor's position WITHIN the crop, in pixels.
        let cursorXInCrop = cx - x
        let cursorYInCrop = cy - y
        let annotated = drawCursorMarker(on: cropped,
                                         atX: cursorXInCrop,
                                         atY: cursorYInCrop) ?? cropped

        // Compute the crop rectangle in "screen points" (top-left origin) so
        // we can describe its position relative to the screen for the LLM.
        let pointsRect = CGRect(x: x / sx, y: y / sy, width: cropW / sx, height: cropH / sy)
        return (cgToPNG(annotated), pointsRect)
    }

    /// Draw a high-contrast crosshair + filled dot on top of `image` at the
    /// exact pixel where the cursor sits. The annotation is bright red with
    /// a translucent halo for readability against any background.
    private static func drawCursorMarker(on image: CGImage,
                                         atX cx: CGFloat,
                                         atY cy: CGFloat) -> CGImage? {
        let w = image.width
        let h = image.height
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        guard let ctx = CGContext(
            data: nil,
            width: w,
            height: h,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: colorSpace,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else { return nil }
        // Coordinate space: CGContext is bottom-left origin, but our cy is
        // top-left. Flip vertically so we draw the original image and then
        // place the marker in top-left coords.
        ctx.saveGState()
        ctx.translateBy(x: 0, y: CGFloat(h))
        ctx.scaleBy(x: 1, y: -1)
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
        ctx.restoreGState()

        // Draw marker. From here on cy is also top-left because we're not
        // flipping again.
        let markerY = CGFloat(h) - cy   // convert top-left → bottom-left for ctx

        // Halo (semi-transparent white ring) for readability on dark BGs.
        ctx.setStrokeColor(red: 1, green: 1, blue: 1, alpha: 0.85)
        ctx.setLineWidth(6)
        ctx.strokeEllipse(in: CGRect(x: cx - 18, y: markerY - 18, width: 36, height: 36))

        // Outer ring (red)
        ctx.setStrokeColor(red: 0.95, green: 0.18, blue: 0.18, alpha: 1)
        ctx.setLineWidth(3)
        ctx.strokeEllipse(in: CGRect(x: cx - 16, y: markerY - 16, width: 32, height: 32))

        // Crosshair lines (red)
        ctx.setLineWidth(2)
        ctx.beginPath()
        ctx.move(to: CGPoint(x: cx - 28, y: markerY))
        ctx.addLine(to: CGPoint(x: cx - 6, y: markerY))
        ctx.move(to: CGPoint(x: cx + 6, y: markerY))
        ctx.addLine(to: CGPoint(x: cx + 28, y: markerY))
        ctx.move(to: CGPoint(x: cx, y: markerY - 28))
        ctx.addLine(to: CGPoint(x: cx, y: markerY - 6))
        ctx.move(to: CGPoint(x: cx, y: markerY + 6))
        ctx.addLine(to: CGPoint(x: cx, y: markerY + 28))
        ctx.strokePath()

        // Center dot (solid red)
        ctx.setFillColor(red: 0.95, green: 0.18, blue: 0.18, alpha: 1)
        ctx.fillEllipse(in: CGRect(x: cx - 3, y: markerY - 3, width: 6, height: 6))

        return ctx.makeImage()
    }

    /// Capture a downscaled (~1280×800) full-screen thumbnail.
    @available(macOS 14.0, *)
    private static func captureFullScreenThumb() async -> Data? {
        guard let cg = await captureMainDisplayCG(maxDim: 1280) else { return nil }
        return cgToPNG(cg)
    }

    /// Capture the main display via SC. Returns a CGImage (already at the
    /// pixel resolution requested by `maxDim`, if given).
    @available(macOS 14.0, *)
    private static func captureMainDisplayCG(maxDim: Int? = nil) async -> CGImage? {
        // Hard gate: don't pop a system prompt.
        if !Permissions.screenRecordingGranted() { return nil }
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(true,
                                                                               onScreenWindowsOnly: true)
            guard let display = content.displays.first else { return nil }
            let cfg = SCStreamConfiguration()
            if let m = maxDim {
                let aspect = CGFloat(display.width) / CGFloat(max(1, display.height))
                if aspect >= 1 {
                    cfg.width = m
                    cfg.height = Int(CGFloat(m) / aspect)
                } else {
                    cfg.height = m
                    cfg.width = Int(CGFloat(m) * aspect)
                }
            } else {
                cfg.width = display.width
                cfg.height = display.height
            }
            cfg.showsCursor = true
            cfg.scalesToFit = true
            cfg.pixelFormat = kCVPixelFormatType_32BGRA
            // Exclude *our own* windows so we never see ourselves
            let ourPID = ProcessInfo.processInfo.processIdentifier
            let ourWindows = content.windows.filter { $0.owningApplication?.processID == ourPID }
            let filter = SCContentFilter(display: display, excludingWindows: ourWindows)
            return try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)
        } catch {
            Log.e(Log.capture, "PointingAnchor SC capture failed: \(error)")
            return nil
        }
    }

    private static func cgToPNG(_ image: CGImage) -> Data? {
        let bitmap = NSBitmapImageRep(cgImage: image)
        return bitmap.representation(using: .png, properties: [.compressionFactor: 0.7])
    }

    private static func pngToCGImage(_ data: Data) -> CGImage? {
        guard let provider = CGDataProvider(data: data as CFData) else { return nil }
        return CGImage(pngDataProviderSource: provider, decode: nil, shouldInterpolate: false, intent: .defaultIntent)
    }

    // MARK: - OCR (cursor neighborhood only — small, fast)

    private static func ocrCGImage(_ cg: CGImage) async -> String {
        await withCheckedContinuation { cont in
            let req = VNRecognizeTextRequest { r, _ in
                guard let obs = r.results as? [VNRecognizedTextObservation] else {
                    cont.resume(returning: "")
                    return
                }
                let text = obs.compactMap { $0.topCandidates(1).first?.string }.joined(separator: " ")
                cont.resume(returning: text)
            }
            req.recognitionLevel = .accurate
            req.usesLanguageCorrection = true
            req.recognitionLanguages = ["zh-Hans", "en-US"]
            do {
                try VNImageRequestHandler(cgImage: cg, options: [:]).perform([req])
            } catch {
                cont.resume(returning: "")
            }
        }
    }
}
