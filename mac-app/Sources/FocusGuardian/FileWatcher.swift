import Foundation
import CoreServices

/// Watch user's home dirs for file modifications. Writes a row to captures
/// whenever a file is created/modified/renamed in monitored paths.
/// Only stores the path, never the file contents. Bursts deduped to 1s.
final class FileWatcher {
    /// Paths we monitor by default. User can extend via Settings later.
    static let defaultPaths: [String] = [
        NSString(string: "~/Documents").expandingTildeInPath,
        NSString(string: "~/Desktop").expandingTildeInPath,
        NSString(string: "~/Developer").expandingTildeInPath,
        NSString(string: "~/Projects").expandingTildeInPath,
        NSString(string: "~/Downloads").expandingTildeInPath
    ].filter { FileManager.default.fileExists(atPath: $0) }

    private var stream: FSEventStreamRef?
    /// Burst dedup: same path within 1s collapses to one event.
    private var lastEmit: [String: Date] = [:]
    private let lock = NSLock()

    /// Block-list — never emit events for these (clutter, sensitive, our own).
    private static let ignoredPathSubstrings: [String] = [
        "/.git/", "/node_modules/", "/.DS_Store", "/Library/Caches/",
        "/Library/Containers/", "/.swiftpm/", "/.build/",
        "/.focusguardian/",
        "/Library/Logs/", "/Library/Saved Application State/"
    ]

    var onChange: ((FileChange) -> Void)?

    struct FileChange {
        let path: String
        let timestamp: Date
        let kind: Kind

        enum Kind: String {
            case modified, created, removed, renamed
        }
    }

    func start() {
        let paths = Self.defaultPaths
        guard !paths.isEmpty else { return }

        var ctx = FSEventStreamContext()
        ctx.info = Unmanaged.passUnretained(self).toOpaque()

        let cfPaths = paths as CFArray
        // FSEvents callback's `paths` parameter is opaque — by default it
        // points at a C `char **` array of NUL-terminated strings; only
        // when `kFSEventStreamCreateFlagUseCFTypes` is set on the stream
        // does it become a `CFArrayRef` of `CFStringRef`.
        let callback: FSEventStreamCallback = { _, info, count, paths, flags, _ in
            guard let info = info else { return }
            let watcher = Unmanaged<FileWatcher>.fromOpaque(info).takeUnretainedValue()
            // With UseCFTypes: paths is a CFArrayRef of CFStringRef,
            // which bridges cleanly to [String].
            let cfArr = Unmanaged<CFArray>.fromOpaque(paths)
                .takeUnretainedValue()
            let pathsArr = cfArr as? [String] ?? []
            let flagsBuf = UnsafeBufferPointer(
                start: flags,
                count: Int(count)
            )
            let n = min(pathsArr.count, Int(count))
            for i in 0..<n {
                watcher.handle(path: pathsArr[i], flags: flagsBuf[i])
            }
        }

        guard let s = FSEventStreamCreate(
            kCFAllocatorDefault,
            callback,
            &ctx,
            cfPaths,
            FSEventStreamEventId(kFSEventStreamEventIdSinceNow),
            1.0,
            UInt32(kFSEventStreamCreateFlagFileEvents
                   | kFSEventStreamCreateFlagNoDefer
                   | kFSEventStreamCreateFlagUseCFTypes)
        ) else {
            Log.e(Log.capture, "FSEventStreamCreate failed")
            return
        }
        FSEventStreamSetDispatchQueue(s, DispatchQueue(label: "fg.fsevents", qos: .utility))
        FSEventStreamStart(s)
        stream = s
        Log.i(Log.capture, "FileWatcher started, watching \(paths.count) paths")
    }

    func stop() {
        if let s = stream {
            FSEventStreamStop(s)
            FSEventStreamInvalidate(s)
            FSEventStreamRelease(s)
        }
        stream = nil
    }

    private func handle(path: String, flags: FSEventStreamEventFlags) {
        // Filter noise paths
        for sub in Self.ignoredPathSubstrings where path.contains(sub) {
            return
        }
        // Dedup bursts
        lock.lock()
        let now = Date()
        if let last = lastEmit[path], now.timeIntervalSince(last) < 1.0 {
            lock.unlock(); return
        }
        lastEmit[path] = now
        // Cap dedup map to 500 entries
        if lastEmit.count > 500 {
            let cutoff = now.addingTimeInterval(-30)
            lastEmit = lastEmit.filter { $0.value >= cutoff }
        }
        lock.unlock()

        let kind: FileChange.Kind = {
            if (flags & UInt32(kFSEventStreamEventFlagItemRenamed)) != 0 { return .renamed }
            if (flags & UInt32(kFSEventStreamEventFlagItemCreated)) != 0 { return .created }
            if (flags & UInt32(kFSEventStreamEventFlagItemRemoved)) != 0 { return .removed }
            return .modified
        }()
        DispatchQueue.main.async { [weak self] in
            self?.onChange?(FileChange(path: path, timestamp: now, kind: kind))
        }
    }
}
