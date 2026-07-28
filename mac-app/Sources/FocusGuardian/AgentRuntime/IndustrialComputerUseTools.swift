import Foundation
import Cocoa
import ApplicationServices
import CoreGraphics

/// Industrial-grade computer-use tools — set-of-mark perception +
/// AX-anchored actions + verification loop.
///
/// **Coexists with** the demo `ComputerUseTools` (8 raw tools — capture_
/// screen, click, type_text, etc.). The agent can use either family;
/// we register both. New work should prefer this family because the
/// element_id flow is dramatically more reliable.
///
/// See `ARCHITECTURE.md` for the full design.
enum IndustrialComputerUseTools {

    static var all: [MCPStdioServer.Tool] {
        return [
            takeUISnapshot,
            clickElement,
            typeInElement,
            scrollElement,
            waitForChange,
            verifyState
        ]
    }

    // MARK: - take_ui_snapshot

    static let takeUISnapshot = MCPStdioServer.Tool(
        name: "take_ui_snapshot",
        title: "Unified perception: screenshot + AX tree + numbered overlay",
        description: """
        Take a complete UI snapshot of a target application's window.

        Returns BOTH:
          • An inline image — the actual annotated PNG of the window,
            with red bounding boxes and numeric IDs drawn on every AX-
            visible interactive element. **You see this directly** in
            the tool result; you do NOT need to call any other tool to
            view it. There is no "screenshot path" to chase.
          • A text block listing: frontmost_app, bundle_id, window_title,
            display_scale, and the AX element list (id / role / title /
            label / value / frame / actions).

        Args:
          target_app  (optional, but PREFERRED) — the localized name or
                      bundle id of the app you want to inspect (e.g.
                      "WeChat", "Cursor", "TextEdit", "com.apple.mail").
                      When given, this snapshot pulls THAT app's largest
                      window — not whatever is system-frontmost.

                      ⚠️ On macOS 14+, "system frontmost" is unreliable:
                      cooperative activation lets the previous app keep
                      focus even after `open -a` / `activate`, so the
                      OS may report Claude Desktop / Notion / a Terminal
                      as frontmost while the window the user actually
                      wants is sitting in the background, fully visible.
                      ALWAYS pass target_app when you know which app you
                      should be working with.
          (no args)   Falls back to "largest non-system window" — only
                      use this for true frontmost-perception tasks.

        How to use:
          1. Read the image to understand visual layout (where things
             are, what state the UI is in, what content is shown).
          2. Cross-reference the text element list — each id in the
             image matches an entry there with role/title/frame.
          3. To act:
               • Element is in the AX list? → `click_element(id)` or
                 `type_text` after focusing.
               • Element is visible in the image but NOT in the AX list
                 (common in Electron / web-rendered apps like WeChat,
                 Feishu, Notion)? → estimate pixel coords from the image
                 and call `click(x, y)` directly.

        Element IDs are local to the latest snapshot and reset each
        call; never reference an ID from a previous snapshot.

        This is the only perception tool you need. There is no separate
        "screenshot" or "vision" tool — everything lives here.
        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "target_app": [
                    "type": "string",
                    "description": "Localized name or bundle id of the app whose window to capture. Strongly recommended — system frontmost is unreliable on modern macOS."
                ]
            ]
        ],
        invoke: { args in
            // Legacy text-only path; kept as a fallback so callers that
            // haven't been routed through `invokeMulti` still get a
            // sensible (text-only) response.
            let target = args["target_app"] as? String
            let snap = try UISnapshotEngine.captureSync(targetApp: target)
            return formatSnapshotText(snap)
        },
        invokeMulti: { args in
            let target = args["target_app"] as? String
            let snap = try UISnapshotEngine.captureSync(targetApp: target)
            let text = formatSnapshotText(snap)
            // Embed the annotated PNG inline so Opus can see it as an
            // actual image content block (~350KB → ~470KB base64).
            // Falls back to text-only if the file disappeared.
            guard let imgData = try? Data(contentsOf: snap.annotatedScreenshot) else {
                return [.text(text)]
            }
            return [.text(text), .image(pngData: imgData)]
        }
    )

    private static func formatSnapshotText(_ s: UISnapshotEngine.Snapshot) -> String {
        var lines: [String] = []
        lines.append("snapshot_id: \(s.id)")
        lines.append("frontmost_app: \(s.frontmostApp)")
        lines.append("bundle_id: \(s.bundleID ?? "")")
        lines.append("window_title: \(s.windowTitle)")
        lines.append("display_scale: \(s.displayScale)")
        lines.append("element_count: \(s.elements.count)")
        if !s.coverageNote.isEmpty {
            lines.append("")
            lines.append(s.coverageNote)
        }
        lines.append("")
        lines.append("Elements (id | role | title | label | frame | actions):")
        for el in s.elements {
            let parts = [
                "id=\(el.id)",
                "role=\(el.role)\(el.subrole.map { "/\($0)" } ?? "")",
                el.title.map { "title=\"\($0.prefix(60))\"" } ?? "",
                el.label.map { "label=\"\($0.prefix(60))\"" } ?? "",
                el.value.map { "value=\"\($0.prefix(40))\"" } ?? "",
                "frame=\(Int(el.frame.minX)),\(Int(el.frame.minY)),\(Int(el.frame.width)),\(Int(el.frame.height))",
                el.actions.isEmpty ? "" : "actions=\(el.actions.joined(separator: ","))"
            ].filter { !$0.isEmpty }
            lines.append("  - \(parts.joined(separator: " "))")
        }
        return lines.joined(separator: "\n")
    }

    // MARK: - click_element

    static let clickElement = MCPStdioServer.Tool(
        name: "click_element",
        title: "Click an element by ID from the latest snapshot",
        description: """
        Click an element by its numeric ID from the most recent
        `take_ui_snapshot` call. Prefers `AXPress` accessibility action
        (more reliable, doesn't move the cursor); falls back to
        synthesizing a mouse click at the element's center if AXPress
        isn't supported by the element.

        Args:
          - element_id (required): the numeric ID
          - double_click: bool, default false
          - right_click: bool, default false

        Returns "ok" on success, or an error message describing why
        (element not found, AX call failed, etc.).
        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "element_id": ["type": "integer"],
                "double_click": ["type": "boolean"],
                "right_click": ["type": "boolean"]
            ],
            "required": ["element_id"]
        ],
        invoke: { args in
            guard let id = args["element_id"] as? Int else {
                throw IndustrialError.badArgs("element_id required (integer)")
            }
            guard let el = UISnapshotEngine.element(byID: id) else {
                throw IndustrialError.elementNotFound(id)
            }
            let double = (args["double_click"] as? Bool) ?? false
            let right = (args["right_click"] as? Bool) ?? false

            // Try AXPress first (the gold standard). If the element
            // doesn't expose AXPress, fall back to coordinate-synth.
            if !right && !double && el.actions.contains("AXPress") {
                let result = AXUIElementPerformAction(el.axRef, kAXPressAction as CFString)
                if result == .success {
                    return "ok (AXPress on element \(id) — \(el.role) \"\(el.title?.prefix(40) ?? "")\")"
                }
                // fall through to synth
            }

            // Coordinate-synthesized click at element center
            let center = CGPoint(x: el.frame.midX, y: el.frame.midY)
            try synthesizedClick(at: center, button: right ? .right : .left, count: double ? 2 : 1)
            return "ok (synthesized \(double ? "double-" : "")\(right ? "right-" : "")click at element \(id) center=(\(Int(center.x)), \(Int(center.y))))"
        }
    )

    // MARK: - type_in_element

    static let typeInElement = MCPStdioServer.Tool(
        name: "type_in_element",
        title: "Focus an element and type text into it",
        description: """
        Focus an element by ID (clicking it first) and type the given
        text. For text fields, optionally clear existing content first.

        Args:
          - element_id (required): the numeric ID
          - text (required): text to type (Unicode-safe)
          - clear_first: bool, default false — selects all + delete before typing
        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "element_id": ["type": "integer"],
                "text": ["type": "string"],
                "clear_first": ["type": "boolean"]
            ],
            "required": ["element_id", "text"]
        ],
        invoke: { args in
            guard let id = args["element_id"] as? Int else {
                throw IndustrialError.badArgs("element_id required")
            }
            guard let text = args["text"] as? String else {
                throw IndustrialError.badArgs("text required")
            }
            guard let el = UISnapshotEngine.element(byID: id) else {
                throw IndustrialError.elementNotFound(id)
            }
            let clearFirst = (args["clear_first"] as? Bool) ?? false

            // Click to focus
            let center = CGPoint(x: el.frame.midX, y: el.frame.midY)
            try synthesizedClick(at: center, button: .left, count: 1)
            Thread.sleep(forTimeInterval: 0.10)

            if clearFirst {
                // Cmd+A then Delete
                try synthesizedKeyChord(["cmd", "a"])
                Thread.sleep(forTimeInterval: 0.05)
                try synthesizedKeyChord(["delete"])
                Thread.sleep(forTimeInterval: 0.05)
            }

            try synthesizedTypeText(text)
            return "ok (typed \(text.count) chars into element \(id))"
        }
    )

    // MARK: - scroll_element

    static let scrollElement = MCPStdioServer.Tool(
        name: "scroll_element",
        title: "Scroll wheel at the position of an element",
        description: """
        Send a scroll-wheel event at the center of the element. Useful
        for scrolling lists / canvases that aren't the main scroll
        container of the window.

        Args:
          - element_id (required)
          - dy: vertical scroll lines (positive = up). Default 0.
          - dx: horizontal scroll lines. Default 0.
        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "element_id": ["type": "integer"],
                "dy": ["type": "number"],
                "dx": ["type": "number"]
            ],
            "required": ["element_id"]
        ],
        invoke: { args in
            guard let id = args["element_id"] as? Int else {
                throw IndustrialError.badArgs("element_id required")
            }
            guard let el = UISnapshotEngine.element(byID: id) else {
                throw IndustrialError.elementNotFound(id)
            }
            let dy: CGFloat = (args["dy"] as? Double).map { CGFloat($0) } ?? 0
            let dx: CGFloat = (args["dx"] as? Double).map { CGFloat($0) } ?? 0
            try synthesizedScroll(at: CGPoint(x: el.frame.midX, y: el.frame.midY), dx: dx, dy: dy)
            return "ok"
        }
    )

    // MARK: - wait_for_change

    static let waitForChange = MCPStdioServer.Tool(
        name: "wait_for_change",
        title: "Wait for the UI to settle / change",
        description: """
        Block for up to `timeout_ms` (default 1500) milliseconds while
        the OS UI changes (e.g. after a click that opens a dialog).
        Returns the elapsed time in ms — useful for the agent to
        decide whether to immediately re-snapshot or give up.

        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "timeout_ms": ["type": "integer"]
            ]
        ],
        invoke: { args in
            let ms = (args["timeout_ms"] as? Int) ?? 1500
            let clamped = min(max(ms, 50), 10_000)
            Thread.sleep(forTimeInterval: TimeInterval(clamped) / 1000.0)
            return "ok (waited \(clamped)ms)"
        }
    )

    // MARK: - verify_state

    static let verifyState = MCPStdioServer.Tool(
        name: "verify_state",
        title: "Take a fresh snapshot and check whether a state holds",
        description: """
        Convenience verification step: take a fresh `take_ui_snapshot`
        and return what the new annotated screenshot path is, so the
        caller can ask `ask_doubao_vision` "Is X true in this image?".

        Args:
          - description: natural-language description of the desired
                         state, returned in the response so the caller
                         knows what to look for.
        """,
        inputSchema: [
            "type": "object",
            "properties": [
                "description": ["type": "string"]
            ],
            "required": ["description"]
        ],
        invoke: { args in
            let desc = (args["description"] as? String) ?? ""
            let snap = try UISnapshotEngine.captureSync()
            return """
            verify_request: \(desc)
            snapshot_id: \(snap.id)
            annotated_screenshot_path: \(snap.annotatedScreenshot.path)
            element_count: \(snap.elements.count)

            Now call `ask_doubao_vision` with this path and the
            verify_request as the question to judge.
            """
        }
    )

    // MARK: - shared synthesizers (mirror of legacy ComputerUseTools)

    private static func synthesizedClick(at point: CGPoint, button: ClickButton, count: Int) throws {
        guard let src = CGEventSource(stateID: .hidSystemState) else {
            throw IndustrialError.missingPermission("Input Monitoring permission missing.")
        }
        let (down, up, cgBtn) = button.cgTypes
        let n = max(1, min(count, 3))
        for i in 1...n {
            let d = CGEvent(mouseEventSource: src, mouseType: down, mouseCursorPosition: point, mouseButton: cgBtn)
            d?.setIntegerValueField(.mouseEventClickState, value: Int64(i))
            d?.post(tap: .cghidEventTap)
            let u = CGEvent(mouseEventSource: src, mouseType: up, mouseCursorPosition: point, mouseButton: cgBtn)
            u?.setIntegerValueField(.mouseEventClickState, value: Int64(i))
            u?.post(tap: .cghidEventTap)
            if i < n { Thread.sleep(forTimeInterval: 0.05) }
        }
    }

    private static func synthesizedTypeText(_ text: String) throws {
        guard let src = CGEventSource(stateID: .hidSystemState) else {
            throw IndustrialError.missingPermission("Input Monitoring permission missing.")
        }
        let utf16 = Array(text.utf16)
        var i = 0
        while i < utf16.count {
            let end = min(i + 16, utf16.count)
            let slice = Array(utf16[i..<end])
            let d = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true)
            d?.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: slice)
            d?.post(tap: .cghidEventTap)
            let u = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false)
            u?.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: slice)
            u?.post(tap: .cghidEventTap)
            i = end
            Thread.sleep(forTimeInterval: 0.005)
        }
    }

    private static func synthesizedScroll(at point: CGPoint, dx: CGFloat, dy: CGFloat) throws {
        guard let src = CGEventSource(stateID: .hidSystemState) else {
            throw IndustrialError.missingPermission("Input Monitoring permission missing.")
        }
        // Move cursor first so scroll lands on the right view
        let move = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: point, mouseButton: .left)
        move?.post(tap: .cghidEventTap)

        let scroll = CGEvent(scrollWheelEvent2Source: src, units: .line, wheelCount: 2, wheel1: Int32(clamping: Int(dy)), wheel2: Int32(clamping: Int(dx)), wheel3: 0)
        scroll?.post(tap: .cghidEventTap)
    }

    private static func synthesizedKeyChord(_ keys: [String]) throws {
        guard let src = CGEventSource(stateID: .hidSystemState) else {
            throw IndustrialError.missingPermission("Input Monitoring permission missing.")
        }
        var flags: CGEventFlags = []
        var keyCode: CGKeyCode? = nil
        for raw in keys {
            let k = raw.lowercased()
            switch k {
            case "cmd", "command":     flags.insert(.maskCommand)
            case "shift":              flags.insert(.maskShift)
            case "opt", "alt":         flags.insert(.maskAlternate)
            case "ctrl", "control":    flags.insert(.maskControl)
            default:
                keyCode = virtualKey(for: k)
            }
        }
        guard let kc = keyCode else { throw IndustrialError.badArgs("unknown key chord: \(keys)") }
        let d = CGEvent(keyboardEventSource: src, virtualKey: kc, keyDown: true)
        d?.flags = flags
        d?.post(tap: .cghidEventTap)
        let u = CGEvent(keyboardEventSource: src, virtualKey: kc, keyDown: false)
        u?.flags = flags
        u?.post(tap: .cghidEventTap)
    }

    private static func virtualKey(for name: String) -> CGKeyCode? {
        let map: [String: CGKeyCode] = [
            "a": 0x00, "delete": 0x33, "backspace": 0x33, "return": 0x24, "enter": 0x4C,
            "tab": 0x30, "space": 0x31, "esc": 0x35, "escape": 0x35
        ]
        return map[name]
    }

    private enum ClickButton {
        case left, right, middle
        var cgTypes: (CGEventType, CGEventType, CGMouseButton) {
            switch self {
            case .left:   return (.leftMouseDown, .leftMouseUp, .left)
            case .right:  return (.rightMouseDown, .rightMouseUp, .right)
            case .middle: return (.otherMouseDown, .otherMouseUp, .center)
            }
        }
    }

    enum IndustrialError: LocalizedError {
        case badArgs(String)
        case missingPermission(String)
        case elementNotFound(Int)

        var errorDescription: String? {
            switch self {
            case .badArgs(let s): return "bad arguments: \(s)"
            case .missingPermission(let s): return s
            case .elementNotFound(let id): return "no element with id=\(id) in latest snapshot — call take_ui_snapshot first"
            }
        }
    }
}
