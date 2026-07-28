import Cocoa

/// Stitches the four pieces of the point+speak interaction together:
///
///   1. PointingHotkey       → "user pressed talk, user released talk"
///   2. PointingAnchorCapturer → capture one screenshot when the turn submits
///   3. SpeechCapturer       → record + transcribe while held
///   4. PointingAgent        → answer (anchor + transcript → LLM)
///   5. PointingHUDController → show state through the whole flow
///
/// The default runtime path captures the screen **on submit**, immediately
/// before dispatching to the model. This avoids stale early screenshots and
/// keeps the voice context to one image.
///
/// Lives on the main actor — UI, audio engine, AX, and SC capture all need
/// main-thread access.
@MainActor
final class PointingCoordinator {

    private let hotkey = PointingHotkey.shared
    private let speech = SpeechCapturer()
    let hud = PointingHUDController()
    /// Apple-Intelligence-style screen-edge gradient overlay. Spans the
    /// full main display, click-through, fades in on right ⌘ tap and
    /// stays alive across the listening → thinking → speaking phases of
    /// each voice turn. Tear-down is idempotent and runs on every exit
    /// path (final-answer / error / ESC) so the border can't get stuck
    /// painted on screen if a state machine somewhere drops a callback.
    /// Disabled at startup via `FG_VOICE_BORDER_DISABLED=1`.
    let voiceBorder = VoiceWakeBorderOverlay()
    /// Legacy direct point-and-speak agent kept for debug fallback. The
    /// default hot-key path routes through the shared backend
    /// registry so voice and dialog inputs use the same runtime.
    private let agent: PointingAgent
    /// Legacy direct CLI bridge retained for debug fallback.
    /// Default hot-key turns do not route through this bridge.
    private let claude: ClaudeCLIBridge
    /// Optional TTS client — speaks the agent's answer aloud.
    /// Lazily initialized when answer arrives, since each utterance opens
    /// a fresh WebSocket.
    private let tts: VolcTTSClient?

    private var captureTask: Task<Void, Never>?
    /// SFSpeech/Volc ASR can report a socket-close error immediately after
    /// delivering the final transcript. Once we have that final transcript,
    /// the voice turn has moved into screenshot + Hermes execution; a late
    /// transport close must not tear down the thinking border.
    private var speechFinalReceived = false

    /// Buffer used to feed assistant text deltas into the TTS sentence
    /// flusher. We accumulate until a sentence-ending punctuation mark
    /// (or 40-char overflow), then push the chunk into TTS so the user
    /// hears the start of the answer while claude is still thinking.
    private var ttsSentenceBuf = ""
    /// Live state for the active hot-key turn.
    private struct ActiveHotkeyTurn {
        let question: String
        let assistantTurnID: String
        var spokenAnything: Bool = false
        var fullText: String = ""
    }
    private var active: ActiveHotkeyTurn?

    init(llm: LLMClient, config: AppConfig) {
        self.agent = PointingAgent(llm: llm, config: config)
        // Bind the legacy debug bridge to the shared conversation session id.
        // Default turns use BackendRegistry instead.
        let sessionID = ConversationStore.shared.ensureActiveSession()
        self.claude = ClaudeCLIBridge(sessionId: sessionID)
        // Wire up the SAUC bigmodel ASR backend if volc creds are present.
        if let asr = config.volc?.asr {
            self.speech.asrConfig = VolcASRClient.Config.make(
                appKey: asr.appKey,
                accessKey: asr.accessKey,
                resourceID: asr.resourceID
            )
        }
        if let t = config.volc?.tts {
            let client = VolcTTSClient(config: VolcTTSClient.Config.make(
                appID: t.appID,
                accessKey: t.accessKey,
                speaker: t.speaker
            ))
            client.onError = { msg in
                Log.e(Log.session, "TTS volc failed (\(msg)) — staying silent (fallback disabled)")
            }
            self.tts = client
        } else {
            self.tts = nil
        }
        wire()
    }

    /// Inject session context (current goal, recent activity etc.) so the
    /// agent can answer "is this on-task" type questions.
    var sessionContextProvider: (() -> String)? {
        get { agent.sessionContextProvider }
        set { agent.sessionContextProvider = newValue }
    }

    /// Optional observer: fires whenever a fresh anchor + transcript pair
    /// is ready. Debug-only consumers may mirror the payload into a legacy
    /// CLI session. The normal HUD answer flow runs unconditionally.
    var onAnchorTurn: ((_ anchor: PointingAnchor, _ transcript: String) -> Void)?

    func start() {
        guard ProcessInfo.processInfo.environment["MIRA_HOTKEY_VOICE_ENABLED"] == "1" else {
            Log.i(Log.ui, "PointingCoordinator hotkey disabled (set MIRA_HOTKEY_VOICE_ENABLED=1)")
            return
        }
        // Hotkey requires Input Monitoring — same TCC class as KeystrokeMeter.
        // Only attach if user toggle ON. (AppDelegate also re-runs this on
        // toggle flip via FeatureToggles.shared.$inputMonitoring sink.)
        if FeatureToggles.shared.inputMonitoring {
            hotkey.start()
        }
        // Don't start mic/speech proactively — request only on first use, so
        // the user sees the prompt at a meaningful moment.
    }

    func stop() {
        hotkey.stop()
        speech.cancel()
        captureTask?.cancel()
        voiceBorder.dismiss()
    }

    // MARK: - Wiring

    private func wire() {
        hotkey.onToggle = { [weak self] in self?.handleToggle() }
        hotkey.onCancel = { [weak self] in self?.handleEscape() }
        hud.onStopRequested = { [weak self] in
            guard let self, self.hotkey.phase == .recording else { return }
            self.stopRecordingAndSubmit()
        }
        hud.onCancelRequested = { [weak self] in
            guard let self, self.hotkey.phase == .recording else { return }
            self.handleEscape()
        }

        speech.onState = { [weak self] state in
            self?.handleSpeechState(state)
        }
        speech.onFinal = { [weak self] text in
            self?.handleSpeechFinal(text)
        }
        speech.onError = { [weak self] msg in
            guard let self else { return }
            if self.shouldIgnoreLateSpeechError(msg) {
                Log.i(Log.ui, "POINT: ignored late ASR error after final transcript: \(msg)")
                return
            }
            self.hotkey.phase = .idle
            self.hud.setError("ASR 错误：\(msg)", autoDismiss: 6)
            // ASR exploded — no agent turn, no TTS, nothing else will
            // dismiss the border for us. Pull it down now.
            self.voiceBorder.dismiss()
        }
        speech.onSiriDictationDisabled = { [weak self] in
            self?.handleSiriDictationDisabled()
        }

        // Claude streaming callbacks — drives the HUD + TTS for hot-key
        // turns. We treat text deltas as the agent's spoken voice, push
        // sentence-sized chunks into TTS, and mirror everything into
        // ConversationStore so the dialog tab updates in real time.
        claude.onDelta = { [weak self] delta in
            guard let self else { return }
            // Only TEXT deltas should drive HUD/TTS. Tool-use partial
            // json or thinking blocks are noise here — claude shows
            // them in the dialog tab's tool cards.
            guard delta.blockKind == .text else { return }
            self.handleClaudeTextDelta(delta.textChunk)
        }
        claude.onToolUseStarted = { [weak self] name, _ in
            guard let self, let active = self.active else { return }
            ConversationStore.shared.recordToolCall(turnID: active.assistantTurnID,
                                                    name: name, argsPreview: "")
            // Surface tool activity on the HUD too so the user sees
            // "looking at screen…" rather than a blank pause.
            let chinese = self.toolFriendlyName(name)
            self.hud.setThinking(question: active.question + "  · " + chinese)
        }
        claude.onToolUseInputClosed = { [weak self] name, _, args in
            guard let self, let active = self.active else { return }
            ConversationStore.shared.recordToolCall(turnID: active.assistantTurnID,
                                                    name: name,
                                                    argsPreview: String(args.prefix(200)))
        }
        claude.onToolResult = { [weak self] _, result in
            guard let self, let active = self.active else { return }
            // Match the most recent unresolved tool call by name —
            // the store records the result onto whichever name still
            // has no result.
            if let last = ConversationStore.shared.liveTurns
                .first(where: { $0.id == active.assistantTurnID })?
                .tools.last(where: { $0.resultPreview == nil }) {
                ConversationStore.shared.recordToolResult(turnID: active.assistantTurnID,
                                                          toolName: last.name,
                                                          resultPreview: String(result.prefix(400)))
            }
        }
        claude.onFinalMessage = { [weak self] finalText in
            self?.handleClaudeFinal(finalText: finalText)
        }
        claude.onError = { [weak self] msg in
            guard let self else { return }
            let visible = "Mira 调用失败：\(msg)"
            self.hud.setError(visible)
            self.speechFinalReceived = false
            if let active = self.active {
                ConversationStore.shared.closeAssistantTurn(turnID: active.assistantTurnID,
                                                            finalText: visible)
                self.active = nil
            }
            self.tts?.cancel()
            // Error path — dismiss the border so the user doesn't see
            // the gradient sitting there forever after a failed turn.
            self.voiceBorder.dismiss()
        }

        // Border lifecycle: dismiss on TTS playback end. This is the
        // user-facing "the answer is done" moment. We deliberately do
        // NOT dismiss on `handleClaudeFinal` — text-final fires the
        // moment Claude finishes streaming, but TTS may still have
        // 5-15s of audio buffered to play. Killing the border then
        // would feel wrong: the screen goes quiet but Claude's voice
        // is still talking.
        //
        // Failure mode this handles: TTS finishes naturally → onSpeakEnd
        // fires → border fades out. If TTS errors mid-playback, onError
        // fires first; we tear down the border there (see onError handler
        // above this block).
        tts?.onSpeakEnd = { [weak self] in
            guard let self else { return }
            Task { @MainActor in self.voiceBorder.dismiss() }
        }
        // If TTS errors out at WebSocket setup (no audio ever plays),
        // onSpeakEnd may never fire. Dismiss on TTS error too, on top
        // of what claude.onError already did. The dismiss() call is
        // idempotent so double-firing is safe.
        let priorOnError = tts?.onError
        tts?.onError = { [weak self] msg in
            priorOnError?(msg)
            guard let self else { return }
            Task { @MainActor in self.voiceBorder.dismiss() }
        }
    }

    /// Map a tool name to a short Chinese label for the HUD's "thinking"
    /// state, so the user sees what's happening without reading English.
    private func toolFriendlyName(_ name: String) -> String {
        switch name {
        case let s where s.contains("vision"): return "看屏幕中…"
        case let s where s.contains("query_timeline"):    return "查时间线…"
        case let s where s.contains("query_memory"):      return "查记忆…"
        case let s where s.contains("Read"):              return "读取文件…"
        case let s where s.contains("Bash"):              return "执行命令…"
        case let s where s.contains("Edit"):              return "编辑文件…"
        case let s where s.contains("Grep"):              return "搜索代码…"
        case let s where s.contains("Glob"):              return "搜索文件…"
        case let s where s.contains("Web"):               return "上网查…"
        default: return "用工具…"
        }
    }

    /// macOS 26 requires the system Dictation switch to be ON for
    /// SFSpeechRecognizer to produce results — even with on-device recognition.
    /// We can't detect this state, only react to the task's error. Show a
    /// clear actionable message and open the Dictation pane.
    private func handleSiriDictationDisabled() {
        Log.e(Log.ui, "POINT: Siri/Dictation disabled — opening Settings")
        hotkey.phase = .idle
        hud.setError("请在「系统设置 › 键盘 › 听写」中打开听写。已为你打开设置。",
                     autoDismiss: 8)
        Permissions.openDictationPane()
        // Dictation off — abort and pull the border down. Without this
        // the gradient would sit glowing while the user opens Settings.
        voiceBorder.dismiss()
    }

    // MARK: - Toggle flow

    /// Called by the hotkey when right ⌘ was tapped cleanly. We use our own
    /// state to decide: not recording → start; recording → stop & submit.
    private func handleToggle() {
        Log.i(Log.ui, "POINT: toggle, phase=\(hotkey.phase == .idle ? "idle" : "recording")")
        switch hotkey.phase {
        case .idle:
            startRecording()
        case .recording:
            stopRecordingAndSubmit()
        }
    }

    private func startRecording() {
        // Hard-gate on permissions. If mic / speech aren't granted, ask once
        // and bail — user has to retry next time.
        let auth = SpeechCapturer.authorizationStatus()
        if !auth.mic || !auth.speech {
            hud.setError("需要麦克风 + 语音识别权限。请到「系统设置 › 隐私与安全」开启。")
            SpeechCapturer.requestAuthorizations { _ in }
            return
        }

        hotkey.phase = .recording
        speechFinalReceived = false

        // 1. Start recording immediately. Show HUD with empty partial. The
        //    screenshot is captured later, at submit time, so Hermes sees the
        //    current screen state.
        speech.start()
        hud.setRecording(partial: "")

        // 2. Light up the screen-edge gradient. Listening is the calm,
        // saturated steady-state — the user just decided to talk, we want
        // a confident "I'm listening" cue, not a panicky pulse.
        voiceBorder.start(state: .listening)
    }

    private func stopRecordingAndSubmit() {
        Log.i(Log.ui, "POINT: stopRecordingAndSubmit — calling speech.stop()")
        hotkey.phase = .idle
        // Stop speech; final transcript comes back via speech.onFinal which
        // routes to handleSpeechFinal → submission.
        speech.stop()
    }

    /// ESC during recording — cancel without submitting.
    private func handleEscape() {
        hotkey.phase = .idle
        speechFinalReceived = false
        speech.cancel()
        hud.hide()
        // ESC must always kill the border — otherwise it sits glowing
        // until the next voice turn, defeating the whole "ESC cancels
        // this interaction" affordance.
        voiceBorder.dismiss()
    }

    // MARK: - Speech callbacks

    private func handleSpeechState(_ state: SpeechCapturer.State) {
        switch state {
        case .recording(let partial):
            hud.setRecording(partial: partial)
        case .error(let msg):
            if shouldIgnoreLateSpeechError(msg) {
                Log.i(Log.ui, "POINT: ignored late ASR state error after final transcript: \(msg)")
                return
            }
            hud.setError("语音识别出错：\(msg)")
            // Border down on ASR state-machine error too — onError is
            // the explicit callback but onState can also surface a
            // .error state, and either route should not leave the
            // gradient glowing.
            voiceBorder.dismiss()
        default:
            break
        }
    }

    private func handleSpeechFinal(_ text: String) {
        Log.i(Log.ui, "POINT: speech final transcript = '\(text)'")
        speechFinalReceived = true
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            Log.i(Log.ui, "POINT: empty transcript — hiding HUD")
            speechFinalReceived = false
            hud.hide()
            // No agent turn → nothing else will dismiss. Border down.
            voiceBorder.dismiss()
            return
        }

        captureTask?.cancel()
        captureTask = Task { [weak self] in
            guard let self else { return }
            guard #available(macOS 14.0, *) else {
                await MainActor.run {
                    self.hud.setError("当前 macOS 版本不支持截图上下文。")
                    self.voiceBorder.dismiss()
                }
                return
            }
            let anchor = await PointingAnchorCapturer.capture(
                includeAX: false,
                includeCursorCrop: false,
                includeFullScreenThumb: true,
                includeOCR: false
            )
            guard let screenshot = anchor.fullScreenThumbPNG else {
                await MainActor.run {
                    self.hud.setError("没有拿到可发送给模型的屏幕截图。请确认屏幕录制权限已授予 Mira.app，并重启 app。")
                    self.voiceBorder.dismiss()
                }
                return
            }

            let stamp = ISO8601DateFormatter().string(from: Date())
                .replacingOccurrences(of: ":", with: "-")
            let assetsDir = ConfigLoader.dataRoot
                .appendingPathComponent("runtime")
                .appendingPathComponent("hotkey_voice")
            try? FileManager.default.createDirectory(at: assetsDir,
                                                      withIntermediateDirectories: true)
            let screenshotURL = assetsDir.appendingPathComponent("\(stamp)-screen.png")
            do {
                try screenshot.write(to: screenshotURL)
            } catch {
                await MainActor.run {
                    self.hud.setError("截图写入失败，无法发送给模型：\(error.localizedDescription)")
                    self.voiceBorder.dismiss()
                }
                return
            }

            // Minimal diagnostics only. The default runtime path captured this
            // anchor with includeAX=false/includeOCR=false, so there is no
            // local AX/OCR text to log, persist, or send as context.
            let storedAnchorRef: ConversationStore.Turn.AnchorRef? = await MainActor.run {
                Log.i(Log.ui, "POINT: firing onAnchorTurn")
                Log.i(Log.ui, "POINT: anchor app=\(anchor.app ?? "?") window=\(anchor.windowTitle ?? "?")")
                Log.i(Log.ui, "POINT: cursor=(\(Int(anchor.cursor.x)), \(Int(anchor.cursor.y))) screen=\(anchor.screenSize.map { "\(Int($0.width))x\(Int($0.height))" } ?? "?")")
                Log.i(Log.ui, "POINT: hotkey screenshot saved to \(screenshotURL.path) (\(screenshot.count) bytes)")
                self.onAnchorTurn?(anchor, trimmed)
                return ConversationStore.Turn.AnchorRef(
                    app: anchor.app,
                    windowTitle: anchor.windowTitle,
                    cursorCropPath: nil,
                    fullScreenThumbPath: nil,
                    preview: "hotkey_voice screenshot captured for Hermes"
                )
            }

            // Persist user turn + open a streaming assistant turn against
            // the shared conversation log. The active turn struct holds
            // everything the backend stream callbacks need (question text,
            // the turn id to mutate, sentence buffer for TTS).
            await MainActor.run {
                let _ = ConversationStore.shared.appendUserTurn(
                    via: .hotkey, text: trimmed, anchor: storedAnchorRef)
                let turnID = ConversationStore.shared.openAssistantTurn(
                    via: .hotkey, model: "hermes-kimi")
                self.active = ActiveHotkeyTurn(question: trimmed,
                                               assistantTurnID: turnID)
                self.ttsSentenceBuf = ""
                Log.i(Log.ui, "POINT: HUD setThinking")
                self.hud.setThinking(question: trimmed)
                // ASR finalized — speed up the gradient to communicate
                // "I heard you, I'm working on it". The agent loop may
                // take several seconds (LLM round-trip + tool calls)
                // and a still gradient during that window would read
                // as frozen / hung.
                self.voiceBorder.transition(to: .thinking)
            }

            var attachments: [ClaudeCLIBridge.Attachment] = [
                .init(label: "hotkey_screen_screenshot",
                      filePath: screenshotURL,
                      inlineText: nil)
            ]
            // 默认 runtime path 不注入 AX chain; legacy ClaudeCLI
            // path 仍保留 AX (legacy tool 仍依赖 ax_chain element_id)。
            let useHermes = await MainActor.run {
                BackendRegistry.shared.activeKind == .hermes
            }
            if !useHermes {
                attachments.append(.init(
                    label: "Pointing anchor (AX chain + window meta + OCR neighborhood)",
                    filePath: ConfigLoader.dataRoot,
                    inlineText: anchor.textDescription()))
            }

            await MainActor.run {
                self.sendToActiveBackend(prompt: trimmed,
                                          attachments: attachments,
                                          extraSystemPrompt: PointingCoordinator.hotkeySystemPrompt)
            }
        }
    }

    private func shouldIgnoreLateSpeechError(_ msg: String) -> Bool {
        guard speechFinalReceived else { return false }
        let lower = msg.lowercased()
        return lower.contains("socket is not connected")
            || lower.contains("socket closed")
            || lower.contains("connection closed")
            || lower.contains("cancelled")
    }

    // MARK: - Backend routing (BackendRegistry.active aware)

    /// In-flight task for the Hermes path. Cancelled on hot-key reset.
    private var hermesTask: Task<Void, Never>?

    /// Router: dispatch the voice / hot-key turn to the active backend.
    /// Mira runtime is the default; ClaudeCLI and other legacy
    /// backends are debug-only. The existing ClaudeCLIBridge callback shape
    /// remains the convergence point for HUD updates, TTS buffering, and
    /// ConversationStore writes, so the rest of PointingCoordinator does not
    /// need to know which backend ran.
    @MainActor
    private func sendToActiveBackend(prompt: String,
                                     attachments: [ClaudeCLIBridge.Attachment],
                                     extraSystemPrompt: String) {
        let kind = BackendRegistry.shared.activeKind
            if kind == .hermes {
                // Hermes path: don't inject any caller-side system prompt
                // (extraSystemPrompt / hotkeySystemPrompt is ClaudeCLI legacy).
                // The runtime constructs its own system prompt. The hotkey
                // path sends exactly one submit-time screenshot attachment.
                sendViaHermes(prompt: prompt, attachments: attachments)
        } else {
            // Legacy debug path: ClaudeCLI direct path.
            self.claude.send(prompt: prompt,
                             attachments: attachments,
                             extraSystemPrompt: extraSystemPrompt)
        }
    }

    @MainActor
    private func sendViaHermes(prompt: String,
                               attachments: [ClaudeCLIBridge.Attachment]) {
        guard let backend = BackendRegistry.shared.active else {
            self.claude.onError?("Mira 服务暂时不可用。请稍后再试，或在诊断里检查模型服务状态。")
            return
        }

        // Build the user message. Hermes receives the spoken prompt plus
        // screenshot image attachments only. Inline anchor text (AX, OCR,
        // window title, URL, document path) is deliberately ignored here;
        // that richer text remains a ClaudeCLI-only legacy behavior.
        var fileAttachments: [AgentAttachment] = []
        for a in attachments {
            guard a.inlineText == nil || a.inlineText?.isEmpty == true else {
                continue
            }
            let ext = a.filePath.pathExtension.lowercased()
            guard ext == "png" || ext == "jpg" || ext == "jpeg" else {
                continue
            }
            fileAttachments.append(.init(kind: .imageFile,
                                         path: a.filePath,
                                         label: a.label))
        }
        if fileAttachments.isEmpty {
            self.claude.onError?("没有拿到可发送给模型的屏幕截图。请确认屏幕录制权限已授予 Mira.app，并重启 app。")
            return
        }

        let req = AgentBackendRequest(
            systemPrompt: "",   // deliberate: Mira runtime uses its own SP stack
            messages: [.init(role: .user, content: prompt, attachments: fileAttachments)],
            traceTag: ConversationStore.shared.ensureActiveSession(),
            sessionKind: "hotkey_voice",
            inputModality: "voice"
        )

        hermesTask?.cancel()
        hermesTask = Task { @MainActor [weak self] in
            guard let self else { return }
            do {
                let stream = backend.sendStreaming(request: req)
                var aggregatedText = ""
                for try await chunk in stream {
                    if Task.isCancelled { break }
                    switch chunk {
                    case .textDelta(let s):
                        aggregatedText += s
                        // Re-emit through the existing ClaudeCLIBridge.Delta
                        // shape so handleClaudeTextDelta + HUD + TTS
                        // pipelines don't need to change.
                        let delta = ClaudeCLIBridge.Delta(blockKind: .text,
                                                          textChunk: s,
                                                          blockIndex: 0,
                                                          toolName: nil)
                        self.claude.onDelta?(delta)
                    case .toolCall(let tc):
                        self.claude.onToolUseStarted?(tc.name, 0)
                        self.claude.onToolUseInputClosed?(tc.name, 0, tc.argsJSON)
                    case .usage(let input, let output):
                        if let turnID = self.active?.assistantTurnID {
                            ConversationStore.shared.recordUsage(
                                turnID: turnID,
                                inputTokens: input,
                                outputTokens: output
                            )
                        }
                    case .done(let reason):
                        switch reason {
                        case .error:
                            let message = aggregatedText.isEmpty
                                ? "Mira 服务返回了空错误。请稍后再试。"
                                : aggregatedText
                            self.claude.onError?(message)
                        default:
                            break
                        }
                        self.claude.onFinalMessage?(aggregatedText)
                    }
                }
            } catch {
                self.claude.onError?("Mira 调用失败：\(error.localizedDescription)")
            }
        }
    }

    // MARK: - Claude streaming → HUD + TTS

    /// Called for every text delta on the active hot-key turn. Updates
    /// the HUD, mirrors into ConversationStore, and pushes sentence-
    /// sized chunks into TTS so the user hears the answer as it streams.
    private func handleClaudeTextDelta(_ piece: String) {
        guard var active = self.active else { return }
        active.fullText += piece
        self.ttsSentenceBuf += piece

        ConversationStore.shared.applyAssistantDelta(
            turnID: active.assistantTurnID, textChunk: piece)
        self.hud.setAnswer(question: active.question,
                           answer: active.fullText,
                           elapsedMs: -1)

        // Sentence flush: cut on Chinese punctuation, or 40-char overflow.
        if let cut = sentenceCutIndex(in: self.ttsSentenceBuf) {
            let head = String(self.ttsSentenceBuf[..<cut])
            let tail = String(self.ttsSentenceBuf[cut...])
            self.ttsSentenceBuf = tail
            self.tts?.appendChunk(head)
            // First time we push audio into TTS = the answer is about
            // to come out of the speaker. Transition the border to the
            // calmer .speaking style so attention shifts from the
            // visuals to the spoken content. `transition(to:)` is
            // idempotent — repeated calls with the same state no-op.
            if !active.spokenAnything {
                self.voiceBorder.transition(to: .speaking)
            }
            active.spokenAnything = true
        } else if self.ttsSentenceBuf.count >= 40 {
            self.tts?.appendChunk(self.ttsSentenceBuf)
            self.ttsSentenceBuf = ""
            if !active.spokenAnything {
                self.voiceBorder.transition(to: .speaking)
            }
            active.spokenAnything = true
        }
        self.active = active
    }

    /// Called by ClaudeCLIBridge when the assistant message is complete.
    /// Drains the sentence buffer, closes TTS + ConversationStore turn.
    private func handleClaudeFinal(finalText: String) {
        guard let active = self.active else { return }
        // Drain anything left in the sentence buffer (last sentence
        // didn't end with punctuation).
        let leftover = self.ttsSentenceBuf
        self.ttsSentenceBuf = ""
        if !leftover.isEmpty {
            self.tts?.appendChunk(leftover)
        }
        self.tts?.endStream()
        self.hud.setAnswer(question: active.question,
                           answer: finalText.isEmpty ? active.fullText : finalText,
                           elapsedMs: -1)
        ConversationStore.shared.closeAssistantTurn(
            turnID: active.assistantTurnID,
            finalText: finalText.isEmpty ? active.fullText : finalText)
        self.active = nil
        self.speechFinalReceived = false
        // Dismiss the border as soon as the assistant text stream finishes —
        // not when the TTS audio buffer drains. Reason: a long verbose
        // answer can buffer 30+ seconds of audio AFTER the text is
        // done; making the border linger that whole time feels like
        // it's stuck. The audio keeps playing; only the visual cue
        // goes away when the agent has said its piece.
        // The `tts.onSpeakEnd` handler still fires later and calls
        // dismiss() again, which is idempotent — safe.
        self.voiceBorder.dismiss()
        Log.i(Log.ui, "POINT: Hermes turn done — \(finalText.prefix(80))")
    }

    // MARK: - System prompt

    static let hotkeySystemPrompt: String = """
    You are Mira's desktop assistant. The user has just spoken
    a question from the global hotkey flow. The primary Mira runtime receives
    the spoken text plus one submit-time screenshot image attachment.

    Legacy debug backends may additionally receive a pointing anchor text
    dump, but do not assume that anchor exists in the primary path.

    Other tools you can use:
    • `query_timeline` — recent desktop activity (apps + windows the
      user touched in the last hour).
    • `query_memory`   — long-term curated facts about the user and
      their projects.
    • Read / Bash / Edit / Grep / Glob — the usual file-system tools.

    Computer-use tools (use only when the user is plainly asking you
    to *do* something on their desktop, not just understand it):

    PREFERRED — set-of-mark workflow:
    • `take_ui_snapshot`   — ONE-CALL perception: returns annotated
      screenshot with numbered IDs on every interactive element + a
      list of those elements. **This is the right entry point.** Look
      at annotated_screenshot_path if a debug vision tool is available,
      then act by ID.
    • `click_element`      — click element by ID. Uses AXPress when
      possible (doesn't move the cursor; survives layout shifts).
    • `type_in_element`    — focus + type into element by ID.
    • `scroll_element`     — scroll at the position of element.
    • `wait_for_change`    — wait for UI to settle after an action.
    • `verify_state`       — fresh snapshot + ask: "is X true now?"

    LEGACY — coordinate-based (use only as fallback when no AX tree):
    • `capture_screen`     — fresh screenshot
    • `list_windows`       — enumerate visible windows
    • `list_ax_elements`   — older AX dump (prefer take_ui_snapshot)
    • `click` / `type_text` / `scroll` / `key_press` / `move_mouse` —
      pixel-coordinate input

    SAFETY: always tell the user what you're about to do before doing
    it. Take a snapshot first to confirm the target. For destructive
    actions (delete / send / submit), say so plainly and pause for the
    user to interject. Multi-step tasks: snapshot → act → wait → verify.

    Reply rules:
    • Answer in the user's language (default 简体中文 if mixed).
    • Be CONCISE — 1–2 sentences unless they ask for detail. The
      answer is going to be spoken aloud by TTS, so plain prose,
      no bullet lists, no markdown headers.
    • If the cursor is pointing at empty space and you genuinely can't
      tell what they mean, say so plainly and ask one clarifying
      question.
    • Never echo the anchor metadata back at the user; just answer.
    """
}

/// Find the index just after the first sentence-end punctuation in `s`,
/// suitable for `s[..<i]` / `s[i...]`. Recognises both Chinese
/// (。！？；,，、) and English (. ! ?) terminators. Returns nil if
/// the string contains none.
///
/// We deliberately include the comma family because TTS synthesis breaks
/// nicely on them too — better to hear three short phrases than wait for
/// the period at the end of a long compound sentence.
private func sentenceCutIndex(in s: String) -> String.Index? {
    // Chinese sentence/clause terminators only — English `.` would also
    // match decimals like "1.8" and version strings, which would shred
    // the answer into too many fragments. The 40-char fallback in the
    // caller covers English-heavy replies.
    let breakers: Set<Character> = ["。", "！", "？", "；", "，", "、", "!", "?"]
    for i in s.indices {
        if breakers.contains(s[i]) {
            // Cut just AFTER the punctuation so the spoken chunk
            // includes its own ending mark (TTS phrasing).
            return s.index(after: i)
        }
    }
    return nil
}
