import Cocoa
import SwiftUI
import UserNotifications
import Combine

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private var statusItem: NSStatusItem!
    private var mainWindow: NSWindow!
    private let session = FocusSession()
    private let onboarding = OnboardingState()
    private let appState = AppState()
    private let notifier = DriftNotifier()
    private let chatRegistry = AgentChatRegistry()
    private var cancellables = Set<AnyCancellable>()

    // Subsystems (wired after config loaded)
    private var watcher: AXWatcher?
    private var dispatcher: EventDispatcher?
    private var cutter: SessionCutter?
    private var compressor: Compressor?
    private var llm: LLMClient?
    private var stream: StreamCapturer?
    private var lastCaptureRowId: Int64 = 0
    private var cleanupTimer: DispatchSourceTimer?

    // Local sensors (process / focus / wifi / calendar / fs / mouse / keystroke)
    private var sensorTimer: DispatchSourceTimer?
    private let calendar = CalendarSensor()
    private var fileWatcher: FileWatcher?
    private var mouseGaze: MouseGazeWatcher?

    // Point + speak coordinator (right ⌘ hold → ask Agent)
    private var pointing: PointingCoordinator?

    // Desktop pet — small floating buddy that mirrors agent state.
    private var pet: PetController?
    /// Pure screen-event emitter. Forwards every AX
    /// `app_activated` / `focused_window_changed` event to the daemon over
    /// the existing socket via `method: "trigger"`. The daemon-side engine
    /// at ``agent-runtime/triggers/engine/`` owns all match / cooldown /
    /// prompt / agent / surface contracts. mac-app no longer reads
    /// triggers.yaml or screen_triggers.yaml.
    private var screenTriggerEngine: ScreenTriggerEngine?

    /// Reminders + Calendar 合一 connector emitter。在
    /// `applicationDidFinishLaunching` 末段 (hermes-daemon eager-spawn 回调
    /// 里) 实例化, 跟 ScreenTriggerEngine 同位置 wired。
    private var macosPimEmitter: MacosPimEmitter?

    /// Vault 监听 emitter. 启动按 config 起 N 个 FSEvents stream
    /// (per vault), 收到文件变化 → obsidian.note_* envelope → daemon。
    /// 没配置 vault 时静默 idle; user 在 Settings 里加完调 restart() 重起。
    private var obsidianEmitter: ObsidianEmitter?
    /// Vault 配置变化通知 observer token — 配置改动后 .post 这个通知,
    /// AppDelegate 接到 → emitter.restart()。
    private var obsidianVaultsChangedObserver: NSObjectProtocol?
    /// Calendar / Reminders TCC 授权变化后重建 macos_pim EventKit bridge。
    private var fgMacosPimPermissionsChangedObserver: NSObjectProtocol?
    /// Screen Recording TCC 授权变化后重新 kick 屏幕采集 loop。
    private var fgScreenRecordingPermissionsChangedObserver: NSObjectProtocol?

    /// macOS PIM reverse-RPC tool dispatcher。daemon 的 fg_tool
    /// 反向调过来时, `DefaultFgToolDispatcher.dispatch` 在标准 tool 名查不到
    /// 时 fallthrough 到这里。
    private var macosPimToolDispatcher: MacosPimToolDispatcher?

    /// Bundles for which AX already exposes structured text via `webText`,
    /// so screen-OCR is redundant noise (~0.5-2s of CPU per frame avoided).
    /// Native apps where AX exposes nothing (video players, image editors,
    /// canvas tools, IDEs without AXText) still get OCR — that's where it
    /// earns its keep.
    private static let webViewBundlePrefixes: [String] = [
        // Browsers
        "com.google.Chrome",
        "com.apple.Safari",
        "company.thebrowser.Browser",      // Arc
        "com.microsoft.edgemac",
        "org.mozilla.firefox",
        // Electron / WebView-wrapped productivity apps (verified bundle IDs)
        "com.anthropic.claudefordesktop",  // Claude Desktop
        "com.openai.codex",                 // Codex
        "com.openai.chat",                  // ChatGPT Desktop
        "com.tinyspeck.slackmacgap",       // Slack
        "notion.id",                        // Notion
        "com.linear",                       // Linear
        "com.hnc.Discord",
        "com.todesktop",                    // Cursor + many other Todesktop-wrapped apps
        "cn.trae.app",                      // TRAE
        "com.microsoft.VSCode",
        "com.exafunction.windsurf",
        // Additional Electron / WebView-wrapped apps (public bundle identifiers)
        "com.bot.pc.doubao",                // 豆包
        "com.bot.pc.doubao.browser",        // 豆包浏览器
        "com.bytedance.macos.feishu",       // 飞书（lark）
        "com.bytedance.macos.douyin",       // 抖音
        "com.tencent.xinWeChat",            // 微信
    ]

    static func shouldSkipOCRForBundle(_ bundleId: String?) -> Bool {
        guard let id = bundleId, !id.isEmpty else { return false }
        for prefix in webViewBundlePrefixes where id.hasPrefix(prefix) {
            return true
        }
        return false
    }

    static func shouldStartComputerUseBridge(
        env: [String: String] = ProcessInfo.processInfo.environment
    ) -> Bool {
        env["FG_ENABLE_COMPUTER_USE_BRIDGE"] == "1" ||
        env["FG_ENABLE_COMPUTER_USE_TOOLS"] == "1"
    }

    static func shouldStartHotkeyVoice(
        env: [String: String] = ProcessInfo.processInfo.environment
    ) -> Bool {
        env["MIRA_HOTKEY_VOICE_ENABLED"] == "1"
    }

    private static func environmentFlagEnabled(
        _ name: String,
        env: [String: String] = ProcessInfo.processInfo.environment
    ) -> Bool {
        guard let value = env[name]?.trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased() else {
            return false
        }
        return ["1", "true", "yes", "on"].contains(value)
    }

    static func shouldStartPassiveCapture(
        env: [String: String] = ProcessInfo.processInfo.environment
    ) -> Bool {
        !environmentFlagEnabled("FG_PASSIVE_CAPTURE_DISABLED", env: env)
    }

    static func shouldStartCaptureRing(
        env: [String: String] = ProcessInfo.processInfo.environment
    ) -> Bool {
        !environmentFlagEnabled("FG_CAPTURE_RING_DISABLED", env: env)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        UNUserNotificationCenter.current().delegate = notifier

        if !ConfigManager.shared.ensurePublicDefaults() {
            Log.e(Log.ui, "Could not create a safe default config; LLM features may remain disabled")
        }

        switch ConfigManager.shared.migrateStaleHermesRepoPath() {
        case .noop:
            break
        case let .migrated(from, to):
            Log.i(Log.ui,
                  "hermes_repo_path migrated: \(from.isEmpty ? "<empty>" : from) → \(to)")
        case let .writeRefused(from, to):
            Log.e(Log.ui,
                  "hermes_repo_path migration refused (config.json malformed): wanted " +
                  "\(from) → \(to). FgDaemonLaunchAgent plist fallback will keep " +
                  "the daemon healthy; user should fix config.json by hand.")
        }
        if ConfigManager.shared.migrateKimiProductRuntime() {
            Log.i(Log.ui, "Kimi product runtime migration: hermes provider/model/base_url -> Kimi Open Platform")
        }
        if ConfigManager.shared.syncExternalToolSecretsFromKeychain(
            readPassword: { service in KeychainSecretStore.password(service: service) }
        ) {
            Log.i(Log.ui, "External tool secrets synced for daemon-readable provider checks")
        }

        // Prime TCC: touching every relevant API ensures this bundle shows
        // up in the corresponding System Settings panes BEFORE the user
        // tries to grant a permission. Without this, "open pane" can land
        // on a list that doesn't yet contain us.
        Permissions.primeTCCRegistration()

        // KAIROS proactive notification pipeline.
        //   1. HermesBackend posts .fgKAIROSPing on `notify_active` event
        //      → we show a UN notification (DriftNotifier.notifyKAIROS).
        //   2. User clicks OPEN_CHAT → DriftNotifier posts .fgKAIROSOpenChat
        //      → we focus the window, switch the sidebar to Hermes, and
        //      hand the payload to KAIROSPipe (which delivers it to the
        //      currently-mounted HermesChatModel — or queues it).
        wireKAIROSObservers()

        onboarding.startPolling()

        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button {
            button.image = NSImage(systemSymbolName: "circle.grid.cross", accessibilityDescription: "Mira")
            button.toolTip = "Mira · 按住右 ⌘ 与 Agent 对话"
            // Left-click opens the window (preserves prior behaviour); right-click
            // surfaces the menu (Trace Viewer + other utility entries land there).
            // We don't attach `statusItem.menu` directly because that would replace
            // the click-to-focus action — both behaviours need to coexist.
            button.action = #selector(handleStatusItemClick(_:))
            button.target = self
            button.sendAction(on: [.leftMouseUp, .rightMouseUp])
        }
        buildStatusMenu()

        // ONE fixed window size for the lifetime of the app. Both onboarding
        // and the main shell render inside the same canvas — no setFrame
        // animation, no jitter on permission polls.
        let windowSize = NSSize(width: 1360, height: 860)
        let hosting = NSHostingController(
            rootView: AppShellView(
                session: session,
                onboarding: onboarding,
                appState: appState,
                chatRegistry: chatRegistry
            )
        )
        // CRITICAL: don't let SwiftUI's intrinsic content size drive the
        // window. The default sizingOptions includes both .preferredContentSize
        // and .intrinsicContentSize, which means a SwiftUI Spacer().frame(...)
        // chain can request infinite height and NSHostingController will
        // honor it, growing the window to thousands of pixels tall.
        // Empty options = window controls the size, SwiftUI fills it.
        hosting.sizingOptions = []
        mainWindow = NSWindow(
            contentRect: NSRect(origin: .zero, size: windowSize),
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        mainWindow.title = "Mira"
        mainWindow.titleVisibility = .hidden                  // 隐藏标题文字，让 SwiftUI 全权控制顶部
        mainWindow.titlebarAppearsTransparent = true          // 让中性画布直接顶到顶
        mainWindow.isMovableByWindowBackground = true
        mainWindow.toolbarStyle = .unifiedCompact
        mainWindow.backgroundColor = NSColor(srgbRed: 245/255, green: 245/255, blue: 245/255, alpha: 1) // Theme.canvas
        mainWindow.contentViewController = hosting
        mainWindow.delegate = self
        // Don't restore prior frame — we want a known good launch size every
        // time. macOS by default remembers the last frame ("autosave"), which
        // can leave the window in a tall+narrow shape from a previous session.
        mainWindow.setFrameAutosaveName("")
        // Force the content to the desired size, then center.
        mainWindow.setContentSize(windowSize)
        mainWindow.center()
        mainWindow.isReleasedWhenClosed = false
        // Disable window restoration entirely — if we crash, macOS won't ask
        // "do you want to reopen its windows?" on next launch.
        mainWindow.isRestorable = false
        mainWindow.makeKeyAndOrderFront(nil)
        // Hard minimum: below this, every layout (CJK title, progress dots,
        // logo column) collapses into single-character verticals — actively
        // unusable. Onboarding can still resize within reason.
        mainWindow.minSize = NSSize(width: 820, height: 620)
        NSApp.activate(ignoringOtherApps: true)

        // Bump min-size when onboarding finishes — main shell needs more room
        // for the 3-column layout.
        onboarding.$didFinish
            .removeDuplicates()
            .sink { [weak self] finished in
                guard let self else { return }
                DispatchQueue.main.async {
                    self.mainWindow.minSize = finished
                        ? NSSize(width: 1040, height: 700)
                        : NSSize(width: 820, height: 620)
                }
            }
            .store(in: &cancellables)

        // Boot subsystems if config is present
        bootSubsystems()

        // Hook session start/stop
        session.onStateChange = { [weak self] in
            self?.refreshStatusTitle()
            self?.toggleForCurrentState()
        }
        refreshStatusTitle()
    }

    private func bootSubsystems() {
        guard let cfg = ConfigLoader.load() else {
            Log.e(Log.ui, "config not loaded; LLM features disabled")
            appState.llmReady = false
            return
        }
        appState.llmReady = true

        let llm = LLMClient(config: cfg.llm)
        self.llm = llm

        let dispatcher = EventDispatcher(config: cfg)
        let cutter = SessionCutter(config: cfg)
        let compressor = Compressor(llm: llm, config: cfg)
        let watcher = AXWatcher()

        let ourBundle = Bundle.main.bundleIdentifier ?? "ai.proactive.focusguardian"
        watcher.onAttachStateChange = { [weak self] attached in
            DispatchQueue.main.async { self?.appState.axAttached = attached }
        }
        watcher.onEvent = { [weak dispatcher, weak cutter, weak self] ev in
            // Skip events from our own app — looking at FG itself shouldn't pollute the stream.
            if ev.bundleId == ourBundle { return }

            dispatcher?.ingest(ev)
            cutter?.recordEvent(app: ev.appName)
            // The pure emitter drops everything except
            // app_activated / focused_window_changed, ships those to the
            // daemon over the existing socket. Match / cooldown / agent
            // invocation live entirely server-side now (no yaml, no
            // matching, no cooldown in mac-app).
            self?.screenTriggerEngine?.process(event: ev)
            let snippet = (ev.webText?.isEmpty == false) ? ev.webText : nil
            self?.appState.appendLiveActivity(LiveActivity(
                ts: ev.timestamp,
                app: ev.appName,
                title: ev.windowTitle.isEmpty ? ev.appName : ev.windowTitle,
                role: ev.focusedRole,
                kind: LiveActivityKind.from(eventType: ev.eventType, role: ev.focusedRole),
                url: ev.url,
                documentPath: ev.documentPath,
                charCount: ev.charCount,
                cursorLine: ev.cursorLine,
                selectedText: ev.selectedText,
                webSnippet: snippet,
                placeholderText: ev.placeholderText,
                helpText: ev.helpText,
                windowStructure: ev.windowStructure
            ))
            if ev.eventType.contains("FocusedWindow") || ev.eventType.contains("ApplicationActivated") {
                if #available(macOS 14.0, *) {
                    self?.stream?.refocusToFrontmost()
                }
            }
        }

        dispatcher.onCapture = { [weak self, weak dispatcher] cap, id in
            self?.appState.bumpCaptureCount()
            self?.lastCaptureRowId = id
            // Push rolling rates into UI state so the inline stats can show
            // "120 字/min, 切窗 4 次/min" etc.
            if let r = dispatcher?.currentRates() {
                DispatchQueue.main.async {
                    guard let self else { return }
                    if self.appState.typingRatePerMin != r.typing { self.appState.typingRatePerMin = r.typing }
                    if self.appState.selectionRatePerMin != r.selection { self.appState.selectionRatePerMin = r.selection }
                    if self.appState.focusSwitchRatePerMin != r.focusSwitch { self.appState.focusSwitchRatePerMin = r.focusSwitch }
                }
            }
        }

        // Always-on screen stream
        if #available(macOS 14.0, *) {
            let stream = StreamCapturer()
            stream.onScreenshot = { [weak self] shot in
                guard let self else { return }
                self.appState.bumpScreenshotCount()
                Task {
                    // OCR is the CPU bottleneck (~0.5-2s of CPU per call).
                    // For browsers / Electron apps we already get structured
                    // text via AX `webText`, so OCR is redundant. Skip it for
                    // those bundles; native apps (videos, canvases, image
                    // editors, IDE without AX text) still get OCR.
                    let skipOCR = AppDelegate.shouldSkipOCRForBundle(shot.bundleId)
                    let ocr: String = skipOCR ? "" : await VisionOCR.extractText(from: shot.pngPath)

                    let snippet = ocr.replacingOccurrences(of: "\n", with: " ").prefix(300)
                    let cap = CaptureRecord(
                        timestamp: ISO8601.from(shot.timestamp),
                        appName: shot.appName,
                        bundleId: shot.bundleId,
                        windowTitle: shot.windowTitle,
                        eventType: "screenshot_tick",
                        focusedRole: nil,
                        focusedValue: nil,
                        url: nil,
                        contentHash: "shot:\(shot.pngPath.lastPathComponent)",
                        jsonPath: nil,
                        screenshotPath: shot.pngPath.path,
                        ocrText: snippet.isEmpty ? nil : String(snippet)
                    )
                    let newId = Store.shared.insertCapture(cap)
                    self.lastCaptureRowId = newId

                    DispatchQueue.main.async {
                        self.appState.bumpCaptureCount()
                        self.appState.appendLiveActivity(LiveActivity(
                            ts: shot.timestamp,
                            app: shot.appName,
                            title: shot.windowTitle.isEmpty ? shot.appName : shot.windowTitle,
                            role: nil,
                            kind: .screenshot,
                            screenshotPath: shot.pngPath.path,
                            ocrSnippet: snippet.isEmpty ? nil : String(snippet)
                        ))
                        self.appState.streamRunning = true
                    }
                }
            }
            stream.onStateChange = { [weak self] running in
                DispatchQueue.main.async { self?.appState.streamRunning = running }
            }
            stream.onError = { error in
                Log.e(Log.capture, "Stream error: \(error)")
            }
            self.stream = stream
            // Start the passive screen stream once at boot,
            // independent of session.isRunning. This is the **OCR fallback
            // pipeline** for native AX-silent apps (image editors, PDF
            // readers, video players, native canvases) — without it KAIROS /
            // Dream have no signal at all for those app categories.
            //
            // shouldSkipOCRForBundle (called inside onScreenshot) already
            // filters out AX-rich apps (browsers / Electron) so we only pay
            // CPU for apps where AX gave us nothing.
            //
            // Privacy: VisionOCR is an on-device Apple framework. Raw buffer
            // files are local, but selected screenshots, OCR excerpts, or
            // derived summaries can enter an explicitly enabled model-backed
            // flow. See SECURITY.md for the public data boundary.
            //
            // FG_PASSIVE_CAPTURE_DISABLED disables StreamCapturer for this
            // process, including permission-change refreshes.
            if Self.shouldStartPassiveCapture() {
                Task { await self.stream?.start() }
                Log.i(Log.capture, "passive screen capture: always-on (OCR fallback active)")
            } else {
                Log.i(Log.capture, "passive screen capture: opted-out via FG_PASSIVE_CAPTURE_DISABLED")
            }
        }

        // Ring buffer of recent screen
        // snapshots, attached to outbound trigger envelopes as
        // `screenshot_path`. Separate from the StreamCapturer above
        // (which feeds OCR + timeline insert); this buffer is short-
        // lived, cyclical, and queried by ScreenTriggerEngine.emit() through
        // latestCapturePath().
        //
        // Idempotent + self-gated on Permissions.screenRecordingGranted()
        // inside each capture tick — safe to start before TCC is granted;
        // buffer just stays empty until the user grants it.
        //
        // Opt-out via FG_CAPTURE_RING_DISABLED=1 (mirrors the passive
        // capture toggle above; useful for cost / privacy investigations).
        if Self.shouldStartCaptureRing() {
            CaptureRingBuffer.shared.start()
        } else {
            Log.i(Log.capture, "CaptureRingBuffer: opted-out via FG_CAPTURE_RING_DISABLED")
        }
        if fgScreenRecordingPermissionsChangedObserver == nil {
            let token = NotificationCenter.default.addObserver(
                forName: .fgScreenRecordingPermissionsChanged,
                object: nil,
                queue: .main
            ) { [weak self] _ in
                self?.refreshScreenCapturePipelines(reason: "permission_changed")
            }
            fgScreenRecordingPermissionsChangedObserver = token
        }

        cutter.onSessionStart = { [weak self] id in
            DispatchQueue.main.async { self?.appState.activeSessionId = id }
        }
        cutter.onSessionEnd = { [weak compressor, weak self] id, _ in
            DispatchQueue.main.async {
                guard let self else { return }
                // Clear all "session-running" UI state so the pane flips back
                // to idle (goal entry). Without this, automatic cuts (idle_gap / timeout)
                // leave the UI permanently looking "in progress".
                self.appState.activeSessionId = nil
                self.session.stop()
            }
            Task {
                await compressor?.reduceSession(id: id, goal: self?.session.goal)
                await compressor?.classifySessionFacts(sessionId: id)
                self?.appState.refreshMemoryFiles()
            }
        }

        self.dispatcher = dispatcher
        self.cutter = cutter
        self.compressor = compressor
        self.watcher = watcher

        watcher.start()
        compressor.startTicks()
        appState.refreshMemoryFiles()

        // Screenshot buffer cleanup — without this the buffer grows unbounded.
        startCleanupTimer()

        // Computer-use IPC bridge. Disabled by default; enable only for
        // eval/debug with FG_ENABLE_COMPUTER_USE_BRIDGE=1 or
        // FG_ENABLE_COMPUTER_USE_TOOLS=1. The implementation remains
        // available so the MCP stdio child can forward ScreenCaptureKit /
        // AX requests back into the GUI process when explicitly requested.
        if Self.shouldStartComputerUseBridge() {
            Task { @MainActor in CUBridgeServer.shared.start() }
        } else {
            Log.i(Log.session,
                  "CUBridgeServer disabled (set FG_ENABLE_COMPUTER_USE_BRIDGE=1 to enable)")
        }

        // ========================================================
        // Local sensors: process/CPU + Focus + Wi-Fi + Calendar +
        // FSEvents + MouseGaze + KeystrokeMeter
        // ========================================================
        startCaptureSensors()

        // ========================================================
        // Point + speak — hold right ⌘, ask while pointing.
        // ========================================================
        DispatchQueue.main.async { [weak self] in
            if Self.shouldStartHotkeyVoice() {
                self?.startPointingCoordinator(llm: llm, cfg: cfg)
            } else {
                Log.i(Log.session,
                      "PointingCoordinator disabled (set MIRA_HOTKEY_VOICE_ENABLED=1 to enable)")
            }
            // Pet has to mount AFTER PointingCoordinator so it can
            // observe the HUD controller. Same runloop tick is fine —
            // PointingCoordinator is fully initialised by the time it
            // returns.
            self?.startDesktopPet()
        }

        // Recover any orphaned active session from a previous process so the
        // user doesn't have to "start" again after a relaunch.
        recoverActiveSessionIfAny()

        // Start the daemon at app boot so memory migrations and enabled
        // background trigger/Dream services do not depend on opening chat.
        //
        // Failure is non-fatal — warmUp() logs and continues; lazy
        // path still works on first chat if eager spawn failed (e.g.
        // missing API key, missing python).
        //
        // Opt-out: FG_DAEMON_EAGER_SPAWN=0 to keep legacy lazy behavior.
        let eagerSpawnDisabled = ProcessInfo.processInfo.environment["FG_DAEMON_EAGER_SPAWN"]
            .map { ["0", "false", "no"].contains($0.lowercased()) } ?? false
        if !eagerSpawnDisabled {
            // warmUp() polls the daemon's Unix socket with a 30s
            // ceiling using Thread.sleep — running this on MAIN queue
            // freezes the entire UI for up to 30s on every cold launch.
            // Dispatch on a background queue and hop back to main only
            // for the screen-trigger engine assignment (cheap MainActor work).
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                guard let hermes = BackendRegistry.shared.active as? HermesBackend else {
                    DispatchQueue.main.async {
                        Log.i(Log.llm, "hermes-daemon eager-spawn skipped: backend not active")
                    }
                    return
                }
                hermes.warmUp()
                // ScreenTriggerEngine.start() is a no-op flag flip
                // now (no yaml read, no rule load). Self.screenTriggerEngine
                // is touched from MainActor so we still hop back.
                DispatchQueue.main.async {
                    guard let self else { return }
                    let engine = ScreenTriggerEngine(backend: hermes)
                    engine.start()
                    self.screenTriggerEngine = engine
                    Log.i(Log.llm, "screen-trigger emitter: started (pure emitter mode)")

                    let macosPimTransport = HermesBackendEmitterTransport(backend: hermes)
                    self.wireMacosPimConnector(transport: macosPimTransport, reason: "startup")
                    if self.fgMacosPimPermissionsChangedObserver == nil {
                        let token = NotificationCenter.default.addObserver(
                            forName: .fgMacosPimPermissionsChanged,
                            object: nil,
                            queue: .main
                        ) { [weak self] _ in
                            guard let self else { return }
                            self.wireMacosPimConnector(transport: macosPimTransport, reason: "permission_changed")
                        }
                        self.fgMacosPimPermissionsChangedObserver = token
                    }

                    // Obsidian FSEvents emitter — 按 config 起 N 个
                    // vault stream. 没配置 vault 时 idle。tools 在 daemon
                    // 端注册 (plugins/obsidian/), 不需要 mac-app 注册 reverse
                    // RPC dispatcher (区别于 macos_pim — obsidian 在 daemon
                    // 直接读 .md 文件, 不走 reverse-RPC fg_tool).
                    let obsTransport = HermesBackendEmitterTransport(backend: hermes)
                    let obs = ObsidianEmitter(transport: obsTransport)
                    obs.start()
                    self.obsidianEmitter = obs

                    // Settings 里 user 加/删 vault → emitter.restart() 重起
                    // FSEvents stream。token 留到 deinit 取消。
                    let token = NotificationCenter.default.addObserver(
                        forName: .fgObsidianVaultsChanged,
                        object: nil,
                        queue: .main
                    ) { [weak self] _ in
                        self?.obsidianEmitter?.restart()
                        Log.i(Log.llm, "Obsidian vault config changed → emitter restarted")
                    }
                    self.obsidianVaultsChangedObserver = token
                    Log.i(Log.llm, "Obsidian FSEvents emitter wired")
                }
            }
        }
    }

    private func wireMacosPimConnector(transport: EmitterTransport, reason: String) {
        // Calendar / Reminders TCC grants can arrive after startup. Rebuild the
        // shared EKEventStore so both event ingestion and reverse-RPC tools see
        // the fresh authorization state without requiring an app restart.
        self.macosPimEmitter?.stop()
        MacosPimToolRouter.shared.unregister()

        let pim = MacosPimEmitter(transport: transport)
        pim.start()
        self.macosPimEmitter = pim

        let dispatcher = MacosPimToolDispatcher(store: pim.eventStore)
        self.macosPimToolDispatcher = dispatcher
        MacosPimToolRouter.shared.register(dispatcher: dispatcher)
        Log.i(Log.llm, "macOS PIM emitter + tool dispatcher wired (\(reason))")
    }

    private func refreshScreenCapturePipelines(reason: String) {
        if #available(macOS 14.0, *) {
            if Self.shouldStartPassiveCapture() {
                Task { await self.stream?.start() }
            } else {
                self.stream?.stop()
            }
        }
        if Self.shouldStartCaptureRing() {
            CaptureRingBuffer.shared.start()
        } else {
            CaptureRingBuffer.shared.stop()
        }
        Log.i(Log.capture, "screen capture pipelines refreshed (\(reason))")
    }

    private func startCaptureSensors() {
        // 1. Periodic samplers (process/CPU + Wi-Fi + Focus mode).
        //    sampleAll() is read-only — it never triggers a system prompt;
        //    Focus mode just returns nil if authorization wasn't granted.
        //    We DO NOT call requestFocusAuthorization() here — that pops a
        //    system prompt and we want all permission prompts gated behind
        //    explicit user action in onboarding/settings, never on boot.
        sensorTimer?.cancel()
        let t = DispatchSource.makeTimerSource(queue: DispatchQueue(label: "fg.sensors", qos: .utility))
        t.schedule(deadline: .now() + 5, repeating: 8)   // 8s
        t.setEventHandler { SystemSensors.sampleAll() }
        t.resume()
        sensorTimer = t

        // 2. Calendar — only refresh if already authorized. Don't ask.
        //    Onboarding/Settings has the explicit "open calendar" flow.
        calendar.syncAuthorizationStatus()
        if Permissions.calendarGranted() {
            calendar.refresh()
        }
        // Refresh every 10 min (no-op when not authorized)
        Timer.scheduledTimer(withTimeInterval: 600, repeats: true) { [weak self] _ in
            self?.calendar.syncAuthorizationStatus()
            if Permissions.calendarGranted() { self?.calendar.refresh() }
        }

        // 3. FSEvents — emit fs_change capture rows
        let fw = FileWatcher()
        fw.onChange = { [weak self] change in
            self?.handleFSEvent(change)
        }
        fw.start()
        fileWatcher = fw

        // 4. MouseGazeWatcher — emit mouse_dwell capture rows
        let gaze = MouseGazeWatcher()
        gaze.onDwell = { [weak self] dwell in
            self?.handleMouseDwell(dwell)
        }
        gaze.start()
        mouseGaze = gaze

        // 5. KeystrokeMeter — start CGEventTap if user toggle ON.
        //    (Will silently fail if Input Monitoring not granted; granted via Settings.)
        if FeatureToggles.shared.inputMonitoring { KeystrokeMeter.shared.start() }

        // 6. CameraSensor — 30s/frame face count + user-present heuristic.
        //    Activates only when permission granted AND user toggle ON.
        if FeatureToggles.shared.camera && Permissions.cameraGranted() {
            CameraSensor.shared.start()
        }
        Timer.scheduledTimer(withTimeInterval: 60, repeats: true) { _ in
            let want = FeatureToggles.shared.camera && Permissions.cameraGranted()
            if want && !CameraSensor.shared.attached {
                CameraSensor.shared.start()
            } else if !want && CameraSensor.shared.attached {
                CameraSensor.shared.stop()
            }
        }

        // Wire toggles → sensor lifecycle so user toggles take effect immediately.
        let toggles = FeatureToggles.shared
        toggles.$camera
            .removeDuplicates()
            .sink { on in
                if on && Permissions.cameraGranted() {
                    CameraSensor.shared.start()
                } else if !on {
                    CameraSensor.shared.stop()
                }
            }
            .store(in: &cancellables)
        toggles.$inputMonitoring
            .removeDuplicates()
            .sink { on in
                if on {
                    KeystrokeMeter.shared.start()
                    if Self.shouldStartHotkeyVoice() {
                        PointingHotkey.shared.start()
                    } else {
                        PointingHotkey.shared.stop()
                    }
                } else {
                    KeystrokeMeter.shared.stop()
                    PointingHotkey.shared.stop()
                }
            }
            .store(in: &cancellables)
    }

    /// Whether the point+speak HUD is currently in recording state. When
    /// true, we tint the status bar icon red so the user has a global
    /// "I'm recording right now" cue regardless of which app they're in.
    private var pointingIsRecording: Bool = false

    @MainActor
    private func startDesktopPet() {
        guard let coord = pointing else { return }   // need HUD reference
        let p = PetController()
        p.start(
            hud: coord.hud,
            onClickToFocus: { [weak self] in
                guard let self else { return }
                self.mainWindow.makeKeyAndOrderFront(nil)
                NSApp.activate(ignoringOtherApps: true)
                NotificationCenter.default.post(
                    name: .fgSwitchSidebarTab,
                    object: nil,
                    userInfo: ["tab": SidebarTab.hermes.rawValue]
                )
            }
        )
        self.pet = p
    }

    @MainActor
    private func startPointingCoordinator(llm: LLMClient, cfg: AppConfig) {
        guard Self.shouldStartHotkeyVoice() else {
            Log.i(Log.session,
                  "PointingCoordinator start skipped (MIRA_HOTKEY_VOICE_ENABLED not set)")
            return
        }
        let coord = PointingCoordinator(llm: llm, config: cfg)
        // Mirror HUD state to the status bar icon.
        coord.hud.$state
            .removeDuplicates()
            .sink { [weak self] s in
                guard let self else { return }
                let recording: Bool
                if case .recording = s { recording = true } else { recording = false }
                if self.pointingIsRecording != recording {
                    self.pointingIsRecording = recording
                    self.refreshStatusTitle()
                }
            }
            .store(in: &cancellables)
        coord.sessionContextProvider = { [weak self] in
            self?.pointingSessionSnapshot() ?? ""
        }
        // Do not wire `coord.onAnchorTurn` to the dialog chat model:
        // PointingCoordinator already persists and dispatches the turn.
        // A second consumer would duplicate both the user turn and model
        // request. The hook has no live consumer here.
        coord.start()
        self.pointing = coord
        Log.i(Log.session, "PointingCoordinator started (right ⌘ hold ≥250ms)")
    }

    /// Compact session+activity context the point+speak agent can use to
    /// answer "is this on-task" type questions. Kept short on purpose.
    private func pointingSessionSnapshot() -> String {
        var parts: [String] = []
        if let goal = self.session.isRunning ? self.session.goal : nil, !goal.isEmpty {
            parts.append("当前目标：\(goal)")
        } else {
            parts.append("当前没有进行中的会话")
        }
        // Last 3 live activities — gives "what app/title was just on screen"
        let recent = self.appState.liveActivities.prefix(3).map {
            "- \($0.app) · \($0.title.prefix(60))"
        }
        if !recent.isEmpty {
            parts.append("最近活动：\n\(recent.joined(separator: "\n"))")
        }
        let cal = self.calendar.promptSummary()
        if !cal.isEmpty {
            parts.append(cal)
        }
        return parts.joined(separator: "\n\n")
    }

    private func handleFSEvent(_ ch: FileWatcher.FileChange) {
        // Emit a capture row tagged fs_change so timeline/agent can see it.
        let cap = CaptureRecord(
            timestamp: ISO8601.from(ch.timestamp),
            appName: "(filesystem)",
            bundleId: nil,
            windowTitle: (ch.path as NSString).lastPathComponent,
            eventType: "fs_\(ch.kind.rawValue)",
            focusedRole: nil,
            focusedValue: nil,
            url: nil,
            contentHash: "fs:\(ch.path)|\(ch.timestamp.timeIntervalSince1970)",
            jsonPath: nil,
            screenshotPath: nil,
            ocrText: nil,
            documentPath: ch.path
        )
        let id = Store.shared.insertCapture(cap)
        lastCaptureRowId = id
        DispatchQueue.main.async { [weak self] in
            self?.appState.bumpCaptureCount()
            self?.appState.appendLiveActivity(LiveActivity(
                ts: ch.timestamp,
                app: "文件",
                title: (ch.path as NSString).lastPathComponent,
                role: nil,
                kind: .axOther("fs_\(ch.kind.rawValue)"),
                documentPath: ch.path
            ))
        }
    }

    private func handleMouseDwell(_ d: MouseGazeWatcher.MouseDwell) {
        // Compose a synthetic capture for "what was the cursor lingering on"
        let title = d.title ?? d.value ?? d.url ?? d.role ?? ""
        let cap = CaptureRecord(
            timestamp: ISO8601.from(d.timestamp),
            appName: d.app ?? "",
            bundleId: d.bundleId,
            windowTitle: title,
            eventType: "mouse_dwell",
            focusedRole: d.role,
            focusedValue: d.value,
            url: d.url,
            contentHash: "dwell:\(d.timestamp.timeIntervalSince1970)|\(title.prefix(60))",
            jsonPath: nil,
            screenshotPath: nil,
            ocrText: nil
        )
        let id = Store.shared.insertCapture(cap)
        lastCaptureRowId = id
        DispatchQueue.main.async { [weak self] in
            self?.appState.bumpCaptureCount()
            self?.appState.appendLiveActivity(LiveActivity(
                ts: d.timestamp,
                app: d.app ?? "光标",
                title: title.isEmpty ? (d.role ?? "—") : title,
                role: d.role,
                kind: .axOther("mouse_dwell"),
                url: d.url,
                selectedText: d.value
            ))
        }
    }

    private func startCleanupTimer() {
        cleanupTimer?.cancel()
        let t = DispatchSource.makeTimerSource(queue: DispatchQueue(label: "fg.cleanup", qos: .background))
        t.schedule(deadline: .now() + 120, repeating: 1800)  // 2 min initial, every 30 min
        t.setEventHandler { [weak self] in
            if #available(macOS 14.0, *) {
                self?.stream?.cleanup(retainHours: 6)
            }
        }
        t.resume()
        cleanupTimer = t
    }

    private func recoverActiveSessionIfAny() {
        // If DB has an active session row left from a prior crash/relaunch,
        // either close it (if too stale) or resume it as the current session.
        guard let row = Store.shared.currentActiveSession() else { return }
        let started = ISO8601.parse(row.startTs) ?? Date()
        let ageMinutes = Date().timeIntervalSince(started) / 60

        if ageMinutes > 20 {
            // Too old to safely resume — close it cleanly.
            Store.shared.closeSession(id: row.id, endTs: ISO8601.now(), primaryApp: row.primaryApp ?? "", cutReason: "process_restart")
            Log.i(Log.session, "closed stale active session id=\(row.id) (\(Int(ageMinutes))m old) on relaunch")
            return
        }

        // Resume in memory so UI + agent + stream pick up where we left off.
        Log.i(Log.session, "resuming active session id=\(row.id) goal=\(row.goal ?? "")")
        if let goal = row.goal, !goal.isEmpty {
            // Mark FocusSession as running with the existing goal & start time
            session.resumeFromDB(goal: goal, startTs: started)
            // Trigger the side-effects (cutter + agent + stream)
            toggleForCurrentState()
        } else {
            Store.shared.closeSession(id: row.id, endTs: ISO8601.now(), primaryApp: row.primaryApp ?? "", cutReason: "no_goal_on_relaunch")
        }
    }

    // MARK: - KAIROS proactive notification wiring

    private func wireKAIROSObservers() {
        // 1. Daemon → mac-app: KAIROS just decided to ping the user.
        //    Show a UN notification. The notification carries the full
        //    payload so DriftNotifier's didReceive handler can rebuild it
        //    on user action.
        NotificationCenter.default.publisher(for: .fgKAIROSPing)
            .receive(on: DispatchQueue.main)
            .sink { [weak self] note in
                guard let self else { return }
                guard let payload = KAIROSNotifyPayload.fromUserInfo(note.userInfo) else {
                    Log.e(Log.session, "KAIROS ping with empty/missing payload")
                    return
                }
                self.notifier.notifyKAIROS(payload: payload)
            }
            .store(in: &cancellables)

        // 2. User clicked OPEN_CHAT on a KAIROS notification → focus window,
        //    flip sidebar to Hermes, hand the payload to the chat pipe.
        //    Hop into a @MainActor task because KAIROSPipe is main-isolated
        //    (its `model` is a SwiftUI @StateObject) — Combine's sink closure
        //    is nonisolated even with .receive(on: .main), so we need an
        //    explicit Task to satisfy strict concurrency.
        NotificationCenter.default.publisher(for: .fgKAIROSOpenChat)
            .receive(on: DispatchQueue.main)
            .sink { [weak self] note in
                guard let self else { return }
                guard let payload = KAIROSNotifyPayload.fromUserInfo(note.userInfo) else { return }
                Task { @MainActor in
                    self.handleKAIROSOpenChat(payload: payload)
                }
            }
            .store(in: &cancellables)

        // Source-agnostic trigger + cron service_notice surface.
        // HermesBackend fans `trigger_result` and (sessionID-stamped)
        // `service_notice` into this notification. Fires only for
        // surface_type=user_notify outcomes whose final response was
        // non-empty + non-[SILENT] (memory_only / silent_action paths run
        // the agent but skip notification — same intent contract as
        // heartbeat). The screen path uses this generic
        // subscriber.
        NotificationCenter.default.publisher(for: .fgTriggerFired)
            .receive(on: DispatchQueue.main)
            .sink { [weak self] note in
                guard let self else { return }
                let info = note.userInfo ?? [:]
                let surface = info["surface_type"] as? String ?? "user_notify"
                let source = info["source"] as? String ?? ""
                let body = info["final_response"] as? String ?? ""
                let ruleID = info["rule_id"] as? String ?? ""
                let sessionID = info["session_id"] as? String ?? ""
                let decision = info["decision"] as? String ?? ""
                if surface != "user_notify" {
                    Log.i(
                        Log.session,
                        "trigger result captured for local diagnostics source=\(source) rule=\(ruleID) decision=\(decision) surface=\(surface) session=\(sessionID)"
                    )
                    if !sessionID.isEmpty {
                        NotificationCenter.default.post(
                            name: .fgAgentSessionUpdated,
                            object: nil,
                            userInfo: [
                                "session_id": sessionID,
                                "session_type": "trigger",
                                "turn_count": 0,
                            ]
                        )
                    }
                    return
                }
                // Preserve the producer's event discriminator in the
                // notification metadata.
                let eventType = info["event_type"] as? String ?? ""
                self.notifier.notifyTriggerResult(
                    source: source,
                    ruleID: ruleID,
                    body: body,
                    sessionID: sessionID,
                    eventType: eventType,
                )
            }
            .store(in: &cancellables)
    }

    @MainActor
    private func handleKAIROSOpenChat(payload: KAIROSNotifyPayload) {
        // Bring the app forward — UN .foreground option already activates
        // us, but if the user dismissed the window earlier we still need
        // makeKeyAndOrderFront.
        mainWindow.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        // Switch sidebar to Hermes pane. AppShellView observes
        // .fgSwitchSidebarTab and animates the tab change.
        NotificationCenter.default.post(
            name: .fgSwitchSidebarTab,
            object: nil,
            userInfo: ["tab": SidebarTab.hermes.rawValue]
        )

        // Deep-link to the specific KAIROS session row in the
        // sidebar. HermesChatPaneView observes this and loads the session
        // (with messages_history pre-seeded by the daemon) — the user
        // lands on the conversation and can reply, with the daemon
        // already holding the right messages stack.
        if let sid = payload.kairosSessionID {
            NotificationCenter.default.post(
                name: .fgOpenAgentSession,
                object: nil,
                userInfo: ["session_id": sid]
            )
            Log.i(Log.session, "KAIROS open-chat: deep-link to session \(sid)")
        } else {
            KAIROSPipe.shared.inject(payload)
        }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            mainWindow.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
        }
        return true
    }

    @objc private func focusMainWindow() {
        mainWindow.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    // Status-item menu construction. Left-click on the menu bar icon
    // still focuses the main window (legacy behaviour); right-click pops the
    // menu, which exposes utility entries like the Trace Viewer.
    private var statusItemMenu: NSMenu?

    private func buildStatusMenu() {
        let menu = NSMenu()
        menu.autoenablesItems = false

        let showItem = NSMenuItem(
            title: "Show Window",
            action: #selector(focusMainWindow),
            keyEquivalent: ""
        )
        showItem.target = self
        menu.addItem(showItem)

        if developerDiagnosticsEnabled {
            menu.addItem(NSMenuItem.separator())

            let traceItem = NSMenuItem(
                title: "Open Trace Viewer",
                action: #selector(openTraceViewer),
                keyEquivalent: ""
            )
            traceItem.target = self
            traceItem.toolTip = "Open the trace platform UI (http://127.0.0.1:9711)"
            menu.addItem(traceItem)
        }

        menu.addItem(NSMenuItem.separator())

        let quitItem = NSMenuItem(
            title: "Quit Mira",
            action: #selector(NSApplication.terminate(_:)),
            keyEquivalent: "q"
        )
        quitItem.target = NSApp
        menu.addItem(quitItem)

        statusItemMenu = menu
    }

    private var developerDiagnosticsEnabled: Bool {
        for key in ["FG_DEVELOPER_DIAGNOSTICS", "FG_LEGACY_TABS"] {
            guard let value = ProcessInfo.processInfo.environment[key]?.lowercased() else {
                continue
            }
            if ["1", "true", "yes", "on"].contains(value) {
                return true
            }
        }
        return false
    }

    @objc private func handleStatusItemClick(_ sender: NSStatusBarButton) {
        let event = NSApp.currentEvent
        let isRightClick = event?.type == .rightMouseUp
            || (event?.modifierFlags.contains(.control) ?? false)
        if isRightClick, let menu = statusItemMenu {
            statusItem.menu = menu
            statusItem.button?.performClick(nil)
            // After the menu dismisses, detach it so the next left-click
            // routes through `action` again instead of opening the menu.
            DispatchQueue.main.async { [weak self] in
                self?.statusItem.menu = nil
            }
        } else {
            focusMainWindow()
        }
    }

    @objc private func openTraceViewer() {
        guard let url = URL(string: "http://127.0.0.1:9711/") else { return }
        NSWorkspace.shared.open(url)
    }

    private func toggleForCurrentState() {
        if session.isRunning {
            cutter?.start(goal: session.goal)
        } else {
            cutter?.stop()
        }
    }

    private func refreshStatusTitle() {
        DispatchQueue.main.async { [weak self] in
            guard let self, let button = self.statusItem.button else { return }
            if self.pointingIsRecording {
                // Recording — strong red dot to make it obvious anywhere on screen
                button.title = " ●"
                let cfg = NSImage.SymbolConfiguration(paletteColors: [.systemRed])
                let img = NSImage(systemSymbolName: "mic.circle.fill", accessibilityDescription: "Recording…")?
                    .withSymbolConfiguration(cfg)
                button.image = img
                return
            }
            button.title = ""
            if self.session.isRunning {
                button.image = NSImage(systemSymbolName: "circle.grid.cross.fill", accessibilityDescription: "Mira")
            } else {
                button.image = NSImage(systemSymbolName: "circle.grid.cross", accessibilityDescription: "Mira")
            }
        }
    }
}

enum LiveActivityKind: Equatable {
    case screenshot
    case axFocusWindow
    case axTitle
    case axAppActivated
    case axAppDeactivated
    case axAppHidden
    case axAppShown
    case axElementFocus
    case axSelection         // user selected text or moved caret
    case axValueChanged      // text in a field changed (typing)
    case axMainWindowChanged
    case axWindowMoved
    case axWindowResized
    case axMinimized
    case axDeminimized
    case axMenuItemSelected
    case axAnnouncement
    case axOther(String)

    /// Classify an AX event into a UI kind. The `role` parameter is the
    /// AX role of the focused element — passed in so we can distinguish
    /// "user is typing in a textarea" from "some image's value bounced".
    static func from(eventType: String, role: String? = nil) -> LiveActivityKind {
        if eventType.contains("FocusedWindow") { return .axFocusWindow }
        if eventType.contains("Title") { return .axTitle }
        if eventType.contains("ApplicationActivated") { return .axAppActivated }
        if eventType.contains("ApplicationDeactivated") { return .axAppDeactivated }
        if eventType.contains("ApplicationHidden") { return .axAppHidden }
        if eventType.contains("ApplicationShown") { return .axAppShown }
        if eventType.contains("FocusedUIElement") { return .axElementFocus }
        if eventType.contains("SelectedText") { return .axSelection }
        if eventType.contains("ValueChanged") {
            // Only call it "typing" if we were on a real text role.
            let textRoles: Set<String> = ["AXTextField", "AXTextArea", "AXComboBox"]
            if let r = role, textRoles.contains(r) { return .axValueChanged }
            return .axOther(eventType)
        }
        if eventType.contains("MainWindow") { return .axMainWindowChanged }
        if eventType.contains("WindowMoved") { return .axWindowMoved }
        if eventType.contains("WindowResized") { return .axWindowResized }
        if eventType.contains("Miniaturized") && !eventType.contains("Demin") { return .axMinimized }
        if eventType.contains("Deminiaturized") { return .axDeminimized }
        if eventType.contains("MenuItemSelected") { return .axMenuItemSelected }
        if eventType.contains("Announcement") { return .axAnnouncement }
        return .axOther(eventType)
    }

    /// Short human label shown in the UI.
    var label: String {
        switch self {
        case .screenshot: return "截屏"
        case .axFocusWindow: return "切窗口"
        case .axTitle: return "标题变"
        case .axAppActivated: return "激活"
        case .axAppDeactivated: return "失焦"
        case .axAppHidden: return "藏起"
        case .axAppShown: return "显示"
        case .axElementFocus: return "焦点"
        case .axSelection: return "选/移光标"
        case .axValueChanged: return "在打字"
        case .axMainWindowChanged: return "主窗口"
        case .axWindowMoved: return "拖窗口"
        case .axWindowResized: return "调大小"
        case .axMinimized: return "最小化"
        case .axDeminimized: return "拉回"
        case .axMenuItemSelected: return "点菜单"
        case .axAnnouncement: return "系统播报"
        case .axOther: return "AX"
        }
    }

    /// SF Symbols name for the row glyph.
    var symbol: String {
        switch self {
        case .screenshot: return "camera.viewfinder"
        case .axFocusWindow: return "macwindow.on.rectangle"
        case .axTitle: return "pencil.line"
        case .axAppActivated: return "app.badge"
        case .axAppDeactivated: return "app.dashed"
        case .axAppHidden: return "eye.slash"
        case .axAppShown: return "eye"
        case .axElementFocus: return "cursorarrow.rays"
        case .axSelection: return "selection.pin.in.out"
        case .axValueChanged: return "keyboard"
        case .axMainWindowChanged: return "rectangle.on.rectangle"
        case .axWindowMoved: return "arrow.up.and.down.and.arrow.left.and.right"
        case .axWindowResized: return "arrow.up.left.and.down.right.magnifyingglass"
        case .axMinimized: return "arrow.down.to.line.compact"
        case .axDeminimized: return "arrow.up.to.line.compact"
        case .axMenuItemSelected: return "line.3.horizontal.decrease.circle"
        case .axAnnouncement: return "speaker.wave.2"
        case .axOther: return "dot.radiowaves.left.and.right"
        }
    }
}

struct LiveActivity: Identifiable, Equatable {
    let id = UUID()
    let ts: Date
    let app: String
    let title: String
    let role: String?
    var kind: LiveActivityKind = .screenshot
    var screenshotPath: String? = nil
    var ocrSnippet: String? = nil

    // Rich AX bits — render in the row when present.
    var url: String? = nil
    var documentPath: String? = nil
    var charCount: Int? = nil
    var cursorLine: Int? = nil
    var selectedText: String? = nil
    var webSnippet: String? = nil
    var placeholderText: String? = nil
    var helpText: String? = nil
    var windowStructure: String? = nil
}

final class AppState: ObservableObject {
    @Published var llmReady: Bool = false
    @Published var activeSessionId: Int64? = nil
    @Published var liveActivities: [LiveActivity] = []
    @Published var captureCount: Int = 0
    @Published var screenshotCount: Int = 0
    @Published var streamRunning: Bool = false
    @Published var memoryFiles: [String] = []
    @Published var typingRatePerMin: Int = 0
    @Published var selectionRatePerMin: Int = 0
    @Published var focusSwitchRatePerMin: Int = 0
    @Published var axAttached: Bool = false

    func appendLiveActivity(_ activity: LiveActivity) {
        DispatchQueue.main.async {
            self.liveActivities.insert(activity, at: 0)
            if self.liveActivities.count > 80 { self.liveActivities = Array(self.liveActivities.prefix(80)) }
        }
    }

    func attachScreenshotToLatest(path: String, ocr: String) {
        DispatchQueue.main.async {
            guard !self.liveActivities.isEmpty else { return }
            var first = self.liveActivities[0]
            first.screenshotPath = path
            let snippet = ocr.replacingOccurrences(of: "\n", with: " ").prefix(120)
            first.ocrSnippet = snippet.isEmpty ? nil : String(snippet)
            self.liveActivities[0] = first
        }
    }

    func bumpCaptureCount() {
        DispatchQueue.main.async { self.captureCount += 1 }
    }

    func bumpScreenshotCount() {
        DispatchQueue.main.async { self.screenshotCount += 1 }
    }

    func refreshMemoryFiles() {
        DispatchQueue.main.async {
            let files = MemoryStore().listFiles().map { $0.url.lastPathComponent }
            self.memoryFiles = files
        }
    }
}
