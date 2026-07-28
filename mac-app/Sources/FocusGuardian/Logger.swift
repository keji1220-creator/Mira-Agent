import Foundation
import os

/// File-backed logger so we can actually see what's happening in release.
///
/// Why both file + os_log: os_log is great for Console.app and structured
/// querying, but in `--last 5m log show` it's frequently empty for our
/// process (the unified log keeps a small live buffer for low-priority
/// info events). File-backed logging is bulletproof: tail it, grep it,
/// share it.
///
/// Path: ~/.focusguardian/logs/app.log (rolled at 5 MB, keep last 3)
enum Log {
    private static let subsystem = "ai.proactive.focusguardian"
    static let capture = OSLog(subsystem: subsystem, category: "capture")
    static let session = OSLog(subsystem: subsystem, category: "session")
    static let llm = OSLog(subsystem: subsystem, category: "llm")
    static let writer = OSLog(subsystem: subsystem, category: "writer")
    static let ui = OSLog(subsystem: subsystem, category: "ui")

    static func i(_ log: OSLog, _ msg: String) {
        FileLog.write("I", category(of: log), msg)
        os_log("%{public}@", log: log, type: .info, msg)
    }
    static func e(_ log: OSLog, _ msg: String) {
        FileLog.write("E", category(of: log), msg)
        os_log("%{public}@", log: log, type: .error, msg)
    }
    static func d(_ log: OSLog, _ msg: String) {
        FileLog.write("D", category(of: log), msg)
        os_log("%{public}@", log: log, type: .debug, msg)
    }

    private static func category(of log: OSLog) -> String {
        if log === capture { return "capture" }
        if log === session { return "session" }
        if log === llm { return "llm" }
        if log === writer { return "writer" }
        if log === ui { return "ui" }
        return "?"
    }
}

/// Append-only line-buffered log writer. Thread-safe via a serial queue.
enum FileLog {
    nonisolated(unsafe) private static var handle: FileHandle?
    nonisolated(unsafe) private static var openedPath: URL?
    private static let queue = DispatchQueue(label: "ai.proactive.focusguardian.filelog",
                                             qos: .utility)
    private static let maxLogBytes: UInt64 = 5 * 1024 * 1024
    private static let backupCount = 3
    private static let formatter: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "HH:mm:ss.SSS"
        f.timeZone = .current
        return f
    }()

    /// Lazy: opens the file on first write.
    static func write(_ level: String, _ category: String, _ msg: String) {
        let line = "\(formatter.string(from: Date())) [\(level)] [\(category)] \(msg)\n"
        queue.async {
            ensureHandle()
            guard let h = handle, let data = line.data(using: .utf8) else { return }
            try? h.write(contentsOf: data)
        }
    }

    private static func ensureHandle() {
        if handle != nil { return }
        let logsDir = ConfigLoader.logsDir
        try? FileManager.default.createDirectory(at: logsDir, withIntermediateDirectories: true)
        let url = logsDir.appendingPathComponent("app.log")
        rotateIfNeeded(url)
        if !FileManager.default.fileExists(atPath: url.path) {
            FileManager.default.createFile(atPath: url.path, contents: nil)
        }
        handle = try? FileHandle(forWritingTo: url)
        try? handle?.seekToEnd()
        openedPath = url
        // Boot marker so each launch is delimited.
        let banner = "\n=== FocusGuardian launched pid=\(ProcessInfo.processInfo.processIdentifier) ts=\(Date()) ===\n"
        if let data = banner.data(using: .utf8) { try? handle?.write(contentsOf: data) }
    }

    private static func rotateIfNeeded(_ url: URL) {
        let fm = FileManager.default
        guard
            let attrs = try? fm.attributesOfItem(atPath: url.path),
            let size = attrs[.size] as? NSNumber,
            size.uint64Value > maxLogBytes
        else {
            return
        }

        let oldest = rotatedURL(url, backupCount)
        try? fm.removeItem(at: oldest)
        if backupCount > 1 {
            for idx in stride(from: backupCount - 1, through: 1, by: -1) {
                let src = rotatedURL(url, idx)
                let dst = rotatedURL(url, idx + 1)
                if fm.fileExists(atPath: src.path) {
                    try? fm.removeItem(at: dst)
                    try? fm.moveItem(at: src, to: dst)
                }
            }
        }
        let first = rotatedURL(url, 1)
        try? fm.removeItem(at: first)
        try? fm.moveItem(at: url, to: first)
    }

    private static func rotatedURL(_ url: URL, _ index: Int) -> URL {
        url.deletingLastPathComponent()
            .appendingPathComponent("\(url.lastPathComponent).\(index)")
    }
}
