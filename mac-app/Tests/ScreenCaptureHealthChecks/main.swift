import Foundation

var failures: [String] = []
var passed = 0

func check(_ condition: @autoclosure () -> Bool, _ name: String, _ msg: String) {
    if condition() {
        passed += 1
        print("  PASS  \(name)")
    } else {
        failures.append("\(name): \(msg)")
        print("  FAIL  \(name) — \(msg)")
    }
}

func readJSON(_ url: URL) -> [String: Any] {
    guard let data = try? Data(contentsOf: url),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
        failures.append("readJSON: could not read \(url.path)")
        return [:]
    }
    return obj
}

print("==> ScreenCaptureHealthChecks")
print("")

do {
    let root = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("screen-health-\(UUID().uuidString)")
    let statusURL = ScreenCaptureHealth.statusURL(dataRoot: root)

    ScreenCaptureHealth.markPermissionDenied(
        pipeline: "capture_ring_buffer",
        message: "Screen Recording permission denied by TCC",
        error: NSError(
            domain: "com.apple.ScreenCaptureKit.SCStreamErrorDomain",
            code: -3801,
            userInfo: [NSLocalizedDescriptionKey: "TCC denied"]
        ),
        statusURL: statusURL
    )

    let payload = readJSON(statusURL)
    check(payload["ok"] as? Bool == false,
          "permissionDeniedOkFalse",
          "permission denied status should set ok=false. Got \(String(describing: payload["ok"]))")
    check(payload["state"] as? String == "permission_denied",
          "permissionDeniedState",
          "state should be permission_denied. Got \(String(describing: payload["state"]))")
    check(payload["pipeline"] as? String == "capture_ring_buffer",
          "permissionDeniedPipeline",
          "pipeline should be capture_ring_buffer")
    check(payload["error_code"] as? Int == -3801,
          "permissionDeniedErrorCode",
          "error_code should preserve SC/TCC code -3801")
    let remediation = payload["remediation"] as? String ?? ""
    check(remediation.contains("Screen Recording"),
          "permissionDeniedRemediation",
          "remediation should point to Screen Recording permission")
    check(remediation.contains("Mira.app"),
          "permissionDeniedRemediationNamesStableApp",
          "remediation should name the visible Mira.app bundle, got: \(remediation)")
    check(!remediation.lowercased().contains("reopen") &&
          !remediation.lowercased().contains("restart"),
          "permissionDeniedRemediationDoesNotRequireRestart",
          "remediation should not require reopening or restarting Mira after changing TCC permission, got: \(remediation)")
    check(remediation.lowercased().contains("return") &&
          remediation.lowercased().contains("refresh"),
          "permissionDeniedRemediationReturnsToMira",
          "remediation should ask the user to return to Mira and refresh, got: \(remediation)")
}

do {
    let root = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("screen-health-\(UUID().uuidString)")
    let statusURL = ScreenCaptureHealth.statusURL(dataRoot: root)
    let screenshot = root.appendingPathComponent("capture_buffer/capture_0.png")

    ScreenCaptureHealth.markCaptureOK(
        pipeline: "stream_capturer",
        screenshotPath: screenshot,
        statusURL: statusURL
    )

    let payload = readJSON(statusURL)
    check(payload["ok"] as? Bool == true,
          "captureOkTrue",
          "successful capture should set ok=true. Got \(String(describing: payload["ok"]))")
    check(payload["state"] as? String == "capturing",
          "captureOkState",
          "state should be capturing. Got \(String(describing: payload["state"]))")
    check(payload["screenshot_path"] as? String == screenshot.path,
          "captureOkPath",
          "screenshot_path should preserve the written capture path")
}

do {
    let root = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("screen-health-\(UUID().uuidString)")
    let statusURL = ScreenCaptureHealth.statusURL(dataRoot: root)
    let screenshot = root.appendingPathComponent("capture_buffer/capture_1.png")

    ScreenCaptureHealth.markCaptureOK(
        pipeline: "capture_ring_buffer",
        screenshotPath: screenshot,
        statusURL: statusURL
    )
    ScreenCaptureHealth.markCaptureError(
        pipeline: "stream_capturer",
        message: "ScreenCaptureKit failed to capture the frontmost window.",
        error: NSError(
            domain: "com.apple.ScreenCaptureKit.SCStreamErrorDomain",
            code: -3811,
            userInfo: [NSLocalizedDescriptionKey: "stream failed"]
        ),
        statusURL: statusURL
    )

    let payload = readJSON(statusURL)
    check(payload["ok"] as? Bool == true,
          "legacyStreamErrorDoesNotOverrideRingOk",
          "stream_capturer failure should not overwrite healthy capture_ring_buffer status")
    check(payload["pipeline"] as? String == "capture_ring_buffer",
          "legacyStreamErrorKeepsRingPipeline",
          "pipeline should remain capture_ring_buffer after non-authoritative stream failure")
    check(payload["screenshot_path"] as? String == screenshot.path,
          "legacyStreamErrorKeepsRingPath",
          "screenshot_path should remain the last healthy ring-buffer capture")
}

print("")
if failures.isEmpty {
    print("==> ScreenCaptureHealthChecks: \(passed) passed")
    exit(0)
}

print("==> ScreenCaptureHealthChecks: \(failures.count) failure(s), \(passed) passed")
for failure in failures {
    print("  - \(failure)")
}
exit(1)
