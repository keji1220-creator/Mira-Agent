import Foundation

extension Notification.Name {
    static let fgScreenRecordingPermissionsChanged = Notification.Name("FGScreenRecordingPermissionsChanged")
}

enum ScreenCaptureHealth {
    private static let defaultDataRoot = FileManager.default
        .homeDirectoryForCurrentUser
        .appendingPathComponent(".focusguardian")
    private static let screenRecordingRemediation =
        "Open System Settings > Privacy & Security > Screen Recording, enable Mira.app, then return to Mira and refresh."

    static func statusURL(dataRoot: URL = defaultDataRoot) -> URL {
        dataRoot
            .appendingPathComponent("memory")
            .appendingPathComponent("screen")
            .appendingPathComponent("_sync")
            .appendingPathComponent("capture_status.json")
    }

    static func markCaptureOK(
        pipeline: String,
        screenshotPath: URL,
        statusURL: URL = statusURL()
    ) {
        writeStatus(
            ok: true,
            state: "capturing",
            pipeline: pipeline,
            message: "Screen capture is writing fresh screenshots.",
            screenshotPath: screenshotPath,
            error: nil,
            remediation: nil,
            statusURL: statusURL
        )
    }

    static func markPermissionDenied(
        pipeline: String,
        message: String,
        error: Error? = nil,
        statusURL: URL = statusURL()
    ) {
        writeStatus(
            ok: false,
            state: "permission_denied",
            pipeline: pipeline,
            message: message,
            screenshotPath: nil,
            error: error,
            remediation: screenRecordingRemediation,
            statusURL: statusURL
        )
    }

    static func markCaptureError(
        pipeline: String,
        message: String,
        error: Error,
        statusURL: URL = statusURL()
    ) {
        let denied = isPermissionDenied(error)
        if !denied,
           pipeline == "stream_capturer",
           hasHealthyRingBufferStatus(statusURL: statusURL) {
            return
        }
        writeStatus(
            ok: false,
            state: denied ? "permission_denied" : "capture_failed",
            pipeline: pipeline,
            message: message,
            screenshotPath: nil,
            error: error,
            remediation: denied
                ? screenRecordingRemediation
                : "Check Mira logs if screen capture remains unavailable.",
            statusURL: statusURL
        )
    }

    private static func hasHealthyRingBufferStatus(statusURL: URL) -> Bool {
        guard let data = try? Data(contentsOf: statusURL),
              let payload = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return false
        }
        return payload["ok"] as? Bool == true
            && payload["pipeline"] as? String == "capture_ring_buffer"
    }

    static func isPermissionDenied(_ error: Error) -> Bool {
        let ns = error as NSError
        if ns.code == -3801 { return true }
        let haystack = "\(ns.domain) \(ns.localizedDescription)".lowercased()
        return haystack.contains("tcc") || haystack.contains("denied")
    }

    private static func writeStatus(
        ok: Bool,
        state: String,
        pipeline: String,
        message: String,
        screenshotPath: URL?,
        error: Error?,
        remediation: String?,
        statusURL: URL
    ) {
        var payload: [String: Any] = [
            "ok": ok,
            "captured_at": timestamp(),
            "state": state,
            "pipeline": pipeline,
            "message": message,
        ]
        if let screenshotPath {
            payload["screenshot_path"] = screenshotPath.path
        }
        if let remediation {
            payload["remediation"] = remediation
        }
        if let error {
            let ns = error as NSError
            payload["error_domain"] = ns.domain
            payload["error_code"] = ns.code
            payload["error_description"] = ns.localizedDescription
        }
        do {
            try FileManager.default.createDirectory(
                at: statusURL.deletingLastPathComponent(),
                withIntermediateDirectories: true
            )
            let data = try JSONSerialization.data(
                withJSONObject: payload,
                options: [.prettyPrinted, .sortedKeys]
            )
            try data.write(to: statusURL, options: .atomic)
        } catch {
            print("ScreenCaptureHealth write failed: \(error)")
        }
    }

    private static func timestamp() -> String {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter.string(from: Date())
    }
}
