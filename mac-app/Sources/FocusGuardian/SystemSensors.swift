import Cocoa
import Foundation
import CoreWLAN
import Darwin

#if canImport(Intents)
import Intents
#endif

/// Aggregate of various lightweight system signals: running processes,
/// per-process CPU, system Focus mode, Wi-Fi SSID. These are sampled cheaply
/// (no permissions beyond what's already granted) and stamped onto each
/// capture row + injected into the agent prompt.
final class SystemSensors {

    // MARK: - Cached snapshots

    nonisolated(unsafe) private(set) static var lastTopProcesses: [TopProcess] = []
    nonisolated(unsafe) private(set) static var lastSystemCPU: Double = 0
    nonisolated(unsafe) private(set) static var lastFocusMode: String? = nil
    nonisolated(unsafe) private(set) static var lastWiFiSSID: String? = nil

    struct TopProcess {
        let pid: pid_t
        let name: String
        let bundleId: String?
        let cpuPercent: Double
    }

    // MARK: - Public sample API

    /// Sample everything in one call. Cheap. Call ~ every 5-10 seconds from a
    /// timer; never from a hot path.
    static func sampleAll() {
        sampleProcesses()
        sampleWiFiSSID()
        sampleFocusMode()
    }

    // MARK: - Processes / CPU

    private nonisolated(unsafe) static var lastSampleAt: Date = .distantPast
    private nonisolated(unsafe) static var lastCPUSnapshot: [pid_t: TimeInterval] = [:]

    static func sampleProcesses() {
        let now = Date()
        let dt = now.timeIntervalSince(lastSampleAt)
        guard dt > 0.5 else { return }   // never finer than 500ms
        lastSampleAt = now

        // 1. List all running regular-policy apps from NSWorkspace
        let apps = NSWorkspace.shared.runningApplications.filter {
            $0.activationPolicy == .regular
        }

        // 2. For each, compute total CPU time → delta CPU %
        var snapshot: [pid_t: TimeInterval] = [:]
        var rows: [TopProcess] = []
        for app in apps {
            let pid = app.processIdentifier
            guard pid > 0 else { continue }
            let cpuTotal = pidCPUTime(pid: pid)
            snapshot[pid] = cpuTotal
            let prev = lastCPUSnapshot[pid] ?? cpuTotal
            let delta = max(0, cpuTotal - prev)
            // Convert to % of one core (multiply by 100 / dt)
            let percent = (delta / dt) * 100
            rows.append(TopProcess(
                pid: pid,
                name: app.localizedName ?? "?",
                bundleId: app.bundleIdentifier,
                cpuPercent: percent
            ))
        }
        lastCPUSnapshot = snapshot

        let top = rows.sorted { $0.cpuPercent > $1.cpuPercent }
        lastTopProcesses = Array(top.prefix(10))
        lastSystemCPU = top.map { $0.cpuPercent }.reduce(0, +)
    }

    /// Sum of user + system CPU time consumed by a process so far (seconds).
    /// Uses proc_pid_rusage. Returns 0 on failure.
    private static func pidCPUTime(pid: pid_t) -> TimeInterval {
        var usage = rusage_info_current()
        let result = withUnsafeMutablePointer(to: &usage) { ptr -> Int32 in
            ptr.withMemoryRebound(to: rusage_info_t?.self, capacity: 1) { rebound in
                proc_pid_rusage(pid, RUSAGE_INFO_CURRENT, rebound)
            }
        }
        guard result == 0 else { return 0 }
        let user = TimeInterval(usage.ri_user_time) / 1_000_000_000
        let system = TimeInterval(usage.ri_system_time) / 1_000_000_000
        return user + system
    }

    // MARK: - Wi-Fi SSID

    static func sampleWiFiSSID() {
        let client = CWWiFiClient.shared()
        if let ifname = client.interface()?.interfaceName,
           let iface = client.interface(withName: ifname),
           let ssid = iface.ssid() {
            lastWiFiSSID = ssid
        } else {
            lastWiFiSSID = nil
        }
    }

    // MARK: - Focus Mode

    static func sampleFocusMode() {
        #if canImport(Intents)
        if #available(macOS 12.0, *) {
            let focused = INFocusStatusCenter.default.focusStatus
            // INFocusStatus.isFocused is Bool? — true means a focus is active
            if focused.isFocused == true {
                lastFocusMode = "active"
            } else if focused.isFocused == false {
                lastFocusMode = "off"
            } else {
                lastFocusMode = nil   // permission not yet granted
            }
            return
        }
        #endif
        lastFocusMode = nil
    }

    /// Request focus status authorization (one-time, returns immediately if
    /// already granted/denied). Should be called from a button or onboarding.
    static func requestFocusAuthorization() {
        #if canImport(Intents)
        if #available(macOS 12.0, *) {
            INFocusStatusCenter.default.requestAuthorization { _ in
                sampleFocusMode()
            }
        }
        #endif
    }

    // MARK: - Compact summary for prompt

    /// Returns a one-line compact context blob suitable for agent prompts.
    /// Returns "" when nothing notable.
    static func promptSummary() -> String {
        var parts: [String] = []
        if let ssid = lastWiFiSSID, !ssid.isEmpty {
            parts.append("Wi-Fi: \(ssid)")
        }
        if let focus = lastFocusMode, focus == "active" {
            parts.append("Focus mode: ON")
        }
        let topCPU = lastTopProcesses.prefix(5)
            .filter { $0.cpuPercent > 5 }
            .map { "\($0.name) \(Int($0.cpuPercent))%" }
        if !topCPU.isEmpty {
            parts.append("CPU 热进程: " + topCPU.joined(separator: ", "))
        }
        return parts.joined(separator: " · ")
    }
}
