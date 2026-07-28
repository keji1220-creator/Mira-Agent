import Cocoa
import ApplicationServices
import ScreenCaptureKit
import EventKit
import AVFoundation
import Speech
import CoreLocation

enum Permissions {
    static func accessibilityGranted() -> Bool {
        let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: false] as CFDictionary
        return AXIsProcessTrustedWithOptions(opts)
    }

    /// Cached result of the most recent SC probe. Initially false; once
    /// `probeScreenRecording` runs to completion, this reflects reality.
    nonisolated(unsafe) static var cachedScreenRecording: Bool = false

    /// Have we ever called SCShareableContent in this process? Until we do,
    /// CGPreflightScreenCaptureAccess can't tell the truth on a fresh launch.
    /// After we have, preflight is reliable and we should stop probing — every
    /// SC call when permission is missing pops a system prompt.
    nonisolated(unsafe) private static var hasProbedOnce: Bool = false

    /// Cheap, non-prompting check. Use this everywhere except the very first
    /// probe at app start.
    static func screenRecordingGranted() -> Bool {
        if hasProbedOnce {
            // Once we've made one real SC call, preflight reflects the truth
            // and stays in sync without ever popping a prompt.
            return CGPreflightScreenCaptureAccess()
        }
        return cachedScreenRecording || CGPreflightScreenCaptureAccess()
    }

    /// Wake TCC by making one real SC call. Only call this:
    ///   - exactly once at app launch (to bootstrap), OR
    ///   - when the user has explicitly tapped "request permission".
    /// DO NOT call from a polling loop — every call when permission is
    /// missing pops the system prompt.
    static func probeScreenRecording() async -> Bool {
        if #available(macOS 12.3, *) {
            do {
                _ = try await ScreenCaptureKit.SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
                cachedScreenRecording = true
                hasProbedOnce = true
                return true
            } catch {
                cachedScreenRecording = false
                hasProbedOnce = true
                return false
            }
        }
        return true
    }

    static func markScreenRecordingGrantedAfterCaptureSuccess() {
        cachedScreenRecording = true
        hasProbedOnce = true
    }

    static func markScreenRecordingDeniedAfterCaptureFailure() {
        cachedScreenRecording = false
        hasProbedOnce = true
    }

    /// User-initiated request. Triggers the system prompt — only call from a
    /// button handler. Never from a polling tick.
    static func requestScreenRecording() {
        if #available(macOS 11.0, *) {
            _ = CGRequestScreenCaptureAccess()
        }
    }

    static func promptAccessibility() {
        let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        _ = AXIsProcessTrustedWithOptions(opts)
    }

    // MARK: - Input Monitoring (TCC: kTCCServiceListenEvent)
    //
    // Used by KeystrokeMeter (CGEventTap on key + mouse) and PointingHotkey
    // (right-⌘ hold). There is no public API to *check* status without
    // attempting to create a tap. The cheap check below uses
    // `IOHIDCheckAccess(kIOHIDRequestTypeListenEvent)`, which is a documented
    // path and does NOT pop a prompt.

    nonisolated(unsafe) static var cachedInputMonitoring: Bool = false

    /// Real check: did our CGEventTap actually attach?
    ///
    /// Why we don't trust `IOHIDCheckAccess` alone: on macOS 26 with a self-
    /// signed bundle it returns `kIOHIDAccessTypeGranted` (= 0) by default,
    /// even when the user has never approved Input Monitoring. That gives
    /// us a UI claiming "已开启" while the actual `CGEvent.tapCreate` calls
    /// silently fail and no key events are received.
    ///
    /// Ground truth: "did `CGEvent.tapCreate` succeed?". KeystrokeMeter /
    /// PointingHotkey both expose `attached` from their start() routine.
    /// If neither is attached, we treat the permission as not-granted —
    /// even if `IOHIDCheckAccess` claims otherwise. The user can then click
    /// the row's button to retry the request flow.
    static func inputMonitoringGranted() -> Bool {
        let realAttached = KeystrokeMeter.shared.attached || PointingHotkey.shared.attached
        cachedInputMonitoring = realAttached
        return realAttached
    }

    /// Cheap: did we ever consider it granted? Only used by very early
    /// boot probes that run before any tap has had a chance to attach.
    static func inputMonitoringSysQuery() -> Bool {
        return IOHIDCheckAccess(kIOHIDRequestTypeListenEvent) == kIOHIDAccessTypeGranted
    }

    /// User-initiated request. Triggers system prompt + adds the app to the
    /// list in System Settings › Privacy › Input Monitoring. Returns true
    /// if already granted.
    @discardableResult
    static func requestInputMonitoring() -> Bool {
        // IOHIDRequestAccess presents the system prompt (or returns true if
        // already granted). Safe to call from a button.
        return IOHIDRequestAccess(kIOHIDRequestTypeListenEvent)
    }

    // MARK: - Camera

    static func cameraGranted() -> Bool {
        return AVCaptureDevice.authorizationStatus(for: .video) == .authorized
    }

    static func requestCamera(_ completion: @escaping (Bool) -> Void) {
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized:
            completion(true)
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .video) { ok in
                DispatchQueue.main.async { completion(ok) }
            }
        default:
            completion(false)
        }
    }

    static func openCameraPane() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Camera") {
            NSWorkspace.shared.open(url)
        }
    }

    // MARK: - Microphone

    /// Cheap synchronous check.
    static func microphoneGranted() -> Bool {
        return AVCaptureDevice.authorizationStatus(for: .audio) == .authorized
    }

    /// Will trigger system prompt if status is `.notDetermined`. If user
    /// previously denied, this returns false without re-prompting (macOS
    /// behavior); we surface a "open settings" CTA in that case.
    static func requestMicrophone(_ completion: @escaping (Bool) -> Void) {
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized:
            completion(true)
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .audio) { ok in
                DispatchQueue.main.async { completion(ok) }
            }
        default:
            completion(false)
        }
    }

    // MARK: - Speech Recognition

    static func speechRecognitionGranted() -> Bool {
        return SFSpeechRecognizer.authorizationStatus() == .authorized
    }

    static func requestSpeechRecognition(_ completion: @escaping (Bool) -> Void) {
        SFSpeechRecognizer.requestAuthorization { status in
            DispatchQueue.main.async {
                completion(status == .authorized)
            }
        }
    }

    // MARK: - Calendar (EventKit)

    static func calendarGranted() -> Bool {
        if #available(macOS 14.0, *) {
            return EKEventStore.authorizationStatus(for: .event) == .fullAccess
        } else {
            return EKEventStore.authorizationStatus(for: .event) == .authorized
        }
    }

    /// Long-lived EKEventStore used for the auth request. Keeping it alive
    /// past the request prevents the closure from racing with deinit (which
    /// can lose the granted callback on macOS 14+).
    nonisolated(unsafe) private static let calendarRequestStore = EKEventStore()

    static func requestCalendar(_ completion: @escaping (Bool) -> Void) {
        let store = calendarRequestStore
        let status = EKEventStore.authorizationStatus(for: .event)
        if calendarGranted() {
            DispatchQueue.main.async { completion(true) }
            return
        }
        if #available(macOS 14.0, *) {
            switch status {
            case .notDetermined, .writeOnly:
                store.requestFullAccessToEvents { _, _ in
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
                        completion(Permissions.calendarGranted())
                    }
                }
            case .denied, .restricted:
                DispatchQueue.main.async {
                    openCalendarPane()
                    completion(false)
                }
            default:
                DispatchQueue.main.async { completion(Permissions.calendarGranted()) }
            }
        } else {
            switch status {
            case .notDetermined:
                store.requestAccess(to: .event) { _, _ in
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
                        completion(Permissions.calendarGranted())
                    }
                }
            case .denied, .restricted:
                DispatchQueue.main.async {
                    openCalendarPane()
                    completion(false)
                }
            default:
                DispatchQueue.main.async { completion(Permissions.calendarGranted()) }
            }
        }
    }

    // MARK: - Reminders (EventKit)

    static func remindersGranted() -> Bool {
        if #available(macOS 14.0, *) {
            return EKEventStore.authorizationStatus(for: .reminder) == .fullAccess
        } else {
            return EKEventStore.authorizationStatus(for: .reminder) == .authorized
        }
    }

    /// Long-lived EKEventStore used for the auth request. Mirrors calendar
    /// auth handling so the TCC callback cannot race store deallocation.
    nonisolated(unsafe) private static let remindersRequestStore = EKEventStore()

    static func requestReminders(_ completion: @escaping (Bool) -> Void) {
        let store = remindersRequestStore
        let status = EKEventStore.authorizationStatus(for: .reminder)
        if remindersGranted() {
            DispatchQueue.main.async { completion(true) }
            return
        }
        if #available(macOS 14.0, *) {
            switch status {
            case .notDetermined:
                store.requestFullAccessToReminders { _, _ in
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
                        completion(Permissions.remindersGranted())
                    }
                }
            case .denied, .restricted:
                DispatchQueue.main.async {
                    openRemindersPane()
                    completion(false)
                }
            default:
                DispatchQueue.main.async { completion(Permissions.remindersGranted()) }
            }
        } else {
            switch status {
            case .notDetermined:
                store.requestAccess(to: .reminder) { _, _ in
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
                        completion(Permissions.remindersGranted())
                    }
                }
            case .denied, .restricted:
                DispatchQueue.main.async {
                    openRemindersPane()
                    completion(false)
                }
            default:
                DispatchQueue.main.async { completion(Permissions.remindersGranted()) }
            }
        }
    }

    // MARK: - Location (only used to read current Wi-Fi SSID)

    /// Whether the app is allowed to read location. macOS uses Wi-Fi SSID
    /// as a location-derived signal — without "When In Use" we get
    /// `<redacted>` instead of the network name.
    static func locationGranted() -> Bool {
        // The instance `authorizationStatus` is the modern API.
        let status = ensureLocationHolder().manager.authorizationStatus
        switch status {
        case .authorized, .authorizedAlways:
            return true
        default:
            return false
        }
    }

    /// CLLocationManager wrapper. macOS rules for this API are stricter than
    /// other TCC types:
    ///   - Manager MUST be created on the main thread.
    ///   - Manager MUST stay alive — if it deallocates before the user makes
    ///     a choice, the prompt is dismissed silently.
    ///   - Delegate MUST be set BEFORE calling requestWhenInUseAuthorization.
    ///   - On macOS 14+, even reading `authorizationStatus` requires the
    ///     manager to be set up first.
    final class LocationManagerHolder: NSObject, CLLocationManagerDelegate {
        let manager: CLLocationManager
        var onAuthChange: ((CLAuthorizationStatus) -> Void)?

        override init() {
            // Important: must run on main thread per Apple docs.
            self.manager = CLLocationManager()
            super.init()
            self.manager.delegate = self
            // Optional: triggers the manager to wake up locationd.
            // Without this, requestWhenInUseAuthorization can no-op silently.
            self.manager.desiredAccuracy = kCLLocationAccuracyHundredMeters
        }

        func locationManagerDidChangeAuthorization(_ manager: CLLocationManager) {
            let status = manager.authorizationStatus
            Log.i(Log.ui, "PERM-FLOW: locationManagerDidChangeAuthorization -> \(status.rawValue)")
            DispatchQueue.main.async { [weak self] in
                self?.onAuthChange?(status)
            }
        }
    }

    /// Single shared instance, created lazily on main thread.
    nonisolated(unsafe) private static var _locationHolder: LocationManagerHolder?
    private static func ensureLocationHolder() -> LocationManagerHolder {
        if let h = _locationHolder { return h }
        // Must be created on main thread. Block synchronously if we're not on it.
        if Thread.isMainThread {
            let h = LocationManagerHolder()
            _locationHolder = h
            return h
        } else {
            var holder: LocationManagerHolder!
            DispatchQueue.main.sync {
                let h = LocationManagerHolder()
                _locationHolder = h
                holder = h
            }
            return holder
        }
    }

    static func requestLocation() {
        DispatchQueue.main.async {
            let h = ensureLocationHolder()
            let status = h.manager.authorizationStatus
            Log.i(Log.ui, "PERM-FLOW: requestLocation status before request=\(status.rawValue)")
            // .notDetermined = 0, the only state that can pop a prompt.
            h.manager.requestWhenInUseAuthorization()
            // requestAlwaysAuthorization is usually unnecessary for reading
            // SSID; "WhenInUse" is the right fit.
        }
    }

    // MARK: - Settings panes

    static func openAccessibilityPane() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility") {
            NSWorkspace.shared.open(url)
        }
    }

    static func openScreenRecordingPane() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture") {
            NSWorkspace.shared.open(url)
        }
    }

    static func openNotificationsPane() {
        // macOS Ventura+ rebrands System Preferences → System Settings and
        // exposes the notifications pane via a new extension URL. The legacy
        // `preference.notifications` URL still works on most versions but on
        // some Sonoma/Sequoia builds it lands on the parent Settings window
        // instead of the notifications pane. Try modern → legacy.
        let candidates = [
            "x-apple.systempreferences:com.apple.Notifications-Settings.extension",
            "x-apple.systempreferences:com.apple.preference.notifications",
        ]
        for s in candidates {
            if let url = URL(string: s), NSWorkspace.shared.open(url) {
                return
            }
        }
    }

    static func openInputMonitoringPane() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent") {
            NSWorkspace.shared.open(url)
        }
    }

    static func openMicrophonePane() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone") {
            NSWorkspace.shared.open(url)
        }
    }

    static func openSpeechRecognitionPane() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_SpeechRecognition") {
            NSWorkspace.shared.open(url)
        }
    }

    /// Open the macOS Dictation settings pane. macOS 26+ requires system
    /// Dictation to be enabled for SFSpeechRecognizer to produce results,
    /// even when `requiresOnDeviceRecognition = true`. There's no public
    /// API to detect "Dictation switch is on/off" — we only learn it from
    /// the recognition task's "Siri and Dictation are disabled" error.
    static func openDictationPane() {
        // Best-effort URL for Keyboard › Dictation. macOS 14+ uses the
        // Settings app; the panel id is com.apple.Keyboard-Settings.extension
        // with the Dictation tab anchor. Falls back to the generic Keyboard
        // pane if the deep link doesn't resolve.
        let urls = [
            "x-apple.systempreferences:com.apple.Keyboard-Settings.extension?Dictation",
            "x-apple.systempreferences:com.apple.Keyboard-Settings.extension",
            "x-apple.systempreferences:com.apple.preference.keyboard"
        ]
        for s in urls {
            if let url = URL(string: s), NSWorkspace.shared.open(url) {
                return
            }
        }
    }

    static func openCalendarPane() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Calendars") {
            NSWorkspace.shared.open(url)
        }
    }

    static func openRemindersPane() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Reminders") {
            NSWorkspace.shared.open(url)
        }
    }

    static func openLocationPane() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_LocationServices") {
            NSWorkspace.shared.open(url)
        }
    }

    static func revealAppInFinder() {
        guard let bundleURL = Bundle.main.bundleURL as URL? else { return }
        NSWorkspace.shared.activateFileViewerSelecting([bundleURL])
    }

    /// Diagnostic-only inline alert. Set FG_PERM_DEBUG=1 in env to enable.
    /// Used to confirm that a button-action actually reached our code, vs
    /// being silently swallowed somewhere in the SwiftUI hierarchy.
    static func debugAlert(_ title: String, _ message: String) {
        guard ProcessInfo.processInfo.environment["FG_PERM_DEBUG"] == "1" else { return }
        DispatchQueue.main.async {
            let a = NSAlert()
            a.messageText = title
            a.informativeText = message
            a.alertStyle = .informational
            a.addButton(withTitle: "OK")
            a.runModal()
        }
    }

    /// Boot-time TCC priming. Every TCC list (Input Monitoring, Microphone,
    /// Camera, Calendar, Reminders, Speech, Location) only shows our app AFTER we
    /// invoke the relevant request/check API at least once. If we never
    /// touch the API, "open pane" will land on a list that doesn't contain
    /// us, and the user can't add us by hand.
    ///
    /// We do this by calling each *checking* API (which does NOT prompt the
    /// user — they're cheap status queries). For input monitoring,
    /// `IOHIDCheckAccess` is enough to register the app. For mic/camera/
    /// speech/calendar/reminders, the cheap status check is enough.
    static func primeTCCRegistration() {
        // These calls are no-ops if already primed; but they all force the
        // OS to add this bundle to the corresponding TCC database row.
        _ = inputMonitoringGranted()
        _ = microphoneGranted()
        _ = cameraGranted()
        _ = speechRecognitionGranted()
        _ = calendarGranted()
        _ = remindersGranted()
        _ = locationGranted()
        _ = accessibilityGranted()
        _ = screenRecordingGranted()
    }
}
