import Cocoa
import ApplicationServices

/// What AX hands us. Everything optional except the timing/identity tier —
/// most apps don't expose every attribute. Caller decides what to keep.
struct AXEvent {
    let timestamp: Date
    let eventType: String
    let pid: pid_t
    let appName: String
    let bundleId: String

    // Window identity
    let windowTitle: String
    let windowFrame: CGRect?
    let isMinimized: Bool?
    let isFullscreen: Bool?
    let isFrontmost: Bool?
    let isHidden: Bool?

    // Focused element
    let focusedRole: String?
    let focusedSubrole: String?
    let focusedValue: String?
    let charCount: Int?           // total characters in the focused doc/textarea
    let cursorLine: Int?          // 1-based line number of insertion point
    let selectedText: String?
    let selectionRange: NSRange?
    let visibleRange: NSRange?    // window of characters currently on screen — reading position
    let placeholderText: String?  // kAXPlaceholderValue ("What's happening?", "Search…")
    let helpText: String?         // kAXHelp tooltip text — semantic hint

    // Document / URL — preferred over title-regex
    let url: String?              // browser kAXURL or extracted
    let documentPath: String?     // kAXDocument

    // Web area — structured text instead of OCR (Safari/Chrome/Electron)
    let webText: String?

    // Open windows in this app (titles only, capped). Helps detect "Slack has 3 windows".
    let appWindowTitles: [String]

    // Whole-window structural snapshot (tabs, breadcrumbs, side-nav items).
    // Compressed to a small ` · `-joined string. Strictly capped.
    let windowStructure: String?

    // Activity meter — populated by EventDispatcher, not by the watcher itself.
    // Kept here so the consumer downstream gets a single bag of fields.
    var typingRatePerMin: Int? = nil
    var focusSwitchRatePerMin: Int? = nil
    var selectionRatePerMin: Int? = nil
}

final class AXWatcher {
    private var observers: [pid_t: AXObserver] = [:]
    private let lock = NSLock()
    private var workspaceObservers: [NSObjectProtocol] = []
    var onEvent: ((AXEvent) -> Void)?
    var onAttachStateChange: ((Bool) -> Void)?

    private static let blocklistedBundles: Set<String> = [
        "com.apple.keychainaccess",
        "com.1password.1password",
        "com.lastpass.LastPass",
        "com.tencent.xinWeChat",
        "com.tencent.qq",
        "com.tencent.QQMusicMac",
        "com.apple.MobileSMS",
        "com.apple.iChat",
        "com.tinyspeck.slackmacgap",
        "com.hnc.Discord",
        "com.skype.skype",
        "us.zoom.xos",
        "ru.keepcoder.Telegram",
        "com.apple.mail",
        "com.microsoft.Outlook"
    ]

    /// All notifications we register on every observed app.
    /// Order matters only insofar as we want the cheap ones first.
    private static let notifications: [String] = [
        kAXFocusedWindowChangedNotification,
        kAXTitleChangedNotification,
        kAXApplicationActivatedNotification,
        kAXApplicationDeactivatedNotification,
        kAXApplicationHiddenNotification,
        kAXApplicationShownNotification,
        kAXFocusedUIElementChangedNotification,
        kAXSelectedTextChangedNotification,
        kAXValueChangedNotification,
        kAXMainWindowChangedNotification,
        kAXWindowMovedNotification,
        kAXWindowResizedNotification,
        kAXWindowMiniaturizedNotification,
        kAXWindowDeminiaturizedNotification,
        kAXMenuItemSelectedNotification,
        kAXAnnouncementRequestedNotification
    ]

    private var retryTimer: DispatchSourceTimer?
    private var attached: Bool = false
    /// (bundle, window-title) → last heavy-extraction time. Heavy extraction =
    /// AXWebArea recursion + window-structure walk. We skip them if the same
    /// key fired heavy < 2s ago — at 15 events/s that saves >90% of IPC.
    private var heavyLastRun: [String: Date] = [:]
    private let heavyLock = NSLock()
    private let heavyMinGap: TimeInterval = 2.0

    fileprivate func shouldDoHeavyExtraction(bundleId: String, windowTitle: String) -> Bool {
        let key = "\(bundleId)|\(windowTitle)"
        let now = Date()
        heavyLock.lock(); defer { heavyLock.unlock() }
        if let last = heavyLastRun[key], now.timeIntervalSince(last) < heavyMinGap {
            return false
        }
        heavyLastRun[key] = now
        if heavyLastRun.count > 200 {
            let cutoff = now.addingTimeInterval(-30)
            heavyLastRun = heavyLastRun.filter { $0.value >= cutoff }
        }
        return true
    }

    func start() {
        if attemptAttach() { return }
        // AX not granted yet — poll every 3s. When the user grants it in
        // System Settings, we attach without needing a relaunch.
        Log.e(Log.capture, "AX not trusted on launch; will retry every 3s")
        let t = DispatchSource.makeTimerSource(queue: DispatchQueue.main)
        t.schedule(deadline: .now() + 3, repeating: 3)
        t.setEventHandler { [weak self] in
            guard let self else { return }
            if self.attemptAttach() {
                self.retryTimer?.cancel()
                self.retryTimer = nil
            }
        }
        t.resume()
        retryTimer = t
    }

    @discardableResult
    private func attemptAttach() -> Bool {
        let trusted = AXIsProcessTrustedWithOptions([
            kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: false
        ] as CFDictionary)
        if !trusted { return false }
        if attached { return true }
        observeAllRunning()
        installWorkspaceObservers()
        attached = true
        Log.i(Log.capture, "AXWatcher attached (rich mode, \(Self.notifications.count) notifications, \(observers.count) apps)")
        DispatchQueue.main.async { [weak self] in
            self?.onAttachStateChange?(true)
        }
        return true
    }

    func stop() {
        retryTimer?.cancel()
        retryTimer = nil
        for (pid, _) in observers {
            removeObserver(for: pid)
        }
        for token in workspaceObservers {
            NSWorkspace.shared.notificationCenter.removeObserver(token)
        }
        workspaceObservers.removeAll()
        attached = false
    }

    private func observeAllRunning() {
        for app in NSWorkspace.shared.runningApplications {
            guard app.activationPolicy == .regular, !app.isHidden else { continue }
            addObserver(for: app)
        }
    }

    private func installWorkspaceObservers() {
        let nc = NSWorkspace.shared.notificationCenter
        let launch = nc.addObserver(forName: NSWorkspace.didLaunchApplicationNotification, object: nil, queue: .main) { [weak self] note in
            guard let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication else { return }
            guard app.activationPolicy == .regular else { return }
            self?.addObserver(for: app)
        }
        let term = nc.addObserver(forName: NSWorkspace.didTerminateApplicationNotification, object: nil, queue: .main) { [weak self] note in
            guard let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication else { return }
            self?.removeObserver(for: app.processIdentifier)
        }
        workspaceObservers = [launch, term]
    }

    private func addObserver(for app: NSRunningApplication) {
        let pid = app.processIdentifier
        let bundleId = app.bundleIdentifier ?? ""
        if Self.blocklistedBundles.contains(bundleId) { return }
        // Don't observe ourselves — our SwiftUI windows have lazy AX nodes
        // that crash when accessed off the main thread (see runAXExtraction).
        if pid == ProcessInfo.processInfo.processIdentifier { return }
        lock.lock(); defer { lock.unlock() }
        if observers[pid] != nil { return }

        let appElement = AXUIElementCreateApplication(pid)
        var observer: AXObserver?
        let err = AXObserverCreate(pid, axCallback, &observer)
        guard err == .success, let obs = observer else { return }

        let ctx = AppContext(pid: pid, name: app.localizedName ?? "Unknown", bundleId: bundleId, watcher: self)
        let ctxPtr = Unmanaged.passRetained(ctx).toOpaque()

        for n in Self.notifications {
            // Some apps don't support every notification — ignore failures.
            AXObserverAddNotification(obs, appElement, n as CFString, ctxPtr)
        }
        CFRunLoopAddSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(obs), .defaultMode)
        observers[pid] = obs
    }

    private func removeObserver(for pid: pid_t) {
        lock.lock(); defer { lock.unlock() }
        guard let obs = observers.removeValue(forKey: pid) else { return }
        CFRunLoopRemoveSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(obs), .defaultMode)
    }

    fileprivate func emit(_ event: AXEvent) {
        DispatchQueue.main.async { [weak self] in
            self?.onEvent?(event)
        }
    }
}

private final class AppContext {
    let pid: pid_t
    let name: String
    let bundleId: String
    weak var watcher: AXWatcher?
    init(pid: pid_t, name: String, bundleId: String, watcher: AXWatcher) {
        self.pid = pid; self.name = name; self.bundleId = bundleId; self.watcher = watcher
    }
}

// MARK: - AX read helpers

private func axCopy(_ el: AXUIElement, _ attr: String) -> CFTypeRef? {
    var ref: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(el, attr as CFString, &ref)
    return err == .success ? ref : nil
}

private func axString(_ el: AXUIElement, _ attr: String) -> String? {
    return axCopy(el, attr) as? String
}

private func axBool(_ el: AXUIElement, _ attr: String) -> Bool? {
    // AX returns CFBoolean for boolean attrs. `as? Bool` works through the
    // NSNumber bridge sometimes but fails silently on CF objects, which is
    // exactly what we hit on `kAXFrontmost` / `kAXHidden` / `kAXMinimized`.
    // Go through CFBooleanGetValue for correctness.
    guard let raw = axCopy(el, attr) else { return nil }
    if CFGetTypeID(raw) == CFBooleanGetTypeID() {
        return CFBooleanGetValue((raw as! CFBoolean))
    }
    if let n = raw as? NSNumber { return n.boolValue }
    if let b = raw as? Bool { return b }
    return nil
}

private func axInt(_ el: AXUIElement, _ attr: String) -> Int? {
    guard let raw = axCopy(el, attr) else { return nil }
    if let n = raw as? NSNumber { return n.intValue }
    if CFGetTypeID(raw) == CFNumberGetTypeID() {
        var n: Int = 0
        CFNumberGetValue((raw as! CFNumber), .longType, &n)
        return n
    }
    return nil
}

private func axElement(_ el: AXUIElement, _ attr: String) -> AXUIElement? {
    guard let raw = axCopy(el, attr) else { return nil }
    // CFGetTypeID equality is the only safe way to test AXUIElement.
    if CFGetTypeID(raw) == AXUIElementGetTypeID() {
        return (raw as! AXUIElement)
    }
    return nil
}

private func axChildren(_ el: AXUIElement, _ attr: String = kAXChildrenAttribute as String) -> [AXUIElement] {
    guard let raw = axCopy(el, attr) else { return [] }
    if let arr = raw as? [AXUIElement] { return arr }
    // Sometimes returned as CFArray of CFTypeRef
    if CFGetTypeID(raw) == CFArrayGetTypeID() {
        let cfArr = raw as! CFArray
        var out: [AXUIElement] = []
        let count = CFArrayGetCount(cfArr)
        for i in 0..<count {
            if let p = CFArrayGetValueAtIndex(cfArr, i) {
                let item = unsafeBitCast(p, to: CFTypeRef.self)
                if CFGetTypeID(item) == AXUIElementGetTypeID() {
                    out.append(item as! AXUIElement)
                }
            }
        }
        return out
    }
    return []
}

private func axRange(_ el: AXUIElement, _ attr: String) -> NSRange? {
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, attr as CFString, &ref) == .success, let val = ref else { return nil }
    if CFGetTypeID(val) == AXValueGetTypeID() {
        let axVal = val as! AXValue
        var range = CFRange(location: 0, length: 0)
        if AXValueGetValue(axVal, .cfRange, &range) {
            return NSRange(location: range.location, length: range.length)
        }
    }
    return nil
}

private func axRect(_ el: AXUIElement) -> CGRect? {
    var pos = CGPoint.zero
    var size = CGSize.zero
    var posRef: CFTypeRef?
    var sizeRef: CFTypeRef?
    if AXUIElementCopyAttributeValue(el, kAXPositionAttribute as CFString, &posRef) != .success { return nil }
    if AXUIElementCopyAttributeValue(el, kAXSizeAttribute as CFString, &sizeRef) != .success { return nil }
    guard let posVal = posRef, CFGetTypeID(posVal) == AXValueGetTypeID() else { return nil }
    guard let sizeVal = sizeRef, CFGetTypeID(sizeVal) == AXValueGetTypeID() else { return nil }
    if !AXValueGetValue(posVal as! AXValue, .cgPoint, &pos) { return nil }
    if !AXValueGetValue(sizeVal as! AXValue, .cgSize, &size) { return nil }
    return CGRect(origin: pos, size: size)
}

/// Total character count of the focused doc/textarea.
/// Native NSTextView exposes kAXNumberOfCharacters; Chrome/Electron don't.
/// Fall back to len(value).
private func charCount(of el: AXUIElement) -> Int? {
    if let n = axInt(el, kAXNumberOfCharactersAttribute as String) { return n }
    if let v = axString(el, kAXValueAttribute as String) { return v.count }
    return nil
}

/// Get the 1-based line number of the insertion point.
/// Three-tier strategy:
///   1. AXLineForIndex parameterized attribute (native NSTextView only)
///   2. selection.location into focused value, count \n's
///   3. no selection? Treat the cursor as at end-of-value, return total lines.
private func cursorLine(of el: AXUIElement) -> Int? {
    let value = axString(el, kAXValueAttribute as String)
    let range = axRange(el, kAXSelectedTextRangeAttribute as String)

    // Tier 1: parameterized attribute (only works on native AX text views).
    if let r = range {
        var ref: CFTypeRef?
        var cfRange = CFRange(location: r.location, length: 0)
        if let axVal = AXValueCreate(.cfRange, &cfRange) {
            let err = AXUIElementCopyParameterizedAttributeValue(
                el,
                kAXLineForIndexParameterizedAttribute as CFString,
                axVal,
                &ref
            )
            if err == .success {
                if let n = ref as? Int { return n + 1 }
                if let n = (ref as? NSNumber)?.intValue { return n + 1 }
            }
        }
    }

    // Tier 2 / 3: count newlines in the value (up to selection.location, or
    // end-of-value if there's no selection range).
    guard let raw = value, !raw.isEmpty else { return nil }
    let loc: Int = {
        if let r = range { return min(r.location, raw.count) }
        return raw.count // cursor effectively at end if no selection range
    }()
    if loc <= 0 { return 1 }
    let prefix = raw.prefix(loc)
    let lines = prefix.split(separator: "\n", omittingEmptySubsequences: false).count
    return max(1, lines)
}

/// Best-effort URL: try kAXURL on browsers, fall back to title regex.
private func extractURL(window: AXUIElement?, fallbackTitle: String) -> String? {
    if let win = window, let raw = axCopy(win, kAXURLAttribute as String) {
        if let url = raw as? URL { return url.absoluteString }
        if let s = raw as? String { return s }
        if let n = raw as? NSURL { return n.absoluteString }
    }
    return regexURL(in: fallbackTitle)
}

private func regexURL(in text: String) -> String? {
    let pattern = "https?://[\\w\\-./?%&=#:+~]+"
    guard let regex = try? NSRegularExpression(pattern: pattern) else { return nil }
    let range = NSRange(location: 0, length: text.utf16.count)
    if let match = regex.firstMatch(in: text, options: [], range: range),
       let r = Range(match.range, in: text) {
        return String(text[r])
    }
    return nil
}

/// Recursive find of the first AXWebArea under this element.
///
/// CAREFUL: this is invoked from axCallback which runs on the MAIN THREAD
/// (AXObserver attaches its source to the main runloop). Each
/// AXUIElementCopyAttributeValue is a synchronous mach_msg round-trip,
/// 1-3ms each — recursive scans add up to whole-second freezes that lock
/// up the UI. Budget is intentionally tight; 60 mach calls × ~2ms ≈ 120ms
/// worst-case which is the most we tolerate per AX event.
///
/// To exhaust this budget on a real browser tree we'd need to NOT find
/// AXWebArea — and in Chrome/Safari it's typically reachable within 4-5
/// levels via the focused-window subtree.
private func findWebArea(in el: AXUIElement, depth: Int = 0, maxDepth: Int = 5, budget: inout Int) -> AXUIElement? {
    if depth > maxDepth || budget <= 0 { return nil }
    budget -= 1
    if axString(el, kAXRoleAttribute as String) == "AXWebArea" { return el }
    for child in axChildren(el).prefix(8) {
        if let found = findWebArea(in: child, depth: depth + 1, maxDepth: maxDepth, budget: &budget) {
            return found
        }
    }
    return nil
}

/// Walk the focused window's AX tree (NOT into web area; that's handled
/// separately) and pull structural labels: tabs, sidebar items, breadcrumbs,
/// open files, segmented-control items. This is the "skeleton" of what the
/// user sees that isn't part of the document content itself.
///
/// Strictly capped at ~600 nodes / depth 8 / 1.5 KB output.
private func extractWindowStructure(from window: AXUIElement) -> String? {
    // Roles whose title/description tells us "what's on the chrome of this app":
    // tab strips, sidebars, breadcrumbs, toolbars, segmented controls.
    let structuralRoles: Set<String> = [
        "AXTab", "AXTabGroup",
        "AXOutlineRow", "AXRow",
        "AXMenuButton", "AXPopUpButton",
        "AXBreadcrumb",
        "AXSegmentedControl", "AXRadioButton",
        "AXCheckBox",
        "AXDisclosureTriangle"
    ]

    var pieces: [String] = []
    var seen = Set<String>()
    var visited = 0
    var stack: [(AXUIElement, Int)] = [(window, 0)]
    // Reduced from 8/600/40 to 5/120/12 — extractWindowStructure runs on
    // main thread; 600 mach_msg traps at ~2ms each = ~1.2s freeze. Cap
    // total work to ~150 trap budget = ~300ms worst case.
    let maxDepth = 5
    let maxNodes = 120

    while let (el, depth) = stack.popLast(), visited < maxNodes {
        visited += 1
        if depth > maxDepth { continue }

        let role = axString(el, kAXRoleAttribute as String) ?? ""

        // Don't dive INTO web areas — those have their own extractor.
        if role == "AXWebArea" { continue }

        if structuralRoles.contains(role) {
            // Prefer title, then description, then value.
            let title = axString(el, kAXTitleAttribute as String)
                ?? axString(el, kAXDescriptionAttribute as String)
                ?? axString(el, kAXValueAttribute as String)
            if let t = title?.trimmingCharacters(in: .whitespacesAndNewlines), !t.isEmpty, t.count < 80 {
                let stamped = "[\(roleShortName(role))] \(t)"
                if !seen.contains(stamped) {
                    seen.insert(stamped)
                    pieces.append(stamped)
                }
            }
        }

        // Push children — capped per node.
        let children = axChildren(el)
        for c in children.prefix(12) { stack.append((c, depth + 1)) }
    }
    if pieces.isEmpty { return nil }
    let joined = pieces.prefix(30).joined(separator: " · ")
    return String(joined.prefix(1500))
}

private func roleShortName(_ role: String) -> String {
    switch role {
    case "AXTab", "AXTabGroup": return "tab"
    case "AXOutlineRow", "AXRow": return "row"
    case "AXMenuButton", "AXPopUpButton": return "menu"
    case "AXBreadcrumb": return "crumb"
    case "AXSegmentedControl", "AXRadioButton": return "seg"
    case "AXCheckBox": return "chk"
    case "AXDisclosureTriangle": return "▸"
    default: return role.replacingOccurrences(of: "AX", with: "").lowercased()
    }
}

/// Pull static text from a web area, capped. Returns nil if web area absent.
///
/// Budget tightened: see `findWebArea` doc — this runs on main thread, so
/// we cap mach_msg traffic aggressively. Better to occasionally miss webText
/// than to freeze the UI for 1+ seconds.
private func extractWebText(from root: AXUIElement, maxNodes: Int = 60, maxChars: Int = 1200) -> String? {
    var budget = 60
    guard let area = findWebArea(in: root, budget: &budget) else { return nil }
    var visited = 0
    var pieces: [String] = []
    var seen = Set<String>()
    var stack: [AXUIElement] = [area]
    while let el = stack.popLast(), visited < maxNodes {
        visited += 1
        if let role = axString(el, kAXRoleAttribute as String) {
            switch role {
            case "AXStaticText", "AXHeading":
                if let v = axString(el, kAXValueAttribute as String), !v.isEmpty {
                    let trimmed = v.trimmingCharacters(in: .whitespacesAndNewlines)
                    if !trimmed.isEmpty, !seen.contains(trimmed) {
                        seen.insert(trimmed)
                        pieces.append(trimmed)
                    }
                }
            case "AXLink", "AXButton":
                if let title = axString(el, kAXTitleAttribute as String), !title.isEmpty {
                    if !seen.contains(title) {
                        seen.insert(title)
                        pieces.append(title)
                    }
                }
            case "AXImage":
                // Alt text / accessibility description carries semantic content
                if let desc = axString(el, kAXDescriptionAttribute as String), !desc.isEmpty {
                    if !seen.contains(desc) {
                        seen.insert(desc)
                        pieces.append("[img] \(desc)")
                    }
                }
            default:
                break
            }
        }
        let children = axChildren(el)
        for c in children.prefix(50) { stack.append(c) }
    }
    if pieces.isEmpty { return nil }
    let joined = pieces.joined(separator: " · ")
    return String(joined.prefix(maxChars))
}

// MARK: - The callback

/// Background queue used to do AX extraction OFF the main thread.
///
/// Why this matters: `AXObserver` callbacks fire on whatever runloop the
/// observer's source is attached to — in our case the main runloop. Doing
/// any non-trivial AX work inline here freezes the UI because each
/// `AXUIElementCopyAttributeValue` is a synchronous `mach_msg` round-trip.
///
/// AXUIElement is a CFType; it's safe to retain and use from another
/// thread as long as we don't mutate the observer registration itself.
private let axExtractionQueue = DispatchQueue(label: "ai.proactive.focusguardian.ax",
                                               qos: .utility,
                                               attributes: .concurrent)

private func axCallback(_ observer: AXObserver, _ element: AXUIElement, _ notification: CFString, _ refcon: UnsafeMutableRawPointer?) {
    guard let refcon = refcon else { return }
    // Hop OFF the main thread immediately. We retain AXUIElement / AppContext
    // explicitly so they outlive the synchronous callback return.
    let ctx = Unmanaged<AppContext>.fromOpaque(refcon).takeUnretainedValue()
    let elementRef = element
    let notificationCopy = notification as String
    axExtractionQueue.async {
        runAXExtraction(ctx: ctx, element: elementRef, notification: notificationCopy)
    }
}

private func runAXExtraction(ctx: AppContext, element: AXUIElement, notification: String) {
    guard let watcher = ctx.watcher else { return }

    // Never query our own SwiftUI AX tree. SwiftUI's `AccessibilityNode`
    // contents are lazy-resolved on the main thread; calling
    // `AXUIElementCopyAttributeValue` on them from this background
    // utility queue races against SwiftUI's reference counting and
    // crashes with `swift_deallocClassInstance` fatalError. Easiest
    // fix: just skip self.
    if ctx.pid == ProcessInfo.processInfo.processIdentifier {
        return
    }

    let appElement = AXUIElementCreateApplication(ctx.pid)

    // App-level signals
    let notifStr = notification
    let isFrontmost = axBool(appElement, kAXFrontmostAttribute as String)
    let isHidden = axBool(appElement, kAXHiddenAttribute as String)

    // Focused window
    let focusedWindow = axElement(appElement, kAXFocusedWindowAttribute as String)
    var windowTitle = ""
    var windowFrame: CGRect? = nil
    var isMinimized: Bool? = nil
    var isFullscreen: Bool? = nil
    if let win = focusedWindow {
        windowTitle = axString(win, kAXTitleAttribute as String) ?? ""
        windowFrame = axRect(win)
        isMinimized = axBool(win, kAXMinimizedAttribute as String)
        isFullscreen = axBool(win, "AXFullScreen")
    }

    // URL / document path
    let url = extractURL(window: focusedWindow, fallbackTitle: windowTitle)
    var documentPath: String? = nil
    if let win = focusedWindow {
        if let raw = axCopy(win, kAXDocumentAttribute as String) {
            if let s = raw as? String { documentPath = s }
            else if let u = raw as? URL { documentPath = u.path }
        }
    }

    // Focused element + text-y attributes.
    // Two ways to get the source element:
    //   (a) `element` — the AX element that triggered THIS notification (always
    //       valid for value/selection events even if the app isn't frontmost)
    //   (b) `kAXFocusedUIElement` on the app — only meaningful when app is fg
    // Prefer (a) for typing/selection notifications, fall back to (b) so we
    // still know "what's focused" on app-level events.
    var focusedRole: String? = nil
    var focusedSubrole: String? = nil
    var focusedValue: String? = nil
    var charCountVal: Int? = nil
    var cursorLineVal: Int? = nil
    var selectedText: String? = nil
    var selectionRange: NSRange? = nil
    var visibleRange: NSRange? = nil

    let elementSourcedNotifs = Set([
        kAXValueChangedNotification,
        kAXSelectedTextChangedNotification,
        kAXFocusedUIElementChangedNotification,
        kAXTitleChangedNotification
    ])
    let useTriggerElement = elementSourcedNotifs.contains(notifStr)
    let candidate: AXUIElement? = useTriggerElement
        ? element
        : axElement(appElement, kAXFocusedUIElementAttribute as String)

    var placeholderText: String? = nil
    var helpText: String? = nil

    if let fel = candidate {
        focusedRole = axString(fel, kAXRoleAttribute as String)
        focusedSubrole = axString(fel, kAXSubroleAttribute as String)
        // Redact secure fields aggressively — never store password values.
        if focusedRole == "AXTextField" && focusedSubrole == "AXSecureTextField" {
            focusedValue = "[REDACTED]"
        } else {
            let raw = axString(fel, kAXValueAttribute as String) ?? ""
            focusedValue = String(raw.prefix(500))
            charCountVal = charCount(of: fel)
            cursorLineVal = cursorLine(of: fel)
            if let sel = axString(fel, kAXSelectedTextAttribute as String), !sel.isEmpty {
                selectedText = String(sel.prefix(300))
            }
            selectionRange = axRange(fel, kAXSelectedTextRangeAttribute as String)
            visibleRange = axRange(fel, kAXVisibleCharacterRangeAttribute as String)
        }
        // Placeholder ("What's happening?", "Search…") — works on most NSTextFields,
        // Twitter / Slack web inputs, etc. Critical semantic hint.
        if let p = axString(fel, "AXPlaceholderValue"), !p.isEmpty {
            placeholderText = String(p.prefix(120))
        }
        // Tooltip / help — buttons often have this even when title is just "+"
        if let h = axString(fel, kAXHelpAttribute as String), !h.isEmpty {
            helpText = String(h.prefix(120))
        }
    }

    // Web area extraction — gated by throttle (≥2s per bundle+title) so we
    // don't redo the recursion on every Title flicker.
    var webText: String? = nil
    let isBrowserish = ctx.bundleId.hasPrefix("com.google.Chrome")
        || ctx.bundleId.hasPrefix("com.apple.Safari")
        || ctx.bundleId.hasPrefix("company.thebrowser.Browser")
        || ctx.bundleId.hasPrefix("org.mozilla.firefox")
        || ctx.bundleId.hasPrefix("com.microsoft.edgemac")
        || ctx.bundleId.contains("electron")
    let webEligible = ctx.bundleId != Bundle.main.bundleIdentifier
        && !notifStr.contains("WindowMoved")
        && !notifStr.contains("WindowResized")
    let doHeavy = webEligible && watcher.shouldDoHeavyExtraction(bundleId: ctx.bundleId, windowTitle: windowTitle)
    if doHeavy {
        if let win = focusedWindow, let txt = extractWebText(from: win), !txt.isEmpty {
            webText = txt
        } else if let txt = extractWebText(from: appElement), !txt.isEmpty {
            webText = txt
        }
        if isBrowserish && webText == nil {
            Log.i(Log.capture, "web miss: \(ctx.name) [\(ctx.bundleId)] notif=\(notifStr) — no AXWebArea found in tree")
        }
    }

    // App's window list (titles only)
    var titles: [String] = []
    if let raw = axCopy(appElement, kAXWindowsAttribute as String), let arr = raw as? [AXUIElement] {
        for w in arr.prefix(8) {
            if let t = axString(w, kAXTitleAttribute as String), !t.isEmpty {
                titles.append(String(t.prefix(120)))
            }
        }
    }

    // Window-level structural snapshot: tabs, sidebar, breadcrumbs, segments.
    // Only on real navigation events (not every Title flicker), and gated by
    // the same heavy-extraction throttle.
    let isStructuralEvent =
        notifStr.contains("FocusedWindow") ||
        notifStr.contains("ApplicationActivated") ||
        notifStr.contains("MainWindow")
    var windowStructure: String? = nil
    if isStructuralEvent, doHeavy, ctx.bundleId != Bundle.main.bundleIdentifier, let win = focusedWindow {
        windowStructure = extractWindowStructure(from: win)
    }

    let event = AXEvent(
        timestamp: Date(),
        eventType: notifStr,
        pid: ctx.pid,
        appName: ctx.name,
        bundleId: ctx.bundleId,
        windowTitle: windowTitle,
        windowFrame: windowFrame,
        isMinimized: isMinimized,
        isFullscreen: isFullscreen,
        isFrontmost: isFrontmost,
        isHidden: isHidden,
        focusedRole: focusedRole,
        focusedSubrole: focusedSubrole,
        focusedValue: focusedValue,
        charCount: charCountVal,
        cursorLine: cursorLineVal,
        selectedText: selectedText,
        selectionRange: selectionRange,
        visibleRange: visibleRange,
        placeholderText: placeholderText,
        helpText: helpText,
        url: url,
        documentPath: documentPath,
        webText: webText,
        appWindowTitles: titles,
        windowStructure: windowStructure
    )
    watcher.emit(event)
}
