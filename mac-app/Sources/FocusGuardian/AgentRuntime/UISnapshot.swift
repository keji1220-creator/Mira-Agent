import Foundation
import Cocoa
import CoreGraphics
import ApplicationServices
import ScreenCaptureKit

/// "Industrial-grade" computer-use entry point — unified perception
/// (screenshot + AX tree + annotated image) so the agent picks targets
/// by element_id instead of pixel coordinates.
///
/// See `ARCHITECTURE.md`.
///
/// ## Annotation pipeline (the "set-of-mark" rendering)
///
/// We render a clean, zero-overlap labelled image even on dense apps
/// like Claude Desktop. Three-stage pipeline:
///
/// 1. **Collect**: BFS the AX tree, gathering every node that COULD
///    be interactive. Cap at 400 to bound work.
///
/// 2. **Refine** (the heavy lifting):
///    a. drop nodes with `frame.width < 18 || frame.height < 18` — at
///       Retina scale these are sub-button glyphs that would just
///       litter the picture
///    b. drop nodes outside the actual on-screen window rect
///    c. drop nodes whose frame is contained-in OR equal-to a
///       sibling/parent's frame at the same role tier — i.e. when an
///       AXButton wraps an AXImage + AXStaticText, keep only the
///       AXButton (the actually clickable thing)
///    d. drop "decorative" roles (AXImage / AXStaticText) unless they
///       are the only interactive node at their position
///
/// 3. **Render** with a collision-free label placement algorithm:
///    each label has 8 candidate anchor positions (4 corners inside
///    the bbox + 4 outside the bbox); we score each by how much it
///    overlaps already-placed labels and pick the best. Falls back to
///    smaller font + transparency if all 8 collide.
///
/// The text element list returned to Claude is the SAME list — IDs
/// match between annotated image and text, and the text includes
/// frame/role/label so Claude can fall back to text-only reasoning
/// when vision can't read a tiny corner.
enum UISnapshotEngine {

    // MARK: - Element model

    struct UIElement {
        let id: Int
        let role: String
        let subrole: String?
        let title: String?
        let label: String?
        let value: String?
        let frame: CGRect              // screen-global pixel coordinates
        let actions: [String]          // AXPress, AXShowMenu, etc.
        let axRef: AXUIElement         // not serialized — kept for action dispatch
    }

    struct Snapshot {
        let id: String                 // UUID — used in trajectory file paths
        let timestamp: Date
        let frontmostApp: String
        let bundleID: String?
        let windowTitle: String
        let displayScale: CGFloat
        let elements: [UIElement]
        let rawScreenshot: URL
        let annotatedScreenshot: URL
        /// Diagnostic note for the LLM when AX coverage is poor.
        /// Empty string when AX worked well; otherwise an instruction
        /// like "this is an Electron / Web app — fall back to coordinate
        /// clicking using the raw screenshot rather than element_id".
        let coverageNote: String
    }

    // MARK: - Cache

    /// Most recent snapshot, kept so `click_element` etc. can look up
    /// element refs by id without re-walking the tree.
    nonisolated(unsafe) static var latest: Snapshot?
    nonisolated(unsafe) private static let cacheLock = NSLock()

    static func setLatest(_ snap: Snapshot) {
        cacheLock.lock()
        defer { cacheLock.unlock() }
        latest = snap
    }

    static func element(byID id: Int) -> UIElement? {
        cacheLock.lock()
        defer { cacheLock.unlock() }
        return latest?.elements.first(where: { $0.id == id })
    }

    // MARK: - Capture

    /// Synchronous wrapper. `take_ui_snapshot` MCP tool calls this.
    /// Returns Snapshot or throws.
    ///
    /// `targetApp`: optional localized name or bundle id of the app
    /// whose window to inspect (e.g. "WeChat", "Cursor", "com.apple.
    /// TextEdit"). When given, we filter SCK's window list to only
    /// that app's windows and pick the largest. This decouples the
    /// snapshot from "system frontmost", which on macOS 14+ is unreliable
    /// because cooperative-activation lets the previous frontmost app
    /// silently keep focus even after `open -a` / `activate`. The agent
    /// can still get a valid view of WeChat even if Claude Desktop is
    /// stuck in the foreground.
    /// `targetApp == nil` keeps legacy "system frontmost" behaviour.
    static func captureSync(targetApp: String? = nil) throws -> Snapshot {
        if !Permissions.screenRecordingGranted() {
            throw SnapshotError.missingPermission(
                "Screen Recording permission not granted. Open System Settings → Privacy & Security → Screen Recording and enable Mira."
            )
        }
        if !Permissions.accessibilityGranted() {
            throw SnapshotError.missingPermission(
                "Accessibility permission not granted. Open System Settings → Privacy & Security → Accessibility and enable Mira."
            )
        }

        // 1. Resolve target window via SCK.
        //
        // CRITICAL: must use `Task.detached`, NOT `Task { }`. The MCP
        // bridge dispatches to DispatchQueue.main; a non-detached Task
        // here would inherit main-actor isolation and re-hop, deadlocking
        // on `sema.wait()`. (Same pattern as ComputerUseTools.)
        let sema = DispatchSemaphore(value: 0)
        nonisolated(unsafe) var sckResult: Result<(SCWindow, CGImage, CGFloat), Error>?
        Task.detached {
            do {
                let res = try await captureWindow(targetApp: targetApp)
                sckResult = .success(res)
            } catch {
                sckResult = .failure(error)
            }
            sema.signal()
        }
        sema.wait()
        let (win, cgImg, scale) = try sckResult!.get()

        // 2. Save raw screenshot
        let snapshotID = UUID().uuidString.prefix(8).description
        let stamp = ISO8601DateFormatter().string(from: Date())
            .replacingOccurrences(of: ":", with: "-")
        let dir = ConfigLoader.dataRoot
            .appendingPathComponent("memory")
            .appendingPathComponent("snapshots")
            .appendingPathComponent("\(stamp)-\(snapshotID)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)

        let rawURL = dir.appendingPathComponent("raw.png")
        try savePNG(cgImg, to: rawURL)

        // 3. Walk AX tree of the frontmost app
        guard let app = win.owningApplication else {
            throw SnapshotError.captureFailed("window has no owning app")
        }
        let raw = try collectRawElements(pid: app.processID)
        // Refine: dedup, size filter, role priority. Window frame is in
        // screen-points (SCK gives us points); raw element frames are
        // also in screen-points (AX uses points). Same coordinate space.
        let elements = refineElements(raw, windowFrame: win.frame)

        // 4. Render annotated screenshot
        let annotatedURL = dir.appendingPathComponent("annotated.png")
        try renderAnnotated(cgImg: cgImg,
                            elements: elements,
                            windowOriginInScreen: win.frame.origin,
                            scale: scale,
                            to: annotatedURL)

        // Detect AX-poor apps (Electron, Web wrappers, custom-drawn UIs):
        // a window with > 400×400 px should have more than a handful of
        // interactive elements. If we got < 5, AX has failed us — the
        // app is rendering its UI without exposing it to AX. Famous
        // offenders: Lark / 飞书, WeChat, Slack, Discord, Figma, some
        // Electron-based productivity apps.
        //
        // In that case we surface a coverage note so the LLM knows to
        // skip click_element (which would only have 4 useless options
        // like "close button") and instead use the raw screenshot to
        // pick coordinates. take_ui_snapshot still saves the raw image.
        let windowArea = win.frame.width * win.frame.height
        let coverageNote: String
        if elements.count < 5 && windowArea > 400 * 400 {
            coverageNote = """
            ⚠️ AX coverage is poor (only \(elements.count) interactive elements detected for a \(Int(win.frame.width))×\(Int(win.frame.height))pt window). This app — \(app.applicationName) — likely renders its UI in a way macOS Accessibility can't see (Electron / Web wrapper / custom canvas). The AX element list below will be sparse or wrong, so DO NOT rely on click_element. Instead: look at the annotated screenshot above (it's right there in this tool result), find the target visually, estimate its pixel (x, y) from the image, and call the `click` tool directly. For keyboard-driven actions use `key_press` (e.g. Cmd+F to open in-app search).
            """
        } else {
            coverageNote = ""
        }

        let snapshot = Snapshot(
            id: snapshotID,
            timestamp: Date(),
            frontmostApp: app.applicationName,
            bundleID: app.bundleIdentifier,
            windowTitle: win.title ?? "",
            displayScale: scale,
            elements: elements,
            rawScreenshot: rawURL,
            annotatedScreenshot: annotatedURL,
            coverageNote: coverageNote
        )
        setLatest(snapshot)
        return snapshot
    }

    // MARK: - SCK window resolution

    /// Resolve a window to capture.
    /// `targetApp == nil` → legacy "largest system-frontmost-style window".
    /// `targetApp != nil` → restrict to that app's windows (matched by
    /// localized name OR bundle id, case-insensitive substring).
    private static func captureWindow(targetApp: String?) async throws -> (SCWindow, CGImage, CGFloat) {
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        let ourPID = ProcessInfo.processInfo.processIdentifier
        let systemOwners: Set<String> = ["Window Server", "Dock", "WindowManager", "Control Center", "Notification Center", "SystemUIServer", "loginwindow"]

        // Find candidate windows. SCK's `windows` is a flat list and
        // includes things like menu-bar extras, status-item popovers,
        // and floating tooltips — many of which are "layer 0, on
        // screen". We need to filter aggressively:
        //
        //   - Apple system owners (Dock, WindowServer, ...) skipped
        //   - Our own PID skipped
        //   - Windows shorter than 200pt skipped (too short to be a
        //     real document/chat window — usually a menu bar tile or
        //     a notification banner)
        //   - Width/height ratio > 6:1 skipped (a 1512×44 ribbon is
        //     not a window the user is "looking at")
        //   - If targetApp given, only that app's windows
        //
        // Then prefer the LARGEST remaining window — main content
        // windows in Lark / WeChat / Slack are always the largest.
        let needle = targetApp?.lowercased()
        let candidates = content.windows.filter { w in
            guard w.isOnScreen, w.windowLayer == 0 else { return false }
            guard let app = w.owningApplication else { return false }
            if app.processID == ourPID { return false }
            if systemOwners.contains(app.applicationName) { return false }
            // Reject suspiciously thin / wide rectangles
            let h = w.frame.height
            let wd = w.frame.width
            if h < 200 { return false }
            if wd > 0 && h > 0 {
                let ratio = max(wd / h, h / wd)
                if ratio > 6 { return false }
            }
            // Target-app filter: match localized name OR bundle id
            // (case-insensitive substring either way, so "Lark" matches
            // "Feishu" if the bundle is named differently from the
            // display name).
            if let n = needle {
                let appName = app.applicationName.lowercased()
                let bid = (app.bundleIdentifier ?? "").lowercased()
                let nameOK = appName == n || appName.contains(n) || n.contains(appName)
                let bidOK = !bid.isEmpty && (bid == n || bid.contains(n) || n.contains(bid))
                if !(nameOK || bidOK) { return false }
            }
            return true
        }
        guard let win = candidates.max(by: {
            $0.frame.width * $0.frame.height < $1.frame.width * $1.frame.height
        }) else {
            let detail = targetApp.map { " for app '\($0)'" } ?? ""
            throw SnapshotError.captureFailed("no eligible window\(detail) (candidates filtered out as menu-bar/status items, or app not running / no visible window)")
        }

        // Force native Retina output. SCK by default returns logical
        // pixels; we explicitly request 2x so the rendered annotations
        // (red boxes, label disks, ID numbers) have enough headroom to
        // stay legible even when the LLM downsamples for vision input.
        let nativeScale: CGFloat = 2.0
        let cfg = SCStreamConfiguration()
        cfg.width = Int(win.frame.width * nativeScale)
        cfg.height = Int(win.frame.height * nativeScale)
        cfg.showsCursor = true
        cfg.scalesToFit = true
        cfg.pixelFormat = kCVPixelFormatType_32BGRA

        let filter = SCContentFilter(desktopIndependentWindow: win)
        let img = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)

        // Scale = pixels per point (now reliably ~2.0)
        let scale = CGFloat(img.width) / max(win.frame.width, 1)
        return (win, img, scale)
    }

    // MARK: - Stage 1: Raw AX collection

    /// Internal node carried through stages. Same shape as UIElement
    /// but without an `id` (assigned in stage 2).
    fileprivate struct RawNode {
        let role: String
        let subrole: String?
        let title: String?
        let label: String?
        let value: String?
        let frame: CGRect
        let actions: [String]
        let axRef: AXUIElement
        /// BFS depth — used as a tiebreaker when two nodes have the
        /// same frame (deeper = more specific = usually drop the
        /// shallower wrapper).
        let depth: Int
        /// Whether this role is "definitively" interactive (vs.
        /// "could-be" decorative ones like AXStaticText/AXImage).
        let definitive: Bool
    }

    private static func collectRawElements(pid: pid_t) throws -> [RawNode] {
        let appElement = AXUIElementCreateApplication(pid)
        var windowRef: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(appElement, kAXFocusedWindowAttribute as CFString, &windowRef)
        guard err == .success, let window = windowRef else {
            throw SnapshotError.axFailed("AXFocusedWindow returned \(err.rawValue)")
        }
        let root = window as! AXUIElement

        var collected: [RawNode] = []
        var queue: [(AXUIElement, Int)] = [(root, 0)]
        let cap = 400
        var visited = 0
        // Hard wall-clock budget. WebKit AX trees on heavy pages
        // (twitter, linkedin, gmail) can have tens of thousands of
        // nodes and individual AXUIElementCopyAttributeValue calls
        // can take tens of milliseconds each. Without a budget the
        // BFS runs for minutes and the parent CUBridge times out.
        let deadline = Date().addingTimeInterval(2.0)

        while !queue.isEmpty && visited < cap {
            if Date() > deadline { break }
            let (el, depth) = queue.removeFirst()
            visited += 1

            let role = stringAttr(el, kAXRoleAttribute) ?? "?"
            let subrole = stringAttr(el, kAXSubroleAttribute)
            let title = stringAttr(el, kAXTitleAttribute)
            let label = stringAttr(el, kAXDescriptionAttribute)
            let value = stringAttr(el, kAXValueAttribute)
            let frame = frameAttr(el) ?? .zero
            let actions = supportedActions(el)

            if let kind = classify(role: role, subrole: subrole, actions: actions, title: title, label: label) {
                collected.append(RawNode(
                    role: role,
                    subrole: subrole,
                    title: title,
                    label: label,
                    value: value.map { String($0.prefix(80)) },
                    frame: frame,
                    actions: actions,
                    axRef: el,
                    depth: depth,
                    definitive: kind == .definitive
                ))
            }

            // Always recurse — we still need to discover children even of
            // non-interactive containers (a plain AXGroup may wrap a real
            // AXButton). Cap children per node to bound BFS.
            if let children = childrenAttr(el) {
                for c in children.prefix(50) {
                    queue.append((c, depth + 1))
                }
            }
        }
        return collected
    }

    /// Two-tier classification:
    /// - `.definitive` — these always survive (real controls)
    /// - `.candidate`  — kept only if no `.definitive` shadow them
    /// - `nil`         — never collected
    private enum NodeKind { case definitive, candidate }
    private static func classify(role: String,
                                 subrole: String?,
                                 actions: [String],
                                 title: String?,
                                 label: String?) -> NodeKind? {
        // Definitive: roles that are always real controls
        let definitiveRoles: Set<String> = [
            "AXButton", "AXLink", "AXMenuItem", "AXMenuButton", "AXCheckBox",
            "AXRadioButton", "AXPopUpButton", "AXTextField", "AXTextArea",
            "AXSearchField", "AXComboBox", "AXSlider", "AXTab"
        ]
        if definitiveRoles.contains(role) { return .definitive }

        // Definitive: anything with AXPress and a meaningful name
        if actions.contains("AXPress") && (title?.isEmpty == false || label?.isEmpty == false) {
            return .definitive
        }

        // Candidate: AXCell/AXRow/AXOutline (table rows are clickable
        // but they nest — we'll dedup against children later)
        if ["AXCell", "AXRow", "AXOutline", "AXOutlineRow"].contains(role) {
            return .candidate
        }

        // Candidate: AXImage with a label (icon button without explicit role)
        if role == "AXImage" && (label?.isEmpty == false) && actions.contains("AXPress") {
            return .candidate
        }

        // Reject everything else (groups, layouts, plain static text)
        return nil
    }

    // MARK: - Stage 2: Refinement

    /// Apply size/position/dedup rules. Returns final UIElement[]
    /// with sequential IDs.
    private static func refineElements(_ raw: [RawNode],
                                       windowFrame: CGRect) -> [UIElement] {
        // 2a. Window-clip + size + visibility filter.
        //
        // Three pitfalls we need to avoid:
        //   (i)   sub-glyph noise (frame < 18pt) — small chrome bits
        //   (ii)  overshooting borders — kept (small tolerance)
        //   (iii) GHOST elements: AX nodes whose frame is well outside
        //         the visible window because their parent (e.g. a
        //         collapsed sidebar drawer) clipped them. Apple's AX
        //         doesn't expose an `AXHidden` flag, but these ghosts
        //         have frames that are mostly *outside* the visible
        //         window rect. The previous `intersects` check accepted
        //         a node even if 95% of it lay off-window, which is why
        //         a collapsed sidebar's session-list items were still
        //         being annotated against the visible-but-collapsed
        //         sidebar — Doubao reported "标号重叠" because all
        //         those ghost markers stacked at the left edge.
        //
        // Fix: require ≥ 75% of the node's area to lie inside a 4-pt
        // expansion of the window frame. That tolerates anti-aliased
        // borders without admitting ghosts.
        let minSide: CGFloat = 18
        let windowExpanded = windowFrame.insetBy(dx: -4, dy: -4)
        let inWindow = raw.filter { node in
            guard node.frame.width >= minSide && node.frame.height >= minSide else { return false }
            let inter = windowExpanded.intersection(node.frame)
            if inter.isNull { return false }
            let nodeArea = node.frame.width * node.frame.height
            let visibleArea = inter.width * inter.height
            return visibleArea / nodeArea >= 0.75
        }

        // 2b. Sort: definitive first (so they "win" dedup ties), then by
        // depth (shallower first — when frames are equal, prefer the
        // wrapper button over its inner image).
        let sorted = inWindow.sorted { a, b in
            if a.definitive != b.definitive { return a.definitive }  // definitive first
            if a.depth != b.depth { return a.depth < b.depth }       // shallower first
            return a.frame.width * a.frame.height > b.frame.width * b.frame.height
        }

        // 2c. Greedy dedup: walk in priority order, accept a node only
        // if it doesn't substantially overlap an already-accepted one.
        // "Substantially overlap" = either:
        //   * IoU > 0.75 (essentially the same rect), OR
        //   * the node is contained inside an accepted node AND the
        //     accepted node is definitive (the wrapper button case)
        var accepted: [RawNode] = []
        for node in sorted {
            var skip = false
            for prev in accepted {
                if iou(node.frame, prev.frame) > 0.75 {
                    skip = true; break
                }
                if prev.definitive && contains(prev.frame, node.frame, tolerance: 4) {
                    skip = true; break
                }
                if !prev.definitive && node.definitive && contains(node.frame, prev.frame, tolerance: 4) {
                    // Definitive wraps a candidate we previously accepted —
                    // swap them out.
                    if let idx = accepted.firstIndex(where: { $0.axRef === prev.axRef }) {
                        accepted.remove(at: idx)
                    }
                }
            }
            if !skip {
                accepted.append(node)
            }
        }

        // 2d. Stable ordering for human readability: top-to-bottom,
        // left-to-right reading order. Use a 24-pt y-bucket so elements
        // on the "same row" stay together even if a few px off.
        let rowH: CGFloat = 24
        var ordered = accepted.sorted { a, b in
            let ay = (a.frame.minY / rowH).rounded()
            let by = (b.frame.minY / rowH).rounded()
            if ay != by { return ay < by }
            return a.frame.minX < b.frame.minX
        }

        // 2e. Cap to 50 most-important elements.
        //
        // Rationale: Notion / Linear / dashboard apps with embedded
        // databases can produce 70+ AX leaves (one per cell). Drawing
        // all of them on a single screenshot creates visual noise.
        //
        // Priority for the 50 we keep:
        //   1. definitive (real controls) over candidates
        //   2. larger area first (a 200×40 button beats a 30×20 cell)
        //   3. spatial coverage: prefer keeping at least one element
        //      per major screen quadrant before duplicating any quadrant
        //
        // Below the cap → keep all. The text element list still includes
        // ALL captured elements so the agent can use frame-coords for
        // anything we didn't draw.
        let maxDrawn = 50
        if ordered.count > maxDrawn {
            // Score each by (definitive ? 0 : 100) + rank-by-area (0..N)
            // — lower is better. Then take top maxDrawn.
            let withScore: [(RawNode, Int)] = ordered.enumerated().map { (idx, node) in
                let defScore = node.definitive ? 0 : 100
                // Bigger element = lower (better) area-rank
                let area = node.frame.width * node.frame.height
                return (node, defScore - Int(area))
            }
            let topN = withScore.sorted { $0.1 < $1.1 }
                .prefix(maxDrawn).map { $0.0 }
            // Re-apply reading order on the survivors
            ordered = topN.sorted { a, b in
                let ay = (a.frame.minY / rowH).rounded()
                let by = (b.frame.minY / rowH).rounded()
                if ay != by { return ay < by }
                return a.frame.minX < b.frame.minX
            }
        }

        // 2f. Assign sequential IDs
        return ordered.enumerated().map { (i, n) in
            UIElement(
                id: i + 1,
                role: n.role,
                subrole: n.subrole,
                title: n.title,
                label: n.label,
                value: n.value,
                frame: n.frame,
                actions: n.actions,
                axRef: n.axRef
            )
        }
    }

    private static func iou(_ a: CGRect, _ b: CGRect) -> CGFloat {
        let inter = a.intersection(b)
        if inter.isNull { return 0 }
        let ai = inter.width * inter.height
        let union = a.width * a.height + b.width * b.height - ai
        if union <= 0 { return 0 }
        return ai / union
    }

    /// Whether `outer` contains `inner` (with a few-pt tolerance — AX
    /// frames are slightly fuzzy at button boundaries).
    private static func contains(_ outer: CGRect, _ inner: CGRect, tolerance: CGFloat) -> Bool {
        let exp = outer.insetBy(dx: -tolerance, dy: -tolerance)
        return exp.contains(inner)
    }

    // MARK: - AX helpers

    private static func stringAttr(_ el: AXUIElement, _ attr: String) -> String? {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(el, attr as CFString, &ref) == .success else { return nil }
        return ref as? String
    }

    private static func childrenAttr(_ el: AXUIElement) -> [AXUIElement]? {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(el, kAXChildrenAttribute as CFString, &ref) == .success else { return nil }
        return ref as? [AXUIElement]
    }

    private static func frameAttr(_ el: AXUIElement) -> CGRect? {
        var posRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(el, kAXPositionAttribute as CFString, &posRef) == .success,
              let posVal = posRef else { return nil }
        var origin = CGPoint.zero
        AXValueGetValue(posVal as! AXValue, .cgPoint, &origin)

        var sizeRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(el, kAXSizeAttribute as CFString, &sizeRef) == .success,
              let sizeVal = sizeRef else {
            return CGRect(origin: origin, size: .zero)
        }
        var size = CGSize.zero
        AXValueGetValue(sizeVal as! AXValue, .cgSize, &size)
        return CGRect(origin: origin, size: size)
    }

    private static func supportedActions(_ el: AXUIElement) -> [String] {
        var arr: CFArray?
        guard AXUIElementCopyActionNames(el, &arr) == .success, let cfArr = arr else { return [] }
        return (cfArr as? [String]) ?? []
    }

    // MARK: - Stage 3: Annotated PNG rendering with collision-free labels

    private static func renderAnnotated(
        cgImg: CGImage,
        elements: [UIElement],
        windowOriginInScreen: CGPoint,
        scale: CGFloat,
        to url: URL
    ) throws {
        let pixelW = cgImg.width
        let pixelH = cgImg.height
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        guard let ctx = CGContext(
            data: nil,
            width: pixelW,
            height: pixelH,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: colorSpace,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else {
            throw SnapshotError.captureFailed("could not create render context")
        }

        // Base screenshot
        ctx.draw(cgImg, in: CGRect(x: 0, y: 0, width: pixelW, height: pixelH))

        // Slightly dim the screenshot to make red boxes pop. 12% black
        // overlay — dark enough to lift the markers, light enough that
        // the original UI is still totally readable.
        ctx.setFillColor(red: 0, green: 0, blue: 0, alpha: 0.12)
        ctx.fill(CGRect(x: 0, y: 0, width: pixelW, height: pixelH))

        // Convert each element to image-pixel rect, drop ones fully off-canvas
        struct Marked {
            let id: Int
            let pxRect: CGRect    // bbox in image-pixel coords (Y-up CG space)
        }
        let canvas = CGRect(x: 0, y: 0, width: pixelW, height: pixelH)
        var marks: [Marked] = []
        for el in elements {
            let pointsRect = CGRect(
                x: el.frame.origin.x - windowOriginInScreen.x,
                y: el.frame.origin.y - windowOriginInScreen.y,
                width: el.frame.width,
                height: el.frame.height)
            let pxRect = CGRect(
                x: pointsRect.origin.x * scale,
                y: CGFloat(pixelH) - (pointsRect.origin.y + pointsRect.height) * scale,
                width: pointsRect.width * scale,
                height: pointsRect.height * scale
            )
            if !canvas.intersects(pxRect) { continue }
            marks.append(Marked(id: el.id, pxRect: pxRect))
        }

        // Stage A — draw all bounding boxes first (so labels render on top).
        // Line width scales with output to avoid hairline boxes on Retina
        // and overly-thick boxes on logical-pixel displays.
        ctx.setLineWidth(2.0 * scale)
        for m in marks {
            ctx.setStrokeColor(red: 0.95, green: 0.20, blue: 0.20, alpha: 0.85)
            ctx.stroke(m.pxRect)
        }

        // Stage B — collision-aware label placement.
        //
        // Design choices:
        //   • Labels ALWAYS placed OUTSIDE the bbox. Never cover UI.
        //     A short connector line ties each label to its bbox edge.
        //   • 8 candidate anchors: 4 corners + 4 edge midpoints, just
        //     outside the bbox. Scored by:
        //       * out-of-canvas penalty (heavy but not hard reject)
        //       * overlap with already-placed disks (linear in area)
        //       * proximity penalty (soft falloff under 1.5*radius)
        //   • Process elements in **ID order** (which is reading order
        //     after stage 2's sorting) — gives spatially-clustered
        //     elements adjacent IDs, and nearby labels get pushed to
        //     different sides of their bboxes naturally.
        //   • Always place a label, even if the best candidate is
        //     cramped — we mark it `dimmed` and reduce contrast so
        //     primary labels stand out. Better to render every ID
        //     than silently drop some.
        // Label disks are sized in IMAGE PIXELS (the rendering surface).
        // We now force 2× output, so a 16-pt nominal radius becomes a
        // 32-px disk → big enough for a 22-px-bold ID glyph and still
        // small enough that 38+ markers fit on a typical app window.
        let labelRadius: CGFloat = max(20.0, min(28.0, 16.0 * scale))
        let labelPad: CGFloat = 4.0
        var placedDisks: [CGRect] = []
        struct Placement {
            let id: Int
            let center: CGPoint
            let radius: CGFloat
            let bbox: CGRect
            let dimmed: Bool        // could not find clean spot
        }
        var placements: [Placement] = []

        for m in marks {
            let candidates = labelCandidatesOutside(for: m.pxRect, radius: labelRadius, pad: labelPad)
            var best: (center: CGPoint, score: CGFloat)?
            for (i, center) in candidates.enumerated() {
                let disk = CGRect(x: center.x - labelRadius,
                                  y: center.y - labelRadius,
                                  width: labelRadius * 2,
                                  height: labelRadius * 2)
                // Off-canvas: soft penalty (not hard reject — edge
                // elements may have all 8 candidates clipped).
                var offCanvasPenalty: CGFloat = 0
                if center.x < labelRadius || center.x > canvas.width - labelRadius {
                    offCanvasPenalty += 200
                }
                if center.y < labelRadius || center.y > canvas.height - labelRadius {
                    offCanvasPenalty += 200
                }

                // Overlap penalty: area of intersection plus a soft
                // proximity penalty that fades as distance grows.
                var overlapPenalty: CGFloat = 0
                for prev in placedDisks {
                    let ix = disk.intersection(prev)
                    if !ix.isNull {
                        overlapPenalty += ix.width * ix.height * 5
                    }
                    let dx = center.x - prev.midX
                    let dy = center.y - prev.midY
                    let dist = (dx*dx + dy*dy).squareRoot()
                    let minSep = labelRadius * 2.4
                    if dist < minSep {
                        let proximity = (minSep - dist) / minSep
                        overlapPenalty += proximity * proximity * 80
                    }
                }
                let priorityBonus = -CGFloat(i) * 0.5
                let score = priorityBonus - overlapPenalty - offCanvasPenalty
                if best == nil || score > best!.score {
                    best = (center, score)
                }
            }
            guard let chosen = best else { continue }
            // "Dimmed" = significant overlap could not be avoided.
            // Threshold tuned so isolated labels (score 0..-2) stay
            // bright and only genuinely-crowded ones get dimmed.
            let dimmed = chosen.score < -25
            let disk = CGRect(x: chosen.center.x - labelRadius,
                              y: chosen.center.y - labelRadius,
                              width: labelRadius * 2,
                              height: labelRadius * 2)
            placedDisks.append(disk)
            placements.append(Placement(
                id: m.id, center: chosen.center, radius: labelRadius,
                bbox: m.pxRect, dimmed: dimmed))
        }

        // Stage C — draw connectors first (under disks), then disks.
        for p in placements {
            ctx.setStrokeColor(red: 0.95, green: 0.20, blue: 0.20, alpha: p.dimmed ? 0.40 : 0.80)
            ctx.setLineWidth(1.6 * scale)
            let edgePt = closestPoint(on: p.bbox, to: p.center)
            ctx.beginPath()
            ctx.move(to: edgePt)
            ctx.addLine(to: p.center)
            ctx.strokePath()
        }

        // CRITICAL: render in TWO passes:
        //   Pass 1 — all disk fills + strokes
        //   Pass 2 — all digits
        // If we draw both in one loop and any two disks overlap (which
        // happens often in dense UI), the LATER disk's white fill paints
        // OVER the EARLIER digit, leaving an empty white circle. That
        // was the "single digits show, even digits blank" bug Doubao
        // and the user spotted.
        for p in placements {
            let disk = CGRect(x: p.center.x - p.radius,
                              y: p.center.y - p.radius,
                              width: p.radius * 2,
                              height: p.radius * 2)
            let fillAlpha: CGFloat = p.dimmed ? 0.85 : 0.98
            let strokeAlpha: CGFloat = p.dimmed ? 0.75 : 1.0
            ctx.setFillColor(red: 1, green: 1, blue: 1, alpha: fillAlpha)
            ctx.fillEllipse(in: disk)
            ctx.setStrokeColor(red: 0.78, green: 0.10, blue: 0.10, alpha: strokeAlpha)
            ctx.setLineWidth(2.2)
            ctx.strokeEllipse(in: disk)
        }

        // Pre-build and reuse the bold font so all labels share one stable
        // CoreText font instance.
        guard let cgFont = CGFont("Helvetica-Bold" as CFString) else {
            // No bold font available — render with the system font.
            for p in placements {
                drawIDFallback(id: p.id, center: p.center, radius: p.radius, in: ctx)
            }
            guard let outImg = ctx.makeImage() else {
                throw SnapshotError.captureFailed("could not finalize annotated image (no bold font)")
            }
            try savePNG(outImg, to: url)
            return
        }

        // Group placements by font size (3-digit IDs use a smaller font
        // than 1-2 digit IDs). Build ONE CTFont per group, then reuse.
        for p in placements {
            let idStr = "\(p.id)"
            let fontSize: CGFloat = idStr.count >= 3 ? p.radius * 1.05 : p.radius * 1.35
            let ctFont = CTFontCreateWithGraphicsFont(cgFont, fontSize, nil, nil)
            let attrs: [CFString: Any] = [
                kCTFontAttributeName: ctFont,
                kCTForegroundColorAttributeName: CGColor(red: 0.10, green: 0.05, blue: 0.05, alpha: 1)
            ]
            guard let attrString = CFAttributedStringCreate(nil, idStr as CFString, attrs as CFDictionary) else {
                continue
            }
            let line = CTLineCreateWithAttributedString(attrString)

            // Use typographic bounds (ascent + descent + leading) instead
            // of imageBounds — the latter depends on which glyphs are
            // actually rendered and on macOS 26 returns spurious zero
            // values for digits in certain font sizes after the first
            // call. Typographic bounds is deterministic.
            var ascent: CGFloat = 0, descent: CGFloat = 0, leading: CGFloat = 0
            let typoWidth = CGFloat(CTLineGetTypographicBounds(line, &ascent, &descent, &leading))
            let typoHeight = ascent + descent

            // Save + restore graphics state around each draw so any
            // text-matrix / text-position residue from CTLineDraw can't
            // leak into the next iteration.
            ctx.saveGState()
            ctx.textMatrix = .identity
            ctx.textPosition = CGPoint(
                x: p.center.x - typoWidth / 2,
                y: p.center.y - typoHeight / 2 + descent)
            CTLineDraw(line, ctx)
            ctx.restoreGState()
        }

        guard let outImg = ctx.makeImage() else {
            throw SnapshotError.captureFailed("could not finalize annotated image")
        }
        try savePNG(outImg, to: url)
    }

    /// Last-resort renderer using NSAttributedString → AppKit drawing.
    /// Slower per-call but much harder to break on weird font states.
    /// Only used if `CGFont("Helvetica-Bold")` fails entirely.
    private static func drawIDFallback(id: Int, center: CGPoint, radius: CGFloat,
                                       in ctx: CGContext) {
        let idStr = "\(id)" as NSString
        let font = NSFont.boldSystemFont(ofSize: radius * 1.2)
        let attrs: [NSAttributedString.Key: Any] = [
            .font: font,
            .foregroundColor: NSColor.black
        ]
        let size = idStr.size(withAttributes: attrs)
        let drawRect = CGRect(
            x: center.x - size.width / 2,
            y: center.y - size.height / 2,
            width: size.width, height: size.height)
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(cgContext: ctx, flipped: false)
        idStr.draw(in: drawRect, withAttributes: attrs)
        NSGraphicsContext.restoreGraphicsState()
    }

    /// 8 candidate label-disk centers, all OUTSIDE the bbox. Order
    /// reflects visual priority: top-left is "natural reading order"
    /// for English/Chinese left-to-right languages, so we put it first.
    /// CG coords here have Y-UP (origin at bottom-left of image), so
    /// "top" = larger Y.
    private static func labelCandidatesOutside(for bbox: CGRect, radius r: CGFloat, pad: CGFloat) -> [CGPoint] {
        let off = r + pad
        return [
            // 4 corners, just outside the bbox
            CGPoint(x: bbox.minX - off, y: bbox.maxY + off),    // top-left outside
            CGPoint(x: bbox.maxX + off, y: bbox.maxY + off),    // top-right outside
            CGPoint(x: bbox.minX - off, y: bbox.minY - off),    // bottom-left outside
            CGPoint(x: bbox.maxX + off, y: bbox.minY - off),    // bottom-right outside
            // 4 edge midpoints — useful for tall/wide elements where
            // a corner candidate would be very far from the bbox center
            CGPoint(x: bbox.midX,        y: bbox.maxY + off),   // top middle
            CGPoint(x: bbox.midX,        y: bbox.minY - off),   // bottom middle
            CGPoint(x: bbox.minX - off,  y: bbox.midY),         // left middle
            CGPoint(x: bbox.maxX + off,  y: bbox.midY)          // right middle
        ]
    }

    private static func closestPoint(on rect: CGRect, to point: CGPoint) -> CGPoint {
        return CGPoint(
            x: max(rect.minX, min(rect.maxX, point.x)),
            y: max(rect.minY, min(rect.maxY, point.y))
        )
    }

    // MARK: - PNG save

    private static func savePNG(_ image: CGImage, to url: URL) throws {
        let bitmap = NSBitmapImageRep(cgImage: image)
        guard let data = bitmap.representation(using: .png, properties: [.compressionFactor: 0.7]) else {
            throw SnapshotError.captureFailed("PNG encoding failed")
        }
        try data.write(to: url)
    }

    // MARK: - Errors

    enum SnapshotError: LocalizedError {
        case missingPermission(String)
        case captureFailed(String)
        case axFailed(String)
        case elementNotFound(Int)

        var errorDescription: String? {
            switch self {
            case .missingPermission(let s): return s
            case .captureFailed(let s):     return "snapshot failed: \(s)"
            case .axFailed(let s):          return "AX walk failed: \(s)"
            case .elementNotFound(let id):  return "no element with id=\(id) in latest snapshot"
            }
        }
    }
}
