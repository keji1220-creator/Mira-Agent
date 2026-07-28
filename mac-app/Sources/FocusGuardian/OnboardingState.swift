import Foundation
import Combine
import AppKit
import UserNotifications
import AVFoundation
import Speech
import EventKit

enum OnboardingStep: Int, CaseIterable {
    case welcome
    case identity
    case permissions

    var index: Int { rawValue }
    static var total: Int { allCases.count }
}

final class OnboardingState: ObservableObject {
    @Published var step: OnboardingStep
    @Published var notificationsGranted: Bool = false
    @Published var accessibilityGranted: Bool = false
    @Published var screenRecordingGranted: Bool = false
    @Published var inputMonitoringGranted: Bool = false
    @Published var microphoneGranted: Bool = false
    @Published var speechRecognitionGranted: Bool = false
    @Published var calendarGranted: Bool = false
    @Published var remindersGranted: Bool = false
    @Published var feishuAuthorized: Bool = false
    @Published var locationGranted: Bool = false
    @Published var cameraGranted: Bool = false
    @Published var displayName: String
    @Published var roleContext: String
    @Published var didFinish: Bool = false

    private let defaults = UserDefaults.standard
    private let onboardingKey = "fg.onboarded.v1"
    private let displayNameKey = "fg.onboarding.displayName"
    private let roleContextKey = "fg.onboarding.roleContext"

    init() {
        displayName = UserDefaults.standard.string(forKey: "fg.onboarding.displayName") ?? ""
        roleContext = UserDefaults.standard.string(forKey: "fg.onboarding.roleContext") ?? ""
        if UserDefaults.standard.bool(forKey: "fg.onboarded.v1") {
            step = .permissions
            didFinish = true
        } else {
            step = .welcome
        }
        refreshPermissionStatus()
    }

    var canAdvance: Bool {
        true
    }

    func advance() {
        guard canAdvance else { return }
        saveLocalProfileFields()
        if let next = OnboardingStep(rawValue: step.rawValue + 1) {
            step = next
        }
    }

    func back() {
        saveLocalProfileFields()
        if let prev = OnboardingStep(rawValue: step.rawValue - 1) {
            step = prev
        }
    }

    func finish() {
        guard canAdvance else { return }
        saveLocalProfileFields()
        defaults.set(true, forKey: onboardingKey)
        didFinish = true
    }

    private func saveLocalProfileFields() {
        let name = displayName.trimmingCharacters(in: .whitespacesAndNewlines)
        let role = roleContext.trimmingCharacters(in: .whitespacesAndNewlines)
        defaults.set(name, forKey: displayNameKey)
        defaults.set(role, forKey: roleContextKey)
        _ = ConfigManager.shared.set("mira.profile.preferred_name", name)
        _ = ConfigManager.shared.set("mira.profile.profession", role)
        _ = MiraOnboardingProfileStore.writeProfile(
            preferredName: name,
            profession: role
        )
    }

    /// CHEAP refresh — never calls SCShareableContent. Use this in polling.
    /// SCShareableContent triggers a system prompt every time when permission
    /// is missing, so polling-based probing is a UX disaster.
    func refreshPermissionStatus() {
        UNUserNotificationCenter.current().getNotificationSettings { [weak self] settings in
            let granted = (settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional)
            DispatchQueue.main.async {
                guard let self else { return }
                if self.notificationsGranted != granted { self.notificationsGranted = granted }
            }
        }
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            let ax = Permissions.accessibilityGranted()
            if self.accessibilityGranted != ax { self.accessibilityGranted = ax }
            let sr = Permissions.screenRecordingGranted()
            if self.screenRecordingGranted != sr { self.screenRecordingGranted = sr }
            let im = Permissions.inputMonitoringGranted()
            if self.inputMonitoringGranted != im { self.inputMonitoringGranted = im }
            let mic = Permissions.microphoneGranted()
            if self.microphoneGranted != mic { self.microphoneGranted = mic }
            let speech = Permissions.speechRecognitionGranted()
            if self.speechRecognitionGranted != speech { self.speechRecognitionGranted = speech }
            let cal = Permissions.calendarGranted()
            if self.calendarGranted != cal { self.calendarGranted = cal }
            let rem = Permissions.remindersGranted()
            if self.remindersGranted != rem { self.remindersGranted = rem }
            let loc = Permissions.locationGranted()
            if self.locationGranted != loc { self.locationGranted = loc }
            let cam = Permissions.cameraGranted()
            if self.cameraGranted != cam { self.cameraGranted = cam }
        }
    }

    /// EXPENSIVE refresh — calls SCShareableContent once. Triggers system
    /// prompt if permission is missing. Only invoke from explicit user action
    /// (e.g. tapping "request permission" or "recheck after granting").
    func refreshScreenRecordingDeep(completion: ((Bool) -> Void)? = nil) {
        Task {
            let sr = await Permissions.probeScreenRecording()
            await MainActor.run { [weak self] in
                guard let self else { completion?(sr); return }
                if self.screenRecordingGranted != sr { self.screenRecordingGranted = sr }
                if sr {
                    NotificationCenter.default.post(name: .fgScreenRecordingPermissionsChanged, object: nil)
                }
                completion?(sr)
            }
        }
    }

    /// Poll permission state. Uses CHEAP refresh only — never triggers a
    /// system prompt. The interval is conservative (30s) since the only event
    /// we care about is "user toggled a permission in System Settings", and
    /// 30s detection latency for that is fine.
    private var pollTimer: Timer?
    func startPolling() {
        pollTimer?.invalidate()
        refreshPermissionStatus()
        pollTimer = Timer.scheduledTimer(withTimeInterval: 30.0, repeats: true) { [weak self] _ in
            self?.refreshPermissionStatus()
        }
    }
    func stopPolling() {
        pollTimer?.invalidate()
        pollTimer = nil
    }

    func requestNotifications(_ completion: @escaping (Bool) -> Void) {
        // Pre-state log: helps diagnose post-binary-swap "I clicked grant
        // but red dot won't go away" — when status is .denied at this point
        // requestAuthorization silent-returns the cached deny without showing
        // a system prompt, so the user thinks nothing happened.
        UNUserNotificationCenter.current().getNotificationSettings { pre in
            let preStatus = pre.authorizationStatus
            Log.i(Log.ui, "PERM-FLOW: requestNotifications tapped, pre-status=\(preStatus.rawValue)")
            UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge]) { granted, err in
                Log.i(Log.ui, "PERM-FLOW: requestNotifications callback granted=\(granted) err=\(err?.localizedDescription ?? "nil")")
                DispatchQueue.main.async {
                    self.notificationsGranted = granted
                    // Escape hatch: when authorization can't be granted via
                    // the API (cached .denied — typically after binary swap →
                    // cdhash drift in NotificationCenter daemon), the API
                    // silent-returns false without UI. Open System Settings →
                    // 通知 pane so user can find FocusGuardian + toggle on
                    // (or remove + re-add to refresh the cdhash binding).
                    //
                    // We open the pane ONLY when pre-status was .denied —
                    // for .notDetermined we let the request prompt drive UX,
                    // and avoid opening the pane redundantly. For
                    // .authorized/.provisional we shouldn't be here at all.
                    if !granted && preStatus == .denied {
                        Log.i(Log.ui, "PERM-FLOW: requestNotifications denied → opening System Settings pane")
                        Permissions.openNotificationsPane()
                    }
                    completion(granted)
                }
            }
        }
    }

    /// Permission request flows.
    ///
    /// Two-step sequence for each: (1) call the request* API, which either
    /// shows the system prompt OR is a no-op if the user previously denied;
    /// (2) wait briefly then fall back to opening the relevant System Settings
    /// pane so the user sees their choice's path forward.
    ///
    /// Why the open-pane fallback always fires when not granted:
    ///   - On a fresh install, the request API shows the system prompt and
    ///     the user makes a choice — but if they say "Don't Allow", we want
    ///     to point them to Settings to flip it.
    ///   - On a re-prompt, the API silently returns the cached deny — opening
    ///     the pane is the only way the user can change their mind.
    /// We give the system 700ms to finish whatever prompt it was going to show
    /// before opening the pane; that way the user sees the system prompt FIRST
    /// (clean UX) and only sees the pane if they dismiss / deny.

    func requestInputMonitoring() {
        Log.i(Log.ui, "PERM-FLOW: requestInputMonitoring tapped")
        // Phase 1: kick the system to register us in the Input Monitoring list.
        // IOHIDRequestAccess pops the system prompt the first time, no-ops
        // afterwards (returns cached deny). Either way, after this call the
        // bundle is in the System Settings list so the user can toggle.
        let granted = Permissions.requestInputMonitoring()
        Log.i(Log.ui, "PERM-FLOW: IOHIDRequestAccess -> \(granted)")

        // Phase 2: open the System Settings pane after a beat. Even if the
        // prompt was just shown, surfacing the toggle helps users who tend
        // to dismiss prompts.
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) {
            // Try to attach via our taps. If user just allowed in the system
            // prompt, this will succeed and the UI flips to "已开启".
            KeystrokeMeter.shared.start()
            PointingHotkey.shared.start()
            self.refreshPermissionStatus()
            // If still not really attached, open the pane so user can toggle.
            if !Permissions.inputMonitoringGranted() {
                Permissions.openInputMonitoringPane()
                // Keep retrying attach for ~30s — if user toggles in
                // Settings while pane is open, we attach automatically.
                self.startInputMonitoringRetry()
            }
        }
    }

    /// Retry timer for input monitoring — when the user is in System Settings,
    /// we periodically try to attach. As soon as the toggle flips, our taps
    /// succeed and `inputMonitoringGranted` returns true.
    private var inputMonRetryTimer: Timer?
    private func startInputMonitoringRetry() {
        inputMonRetryTimer?.invalidate()
        var ticks = 0
        inputMonRetryTimer = Timer.scheduledTimer(withTimeInterval: 1.5, repeats: true) { [weak self] t in
            ticks += 1
            KeystrokeMeter.shared.start()
            PointingHotkey.shared.start()
            self?.refreshPermissionStatus()
            if Permissions.inputMonitoringGranted() || ticks >= 30 {
                t.invalidate()
                self?.inputMonRetryTimer = nil
                Log.i(Log.ui, "PERM-FLOW: inputMon retry stopped, granted=\(Permissions.inputMonitoringGranted())")
            }
        }
    }

    func requestMicrophone(_ completion: ((Bool) -> Void)? = nil) {
        let status = AVCaptureDevice.authorizationStatus(for: .audio)
        Log.i(Log.ui, "PERM-FLOW: requestMicrophone tapped, current status=\(status.rawValue)")
        let alreadyDecided = status != .notDetermined
        Permissions.requestMicrophone { [weak self] ok in
            Log.i(Log.ui, "PERM-FLOW: requestMicrophone callback -> \(ok)")
            DispatchQueue.main.async {
                self?.microphoneGranted = ok
                if !ok && alreadyDecided {
                    // No system prompt fired (already decided) — open pane
                    Permissions.openMicrophonePane()
                } else if !ok {
                    // Prompt fired and user said no — fallback to pane after a beat
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
                        Permissions.openMicrophonePane()
                    }
                }
                completion?(ok)
            }
        }
    }

    func requestSpeechRecognition(_ completion: ((Bool) -> Void)? = nil) {
        let status = SFSpeechRecognizer.authorizationStatus()
        Log.i(Log.ui, "PERM-FLOW: requestSpeechRecognition tapped, current status=\(status.rawValue)")
        let alreadyDecided = status != .notDetermined
        Permissions.requestSpeechRecognition { [weak self] ok in
            Log.i(Log.ui, "PERM-FLOW: requestSpeechRecognition callback -> \(ok)")
            DispatchQueue.main.async {
                self?.speechRecognitionGranted = ok
                if !ok && alreadyDecided {
                    Permissions.openSpeechRecognitionPane()
                } else if !ok {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
                        Permissions.openSpeechRecognitionPane()
                    }
                }
                completion?(ok)
            }
        }
    }

    func requestCalendar(_ completion: ((Bool) -> Void)? = nil) {
        let status = EKEventStore.authorizationStatus(for: .event)
        Log.i(Log.ui, "PERM-FLOW: requestCalendar tapped, current status=\(status.rawValue)")
        Permissions.requestCalendar { [weak self] ok in
            let postStatus = EKEventStore.authorizationStatus(for: .event)
            let effectiveGranted = ok && Permissions.calendarGranted()
            Log.i(Log.ui, "PERM-FLOW: requestCalendar callback -> \(ok), effective=\(effectiveGranted), postStatus=\(postStatus.rawValue)")
            DispatchQueue.main.async {
                self?.calendarGranted = effectiveGranted
                if effectiveGranted {
                    NotificationCenter.default.post(name: .fgMacosPimPermissionsChanged, object: nil)
                }
                completion?(effectiveGranted)
            }
        }
    }

    func requestReminders(_ completion: ((Bool) -> Void)? = nil) {
        let status = EKEventStore.authorizationStatus(for: .reminder)
        Log.i(Log.ui, "PERM-FLOW: requestReminders tapped, current status=\(status.rawValue)")
        Permissions.requestReminders { [weak self] ok in
            let postStatus = EKEventStore.authorizationStatus(for: .reminder)
            let effectiveGranted = ok && Permissions.remindersGranted()
            Log.i(Log.ui, "PERM-FLOW: requestReminders callback -> \(ok), effective=\(effectiveGranted), postStatus=\(postStatus.rawValue)")
            DispatchQueue.main.async {
                self?.remindersGranted = effectiveGranted
                if effectiveGranted {
                    NotificationCenter.default.post(name: .fgMacosPimPermissionsChanged, object: nil)
                }
                completion?(effectiveGranted)
            }
        }
    }

    func requestCamera(_ completion: ((Bool) -> Void)? = nil) {
        let status = AVCaptureDevice.authorizationStatus(for: .video)
        Log.i(Log.ui, "PERM-FLOW: requestCamera tapped, current status=\(status.rawValue)")
        Permissions.debugAlert("摄像头按钮已触发", "状态=\(status.rawValue) — 即将调 requestAccess")
        let alreadyDecided = status != .notDetermined
        Permissions.requestCamera { [weak self] ok in
            Log.i(Log.ui, "PERM-FLOW: requestCamera callback -> \(ok)")
            Permissions.debugAlert("摄像头回调", "API 返回: \(ok)")
            DispatchQueue.main.async {
                self?.cameraGranted = ok
                if !ok && alreadyDecided {
                    Permissions.openCameraPane()
                } else if !ok {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
                        Permissions.openCameraPane()
                    }
                }
                completion?(ok)
            }
        }
    }

    func requestLocation() {
        Log.i(Log.ui, "PERM-FLOW: requestLocation tapped")
        // Phase 1: call the API on main. May show prompt, may be no-op.
        Permissions.requestLocation()
        // Phase 2: refresh after 700ms; if still not granted, open pane.
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.7) { [weak self] in
            self?.refreshPermissionStatus()
            if !Permissions.locationGranted() {
                Permissions.openLocationPane()
            }
        }
    }

    func resetForDebug() {
        defaults.removeObject(forKey: onboardingKey)
        step = .welcome
        didFinish = false
    }
}
