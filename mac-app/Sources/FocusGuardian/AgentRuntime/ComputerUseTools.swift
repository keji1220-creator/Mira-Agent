import Foundation
import Cocoa
import CoreGraphics
import ApplicationServices
import ScreenCaptureKit

/// Computer-use tools — the "see + act" surface Claude calls through MCP
/// to interact with the user's actual desktop. Kept in a separate file
/// from MCPStdioServer because they're chunky and self-contained: each
/// tool is one closure that takes JSON args and returns a string the LLM
/// can read back.
///
/// **Permission requirements** (must be granted by the user):
///   - Screen Recording   → `capture_screen`, `list_windows`
///   - Accessibility      → `list_ax_elements`
///   - Input Monitoring   → `click`, `type_text`, `scroll`, `key_press`,
///                          `move_mouse`
///
/// The tools are designed to **fail loud**: if a permission is missing
/// they throw an error the LLM can read. Claude knows to suggest the
/// user opens the corresponding settings pane.
///
/// **Coordinate system**: all (x, y) values use screen-global pixel
/// coordinates with the origin at the **top-left** of the primary
/// screen, matching ScreenCaptureKit's convention. CGEventCreateMouseEvent
/// uses the same convention, so no flipping needed.
enum ComputerUseTools {

    static var all: [MCPStdioServer.Tool] {
        return [
            captureScreen,
            listWindows,
            listAXElements,
            click,
            typeText,
            scroll,
            keyPress,
            moveMouse
        ]
    }

    // MARK: - capture_screen

    static let captureScreen = MCPStdioServer.Tool(
        name: "capture_screen",
        title: "Capture a screenshot",
        description: """
        Take a screenshot and save it to `~/.focusguardian/memory/cu/`.
        Returns the absolute path of the saved PNG, the dimensions,
        and a short description (which window/app, if applicable).

        Modes (`target` arg):
          - "main"     → full primary display (default)
          - "frontmost"→ the currently-active window only
          - "window:<id>" → a specific window from `list_windows`
          - "rect:<x>,<y>,<w>,<h>" → a region of the primary display

        After capture, the LLM is expected to call `ask_doubao_vision`
        on the returned path to "see" the image — Claude can also
        Read it directly, but Doubao's Chinese vision is stronger.
        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "target": [
                    "type": "string",
                    "description": "What to capture: 'main', 'frontmost', 'window:<id>', or 'rect:<x>,<y>,<w>,<h>'. Defaults to 'main'."
                ]
            ]
        ],
        invoke: { args in
            let target = (args["target"] as? String) ?? "main"
            return try syncCaptureScreen(target: target)
        }
    )

    // MARK: - list_windows

    static let listWindows = MCPStdioServer.Tool(
        name: "list_windows",
        title: "List on-screen windows",
        description: """
        Enumerate the user's currently-visible application windows. For
        each one returns: window_id (CGWindowID), app_name, bundle_id,
        title, frame {x,y,w,h}. Use this BEFORE calling click/type when
        you need to know what's actually on screen.

        Excludes the desktop, dock, system UI, and Mira itself.
        """,
        inputSchema: [
            "type": "object",
            "properties": [:] as [String: Any]
        ],
        invoke: { _ in
            try listWindowsSync()
        }
    )

    // MARK: - list_ax_elements

    static let listAXElements = MCPStdioServer.Tool(
        name: "list_ax_elements",
        title: "Dump AX tree of a window",
        description: """
        Read the macOS Accessibility tree of an app's frontmost window
        (or a specific window by id). Returns a flat list of clickable /
        focusable elements with role, title, label, value, and frame.

        Why this matters: clicking a button by AX is far more robust
        than clicking by pixel — text/layout shifts won't break the
        action. Prefer this over coordinate-based clicks when possible.

        Required args:
          - bundle_id: The app to introspect (e.g. "com.apple.Safari").
            Use `list_windows` first to figure out the right one.
        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "bundle_id": [
                    "type": "string",
                    "description": "Bundle id of the app whose frontmost window's AX tree to dump."
                ],
                "max_elements": [
                    "type": "integer",
                    "description": "Cap on returned elements. Defaults to 80."
                ]
            ],
            "required": ["bundle_id"]
        ],
        invoke: { args in
            guard let bundle = args["bundle_id"] as? String, !bundle.isEmpty else {
                throw CUError.badArgs("bundle_id required")
            }
            let cap = (args["max_elements"] as? Int) ?? 80
            return try dumpAXTree(bundleId: bundle, cap: cap)
        }
    )

    // MARK: - click

    static let click = MCPStdioServer.Tool(
        name: "click",
        title: "Mouse click at coordinates",
        description: """
        Synthesize a mouse click at screen coordinates. Coordinates use
        the screen's top-left origin in pixels. Calling click DOES NOT
        move the cursor first — pass exactly the spot you want to click.

        Args:
          - x, y (required): screen coordinates
          - button: "left" (default), "right", or "middle"
          - clicks: 1 (default) or 2 for double-click

        Requires Input Monitoring permission. If the user hasn't granted
        it, this returns an error that includes the path to System
        Settings → Privacy → Input Monitoring.
        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "x": ["type": "number"],
                "y": ["type": "number"],
                "button": ["type": "string", "description": "'left', 'right', or 'middle'. Default: left."],
                "clicks": ["type": "integer", "description": "1 or 2. Default: 1."]
            ],
            "required": ["x", "y"]
        ],
        invoke: { args in
            guard let x = numericArg(args, "x"), let y = numericArg(args, "y") else {
                throw CUError.badArgs("x and y are required")
            }
            let button = (args["button"] as? String) ?? "left"
            let clicks = (args["clicks"] as? Int) ?? 1
            return try synthClick(x: x, y: y, button: button, clicks: clicks)
        }
    )

    // MARK: - type_text

    static let typeText = MCPStdioServer.Tool(
        name: "type_text",
        title: "Type a string of text",
        description: """
        Synthesize keyboard typing of `text` into whichever app currently
        has focus. Supports Unicode (Chinese, emoji, etc.) — uses
        CGEventKeyboardSetUnicodeString rather than per-key virtual codes.

        Tip: if you need to focus a specific text field first, call
        `click` with the field's coordinates (or use `list_ax_elements`
        to find the field's frame). type_text does NOT focus on its own.

        Requires Input Monitoring.
        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "text": ["type": "string"]
            ],
            "required": ["text"]
        ],
        invoke: { args in
            guard let text = args["text"] as? String else {
                throw CUError.badArgs("text required")
            }
            try synthTypeText(text)
            return "ok (typed \(text.count) chars)"
        }
    )

    // MARK: - scroll

    static let scroll = MCPStdioServer.Tool(
        name: "scroll",
        title: "Scroll wheel at coordinates",
        description: """
        Send a scroll-wheel event at screen coordinates. dy > 0 scrolls
        up, dy < 0 scrolls down. dx is horizontal (right > 0). The event
        is dispatched at (x, y) — the cursor isn't moved there.

        Args:
          - x, y (required): screen coordinates of the scroll target
          - dy (default 0): vertical scroll amount in lines
          - dx (default 0): horizontal scroll amount in lines

        Requires Input Monitoring.
        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "x": ["type": "number"],
                "y": ["type": "number"],
                "dy": ["type": "number"],
                "dx": ["type": "number"]
            ],
            "required": ["x", "y"]
        ],
        invoke: { args in
            guard let x = numericArg(args, "x"), let y = numericArg(args, "y") else {
                throw CUError.badArgs("x and y are required")
            }
            let dy = numericArg(args, "dy") ?? 0
            let dx = numericArg(args, "dx") ?? 0
            try synthScroll(x: x, y: y, dx: dx, dy: dy)
            return "ok"
        }
    )

    // MARK: - key_press

    static let keyPress = MCPStdioServer.Tool(
        name: "key_press",
        title: "Press a keyboard shortcut",
        description: """
        Synthesize a keyboard shortcut. Pass `keys` as a string like
        "cmd+s", "cmd+shift+t", "esc", "return", "tab", "left", "f5".

        Recognised modifiers: cmd, shift, opt/alt, ctrl, fn.
        Recognised special keys: return, esc, tab, space, delete,
        up/down/left/right, home, end, pageup, pagedown, f1…f12.

        For typing arbitrary text, prefer `type_text` — this is for
        chords like Cmd+S, Cmd+W, Cmd+Tab.
        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "keys": ["type": "string"]
            ],
            "required": ["keys"]
        ],
        invoke: { args in
            guard let keys = args["keys"] as? String, !keys.isEmpty else {
                throw CUError.badArgs("keys required")
            }
            try synthKeyPress(keys)
            return "ok"
        }
    )

    // MARK: - move_mouse

    static let moveMouse = MCPStdioServer.Tool(
        name: "move_mouse",
        title: "Move the mouse cursor",
        description: """
        Move the cursor to screen coordinates without clicking. Mostly
        useful for hover-driven UI. Pair with `capture_screen` to see
        what tooltip/menu appeared.

        Requires Input Monitoring.
        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "x": ["type": "number"],
                "y": ["type": "number"]
            ],
            "required": ["x", "y"]
        ],
        invoke: { args in
            guard let x = numericArg(args, "x"), let y = numericArg(args, "y") else {
                throw CUError.badArgs("x and y are required")
            }
            try synthMoveMouse(x: x, y: y)
            return "ok"
        }
    )

    // MARK: - Errors

    enum CUError: LocalizedError {
        case badArgs(String)
        case missingPermission(String)
        case captureFailed(String)
        case axFailed(String)

        var errorDescription: String? {
            switch self {
            case .badArgs(let s): return "bad arguments: \(s)"
            case .missingPermission(let s): return s
            case .captureFailed(let s): return "screen capture failed: \(s)"
            case .axFailed(let s): return "AX tree read failed: \(s)"
            }
        }
    }

    // MARK: - Implementations

    private static func numericArg(_ args: [String: Any], _ key: String) -> CGFloat? {
        if let v = args[key] as? CGFloat { return v }
        if let v = args[key] as? Double { return CGFloat(v) }
        if let v = args[key] as? Int { return CGFloat(v) }
        if let v = args[key] as? NSNumber { return CGFloat(truncating: v) }
        return nil
    }

    /// Save directory for screenshots taken by these tools. Lives under
    /// `memory/` so they're treated as durable artefacts the agent can
    /// reference back to in subsequent turns.
    private static var captureDir: URL {
        let url = ConfigLoader.dataRoot
            .appendingPathComponent("memory", isDirectory: true)
            .appendingPathComponent("cu", isDirectory: true)
        try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    private static func savePNG(_ image: CGImage, label: String) throws -> URL {
        let f = DateFormatter()
        f.dateFormat = "yyyyMMdd-HHmmss-SSS"
        let url = captureDir.appendingPathComponent("\(f.string(from: Date()))-\(label).png")
        let bitmap = NSBitmapImageRep(cgImage: image)
        guard let data = bitmap.representation(using: .png, properties: [.compressionFactor: 0.7]) else {
            throw CUError.captureFailed("PNG encoding failed")
        }
        try data.write(to: url)
        return url
    }

    // MARK: capture_screen impl

    /// Synchronous wrapper around the ScreenCaptureKit async API. We're
    /// already in a worker thread (the MCP stdio server doesn't share
    /// the SwiftUI main loop), so blocking with a semaphore is fine.
    private static func syncCaptureScreen(target: String) throws -> String {
        if !Permissions.screenRecordingGranted() {
            throw CUError.missingPermission(
                "Screen Recording permission not granted. Open System Settings → Privacy & Security → Screen Recording and enable Mira, then retry."
            )
        }

        // CRITICAL: detached Task — see UISnapshot.swift comment. A plain
        // `Task { }` here was deadlocking when called from the MCP stdio
        // server's blocking-stdin loop: the await tries to hop back to the
        // caller's actor context, but the caller is parked on `sema.wait()`,
        // so `sema.signal()` never fires → SIGABRT under watchdog.
        let sema = DispatchSemaphore(value: 0)
        nonisolated(unsafe) var result: Result<String, Error>?
        Task.detached {
            do {
                result = .success(try await captureAsync(target: target))
            } catch {
                result = .failure(error)
            }
            sema.signal()
        }
        sema.wait()
        switch result! {
        case .success(let s): return s
        case .failure(let e): throw e
        }
    }

    private static func captureAsync(target: String) async throws -> String {
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        let cfg = SCStreamConfiguration()
        cfg.showsCursor = true
        cfg.scalesToFit = true
        cfg.pixelFormat = kCVPixelFormatType_32BGRA

        let filter: SCContentFilter
        var label = "main"

        if target == "main" {
            guard let display = content.displays.first else {
                throw CUError.captureFailed("no display found")
            }
            cfg.width = display.width
            cfg.height = display.height
            filter = SCContentFilter(display: display, excludingWindows: [])
            label = "main"
        } else if target == "frontmost" {
            // Pick the frontmost non-FG, non-system window.
            let ourPID = ProcessInfo.processInfo.processIdentifier
            let systemOwners: Set<String> = ["Window Server", "Dock", "WindowManager", "Control Center", "Notification Center", "SystemUIServer", "loginwindow"]
            let win = content.windows.first { w in
                guard w.isOnScreen, w.windowLayer == 0 else { return false }
                guard let app = w.owningApplication else { return false }
                if app.processID == ourPID { return false }
                if systemOwners.contains(app.applicationName) { return false }
                return !((w.title ?? "").isEmpty && app.applicationName.isEmpty)
            }
            guard let win else {
                throw CUError.captureFailed("no eligible frontmost window")
            }
            cfg.width = max(640, Int(win.frame.width))
            cfg.height = max(400, Int(win.frame.height))
            filter = SCContentFilter(desktopIndependentWindow: win)
            label = sanitize(win.owningApplication?.applicationName ?? "frontmost")
        } else if target.hasPrefix("window:") {
            let idStr = String(target.dropFirst("window:".count))
            guard let id = UInt32(idStr) else {
                throw CUError.badArgs("window:<id> — id must be numeric")
            }
            guard let win = content.windows.first(where: { $0.windowID == id }) else {
                throw CUError.captureFailed("no window with id \(id)")
            }
            cfg.width = max(640, Int(win.frame.width))
            cfg.height = max(400, Int(win.frame.height))
            filter = SCContentFilter(desktopIndependentWindow: win)
            label = sanitize("win-\(id)")
        } else if target.hasPrefix("rect:") {
            let parts = target.dropFirst("rect:".count).split(separator: ",").compactMap { Double($0) }
            guard parts.count == 4 else {
                throw CUError.badArgs("rect:x,y,w,h — exactly 4 numbers")
            }
            guard let display = content.displays.first else {
                throw CUError.captureFailed("no display found")
            }
            cfg.width = Int(parts[2])
            cfg.height = Int(parts[3])
            cfg.sourceRect = CGRect(x: parts[0], y: parts[1], width: parts[2], height: parts[3])
            filter = SCContentFilter(display: display, excludingWindows: [])
            label = "rect"
        } else {
            throw CUError.badArgs("unknown target: \(target)")
        }

        let cgImage = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)
        let url = try savePNG(cgImage, label: label)
        return """
        path: \(url.path)
        size: \(cgImage.width)x\(cgImage.height)
        target: \(target)

        Tip: call `ask_doubao_vision` with this path and a focused
        question to "see" the screenshot.
        """
    }

    private static func sanitize(_ s: String) -> String {
        let allowed = CharacterSet.alphanumerics.union(.init(charactersIn: "-_"))
        return s.unicodeScalars.map { allowed.contains($0) ? Character($0) : "_" }.reduce(into: "") { $0.append($1) }
    }

    // MARK: list_windows impl

    private static func listWindowsSync() throws -> String {
        let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
        guard let list = CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]] else {
            throw CUError.captureFailed("CGWindowListCopyWindowInfo returned nil")
        }
        let ourPID = ProcessInfo.processInfo.processIdentifier
        let systemOwners: Set<String> = ["Window Server", "Dock", "WindowManager", "Control Center", "Notification Center", "SystemUIServer", "loginwindow"]

        var lines: [String] = []
        for entry in list {
            guard let pid = entry[kCGWindowOwnerPID as String] as? pid_t else { continue }
            guard let layer = entry[kCGWindowLayer as String] as? Int, layer == 0 else { continue }
            if pid == ourPID { continue }
            let owner = (entry[kCGWindowOwnerName as String] as? String) ?? ""
            if systemOwners.contains(owner) { continue }

            let id = (entry[kCGWindowNumber as String] as? UInt32) ?? 0
            let title = (entry[kCGWindowName as String] as? String) ?? ""
            let bounds = entry[kCGWindowBounds as String] as? [String: Any]
            let x = (bounds?["X"] as? CGFloat) ?? 0
            let y = (bounds?["Y"] as? CGFloat) ?? 0
            let w = (bounds?["Width"] as? CGFloat) ?? 0
            let h = (bounds?["Height"] as? CGFloat) ?? 0

            let runningApp = NSRunningApplication(processIdentifier: pid)
            let bundleId = runningApp?.bundleIdentifier ?? ""

            let titleForOutput = title.isEmpty ? "(untitled)" : title.prefix(80)
            lines.append("- id=\(id) app=\"\(owner)\" bundle=\(bundleId) title=\"\(titleForOutput)\" frame=\(Int(x)),\(Int(y)),\(Int(w)),\(Int(h))")
        }
        if lines.isEmpty {
            return "(no on-screen windows)"
        }
        return lines.joined(separator: "\n")
    }

    // MARK: list_ax_elements impl

    private static func dumpAXTree(bundleId: String, cap: Int) throws -> String {
        if !Permissions.accessibilityGranted() {
            throw CUError.missingPermission(
                "Accessibility permission not granted. Open System Settings → Privacy & Security → Accessibility and enable Mira, then retry."
            )
        }
        // Find a running app with this bundle id
        let running = NSWorkspace.shared.runningApplications.first { $0.bundleIdentifier == bundleId }
        guard let app = running else {
            throw CUError.axFailed("no running app with bundle id \(bundleId)")
        }
        let pid = app.processIdentifier
        let appElement = AXUIElementCreateApplication(pid)

        // Get its focused/frontmost window
        var windowRef: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(appElement, kAXFocusedWindowAttribute as CFString, &windowRef)
        guard err == .success, let window = windowRef else {
            throw CUError.axFailed("focused window query returned \(err.rawValue)")
        }
        let windowAX = window as! AXUIElement

        // BFS the AX tree, capping at `cap` elements.
        var lines: [String] = []
        var queue: [(AXUIElement, String)] = [(windowAX, "")]   // (element, breadcrumb)
        var visited = 0
        while !queue.isEmpty && visited < cap {
            let (el, crumb) = queue.removeFirst()
            visited += 1

            let role = stringAttr(el, kAXRoleAttribute) ?? "?"
            let title = stringAttr(el, kAXTitleAttribute) ?? ""
            let label = stringAttr(el, kAXDescriptionAttribute) ?? ""
            let value = stringAttr(el, kAXValueAttribute)?.prefix(60) ?? ""
            let frame = frameAttr(el)

            // Only emit "interesting" elements — buttons, fields, links, menus
            // and titled containers. Skip purely-visual layout nodes that have
            // no role-specific affordance.
            let interesting: Set<String> = [
                "AXButton", "AXLink", "AXMenuItem", "AXMenuButton", "AXCheckBox",
                "AXRadioButton", "AXPopUpButton", "AXTextField", "AXTextArea",
                "AXSearchField", "AXComboBox", "AXTabGroup", "AXTab",
                "AXSlider", "AXStaticText", "AXImage", "AXOutline",
                "AXStaticText", "AXWindow", "AXSheet"
            ]
            if interesting.contains(role) || !title.isEmpty || !label.isEmpty {
                let frameStr = frame.map { "frame=\(Int($0.minX)),\(Int($0.minY)),\(Int($0.width)),\(Int($0.height))" } ?? ""
                let titleStr = title.isEmpty ? "" : " title=\"\(title.prefix(60))\""
                let labelStr = label.isEmpty ? "" : " label=\"\(label.prefix(60))\""
                let valueStr = value.isEmpty ? "" : " value=\"\(value)\""
                lines.append("- \(crumb)\(role)\(titleStr)\(labelStr)\(valueStr) \(frameStr)")
            }

            // Enqueue children (capped to keep BFS bounded)
            if let children = childrenAttr(el) {
                let nextCrumb = crumb.isEmpty ? "" : "\(crumb)→ "
                for c in children.prefix(40) {
                    queue.append((c, nextCrumb))
                }
            }
        }
        if lines.isEmpty {
            return "(no AX-readable elements in frontmost window of \(bundleId))"
        }
        if visited >= cap {
            lines.append("... (truncated at \(cap) elements; pass max_elements to grow)")
        }
        return lines.joined(separator: "\n")
    }

    private static func stringAttr(_ el: AXUIElement, _ attr: String) -> String? {
        var ref: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(el, attr as CFString, &ref)
        guard err == .success else { return nil }
        return ref as? String
    }

    private static func childrenAttr(_ el: AXUIElement) -> [AXUIElement]? {
        var ref: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(el, kAXChildrenAttribute as CFString, &ref)
        guard err == .success else { return nil }
        return ref as? [AXUIElement]
    }

    private static func frameAttr(_ el: AXUIElement) -> CGRect? {
        var ref: CFTypeRef?
        let posErr = AXUIElementCopyAttributeValue(el, kAXPositionAttribute as CFString, &ref)
        guard posErr == .success, let posVal = ref else { return nil }
        var origin = CGPoint.zero
        AXValueGetValue(posVal as! AXValue, .cgPoint, &origin)

        var sref: CFTypeRef?
        let szErr = AXUIElementCopyAttributeValue(el, kAXSizeAttribute as CFString, &sref)
        guard szErr == .success, let szVal = sref else {
            return CGRect(origin: origin, size: .zero)
        }
        var size = CGSize.zero
        AXValueGetValue(szVal as! AXValue, .cgSize, &size)

        return CGRect(origin: origin, size: size)
    }

    // MARK: synthClick

    private static func synthClick(x: CGFloat, y: CGFloat, button: String, clicks: Int) throws -> String {
        guard let src = CGEventSource(stateID: .hidSystemState) else {
            throw CUError.missingPermission("CGEventSource creation failed — Input Monitoring may not be granted.")
        }
        let pt = CGPoint(x: x, y: y)
        let (downType, upType, btn): (CGEventType, CGEventType, CGMouseButton)
        switch button.lowercased() {
        case "right":
            downType = .rightMouseDown; upType = .rightMouseUp; btn = .right
        case "middle":
            downType = .otherMouseDown; upType = .otherMouseUp; btn = .center
        default:
            downType = .leftMouseDown; upType = .leftMouseUp; btn = .left
        }
        let count = max(1, min(clicks, 3))
        for i in 1...count {
            let down = CGEvent(mouseEventSource: src, mouseType: downType, mouseCursorPosition: pt, mouseButton: btn)
            down?.setIntegerValueField(.mouseEventClickState, value: Int64(i))
            down?.post(tap: .cghidEventTap)

            let up = CGEvent(mouseEventSource: src, mouseType: upType, mouseCursorPosition: pt, mouseButton: btn)
            up?.setIntegerValueField(.mouseEventClickState, value: Int64(i))
            up?.post(tap: .cghidEventTap)

            if i < count {
                Thread.sleep(forTimeInterval: 0.05)
            }
        }
        return "ok (\(button) click x\(count) at \(Int(x)),\(Int(y)))"
    }

    // MARK: type_text

    private static func synthTypeText(_ text: String) throws {
        guard let src = CGEventSource(stateID: .hidSystemState) else {
            throw CUError.missingPermission("CGEventSource creation failed — Input Monitoring may not be granted.")
        }
        // Send the whole string through CGEvent's UnicodeString API. macOS
        // accepts up to 20 UTF-16 code units per event; we chunk to 16
        // for safety on supplementary-plane characters (emoji, rare CJK).
        let utf16 = Array(text.utf16)
        var i = 0
        while i < utf16.count {
            let end = min(i + 16, utf16.count)
            let slice = Array(utf16[i..<end])
            let down = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true)
            down?.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: slice)
            down?.post(tap: .cghidEventTap)
            let up = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false)
            up?.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: slice)
            up?.post(tap: .cghidEventTap)
            i = end
            Thread.sleep(forTimeInterval: 0.005)
        }
    }

    // MARK: scroll

    private static func synthScroll(x: CGFloat, y: CGFloat, dx: CGFloat, dy: CGFloat) throws {
        guard let src = CGEventSource(stateID: .hidSystemState) else {
            throw CUError.missingPermission("CGEventSource creation failed.")
        }
        // Move cursor to (x, y) first so the scroll lands in the right
        // place — many apps route scroll-wheel events to "the view under
        // the cursor", not "the active window".
        let move = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: CGPoint(x: x, y: y), mouseButton: .left)
        move?.post(tap: .cghidEventTap)

        let scrollEvent = CGEvent(scrollWheelEvent2Source: src, units: .line, wheelCount: 2, wheel1: Int32(clamping: Int(dy)), wheel2: Int32(clamping: Int(dx)), wheel3: 0)
        scrollEvent?.post(tap: .cghidEventTap)
    }

    // MARK: key_press

    private static func synthKeyPress(_ keys: String) throws {
        guard let src = CGEventSource(stateID: .hidSystemState) else {
            throw CUError.missingPermission("CGEventSource creation failed.")
        }
        let parts = keys.lowercased().split(separator: "+").map { String($0).trimmingCharacters(in: .whitespaces) }
        var flags: CGEventFlags = []
        var keyName: String? = nil
        for p in parts {
            switch p {
            case "cmd", "command", "⌘": flags.insert(.maskCommand)
            case "shift", "⇧":          flags.insert(.maskShift)
            case "opt", "alt", "option", "⌥": flags.insert(.maskAlternate)
            case "ctrl", "control", "⌃":     flags.insert(.maskControl)
            case "fn":                       flags.insert(.maskSecondaryFn)
            default:                         keyName = p
            }
        }
        guard let kname = keyName, let code = virtualKeyCode(for: kname) else {
            throw CUError.badArgs("unknown key: \(keys)")
        }
        let down = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: true)
        down?.flags = flags
        down?.post(tap: .cghidEventTap)
        let up = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: false)
        up?.flags = flags
        up?.post(tap: .cghidEventTap)
    }

    /// Map a friendly key name to a macOS virtual key code. Coverage is
    /// intentionally limited to keys that come up in real shortcuts;
    /// arbitrary unicode goes through `type_text` instead.
    private static func virtualKeyCode(for name: String) -> CGKeyCode? {
        let map: [String: CGKeyCode] = [
            "a": 0x00, "s": 0x01, "d": 0x02, "f": 0x03, "h": 0x04, "g": 0x05,
            "z": 0x06, "x": 0x07, "c": 0x08, "v": 0x09, "b": 0x0B, "q": 0x0C,
            "w": 0x0D, "e": 0x0E, "r": 0x0F, "y": 0x10, "t": 0x11,
            "1": 0x12, "2": 0x13, "3": 0x14, "4": 0x15, "6": 0x16, "5": 0x17,
            "=": 0x18, "9": 0x19, "7": 0x1A, "-": 0x1B, "8": 0x1C, "0": 0x1D,
            "]": 0x1E, "o": 0x1F, "u": 0x20, "[": 0x21, "i": 0x22, "p": 0x23,
            "l": 0x25, "j": 0x26, "'": 0x27, "k": 0x28, ";": 0x29, "\\": 0x2A,
            ",": 0x2B, "/": 0x2C, "n": 0x2D, "m": 0x2E, ".": 0x2F,
            "return": 0x24, "enter": 0x4C, "tab": 0x30, "space": 0x31,
            "delete": 0x33, "backspace": 0x33, "esc": 0x35, "escape": 0x35,
            "left": 0x7B, "right": 0x7C, "down": 0x7D, "up": 0x7E,
            "home": 0x73, "end": 0x77, "pageup": 0x74, "pagedown": 0x79,
            "f1": 0x7A, "f2": 0x78, "f3": 0x63, "f4": 0x76, "f5": 0x60,
            "f6": 0x61, "f7": 0x62, "f8": 0x64, "f9": 0x65, "f10": 0x6D,
            "f11": 0x67, "f12": 0x6F
        ]
        return map[name]
    }

    // MARK: move_mouse

    private static func synthMoveMouse(x: CGFloat, y: CGFloat) throws {
        guard let src = CGEventSource(stateID: .hidSystemState) else {
            throw CUError.missingPermission("CGEventSource creation failed.")
        }
        let move = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: CGPoint(x: x, y: y), mouseButton: .left)
        move?.post(tap: .cghidEventTap)
    }
}
