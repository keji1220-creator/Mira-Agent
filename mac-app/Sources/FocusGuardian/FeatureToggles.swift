import Foundation
import Combine

/// User-facing on/off switches for each optional sensor / feature.
///
/// These are independent of the OS permission state:
///   - **Permission** (TCC) is whether macOS lets us read this signal.
///   - **Toggle** is whether the user wants us to actually use it, given we
///     have permission.
///
/// The active state of a feature is `permission && toggle`. When permission
/// is missing, the toggle is shown but visually disabled — the user has to
/// fix permission first.
///
/// Persisted as plain bools in `UserDefaults.standard`. Defaults to ON for
/// every feature so a fresh install with all permissions granted just works.
final class FeatureToggles: ObservableObject {

    static let shared = FeatureToggles()

    // Defaults
    @Published var camera: Bool { didSet { save("fg.toggle.camera", camera) } }
    @Published var microphone: Bool { didSet { save("fg.toggle.microphone", microphone) } }
    @Published var speechRecognition: Bool { didSet { save("fg.toggle.speech", speechRecognition) } }
    @Published var inputMonitoring: Bool { didSet { save("fg.toggle.inputmon", inputMonitoring) } }
    @Published var calendar: Bool { didSet { save("fg.toggle.calendar", calendar) } }
    @Published var reminders: Bool { didSet { save("fg.toggle.reminders", reminders) } }
    @Published var location: Bool { didSet { save("fg.toggle.location", location) } }

    private init() {
        let d = UserDefaults.standard
        // Default ON for first-time install (no key present == ON).
        self.camera = d.object(forKey: "fg.toggle.camera") as? Bool ?? true
        self.microphone = d.object(forKey: "fg.toggle.microphone") as? Bool ?? true
        self.speechRecognition = d.object(forKey: "fg.toggle.speech") as? Bool ?? true
        self.inputMonitoring = d.object(forKey: "fg.toggle.inputmon") as? Bool ?? true
        self.calendar = d.object(forKey: "fg.toggle.calendar") as? Bool ?? true
        self.reminders = d.object(forKey: "fg.toggle.reminders") as? Bool ?? true
        self.location = d.object(forKey: "fg.toggle.location") as? Bool ?? true
    }

    private func save(_ key: String, _ value: Bool) {
        UserDefaults.standard.set(value, forKey: key)
    }

    /// Effective state: feature is active iff permission is granted AND
    /// toggle is on. Used by sensors / coordinators to decide whether to run.
    func cameraActive(perms: OnboardingState) -> Bool { camera && perms.cameraGranted }
    func microphoneActive(perms: OnboardingState) -> Bool { microphone && perms.microphoneGranted }
    func speechRecognitionActive(perms: OnboardingState) -> Bool { speechRecognition && perms.speechRecognitionGranted }
    func inputMonitoringActive(perms: OnboardingState) -> Bool { inputMonitoring && perms.inputMonitoringGranted }
    func calendarActive(perms: OnboardingState) -> Bool { calendar && perms.calendarGranted }
    func remindersActive(perms: OnboardingState) -> Bool { reminders && perms.remindersGranted }
    func locationActive(perms: OnboardingState) -> Bool { location && perms.locationGranted }
}
