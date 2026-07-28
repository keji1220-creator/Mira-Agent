import Foundation
import CoreServices

// =============================================================================
// ObsidianEmitter — mac-app 侧 obsidian connector 的纯事件 emitter。
//
// 监听 user-selected vault 目录的文件变化, 把每条变化
// 包成 {source: "obsidian", type, time, payload} envelope 发到 daemon。
//
// 跟 ScreenTriggerEngine / MacosPimEmitter 的对比:
//
//   - ScreenTrigger: 监听 NSWorkspace + AX, 数据流是 system-level event
//   - MacosPim: 监听 EventKit notification + 60s poll 兜底
//   - Obsidian (本文件): 监听 FSEvents (filesystem 事件) + 1h poll 兜底
//
// 设计要点:
//
//   1. **多 vault 支持** — user 可能配 work / personal 两个 vault。
//      `start()` 时按 config 起 N 个独立 FSEventStream, 每个 stream 用同一个
//      callback 静态函数但绑不同 context. **配置变了**(user 在 Settings 里
//      添/删 vault) → 调 `restart()` 全部 stream tear down 再起。
//
//   2. **冷启动不刷历史** — 进程启动时第一轮 1h poll 完成前先填 `seenPaths`
//      snapshot (mtime + checksum 简化为 mtime), 不 emit. 否则每次重启都把
//      vault 里所有 note 当 created/modified 发出去。
//
//   3. **bounce dedup** — FSEvents 有时同一文件几十 ms 内连发好几条 (autosave
//      / editor 多 write); 用 (path, mtime) tuple 短窗口 dedup, 跟
//      FileWatcher.swift 同思路。
//
//   4. **checkbox toggle 检测** — modified 事件需要 read 文件 diff 旧 vs
//      新 checkbox state. 我们**不**真做行 diff (要 cache 全文太重); 而是
//      简单地: 如果文件 contains `- [ ]` 或 `- [x]` 模式, 总是 emit 一个
//      `checkbox_toggled` 候选事件, 让 daemon 端配合 cron skill 抽 commitments.
//
//   5. **目录消失保护** — vault path 被 user 删了 / 外置盘没挂载, FSEvents
//      创建会失败. log + skip 那个 vault, 不阻断其他 vault.
//
//   6. **黑名单** — `.obsidian/` (vault 自己的元数据), `.trash/`, `.git/`,
//      `node_modules/` 全部 skip; 也 skip `.DS_Store`。
//
// 静默 fail / retry: 由 BaseEmitter 接管, emitter 自身不重试不打扰用户。
// =============================================================================

/// FSEvents-based obsidian vault emitter。
///
/// 用法 (AppDelegate 启动时):
///
///     let transport = HermesBackendEmitterTransport(backend: hermesBackend)
///     let emitter = ObsidianEmitter(transport: transport)
///     emitter.start()  // 按 config 配的 vaults 起 N 个 stream
///
/// vault 配置变后 (Settings 里 user 加/删) 调 `restart()`。
final class ObsidianEmitter: BaseEmitter, @unchecked Sendable {

    // MARK: - Stored state

    /// 每个 vault 一个 stream + state. 用 vault.id 做 key。
    private struct VaultStream {
        let vault: ObsidianVault
        var stream: FSEventStreamRef?
        /// 已观察过的 (rel_path → mtime) snapshot。冷启动时填 baseline, 之后
        /// diff: 新文件不在 set → created; 旧文件 mtime 变 → modified;
        /// 旧文件消失 (poll 时看不见) → deleted。
        var snapshot: [String: TimeInterval] = [:]
        /// FSEvents 短窗口 dedup — (path, mtime) → last emit 时间。
        var lastEmit: [String: Date] = [:]
    }

    /// vault.id → VaultStream. 受 `lock` 保护。
    private var streams: [String: VaultStream] = [:]
    /// 锁: streams / started / baseline。
    private let lock = NSLock()
    /// 启动状态。
    private var started: Bool = false
    /// 冷启动后 baseline 是否完成 — 完成前只填快照, 不 emit。
    private var baselineEstablished: Bool = false
    /// 兜底 hourly poll timer。
    private var pollTimer: DispatchSourceTimer?
    /// 兜底 poll 间隔 (秒). 默认 3600s = 1h. 测试可调小。
    let pollIntervalSec: Int

    // MARK: - Init

    /// - Parameters:
    ///   - transport: 实际把 envelope 投递到 daemon 的传输。生产用
    ///     `HermesBackendEmitterTransport(backend:)`。
    ///   - pollIntervalSec: 兜底 poll 间隔, 默认 3600s (1 hr)。
    init(transport: EmitterTransport, pollIntervalSec: Int = 3600) {
        self.pollIntervalSec = max(60, pollIntervalSec)
        super.init(connectorId: "obsidian", transport: transport)
    }

    // MARK: - Lifecycle

    /// 启动 FSEvents stream(s) + hourly poll。**幂等** — 已 started 再调 no-op。
    func start() {
        lock.lock()
        let already = started
        if !already { started = true }
        lock.unlock()
        if already { return }

        // 1) load vaults from config
        let vaults = ObsidianConfigManager.loadVaults()
        guard !vaults.isEmpty else {
            NSLog("[FG.Obsidian] emitter start: no vaults configured — staying idle")
            return
        }

        // 2) 给每个 vault 起一个独立 FSEventStream
        for vault in vaults {
            guard vault.existsOnDisk else {
                NSLog("[FG.Obsidian] vault %@ path missing on disk: %@ — skipping",
                      vault.id, vault.path)
                continue
            }
            startStream(for: vault)
        }

        // 3) baseline + hourly poll 兜底
        let q = DispatchQueue(label: "fg.obsidian.poll", qos: .utility)
        let t = DispatchSource.makeTimerSource(queue: q)
        // 启动 5s 后第一次 poll (建 baseline), 之后每 hour
        t.schedule(deadline: .now() + 5.0, repeating: .seconds(pollIntervalSec))
        t.setEventHandler { [weak self] in
            Task.detached(priority: .utility) { [weak self] in
                await self?.pollAllVaults()
            }
        }
        t.resume()
        pollTimer = t

        NSLog("[FG.Obsidian] emitter started (vaults=%d, poll=%ds)",
              vaults.count, pollIntervalSec)
    }

    /// 停止全部 stream + timer。**幂等**。
    func stop() {
        lock.lock()
        let snapshotStreams = streams
        let t = pollTimer
        streams.removeAll()
        pollTimer = nil
        started = false
        baselineEstablished = false
        lock.unlock()

        for (_, vs) in snapshotStreams {
            if let s = vs.stream {
                FSEventStreamStop(s)
                FSEventStreamInvalidate(s)
                FSEventStreamRelease(s)
            }
        }
        t?.cancel()
    }

    /// vault 配置变了 (Settings 里 user 加/删 vault) 后调 — tear down 全部
    /// stream 再起。
    func restart() {
        stop()
        start()
    }

    // MARK: - FSEvents stream setup

    /// 为单个 vault 起 FSEventStream。复刻 FileWatcher.swift 同样的 ARM64e
    /// PAC-safe callback 写法 (UseCFTypes flag → CFArray cast 合法)。
    private func startStream(for vault: ObsidianVault) {
        // pass vault.id via context.info — callback 把它转回来。
        let cfPaths = [vault.path] as CFArray

        // 用 Unmanaged 包一个 stable pointer (vault.id 用 strdup 复制, 避免
        // ARC 把它放走)。回收在 stop() 里 free。
        let idBytes = strdup(vault.id)
        var ctx = FSEventStreamContext()
        ctx.info = UnsafeMutableRawPointer(idBytes)
        ctx.copyDescription = nil
        // release: 在 stream invalidate 时 free 我们 strdup 的 cstring
        ctx.release = { ptr in
            if let p = ptr {
                free(UnsafeMutableRawPointer(mutating: p))
            }
        }

        let callback: FSEventStreamCallback = { _, info, count, paths, flags, _ in
            guard let info = info else { return }
            let vaultIDCStr = info.assumingMemoryBound(to: CChar.self)
            let vaultID = String(cString: vaultIDCStr)
            let cfArr = Unmanaged<CFArray>.fromOpaque(paths)
                .takeUnretainedValue()
            let pathsArr = cfArr as? [String] ?? []
            let flagsBuf = UnsafeBufferPointer(
                start: flags,
                count: Int(count)
            )
            let n = min(pathsArr.count, Int(count))
            // 通过 NotificationCenter 把事件甩到 ObsidianEmitter 里
            // (callback 是 C-funcptr, 没法直接拿到 self instance)
            for i in 0..<n {
                let payload: [String: Any] = [
                    "vault_id": vaultID,
                    "path": pathsArr[i],
                    "flags": UInt32(flagsBuf[i]),
                ]
                NotificationCenter.default.post(
                    name: .fgObsidianFSEvent,
                    object: nil,
                    userInfo: payload
                )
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
            NSLog("[FG.Obsidian] FSEventStreamCreate failed for vault %@", vault.id)
            free(UnsafeMutableRawPointer(mutating: idBytes))
            return
        }
        FSEventStreamSetDispatchQueue(s, DispatchQueue(label: "fg.obsidian.fsevents.\(vault.id)", qos: .utility))
        FSEventStreamStart(s)

        lock.lock()
        streams[vault.id] = VaultStream(vault: vault, stream: s)
        lock.unlock()

        // 接 notification — 单个 observer 处理全部 vault, 然后按 vault_id 路由
        // (如果之前 attach 过就不重 attach; FSEvent 通知 ID 不冲突)。
        // 注: 多 vault 多 stream 都 post 到同一个 fgObsidianFSEvent;
        // observer 在 init 时一次性注册到 self, 不per-vault add (见
        // attachNotificationObserverIfNeeded)。
        attachNotificationObserverIfNeeded()

        NSLog("[FG.Obsidian] FSEvents stream started for vault=%@ path=%@",
              vault.id, vault.path)
    }

    /// observer 注册 — 跨 vault 共享。lazy: 首次起 stream 时 attach 一次。
    private var fgFSObserver: NSObjectProtocol?
    private let observerLock = NSLock()
    private func attachNotificationObserverIfNeeded() {
        observerLock.lock()
        defer { observerLock.unlock() }
        if fgFSObserver != nil { return }
        let token = NotificationCenter.default.addObserver(
            forName: .fgObsidianFSEvent, object: nil, queue: nil
        ) { [weak self] note in
            guard let info = note.userInfo,
                  let vaultID = info["vault_id"] as? String,
                  let path = info["path"] as? String,
                  let rawFlags = info["flags"] as? UInt32 else { return }
            self?.handleFSEvent(vaultID: vaultID, path: path, flags: rawFlags)
        }
        fgFSObserver = token
    }

    deinit {
        if let t = fgFSObserver {
            NotificationCenter.default.removeObserver(t)
        }
    }

    // MARK: - Event handling

    private func handleFSEvent(vaultID: String, path: String, flags: UInt32) {
        // 黑名单
        if Self.shouldSkip(path: path) { return }
        // 仅 .md 文件
        guard path.hasSuffix(".md") else { return }

        lock.lock()
        guard let vault = streams[vaultID]?.vault else {
            lock.unlock()
            return
        }
        let baseline = baselineEstablished
        // dedup: 同 path 1s 内只 emit 1 条
        let now = Date()
        let last = streams[vaultID]?.lastEmit[path]
        if let last = last, now.timeIntervalSince(last) < 1.0 {
            lock.unlock()
            return
        }
        streams[vaultID]?.lastEmit[path] = now
        // cap dedup map 防爆内存. Swift 5+ 严格 exclusive access:
        // 不能在 streams[vaultID] modify 表达式右侧再读 streams[vaultID] —
        // 先拷贝出来再 filter 再写回。
        if let count = streams[vaultID]?.lastEmit.count, count > 500 {
            let cutoff = now.addingTimeInterval(-60)
            let oldMap = streams[vaultID]?.lastEmit ?? [:]
            let filtered = oldMap.filter { $0.value >= cutoff }
            streams[vaultID]?.lastEmit = filtered
        }
        lock.unlock()

        // baseline 模式: 还没建 baseline → 不 emit, 但更新 snapshot
        if !baseline {
            updateSnapshot(vaultID: vaultID, path: path)
            return
        }

        // 分类: 文件存在 → created/modified; 不存在 → deleted; rename 走 FSEvents
        // flags 判断
        let fm = FileManager.default
        let exists = fm.fileExists(atPath: path)
        let isRenamed = (flags & UInt32(kFSEventStreamEventFlagItemRenamed)) != 0
        let isCreated = (flags & UInt32(kFSEventStreamEventFlagItemCreated)) != 0
        let isRemoved = (flags & UInt32(kFSEventStreamEventFlagItemRemoved)) != 0

        let relPath = Self.relativePath(of: path, in: vault.path)
        let fileName = (path as NSString).lastPathComponent

        var eventType: String
        var fsEventLabel: String
        if isRenamed {
            eventType = "obsidian.note_renamed"
            fsEventLabel = "renamed"
        } else if !exists || isRemoved {
            eventType = "obsidian.note_deleted"
            fsEventLabel = "deleted"
        } else if isCreated {
            eventType = "obsidian.note_created"
            fsEventLabel = "created"
        } else {
            eventType = "obsidian.note_modified"
            fsEventLabel = "modified"
        }

        var payload: [String: Any] = [
            "vault_id": vault.id,
            "vault_name": vault.name,
            "rel_path": relPath,
            "abs_path": path,
            "file_name": fileName,
            "fs_event": fsEventLabel,
        ]

        // checkbox_toggled 是 modified 的特化: 如果文件 contains checkbox
        // 模式, 我们 emit 一个 obsidian.checkbox_toggled (附带主事件).
        // 不 diff 旧 vs 新内容, 只 emit "可能 toggle" 信号; 让 daemon
        // 端 cron skill 走 commitments_writer 抽。
        if eventType == "obsidian.note_modified", exists {
            if let content = try? String(contentsOfFile: path, encoding: .utf8),
               Self.containsCheckboxPattern(content) {
                var cbPayload = payload
                cbPayload["checkbox_state"] = Self.firstCheckboxState(in: content) ?? "unknown"
                self.emitEnvelope(
                    eventType: "obsidian.checkbox_toggled",
                    payload: cbPayload,
                    firedAt: Date()
                )
            }
        }

        self.emitEnvelope(eventType: eventType, payload: payload, firedAt: Date())

        // 更新 snapshot mtime 反映这次变更
        updateSnapshot(vaultID: vaultID, path: path)
    }

    // MARK: - Hourly poll (兜底)

    /// 1h 全 scan 全部 vault → diff snapshot → emit missing fields。
    private func pollAllVaults() async {
        lock.lock()
        let vaults = streams.values.map { $0.vault }
        let isBaseline = baselineEstablished
        lock.unlock()

        for vault in vaults {
            await pollOne(vault: vault, baseline: isBaseline)
        }

        if !isBaseline {
            lock.lock()
            baselineEstablished = true
            lock.unlock()
            NSLog("[FG.Obsidian] baseline established across %d vault(s)", vaults.count)
        }
    }

    private func pollOne(vault: ObsidianVault, baseline: Bool) async {
        guard vault.existsOnDisk else {
            NSLog("[FG.Obsidian] poll: vault %@ path missing — skipping", vault.id)
            return
        }
        let fm = FileManager.default
        let url = URL(fileURLWithPath: vault.path)
        guard let enumerator = fm.enumerator(
            at: url,
            includingPropertiesForKeys: [.isRegularFileKey, .contentModificationDateKey],
            options: [.skipsHiddenFiles, .skipsPackageDescendants]
        ) else {
            NSLog("[FG.Obsidian] poll: enumerator failed for vault %@", vault.id)
            return
        }

        var currentSnapshot: [String: TimeInterval] = [:]
        for case let fileURL as URL in enumerator {
            // skip dirs we don't want to recurse into (一些得在 enumerator 这层手判, FSEvents 那边也会过)
            let path = fileURL.path
            if Self.shouldSkip(path: path) {
                if let isDir = (try? fileURL.resourceValues(forKeys: [.isDirectoryKey]).isDirectory), isDir {
                    enumerator.skipDescendants()
                }
                continue
            }
            guard path.hasSuffix(".md") else { continue }
            let mtime: TimeInterval
            do {
                let values = try fileURL.resourceValues(forKeys: [.contentModificationDateKey])
                mtime = values.contentModificationDate?.timeIntervalSince1970 ?? 0
            } catch {
                continue
            }
            currentSnapshot[path] = mtime
        }

        // diff against old snapshot
        lock.lock()
        let old = streams[vault.id]?.snapshot ?? [:]
        // update first - 即使 baseline 期也要存这次结果作为下一轮 baseline
        streams[vault.id]?.snapshot = currentSnapshot
        lock.unlock()

        guard baseline else { return }  // 第一轮: 不 emit

        // 文件被加 / 被改
        for (path, mtime) in currentSnapshot {
            let relPath = Self.relativePath(of: path, in: vault.path)
            let fileName = (path as NSString).lastPathComponent
            if let oldMtime = old[path] {
                if mtime > oldMtime + 0.5 {
                    // modified (mtime 变了)
                    self.emitEnvelope(
                        eventType: "obsidian.note_modified",
                        payload: [
                            "vault_id": vault.id,
                            "vault_name": vault.name,
                            "rel_path": relPath,
                            "abs_path": path,
                            "file_name": fileName,
                            "fs_event": "modified_from_poll",
                        ],
                        firedAt: Date()
                    )
                }
            } else {
                self.emitEnvelope(
                    eventType: "obsidian.note_created",
                    payload: [
                        "vault_id": vault.id,
                        "vault_name": vault.name,
                        "rel_path": relPath,
                        "abs_path": path,
                        "file_name": fileName,
                        "fs_event": "created_from_poll",
                    ],
                    firedAt: Date()
                )
            }
        }

        // 文件被删
        for path in old.keys {
            if currentSnapshot[path] == nil {
                let relPath = Self.relativePath(of: path, in: vault.path)
                let fileName = (path as NSString).lastPathComponent
                self.emitEnvelope(
                    eventType: "obsidian.note_deleted",
                    payload: [
                        "vault_id": vault.id,
                        "vault_name": vault.name,
                        "rel_path": relPath,
                        "abs_path": path,
                        "file_name": fileName,
                        "fs_event": "deleted_from_poll",
                    ],
                    firedAt: Date()
                )
            }
        }
    }

    // MARK: - Helpers

    private func updateSnapshot(vaultID: String, path: String) {
        let mtime = (try? FileManager.default.attributesOfItem(atPath: path)[.modificationDate] as? Date)?.timeIntervalSince1970
        lock.lock()
        if mtime != nil {
            streams[vaultID]?.snapshot[path] = mtime!
        } else {
            streams[vaultID]?.snapshot[path] = 0
        }
        lock.unlock()
    }

    /// 是否要跳过这条 path. 黑名单跟 daemon-side _obsidian.py 对齐, 加上 FS
    /// 元数据 + git 之类。
    private static func shouldSkip(path: String) -> Bool {
        let skipSubstrings: [String] = [
            "/.obsidian/", "/.trash/", "/.git/", "/node_modules/",
            "/__pycache__/", "/.DS_Store", "/.swiftpm/",
        ]
        for sub in skipSubstrings where path.contains(sub) {
            return true
        }
        return false
    }

    /// 计算相对路径 (vault_root 去掉前缀). 失败时返回 file_name。
    static func relativePath(of absPath: String, in vaultRoot: String) -> String {
        var rootClean = vaultRoot
        if !rootClean.hasSuffix("/") { rootClean += "/" }
        if absPath.hasPrefix(rootClean) {
            return String(absPath.dropFirst(rootClean.count))
        }
        return (absPath as NSString).lastPathComponent
    }

    /// 文件里是否含 markdown checkbox 模式 (`- [ ]` / `- [x]` / `* [X]`).
    /// **简化版**: 只看是否含, 不做 line-level diff.
    static func containsCheckboxPattern(_ content: String) -> Bool {
        // 用 NSRegularExpression 不必要 — String.contains 足够 + 快
        return content.contains("- [ ]")
            || content.contains("- [x]")
            || content.contains("- [X]")
            || content.contains("* [ ]")
            || content.contains("* [x]")
            || content.contains("* [X]")
    }

    /// 找出第一个 checkbox 的 state ("open" | "done" | nil).
    static func firstCheckboxState(in content: String) -> String? {
        if content.contains("- [ ]") || content.contains("* [ ]") {
            return "open"
        }
        if content.contains("- [x]") || content.contains("- [X]")
            || content.contains("* [x]") || content.contains("* [X]") {
            return "done"
        }
        return nil
    }
}

// MARK: - Notification name

extension Notification.Name {
    /// FSEvents callback 用来从 C-funcptr context 跨回 ObsidianEmitter instance
    /// 的内部通道。userInfo 含 {"vault_id", "path", "flags"}。
    /// **internal — 仅同 module 用**: 别的 connector 不应该订阅这个。
    static let fgObsidianFSEvent = Notification.Name("FGObsidianFSEvent")
}
