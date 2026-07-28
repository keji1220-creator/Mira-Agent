import Cocoa
import ApplicationServices

/// Watches where the mouse is hovering. When the cursor stays still for
/// ≥ 500ms (dwell), queries the AX element under the cursor — gives the
/// agent visibility into "user is reading X" / "user hovering link Y" /
/// "mouse hovers Twitter timeline while keyboard focus is in Cursor".
///
/// Uses AX permission (already granted) — no new entitlement.
final class MouseGazeWatcher {
    private var timer: DispatchSourceTimer?
    private var lastPos: NSPoint = .zero
    private var lastMoveAt: Date = Date()
    private var lastDwellEmitAt: Date = .distantPast
    private var lastDwellKey: String = ""

    /// Fires every dwell with the AX node under cursor (when meaningful).
    var onDwell: ((MouseDwell) -> Void)?

    struct MouseDwell {
        let timestamp: Date
        let position: NSPoint
        let dwellMs: Int
        let role: String?
        let value: String?
        let title: String?
        let url: String?
        let app: String?
        let bundleId: String?
    }

    private static let systemWide = AXUIElementCreateSystemWide()

    func start() {
        timer?.cancel()
        let t = DispatchSource.makeTimerSource(queue: DispatchQueue.main)
        t.schedule(deadline: .now() + 0.2, repeating: 0.2)
        t.setEventHandler { [weak self] in self?.tick() }
        t.resume()
        timer = t
    }

    func stop() {
        timer?.cancel()
        timer = nil
    }

    private func tick() {
        let p = NSEvent.mouseLocation
        if abs(p.x - lastPos.x) > 3 || abs(p.y - lastPos.y) > 3 {
            lastPos = p
            lastMoveAt = Date()
            return
        }
        let stillFor = Date().timeIntervalSince(lastMoveAt)
        guard stillFor >= 0.5 else { return }                 // dwell threshold

        // Don't emit more than once every 1.2s for the same element
        guard Date().timeIntervalSince(lastDwellEmitAt) >= 1.2 else { return }

        guard let el = elementAtPosition(p) else { return }
        let role = axStr(el, kAXRoleAttribute as String)
        let value = axStr(el, kAXValueAttribute as String)
        let title = axStr(el, kAXTitleAttribute as String)
        let url = axStr(el, "AXURL")
            ?? axStr(el, kAXURLAttribute as String)
        let appName = NSWorkspace.shared.frontmostApplication?.localizedName
        let bundleId = NSWorkspace.shared.frontmostApplication?.bundleIdentifier

        let key = "\(role ?? "")|\(value ?? "")|\(title ?? "")"
        if key == lastDwellKey { return }                       // same target

        // Skip uninteresting roles — root window / unknown / generic group
        let interesting: Set<String> = [
            "AXLink", "AXButton", "AXMenuItem", "AXStaticText", "AXHeading",
            "AXTextField", "AXTextArea", "AXTab", "AXImage", "AXOutlineRow",
            "AXRow", "AXCheckBox", "AXMenuButton", "AXPopUpButton"
        ]
        guard let r = role, interesting.contains(r) else { return }

        // Skip empty payloads
        if (value?.isEmpty ?? true) && (title?.isEmpty ?? true) && (url?.isEmpty ?? true) {
            return
        }

        lastDwellKey = key
        lastDwellEmitAt = Date()
        let evt = MouseDwell(
            timestamp: Date(),
            position: p,
            dwellMs: Int(stillFor * 1000),
            role: role,
            value: value.map { String($0.prefix(200)) },
            title: title.map { String($0.prefix(200)) },
            url: url.map { String($0.prefix(300)) },
            app: appName,
            bundleId: bundleId
        )
        onDwell?(evt)
    }

    private func elementAtPosition(_ p: NSPoint) -> AXUIElement? {
        // macOS AX coordinates: top-left origin. NSEvent.mouseLocation is
        // bottom-left. Convert.
        guard let mainScreen = NSScreen.screens.first else { return nil }
        let h = mainScreen.frame.height
        let axX = Float(p.x)
        let axY = Float(h - p.y)

        var ref: AXUIElement?
        let err = AXUIElementCopyElementAtPosition(Self.systemWide, axX, axY, &ref)
        if err == .success { return ref }
        return nil
    }

    private func axStr(_ el: AXUIElement, _ attr: String) -> String? {
        var ref: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(el, attr as CFString, &ref)
        guard err == .success, let v = ref else { return nil }
        if let s = v as? String { return s }
        if let u = v as? URL { return u.absoluteString }
        return nil
    }
}
