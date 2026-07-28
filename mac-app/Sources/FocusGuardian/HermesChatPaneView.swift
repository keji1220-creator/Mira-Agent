import SwiftUI
import AppKit

@MainActor
final class HermesChatModel: ObservableObject {

    // MARK: - Observable transcript
    struct Turn: Identifiable, Equatable {
        let id = UUID()
        var role: Role
        var text: String
        var toolCalls: [ToolCallView]
        var isStreaming: Bool
        var error: String?
        var attachmentLabels: [String] = []
        var inputTokens: Int? = nil
        var outputTokens: Int? = nil
        /// Persistent turn id from ConversationStore / SessionStore. When
        /// the user switches away and back during an active run, this lets
        /// the streaming UI rebind to the real in-flight assistant turn
        /// instead of marking the previous completed answer as streaming.
        var sourceTurnID: String? = nil
        // KAIROS-specific metadata. Set when role == .kairos so the UI can
        // render a "trigger badge" (commitment_due / state_change / ...)
        // and the user knows WHY KAIROS surfaced this. Nil for normal turns.
        var kairosTrigger: String? = nil
        var kairosUrgency: String? = nil
        var kairosReflectionID: String? = nil
    }
    /// `.kairos` is the proactive trigger session voice — distinct from the
    /// main `.assistant` (the chat agent the user is conversing with). KAIROS
    /// turns are injected from outside the normal send/receive flow (see
    /// `injectKAIROS(payload:)`), so they never have `isStreaming = true`.
    enum Role: String { case user, assistant, kairos }
    struct ToolCallView: Equatable {
        let id: String
        let name: String
        let argsJSON: String
    }
    struct ScrollToLatestRequest: Equatable {
        let id = UUID()
        let animated: Bool
    }

    @Published var transcript: [Turn] = []
    @Published var input: String = ""
    @Published var isBusy: Bool = false
    @Published var lastError: String?
    @Published var activeBackendDisplay: String = "(none)"
    @Published var displayTitle: String = "对话"
    @Published private(set) var scrollToLatestRequest = ScrollToLatestRequest(animated: false)

    // The session the model is currently chatting on. The daemon
    // keeps separate `messages` stacks per session_id; the model just
    // forwards this id with every send so the daemon routes correctly.
    // Default ("default") is the legacy single-conversation session.
    @Published var currentSessionID: String = "default"

    // SessionStore session_id the user wants to RESUME on the next
    // send. Set when a notification tap (cron / trigger spawned session)
    // routes us into a session that originated daemon-side. Consumed +
    // cleared on the next send(): only the FIRST envelope after the tap
    // carries `resume_session_id`; the daemon's switch_session re-keys
    // the mac-app's session_key permanently, so subsequent sends don't
    // need to repeat it. Nil = normal chat (no resume needed).
    // See ARCHITECTURE.md.
    fileprivate var pendingResumeSessionID: String?
    /// True when the model is showing a session it loaded from disk
    /// (KAIROS / Dream / a past user_dialog). Render a "🌙 KAIROS opened
    /// this conversation" header in the detail view; user can still reply.
    @Published var currentSessionType: String = "user_dialog"
    @Published var currentSessionTriggerType: String? = nil

    /// Append-only message list shipped to the backend. We persist the
    /// shape OpenAI-compat expects so any backend can consume.
    private var messages: [AgentMessage] = []
    private var currentSessionStorageRef: String?

    /// Held strong while streams are active so onTermination cancellation
    /// reaches the backend. Runs are keyed by the displayed session identity;
    /// this lets multiple chat sessions continue independently while the user
    /// switches between them.
    private var currentTasks: [String: Task<Void, Never>] = [:]

    /// True only while ``loadFromSessionDetail`` is replaying a persisted
    /// session into ``transcript``. The transcript ScrollView's
    /// auto-scroll-to-bottom should NOT animate during this — bulk-load
    /// would otherwise queue one withAnimation per appended turn (~7 for
    /// a heartbeat session), which the SwiftUI runloop tries to schedule
    /// back-to-back and makes the click feel like the app froze. With
    /// the new single-assign batch in loadFromSessionDetail this is
    /// belt-and-braces; if the count change still fires once, the flag
    /// suppresses animation for it.
    fileprivate var isBulkLoading = false

    /// Coalesce text-delta chunks per active run so SwiftUI doesn't
    /// re-render the whole transcript on every token. This must be keyed by
    /// run/session: users can keep several sessions streaming while switching
    /// tabs, and a global buffer can flush text into the wrong assistant turn.
    private var pendingTextBuffers: [String: String] = [:]
    private var pendingTextTurns: [String: UUID] = [:]
    private var flushTimers: [String: Task<Void, Never>] = [:]
    private static let textFlushIntervalNs: UInt64 = 60_000_000  // 60 ms

    private final class ActiveAssistantRun {
        let sessionID: String
        let storageRef: String?
        var visibleTurnID: UUID
        let persistedTurnID: String?
        let pendingUserTurn: Turn?
        let pendingUserMessage: AgentMessage?
        var accumulatedText: String = ""

        init(
            sessionID: String,
            storageRef: String?,
            visibleTurnID: UUID,
            persistedTurnID: String?,
            pendingUserTurn: Turn?,
            pendingUserMessage: AgentMessage?
        ) {
            self.sessionID = sessionID
            self.storageRef = storageRef
            self.visibleTurnID = visibleTurnID
            self.persistedTurnID = persistedTurnID
            self.pendingUserTurn = pendingUserTurn
            self.pendingUserMessage = pendingUserMessage
        }
    }

    private var activeRuns: [String: ActiveAssistantRun] = [:]

    init() {
        refreshActiveBackend()
    }

    var canRetryLastResponse: Bool {
        !isBusyInDisplayedSession && messages.last?.role == .user
    }

    var isBusyInDisplayedSession: Bool {
        activeRunForDisplayedSession() != nil
    }

    private func activeRunKey(sessionID: String, storageRef: String?) -> String {
        "\(sessionID)\u{1F}\(storageRef ?? "")"
    }

    private func activeRunKey(for run: ActiveAssistantRun) -> String {
        activeRunKey(sessionID: run.sessionID, storageRef: run.storageRef)
    }

    private func activeRunKeyForDisplayedSession() -> String {
        activeRunKey(sessionID: currentSessionID, storageRef: currentSessionStorageRef)
    }

    private func activeRunForDisplayedSession() -> ActiveAssistantRun? {
        if let exact = activeRuns[activeRunKeyForDisplayedSession()] {
            return exact
        }
        return activeRuns.values.first { isDisplaying($0) }
    }

    func refreshActiveBackend() {
        if let backend = BackendRegistry.shared.active {
            activeBackendDisplay = "\(backend.displayName) · \(backend.modelID)"
        } else {
            activeBackendDisplay = "(unavailable)"
        }
    }

    private static func backendPrompt(from prompt: String, attachments: [AgentAttachment]) -> String {
        let trimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !attachments.isEmpty else { return prompt }
        let base = trimmed.isEmpty ? "请根据以下附件继续。" : trimmed
        return "\(base)\n\n\(attachmentContextBlock(for: attachments))"
    }

    private static func attachmentContextBlock(for attachments: [AgentAttachment]) -> String {
        var lines: [String] = ["附件上下文："]
        for (index, attachment) in attachments.enumerated() {
            let label = attachment.label ?? attachment.path.lastPathComponent
            lines.append("\(index + 1). \(label)")
            lines.append("   - kind: \(attachment.kind.rawValue)")
            lines.append("   - path: \(attachment.path.path)")
            switch attachment.kind {
            case .imageFile:
                lines.append("   - note: 图片已作为本地路径发送；需要视觉内容时请用 vision_analyze 读取 path。")
            case .audioFile:
                lines.append("   - note: 音频文件已作为本地路径发送；如需处理，请使用可用的音频/文件工具读取 path。")
            case .documentFile:
                lines.append("   - note: 文档已作为本地路径发送；请用 read_file、search_files、vision_analyze 或合适工具读取 path，不要根据文件名猜测内容。")
            }
        }
        return lines.joined(separator: "\n")
    }

    func send(attachments: [AgentAttachment] = []) {
        let prompt = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !prompt.isEmpty || !attachments.isEmpty else { return }
        guard guardCanStartRunInDisplayedSession() else { return }
        input = ""
        lastError = nil

        let continuationTarget = ConversationSessionIdentity.continuationTarget(
            currentSessionID: currentSessionID,
            storageRef: currentSessionStorageRef
        )
        let shouldPersistLocally: Bool
        switch continuationTarget {
        case .fresh:
            currentSessionID = ConversationStore.shared.startNewSession()
            currentSessionStorageRef = ConversationStore.shared.activeSessionStorageRef
            _ = ConversationStore.shared.appendUserTurn(via: .dialog, text: prompt, anchor: nil, attachments: ConversationStore.Turn.AttachmentRef.from(agentAttachments: attachments))
            shouldPersistLocally = true
        case .local(let localSessionID):
            currentSessionID = localSessionID
            guard ensureDisplayedSessionIsAppendTarget() else {
                input = prompt
                lastError = "Mira 没有找到当前对话。请重新打开这条对话后再试。"
                return
            }
            _ = ConversationStore.shared.appendUserTurn(via: .dialog, text: prompt, anchor: nil, attachments: ConversationStore.Turn.AttachmentRef.from(agentAttachments: attachments))
            shouldPersistLocally = true
        case .remote(let sessionID, let storageRef):
            currentSessionID = sessionID
            currentSessionStorageRef = storageRef ?? currentSessionStorageRef
            shouldPersistLocally = false
        }

        // Append user turn
        let userTurn = Turn(
            role: .user,
            text: prompt,
            toolCalls: [],
            isStreaming: false,
            error: nil,
            attachmentLabels: attachments.map { $0.label ?? $0.path.lastPathComponent }
        )
        if displayTitle == "对话" {
            displayTitle = Self.shortTitle(from: prompt.isEmpty ? (attachments.first?.label ?? "查看附件") : prompt)
        }
        transcript.append(userTurn)
        let backendPrompt = Self.backendPrompt(from: prompt, attachments: attachments)
        let backendUserMessage = AgentMessage(role: .user, content: backendPrompt, attachments: attachments)
        messages.append(backendUserMessage)
        notifySessionListChanged(deferred: true)

        openAssistantTurnForCurrentMessages(
            persistLocally: shouldPersistLocally,
            pendingUserTurn: shouldPersistLocally ? nil : userTurn,
            pendingUserMessage: shouldPersistLocally ? nil : backendUserMessage
        )
    }

    func retryLastResponse() {
        guard guardCanStartRunInDisplayedSession(), messages.last?.role == .user else { return }
        lastError = nil
        if let lastIndex = transcript.indices.last,
           transcript[lastIndex].role == .assistant,
           transcript[lastIndex].error != nil {
            transcript.remove(at: lastIndex)
        }
        openAssistantTurnForCurrentMessages(persistLocally: shouldPersistCurrentSessionLocally())
    }

    private func shouldPersistCurrentSessionLocally() -> Bool {
        switch ConversationSessionIdentity.continuationTarget(
            currentSessionID: currentSessionID,
            storageRef: currentSessionStorageRef
        ) {
        case .fresh, .local:
            return true
        case .remote:
            return false
        }
    }

    @discardableResult
    private func ensureDisplayedSessionIsAppendTarget() -> Bool {
        let cleanID = currentSessionID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard ConversationStore.isAppendableUserSessionID(cleanID) else { return false }
        guard ConversationStore.shared.switchToSession(cleanID, storageRef: currentSessionStorageRef) else {
            return false
        }
        currentSessionID = cleanID
        currentSessionStorageRef = ConversationStore.shared.activeSessionStorageRef
            ?? currentSessionStorageRef
        return true
    }

    private func openAssistantTurnForCurrentMessages(
        persistLocally: Bool,
        pendingUserTurn: Turn? = nil,
        pendingUserMessage: AgentMessage? = nil
    ) {
        let runSessionID = currentSessionID
        let runKey = activeRunKeyForDisplayedSession()
        guard currentTasks[runKey] == nil, activeRuns[runKey] == nil else {
            lastError = "Mira 还在处理上一条消息。"
            return
        }
        let persistedTurnID: String?
        let runStorageRef: String?
        if persistLocally {
            guard ensureDisplayedSessionIsAppendTarget() else {
                lastError = "Mira 没有找到当前对话。请重新打开这条对话后再试。"
                return
            }
            persistedTurnID = ConversationStore.shared.openAssistantTurn(
                via: .dialog,
                model: BackendRegistry.shared.active?.modelID
            )
            runStorageRef = ConversationStore.shared.activeSessionStorageRef
            currentSessionStorageRef = runStorageRef
        } else {
            persistedTurnID = nil
            runStorageRef = currentSessionStorageRef
        }
        let assistantTurn = Turn(
            role: .assistant,
            text: "",
            toolCalls: [],
            isStreaming: true,
            error: nil,
            sourceTurnID: persistedTurnID
        )
        let assistantID = assistantTurn.id
        transcript.append(assistantTurn)
        isBusy = true
        let run = ActiveAssistantRun(
            sessionID: runSessionID,
            storageRef: runStorageRef,
            visibleTurnID: assistantID,
            persistedTurnID: persistedTurnID,
            pendingUserTurn: pendingUserTurn,
            pendingUserMessage: pendingUserMessage
        )
        activeRuns[activeRunKey(for: run)] = run
        notifySessionListChanged(deferred: true)

        guard let backend = BackendRegistry.shared.active else {
            let readable = userReadableHermesError("no active backend")
            failAssistantRun(run, readableError: readable)
            lastError = readable
            return
        }

        // Consume + clear the pending resume id. Only the first
        // envelope after a notification tap carries it; SessionStore.switch
        // _session re-keys the mac-app session_key once, after which all
        // subsequent envelopes for this chat namespace land in the right
        // session without re-passing the id.
        let resumeID = pendingResumeSessionID
        pendingResumeSessionID = nil

        let request = AgentBackendRequest(
            systemPrompt: "",   // empty — let the runtime assemble its system prompt
            messages: messages,
            tools: [],          // hermes registers its own toolset internally
            traceTag: "fg-mac-app-\(Int(Date().timeIntervalSince1970))",
            sessionKind: "chat",
            inputModality: "text",
            sessionID: runSessionID,      // route to per-session messages stack
            resumeSessionID: resumeID     // one-shot resume after notification tap
        )

        let task = Task { [weak self] in
            do {
                let stream = backend.sendStreaming(request: request)
                for try await chunk in stream {
                    if Task.isCancelled { return }
                    await MainActor.run {
                        self?.handleChunk(chunk, run: run)
                    }
                }
                if Task.isCancelled { return }
                await MainActor.run {
                    self?.closeAssistantRun(run)
                }
            } catch {
                if Task.isCancelled { return }
                await MainActor.run {
                    self?.failAssistantRun(run, error: error)
                }
            }
        }
        currentTasks[activeRunKey(for: run)] = task
    }

    private func guardCanStartRunInDisplayedSession() -> Bool {
        if activeRunForDisplayedSession() != nil ||
            currentTasks[activeRunKeyForDisplayedSession()] != nil {
            lastError = "Mira 还在处理这条对话，完成后再发送。"
            return false
        }
        return true
    }

    func sendInitialPrompt(_ prompt: String, attachments: [AgentAttachment] = []) {
        startNewSession()
        input = prompt
        send(attachments: attachments)
    }

    func cancel() {
        guard let run = activeRunForDisplayedSession() else { return }
        cancel(run: run)
    }

    func cancelDisplayedRun() {
        guard let run = activeRunForDisplayedSession() else { return }
        cancel(run: run)
    }

    private func cancel(run: ActiveAssistantRun) {
        let key = activeRunKey(for: run)
        currentTasks[key]?.cancel()
        currentTasks[key] = nil
        flushPendingTextNow(for: run)
        var finalText = run.accumulatedText
        if currentSessionID == run.sessionID,
           let index = transcript.firstIndex(where: { $0.id == run.visibleTurnID }) {
            transcript[index].isStreaming = false
            if !transcript[index].text.isEmpty {
                finalText = transcript[index].text
            }
        }
        if let persistedTurnID = run.persistedTurnID {
            ConversationStore.shared.closeAssistantTurn(
                sessionID: run.sessionID,
                storageRef: run.storageRef,
                turnID: persistedTurnID,
                finalText: finalText
            )
        }
        activeRuns[key] = nil
        isBusy = !activeRuns.isEmpty
        notifySessionListChanged(deferred: true, sessionID: run.sessionID)
    }

    func clear() {
        cancel()
        transcript.removeAll()
        messages.removeAll()
        displayTitle = "对话"
        lastError = nil
    }

    // MARK: - Multi-session navigation

    /// Start a fresh user_dialog session without cancelling any existing
    /// active run. Background sessions must continue when the user opens a
    /// new conversation from Today or the sidebar.
    func startNewSession() {
        let newIDStr = ConversationStore.shared.startNewSession()
        currentSessionID = newIDStr
        currentSessionStorageRef = ConversationStore.shared.activeSessionStorageRef
        currentSessionType = "user_dialog"
        currentSessionTriggerType = nil
        transcript.removeAll()
        messages.removeAll()
        displayTitle = "对话"
        lastError = nil
        if let backend = BackendRegistry.shared.active as? HermesBackend {
            backend.resetSession(sessionID: newIDStr)
        }
    }

    /// Reset the chat surface to an unsaved draft. This intentionally does
    /// not create a JSONL file yet; the first non-empty send will create a
    /// fresh UUID session. It also avoids cancelling a run in another session
    /// when the user only wants to open a blank compose surface.
    func prepareNewSessionDraft() {
        currentSessionID = "default"
        currentSessionStorageRef = nil
        currentSessionType = "user_dialog"
        currentSessionTriggerType = nil
        pendingResumeSessionID = nil
        transcript.removeAll()
        messages.removeAll()
        input = ""
        displayTitle = "对话"
        lastError = nil
        refreshActiveBackend()
    }

    /// Load a session previously persisted by the daemon (user dialog,
    /// heartbeat or dream cron output). Repopulates transcript from the
    /// messages array on the SessionDetail; the daemon already has the
    /// messages stack on its side, so subsequent sends will continue that
    /// conversation.
    func loadFromSessionDetail(_ detail: AgentSessionAdapter.SessionDetail) {
        let sum = detail.summary
        let appendSessionID = ConversationSessionIdentity.appendSessionIDForLoadedSession(
            sessionID: sum.sessionID,
            storageRef: sum.storageRef
        )
        currentSessionID = appendSessionID
        let switchedToLocalAppendTarget = ConversationStore.shared.switchToSession(
            appendSessionID,
            storageRef: sum.storageRef
        )
        currentSessionStorageRef = switchedToLocalAppendTarget
            ? ConversationStore.shared.activeSessionStorageRef
            : sum.storageRef
        let localTurns = switchedToLocalAppendTarget ? ConversationStore.shared.liveTurns : []
        if SessionVisibilityPolicy.isNoopOrSuppressedOutcome(sum.outcome) {
            pendingResumeSessionID = nil
        } else if sum.sessionID != appendSessionID || !switchedToLocalAppendTarget {
            pendingResumeSessionID = sum.sessionID
        } else {
            pendingResumeSessionID = nil
        }
        currentSessionType = sum.sessionType
        currentSessionTriggerType = nil
        displayTitle = Self.shortTitle(from: sum.title ?? detail.messages.first(where: { $0.role == "user" })?.content ?? "对话")
        lastError = nil
        // Mark we're bulk-loading so the transcript ScrollView doesn't
        // animate-scroll once per appended turn (was triggering 7+
        // back-to-back withAnimation calls per heartbeat session load,
        // visible to the user as "click row → freeze for 200-400ms").
        // Single batch assign + skip-animation flag → 1 layout pass.
        isBulkLoading = true
        defer { isBulkLoading = false }
        flushAllPendingTextNow()

        // Build new arrays out-of-line, then assign to @Published once.
        // SwiftUI batches updates within a runloop tick, so a single
        // `transcript = ...` triggers exactly one body re-eval; many
        // `.append` calls inside a loop allocate intermediate states and
        // can confuse SwiftUI's diff algorithm into per-element work.
        let preferLocalTurns = shouldPreferLocalTurnsForDisplay(
            localTurns,
            detailMessages: detail.messages,
            hasActiveRun: activeRunForDisplayedSession() != nil
        )
        let rebuilt = preferLocalTurns
            ? buildTranscript(fromLocalTurns: localTurns)
            : buildTranscript(fromSessionMessages: detail.messages)
        var newTranscript = rebuilt.transcript
        var newMessages = rebuilt.messages
        mergeActiveRunVisibleTurns(&newTranscript, messages: &newMessages)
        normalizeStreamingState(&newTranscript)
        // SINGLE assignment — SwiftUI re-evaluates body once.
        transcript = newTranscript
        messages = newMessages
        rebindActiveRunAfterSessionLoad()
        requestScrollToLatest(animated: false)
    }

    private func shouldPreferLocalTurnsForDisplay(
        _ localTurns: [ConversationStore.Turn],
        detailMessages: [AgentSessionAdapter.SessionDetail.Message],
        hasActiveRun: Bool
    ) -> Bool {
        guard !localTurns.isEmpty else { return false }
        guard !detailMessages.isEmpty else { return true }

        let localUserCount = localTurns.filter {
            $0.role == .user && !$0.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        }.count
        let detailUserCount = detailMessages.filter {
            $0.role == "user" && !$0.content.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        }.count

        if localUserCount > detailUserCount {
            return true
        }
        if hasActiveRun, localUserCount >= detailUserCount {
            return true
        }
        return false
    }

    func requestScrollToLatest(animated: Bool) {
        scrollToLatestRequest = ScrollToLatestRequest(animated: animated)
    }

    // MARK: - KAIROS proactive injection

    /// Render a KAIROS payload as a synthetic `.kairos` turn at the bottom
    /// of the transcript. The user can then respond naturally; their reply
    /// goes through the normal `send()` path to the main hermes agent.
    ///
    /// We deliberately do NOT add the KAIROS message to `messages`
    /// (the daemon-bound history) — it's a separate session in the
    /// daemon, and the main agent shouldn't hallucinate that it said it.
    /// If the user's reply needs cross-context, the main agent can call
    /// `fg_query_reflection(reflection_id=...)` via its tools.
    func injectKAIROS(payload: KAIROSNotifyPayload) {
        let turn = Turn(
            role: .kairos,
            text: payload.message,
            toolCalls: [],
            isStreaming: false,
            error: nil,
            kairosTrigger: payload.triggerType,
            kairosUrgency: payload.urgency,
            kairosReflectionID: payload.reflectionID
        )
        transcript.append(turn)
        // Surface as last error none — clear any stale error so the user
        // sees a clean screen for the proactive ping.
        lastError = nil
    }

    // MARK: - Private

    private func handleChunk(_ chunk: AgentBackendChunk, run: ActiveAssistantRun) {
        switch chunk {
        case .textDelta(let s):
            // Coalesce: append to buffer, schedule a single flush. Avoids
            // a SwiftUI re-render per-token (which froze the main thread on
            // long ReAct loops).
            run.accumulatedText += s
            if let persistedTurnID = run.persistedTurnID {
                ConversationStore.shared.applyAssistantDelta(
                    sessionID: run.sessionID,
                    storageRef: run.storageRef,
                    turnID: persistedTurnID,
                    textChunk: s
                )
            }
            if let turnID = visibleAssistantTurnID(for: run) {
                let key = activeRunKey(for: run)
                pendingTextBuffers[key, default: ""] += s
                pendingTextTurns[key] = turnID
                scheduleFlush(forKey: key)
            }
        case .toolCall(let call):
            // Flush pending text first so tool call lands in the right order.
            flushPendingTextNow(for: run)
            if let turnID = visibleAssistantTurnID(for: run) {
                updateAssistant(turnID) { t in
                    t.toolCalls.append(.init(id: call.id, name: call.name, argsJSON: call.argsJSON))
                }
            }
            if let persistedTurnID = run.persistedTurnID {
                ConversationStore.shared.recordToolCall(
                    sessionID: run.sessionID,
                    storageRef: run.storageRef,
                    turnID: persistedTurnID,
                    name: call.name,
                    argsPreview: call.argsJSON
                )
            }
        case .usage(let input, let output):
            if let turnID = visibleAssistantTurnID(for: run) {
                updateAssistant(turnID) { t in
                    t.inputTokens = input
                    t.outputTokens = output
                }
            }
            if let persistedTurnID = run.persistedTurnID {
                ConversationStore.shared.recordUsage(
                    sessionID: run.sessionID,
                    storageRef: run.storageRef,
                    turnID: persistedTurnID,
                    inputTokens: input,
                    outputTokens: output
                )
            }
        case .done(let reason):
            flushPendingTextNow(for: run)
            switch reason {
            case .error:
                if let turnID = visibleAssistantTurnID(for: run) {
                    updateAssistant(turnID) { t in
                        t.error = userReadableHermesError("backend reported done(.error)")
                        t.isStreaming = false
                    }
                }
            default:
                break
            }
        }
    }

    private func scheduleFlush(forKey key: String) {
        // Idempotent: if a timer is already in flight, skip — its tick will
        // pick up whatever is in the buffer at flush time.
        guard flushTimers[key] == nil else { return }
        flushTimers[key] = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: Self.textFlushIntervalNs)
            self?.flushPendingTextNow(forKey: key)
        }
    }

    private func flushPendingTextNow(for run: ActiveAssistantRun) {
        flushPendingTextNow(forKey: activeRunKey(for: run))
    }

    private func flushPendingTextNow(forKey key: String) {
        flushTimers[key]?.cancel()
        flushTimers[key] = nil
        let buf = pendingTextBuffers[key] ?? ""
        guard !buf.isEmpty, let turnID = pendingTextTurns[key] else { return }
        pendingTextBuffers[key] = nil
        pendingTextTurns[key] = nil
        updateAssistant(turnID) { $0.text += buf }
    }

    private func flushAllPendingTextNow() {
        for key in Array(pendingTextBuffers.keys) {
            flushPendingTextNow(forKey: key)
        }
    }

    private func updateAssistant(_ id: UUID, _ mutate: (inout Turn) -> Void) {
        guard let i = transcript.firstIndex(where: { $0.id == id }) else { return }
        mutate(&transcript[i])
    }

    private func buildTranscript(
        fromSessionMessages sessionMessages: [AgentSessionAdapter.SessionDetail.Message]
    ) -> (transcript: [Turn], messages: [AgentMessage]) {
        var newTranscript: [Turn] = []
        newTranscript.reserveCapacity(sessionMessages.count)
        var newMessages: [AgentMessage] = []
        newMessages.reserveCapacity(sessionMessages.count)

        for msg in sessionMessages {
            let role: Role
            if msg.role == "user" {
                role = .user
            } else if msg.role == "assistant" {
                role = .assistant
            } else {
                continue   // skip system / tool roles for the user-facing transcript
            }

            let agentAttachments = agentAttachments(from: msg.attachments)
            newTranscript.append(Turn(
                role: role,
                text: msg.content,
                toolCalls: [],
                isStreaming: msg.isStreaming,
                error: nil,
                attachmentLabels: msg.attachments.map(\.label),
                sourceTurnID: msg.turnID
            ))
            if let agentRole = AgentMessage.Role(rawValue: msg.role),
               !msg.content.isEmpty || !agentAttachments.isEmpty {
                newMessages.append(AgentMessage(
                    role: agentRole,
                    content: msg.content,
                    attachments: agentAttachments
                ))
            }
        }

        return (newTranscript, newMessages)
    }

    private static func shortTitle(from raw: String) -> String {
        let cleaned = ProductChatTextSanitizer.clean(raw)
            .replacingOccurrences(of: "\n", with: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleaned.isEmpty else { return "对话" }
        if cleaned.count <= 24 {
            return cleaned
        }
        return String(cleaned.prefix(24))
    }

    private func buildTranscript(
        fromLocalTurns localTurns: [ConversationStore.Turn]
    ) -> (transcript: [Turn], messages: [AgentMessage]) {
        var newTranscript: [Turn] = []
        newTranscript.reserveCapacity(localTurns.count)
        var newMessages: [AgentMessage] = []
        newMessages.reserveCapacity(localTurns.count)

        for localTurn in localTurns {
            let role: Role
            switch localTurn.role {
            case .user:
                role = .user
            case .assistant:
                role = .assistant
            case .tool, .system:
                continue
            }

            let toolCalls = localTurn.tools.enumerated().map { index, tool in
                ToolCallView(
                    id: "\(localTurn.id)-tool-\(index)",
                    name: tool.name,
                    argsJSON: tool.argsPreview
                )
            }
            let attachments = localTurnAttachments(from: localTurn)

            newTranscript.append(Turn(
                role: role,
                text: localTurn.text,
                toolCalls: toolCalls,
                isStreaming: localTurn.isStreaming,
                error: nil,
                attachmentLabels: attachments.map { $0.label ?? $0.path.lastPathComponent },
                inputTokens: localTurn.usage?.inputTokens,
                outputTokens: localTurn.usage?.outputTokens,
                sourceTurnID: localTurn.id
            ))
            if !localTurn.text.isEmpty || !attachments.isEmpty {
                let agentRole: AgentMessage.Role = role == .user ? .user : .assistant
                newMessages.append(AgentMessage(
                    role: agentRole,
                    content: localTurn.text,
                    attachments: attachments
                ))
            }
        }

        return (newTranscript, newMessages)
    }

    private func agentAttachments(
        from attachments: [AgentSessionAdapter.SessionDetail.Message.Attachment]
    ) -> [AgentAttachment] {
        attachments.compactMap { attachment in
            guard let path = attachment.path, !path.isEmpty else { return nil }
            let fileURL = URL(fileURLWithPath: NSString(string: path).expandingTildeInPath)
            return AgentAttachment.inferred(fileURL: fileURL, label: attachment.label)
        }
    }

    private func localTurnAttachments(from localTurn: ConversationStore.Turn) -> [AgentAttachment] {
        let attachments = localTurn.attachments ?? []
        var result = attachments.compactMap { attachment -> AgentAttachment? in
            guard !attachment.path.isEmpty else { return nil }
            let fileURL = URL(fileURLWithPath: NSString(string: attachment.path).expandingTildeInPath)
            return AgentAttachment.inferred(fileURL: fileURL, label: attachment.label)
        }
        result.append(contentsOf: localAnchorAttachments(from: localTurn))
        return result
    }

    private func localAnchorAttachments(from turn: ConversationStore.Turn) -> [AgentAttachment] {
        var paths: [String] = []
        if let cursorCropPath = turn.anchor?.cursorCropPath, !cursorCropPath.isEmpty {
            paths.append(cursorCropPath)
        }
        if let fullScreenThumbPath = turn.anchor?.fullScreenThumbPath, !fullScreenThumbPath.isEmpty {
            paths.append(fullScreenThumbPath)
        }
        return paths.map { path in
            let fileURL = URL(fileURLWithPath: NSString(string: path).expandingTildeInPath)
            return AgentAttachment.inferred(fileURL: fileURL)
        }
    }

    private func isDisplaying(_ run: ActiveAssistantRun) -> Bool {
        guard currentSessionID == run.sessionID else { return false }
        if let runRef = run.storageRef {
            return currentSessionStorageRef == runRef
        }
        return true
    }

    private func mergeActiveRunVisibleTurns(
        _ turns: inout [Turn],
        messages: inout [AgentMessage]
    ) {
        guard let run = activeRunForDisplayedSession() else { return }

        if let pendingUserTurn = run.pendingUserTurn {
            let hasPendingUserTurn = turns.contains { turn in
                turn.role == .user &&
                    (
                        turn.id == pendingUserTurn.id ||
                        (
                            turn.text == pendingUserTurn.text &&
                            turn.attachmentLabels == pendingUserTurn.attachmentLabels
                        )
                    )
            }
            if !hasPendingUserTurn {
                turns.append(pendingUserTurn)
            }
        }

        if let pendingUserMessage = run.pendingUserMessage {
            let hasPendingUserMessage = messages.contains { message in
                message.role == pendingUserMessage.role &&
                    message.content == pendingUserMessage.content &&
                    message.attachments == pendingUserMessage.attachments
            }
            if !hasPendingUserMessage {
                messages.append(pendingUserMessage)
            }
        }

        let hasAssistantTurn = turns.contains { turn in
            guard turn.role == .assistant else { return false }
            if let persistedTurnID = run.persistedTurnID {
                return turn.sourceTurnID == persistedTurnID
            }
            return turn.id == run.visibleTurnID
        }
        if !hasAssistantTurn {
            let assistantTurn = Turn(
                role: .assistant,
                text: run.accumulatedText,
                toolCalls: [],
                isStreaming: true,
                error: nil,
                sourceTurnID: run.persistedTurnID
            )
            turns.append(assistantTurn)
            run.visibleTurnID = assistantTurn.id
        }
    }

    private func normalizeStreamingState(_ turns: inout [Turn]) {
        guard let run = activeRunForDisplayedSession() else {
            for i in turns.indices where turns[i].role == .assistant {
                turns[i].isStreaming = false
            }
            return
        }

        var reboundTurnID: UUID?
        for i in turns.indices where turns[i].role == .assistant {
            let isRunTurn: Bool
            if let persistedTurnID = run.persistedTurnID {
                isRunTurn = turns[i].sourceTurnID == persistedTurnID
            } else {
                isRunTurn = turns[i].id == run.visibleTurnID
            }
            turns[i].isStreaming = isRunTurn
            if isRunTurn {
                if turns[i].text.isEmpty, !run.accumulatedText.isEmpty {
                    turns[i].text = run.accumulatedText
                }
                reboundTurnID = turns[i].id
            }
        }
        if let reboundTurnID {
            run.visibleTurnID = reboundTurnID
        }
    }

    private func markOnlyAssistantStreaming(_ activeTurnID: UUID?) {
        for i in transcript.indices where transcript[i].role == .assistant {
            transcript[i].isStreaming = activeTurnID.map { transcript[i].id == $0 } ?? false
        }
    }

    private func visibleAssistantTurnID(for run: ActiveAssistantRun) -> UUID? {
        guard isDisplaying(run) else { return nil }
        if transcript.contains(where: { $0.id == run.visibleTurnID }) {
            markOnlyAssistantStreaming(run.visibleTurnID)
            return run.visibleTurnID
        }
        if let persistedTurnID = run.persistedTurnID,
           let index = transcript.firstIndex(where: {
               $0.role == .assistant && $0.sourceTurnID == persistedTurnID
           }) {
            transcript[index].isStreaming = true
            if transcript[index].text.isEmpty, !run.accumulatedText.isEmpty {
                transcript[index].text = run.accumulatedText
            }
            run.visibleTurnID = transcript[index].id
            markOnlyAssistantStreaming(run.visibleTurnID)
            return run.visibleTurnID
        }
        let turn = Turn(
            role: .assistant,
            text: run.accumulatedText,
            toolCalls: [],
            isStreaming: true,
            error: nil,
            sourceTurnID: run.persistedTurnID
        )
        transcript.append(turn)
        run.visibleTurnID = turn.id
        markOnlyAssistantStreaming(run.visibleTurnID)
        return turn.id
    }

    private func rebindActiveRunAfterSessionLoad() {
        guard let run = activeRunForDisplayedSession() else { return }
        _ = visibleAssistantTurnID(for: run)
    }

    private func closeAssistantRun(_ run: ActiveAssistantRun) {
        flushPendingTextNow(for: run)
        var finalText = run.accumulatedText
        if let turnID = visibleAssistantTurnID(for: run),
           let index = transcript.firstIndex(where: { $0.id == turnID }) {
            transcript[index].isStreaming = false
            if !transcript[index].text.isEmpty {
                finalText = transcript[index].text
            }
        }
        // Append to messages so subsequent send() includes history
        if isDisplaying(run), !finalText.isEmpty {
            messages.append(AgentMessage(role: .assistant, content: finalText))
        }
        if let persistedTurnID = run.persistedTurnID {
            ConversationStore.shared.closeAssistantTurn(
                sessionID: run.sessionID,
                storageRef: run.storageRef,
                turnID: persistedTurnID,
                finalText: finalText
            )
        }
        let key = activeRunKey(for: run)
        activeRuns[key] = nil
        currentTasks[key] = nil
        isBusy = !activeRuns.isEmpty
        notifySessionListChanged(deferred: true, sessionID: run.sessionID)
    }

    private func failAssistantRun(_ run: ActiveAssistantRun, error: Error) {
        failAssistantRun(run, readableError: userReadableHermesError(error.localizedDescription))
    }

    private func failAssistantRun(_ run: ActiveAssistantRun, readableError: String) {
        flushPendingTextNow(for: run)
        var finalText = run.accumulatedText
        if let turnID = visibleAssistantTurnID(for: run),
           let index = transcript.firstIndex(where: { $0.id == turnID }) {
            transcript[index].isStreaming = false
            transcript[index].error = readableError
            if transcript[index].text.isEmpty {
                transcript[index].text = readableError
            }
            finalText = transcript[index].text
        }
        if finalText.isEmpty {
            finalText = readableError
        }
        if run.accumulatedText.isEmpty, let persistedTurnID = run.persistedTurnID {
            ConversationStore.shared.applyAssistantDelta(
                sessionID: run.sessionID,
                storageRef: run.storageRef,
                turnID: persistedTurnID,
                textChunk: readableError
            )
        }
        if let persistedTurnID = run.persistedTurnID {
            ConversationStore.shared.closeAssistantTurn(
                sessionID: run.sessionID,
                storageRef: run.storageRef,
                turnID: persistedTurnID,
                finalText: finalText
            )
        }
        if isDisplaying(run) {
            lastError = readableError
        }
        let key = activeRunKey(for: run)
        activeRuns[key] = nil
        currentTasks[key] = nil
        isBusy = !activeRuns.isEmpty
        notifySessionListChanged(deferred: true, sessionID: run.sessionID)
    }

    private func userReadableHermesError(_ raw: String) -> String {
        let lower = raw.lowercased()
        if lower.contains("429")
            || lower.contains("rate limit")
            || lower.contains("ratelimit")
            || lower.contains("quota")
            || lower.contains("exceeded_current_quota")
            || lower.contains("insufficient balance")
            || lower.contains("suspended due to insufficient")
            || lower.contains("余额")
            || lower.contains("额度") {
            return "Mira 模型服务额度或余额异常。请检查当前模型 provider 的余额、额度或频率限制后再试。"
        }
        if lower.contains("401")
            || lower.contains("invalid authentication")
            || lower.contains("authenticationerror")
            || lower.contains("unauthorized")
            || lower.contains("invalid api key") {
            return "Mira 模型服务认证失败。请检查当前模型 provider 的 API key 是否有效。"
        }
        if lower.contains("403")
            || lower.contains("forbidden")
            || lower.contains("permission")
            || lower.contains("denied") {
            return "Mira 模型服务拒绝访问。请检查当前模型 provider 的账号权限、模型权限或 API key。"
        }
        if lower.contains("no active backend")
            || lower.contains("missing api key")
            || lower.contains("api key") {
            return "Mira 还没有准备好模型服务。请稍后再试。"
        }
        if lower.contains("timed out") || lower.contains("timeout") {
            return "Mira 这次连接超时了。可以稍后再试一次。"
        }
        if lower.contains("connection refused")
            || lower.contains("broken pipe")
            || lower.contains("socket") {
            return "Mira 服务暂时没有响应。可以稍后再试一次。"
        }
        if lower.contains("done(.error)") || lower.contains("backend reported done") {
            return "Mira 这次没有完成回复。可以再试一次。"
        }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? "Mira 这次没有拿到回复。可以再试一次。" : "Mira 这次没有完成回复：\(trimmed)"
    }

    private func notifySessionListChanged(deferred: Bool = false, sessionID overrideSessionID: String? = nil) {
        let sessionID = overrideSessionID ?? currentSessionID
        NotificationCenter.default.post(
            name: .fgAgentSessionUpdated,
            object: nil,
            userInfo: ["session_id": sessionID]
        )
        guard deferred else { return }
        Task { @MainActor in
            try? await Task.sleep(nanoseconds: 350_000_000)
            NotificationCenter.default.post(
                name: .fgAgentSessionUpdated,
                object: nil,
                userInfo: ["session_id": sessionID]
            )
        }
    }
}


struct HermesChatPaneView: View {
    @ObservedObject private var model: HermesChatModel
    @ObservedObject private var registry = BackendRegistry.shared
    @Binding var pendingNavigation: HermesNavigationSlot
    @State private var pendingAttachments: [HermesPendingAttachment] = []
    @State private var isTranscriptAtBottom = true

    init(model: HermesChatModel, pendingNavigation: Binding<HermesNavigationSlot>) {
        self.model = model
        self._pendingNavigation = pendingNavigation
    }

    var body: some View {
        let showsEmptyLanding = model.transcript.isEmpty && model.lastError == nil && !model.isBusyInDisplayedSession
        VStack(spacing: 0) {
            if !showsEmptyLanding {
                header
            }
            if showsEmptyLanding {
                emptyChatLanding
            } else {
                transcript
                composer
            }
        }
        .background(Theme.panel)
        .onAppear {
            model.refreshActiveBackend()
            // Register with the KAIROS pipe so any pending proactive
            // ping(s) that arrived while this pane was offscreen drain into
            // the transcript now. Future pings are delivered live.
            KAIROSPipe.shared.register(model: model)
            consumePendingNavigation()
        }
        .onDisappear {
            // Stop receiving KAIROS injections while the pane is offscreen.
            // Pings that fire after this point are queued in the pipe and
            // replayed on the next .onAppear.
            KAIROSPipe.shared.deregister(model: model)
        }
        .onChange(of: registry.activeKind) { _, _ in
            model.refreshActiveBackend()
        }
        .onChange(of: pendingNavigation.pending) { _, _ in
            consumePendingNavigation()
        }
    }

    private var emptyChatLanding: some View {
        VStack(spacing: 0) {
            Spacer(minLength: 72)
            VStack(alignment: .leading, spacing: 22) {
                Text("Hi，让我们从你关注的目标开始聊。")
                    .font(Theme.serifDisplay(32))
                    .foregroundStyle(Theme.ink)
                    .lineLimit(2)
                    .fixedSize(horizontal: false, vertical: true)

                landingComposer

                HStack(spacing: 8) {
                    quickPromptButton("总结我最近的工作")
                    quickPromptButton("检查我是否有遗漏的事项")
                    quickPromptButton("帮我盯着某些事情，比如…")
                }
            }
            .frame(maxWidth: 760, alignment: .leading)
            .offset(y: -34)
            Spacer(minLength: 120)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(.horizontal, 56)
        .background(Theme.panel)
    }

    private var landingComposer: some View {
        VStack(alignment: .leading, spacing: 8) {
            if !pendingAttachments.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(pendingAttachments) { attachment in
                            attachmentChip(attachment)
                        }
                    }
                    .padding(.vertical, 1)
                }
                .frame(maxWidth: 760)
            }
            MiraComposerBar(
                text: $model.input,
                placeholder: "问 Mira 任何事",
                notice: nil,
                isBusy: model.isBusyInDisplayedSession,
                canSubmit: !model.isBusyInDisplayedSession && !composerIsEmpty,
                plusEnabled: !model.isBusyInDisplayedSession,
                voiceEnabled: !model.isBusyInDisplayedSession,
                showsVoiceButton: false,
                plusHelp: "添加附件",
                voiceHelp: "语音输入",
                style: .floating,
                onPlus: {
                    guard !model.isBusyInDisplayedSession else { return }
                    openAttachmentPanel()
                },
                onVoice: {},
                onSubmit: sendComposerMessage,
                onStop: { model.cancelDisplayedRun() }
            )
        }
    }

    private func quickPromptButton(_ prompt: String) -> some View {
        Button(action: {
            model.input = prompt
        }) {
            Text(prompt)
                .font(Theme.caption())
                .foregroundStyle(Theme.inkSecondary)
                .lineLimit(1)
                .padding(.horizontal, 11)
                .frame(height: 30)
                .background(
                    Capsule(style: .continuous)
                        .fill(Theme.surfaceHover)
                        .overlay(Capsule(style: .continuous).strokeBorder(Theme.hairline, lineWidth: 0.5))
                )
        }
        .buttonStyle(.plain)
    }

    @MainActor
    private func consumePendingNavigation() {
        guard let request = pendingNavigation.consume() else { return }
        switch request {
        case .newChat:
            model.startNewSession()
        case .newChatDraft:
            model.prepareNewSessionDraft()
        case .prompt(let prompt, let attachments):
            let agentAttachments = attachments.map {
                AgentAttachment.inferred(
                    fileURL: URL(fileURLWithPath: $0.path),
                    label: $0.label
                )
            }
            model.sendInitialPrompt(prompt, attachments: agentAttachments)
        case .openSession(let sid, let storageRef, let wantsResume):
            if wantsResume {
                model.pendingResumeSessionID = sid
            }
            Task { @MainActor in
                await openSessionByID(sid, storageRef: storageRef)
            }
        }
    }

    @MainActor
    private func loadSession(_ summary: AgentSessionAdapter.SessionSummary) async {
        await openSessionByID(summary.sessionID, storageRef: summary.storageRef)
    }

    @MainActor
    private func openSessionByID(_ sid: String, storageRef: String? = nil) async {
        // Run getSession on a background queue. Annotating the detached
        // closure with @MainActor would move JSON parsing and filesystem
        // traversal back onto the UI thread.
        //
        // AgentSessionAdapter is now @unchecked Sendable + non-isolated
        // (see its file header) precisely so we can call it from a real
        // background context.
        let detail: AgentSessionAdapter.SessionDetail? = await Task.detached(priority: .userInitiated) {
            AgentSessionAdapter().getSession(id: sid, storageRef: storageRef)
        }.value
        guard let detail = detail else {
            model.lastError = "无法打开这条对话"
            return
        }
        model.loadFromSessionDetail(detail)
    }

    private var header: some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Text(model.displayTitle)
                .font(Theme.title())
                .lineLimit(1)
                .foregroundStyle(Theme.ink)
            Spacer()
        }
        .padding(.horizontal, 24)
        .padding(.vertical, 12)
        .background(Theme.panel)
        .overlay(alignment: .bottom) {
            Rectangle().fill(Theme.hairline).frame(height: 0.5)
        }
    }

    /// Chat transcript view. Uses `List` for the same reason as the
    /// sidebar — see the history note on `SessionListView.list`.
    /// Heartbeat sessions can have several multi-paragraph turns. Using
    /// ScrollView+LazyVStack here can enter repeated layout work in debug
    /// builds, so the transcript uses `List`.
    private var transcript: some View {
        ScrollViewReader { proxy in
            ZStack(alignment: .bottom) {
                List {
                    if model.transcript.isEmpty {
                        VStack(alignment: .leading, spacing: 8) {
                            Text("新对话")
                                .font(Theme.title())
                                .foregroundStyle(Theme.ink)
                            Text("把目标、问题或下一步交给 Mira。它会在同一条对话里保留上下文。")
                                .font(Theme.caption())
                                .foregroundStyle(Theme.inkSecondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        .padding(.horizontal, 24)
                        .padding(.top, 42)
                        .padding(.bottom, 120)
                        .frame(maxWidth: 820, alignment: .leading)
                        .listRowSeparator(.hidden)
                        .listRowBackground(Color.clear)
                        .listRowInsets(EdgeInsets(top: 0, leading: 0, bottom: 0, trailing: 0))
                    }
                    ForEach(model.transcript) { turn in
                        HermesTurnView(
                            turn: turn,
                            canRetry: model.canRetryLastResponse,
                            onRetry: model.retryLastResponse
                        )
                            .id(turn.id)
                            .listRowSeparator(.hidden)
                            .listRowBackground(Color.clear)
                            .listRowInsets(EdgeInsets(top: 7, leading: 0, bottom: 7, trailing: 0))
                    }
                    if let err = model.lastError {
                        HStack(spacing: 6) {
                            Circle().fill(Theme.drift).frame(width: 5, height: 5)
                            Text(err)
                                .font(Theme.caption())
                                .foregroundStyle(Theme.inkSecondary)
                                .lineLimit(2)
                            Spacer()
                            Button(action: model.retryLastResponse) {
                                Text("再试一次")
                                    .font(Theme.caption())
                                    .foregroundStyle(Theme.ink)
                            }
                            .buttonStyle(.plain)
                            .disabled(!model.canRetryLastResponse)
                            .help("重新发送上一条消息")
                        }
                            .padding(.horizontal, 24)
                            .padding(.vertical, 6)
                        .listRowSeparator(.hidden)
                        .listRowBackground(Color.clear)
                        .listRowInsets(EdgeInsets(top: 0, leading: 0, bottom: 0, trailing: 0))
                    }
                    Color.clear.frame(height: 12)
                        .id("end")
                        .onAppear {
                            isTranscriptAtBottom = true
                        }
                        .onDisappear {
                            isTranscriptAtBottom = false
                        }
                        .listRowSeparator(.hidden)
                        .listRowBackground(Color.clear)
                        .listRowInsets(EdgeInsets())
                }
                .listStyle(.plain)
                .scrollContentBackground(.hidden)
                .background(Theme.panel)
                .onChange(of: model.transcript.count) { _, _ in
                    // Skip animation during bulk load (loadFromSessionDetail
                    // assigns the whole transcript at once; we want one
                    // jump-to-bottom, no animation chains).
                    scrollToLatest(proxy, animated: !model.isBulkLoading)
                }
                .onChange(of: model.scrollToLatestRequest) { _, request in
                    scrollToLatest(proxy, animated: request.animated)
                }

                if model.transcript.count > 3 && !isTranscriptAtBottom {
                    scrollToLatestButton {
                        model.requestScrollToLatest(animated: true)
                    }
                    .padding(.bottom, 18)
                }
            }
        }
    }

    private func scrollToLatest(_ proxy: ScrollViewProxy, animated: Bool) {
        let scroll = {
            proxy.scrollTo("end", anchor: .bottom)
        }
        DispatchQueue.main.async {
            if animated {
                withAnimation(.easeOut(duration: 0.18)) {
                    scroll()
                }
            } else {
                scroll()
            }
            isTranscriptAtBottom = true
            // A second pass catches the common List case where rows are
            // present in state but their final layout is not yet committed.
            DispatchQueue.main.async {
                scroll()
                isTranscriptAtBottom = true
            }
        }
    }

    private func scrollToLatestButton(action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: "arrow.down")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(Theme.inkSecondary)
                .frame(width: 30, height: 30)
                .background(
                    Circle()
                        .fill(Theme.panel)
                        .shadow(color: Color.black.opacity(0.08), radius: 8, y: 3)
                )
                .overlay(
                    Circle()
                        .stroke(Theme.hairline, lineWidth: 1)
                )
        }
        .buttonStyle(.plain)
        .help("跳到最新消息")
    }

    private var composer: some View {
        VStack(alignment: .leading, spacing: 8) {
            if !pendingAttachments.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(pendingAttachments) { attachment in
                            attachmentChip(attachment)
                        }
                    }
                    .padding(.vertical, 1)
                }
                .frame(maxWidth: 820)
            }
            MiraComposerBar(
                text: $model.input,
                placeholder: "问 Mira 任何事",
                notice: nil,
                isBusy: model.isBusyInDisplayedSession,
                canSubmit: !model.isBusyInDisplayedSession && !composerIsEmpty,
                plusEnabled: !model.isBusyInDisplayedSession,
                voiceEnabled: !model.isBusyInDisplayedSession,
                showsVoiceButton: false,
                plusHelp: "添加附件",
                voiceHelp: "语音输入",
                style: .docked,
                onPlus: {
                    guard !model.isBusyInDisplayedSession else { return }
                    openAttachmentPanel()
                },
                onVoice: {},
                onSubmit: sendComposerMessage,
                onStop: { model.cancelDisplayedRun() }
            )
        }
        .frame(maxWidth: 820)
        .frame(maxWidth: .infinity, alignment: .center)
        .padding(.horizontal, 56)
        .padding(.vertical, 16)
        .background(Theme.panel)
    }

    private var composerIsEmpty: Bool {
        model.input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && pendingAttachments.isEmpty
    }

    private func attachmentChip(_ attachment: HermesPendingAttachment) -> some View {
        HStack(spacing: 5) {
            Image(systemName: attachment.systemImage)
            Text(attachment.label)
                .lineLimit(1)
            Button(action: {
                pendingAttachments.removeAll { $0.id == attachment.id }
            }) {
                Image(systemName: "xmark")
                    .font(.system(size: 9, weight: .semibold))
            }
            .buttonStyle(.plain)
            .help("移除")
        }
        .font(.caption2)
        .foregroundStyle(Theme.inkSecondary)
        .padding(.horizontal, 8)
        .padding(.vertical, 4)
        .background(Capsule().fill(Theme.surfaceHover))
    }

    private func openAttachmentPanel() {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = true
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.resolvesAliases = true
        panel.begin { response in
            guard response == .OK else { return }
            let selected = panel.urls.map { HermesPendingAttachment(url: $0) }
            pendingAttachments.append(contentsOf: selected)
        }
    }

    private func sendComposerMessage() {
        let attachments = pendingAttachments.map { $0.agentAttachment }
        pendingAttachments.removeAll()
        model.send(attachments: attachments)
    }

    private func copyTranscript() {
        let text = model.transcript.map { turn in
            let role: String
            switch turn.role {
            case .user: role = "你"
            case .assistant: role = "Mira"
            case .kairos: role = "提醒"
            }
            let attachmentSuffix = turn.attachmentLabels.isEmpty
                ? ""
                : "\n附件: \(turn.attachmentLabels.joined(separator: ", "))"
            return "\(role): \(ProductChatTextSanitizer.clean(turn.text))\(attachmentSuffix)"
        }.joined(separator: "\n\n")
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
    }
}

private struct HermesTurnView: View {
    let turn: HermesChatModel.Turn
    let canRetry: Bool
    let onRetry: () -> Void

    private var isUser: Bool { turn.role == .user }
    private var visibleText: String { ProductChatTextSanitizer.clean(turn.text) }

    private var headerForeground: Color {
        switch turn.role {
        case .user:      return Theme.inkSecondary
        case .assistant: return Theme.inkTertiary
        case .kairos:    return Theme.inkSecondary
        }
    }

    private var messageForeground: Color {
        switch turn.role {
        case .user:      return Theme.ink
        case .assistant: return Theme.ink
        case .kairos:    return Theme.ink
        }
    }

    private var kairosTriggerLabel: String? {
        guard turn.role == .kairos, let t = turn.kairosTrigger else { return nil }
        switch t {
        case "commitment_due":     return "承诺到期"
        case "state_change":       return "状态切换"
        case "importance_accum":   return "信息累积"
        case "pattern_match":      return "模式触发"
        case "external_event":     return "外部事件"
        default:                   return t
        }
    }

    var body: some View {
        VStack(alignment: isUser ? .trailing : .leading, spacing: 8) {
            HStack(spacing: 8) {
                if chatDeveloperDiagnosticsEnabled, let label = kairosTriggerLabel {
                    Text(label)
                        .font(Theme.tiny())
                        .foregroundStyle(Theme.inkSecondary)
                        .padding(.horizontal, 7)
                        .padding(.vertical, 2)
                        .background(Capsule().fill(Theme.surfaceHover))
                }
                if chatDeveloperDiagnosticsEnabled,
                   let urgency = turn.kairosUrgency,
                   urgency.lowercased() == "high" {
                    Text("重要")
                        .font(Theme.tiny())
                        .foregroundStyle(Theme.inkSecondary)
                }
                if turn.isStreaming {
                    ProgressView().controlSize(.small)
                }
                if chatDeveloperDiagnosticsEnabled, let usageLabel {
                    Text(usageLabel)
                        .font(Theme.mono(10))
                        .foregroundStyle(Theme.inkTertiary)
                }
                if !isUser {
                    Spacer()
                }
            }
            .frame(maxWidth: .infinity, alignment: isUser ? .trailing : .leading)
            if !turn.attachmentLabels.isEmpty {
                HStack(spacing: 6) {
                    ForEach(turn.attachmentLabels, id: \.self) { label in
                        HStack(spacing: 4) {
                            Image(systemName: "paperclip")
                            Text(label)
                                .lineLimit(1)
                        }
                        .font(Theme.tiny())
                        .foregroundStyle(Theme.inkSecondary)
                        .padding(.horizontal, 7)
                        .padding(.vertical, 3)
                        .background(Capsule().fill(Theme.surfaceHover))
                    }
                }
            }
            messageBody
            if chatDeveloperDiagnosticsEnabled {
                ForEach(turn.toolCalls, id: \.id) { tc in
                    VStack(alignment: .leading, spacing: 2) {
                        HStack(spacing: 6) {
                            Image(systemName: "wrench")
                                .font(.system(size: 10, weight: .medium))
                                .foregroundStyle(Theme.inkTertiary)
                            Text(tc.name)
                                .font(Theme.mono(11))
                                .foregroundStyle(Theme.inkSecondary)
                        }
                        Text(tc.argsJSON)
                            .font(Theme.mono(10))
                            .foregroundStyle(Theme.inkTertiary)
                            .padding(8)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(
                                RoundedRectangle(cornerRadius: 6, style: .continuous)
                                    .fill(Theme.surfaceHover)
                            )
                            .textSelection(.enabled)
                    }
                }
            }
            if let err = turn.error {
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    Text(err)
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkSecondary)
                    Spacer(minLength: 8)
                    Button(action: onRetry) {
                        Text("再试一次")
                            .font(Theme.caption())
                            .foregroundStyle(Theme.ink)
                    }
                    .buttonStyle(.plain)
                    .disabled(!canRetry)
                    .help("重新发送上一条消息")
                }
                .padding(8)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(
                    RoundedRectangle(cornerRadius: 6, style: .continuous)
                        .fill(Theme.surfaceHover)
                )
            }
        }
        .frame(maxWidth: 760, alignment: isUser ? .trailing : .leading)
        .padding(.horizontal, 24)
        .frame(maxWidth: .infinity, alignment: .center)
        .textSelection(.enabled)
    }

    @ViewBuilder
    private var messageBody: some View {
        if !visibleText.isEmpty {
            if isUser {
                userMessageBody
            } else {
                RichMessageText(
                    text: visibleText,
                    foreground: messageForeground,
                    alignment: .leading,
                    isStreaming: turn.isStreaming
                )
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        } else if turn.isStreaming {
            Text("...")
                .font(Theme.body())
                .foregroundStyle(Theme.inkTertiary)
        }
    }

    private var userMessageBody: some View {
        ViewThatFits(in: .horizontal) {
            userMessageBody(fixedWidth: true)
            userMessageBody(fixedWidth: false)
        }
        .frame(maxWidth: 520, alignment: .trailing)
    }

    @ViewBuilder
    private func userMessageBody(fixedWidth: Bool) -> some View {
        if fixedWidth {
            RichMessageText(
                text: visibleText,
                foreground: messageForeground,
                alignment: .leading,
                isStreaming: turn.isStreaming
            )
            .fixedSize(horizontal: true, vertical: false)
            .padding(.horizontal, 13)
            .padding(.vertical, 9)
            .background(messageBackground)
        } else {
            RichMessageText(
                text: visibleText,
                foreground: messageForeground,
                alignment: .leading,
                isStreaming: turn.isStreaming
            )
            .padding(.horizontal, 13)
            .padding(.vertical, 9)
            .background(messageBackground)
            .frame(maxWidth: 520, alignment: .leading)
        }
    }

    @ViewBuilder
    private var messageBackground: some View {
        if turn.role == .kairos {
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(Theme.surfaceHover)
        } else if isUser {
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .fill(Theme.surfaceHover.opacity(0.72))
        } else {
            Color.clear
        }
    }

    private var usageLabel: String? {
        guard let input = turn.inputTokens, let output = turn.outputTokens else { return nil }
        return "\(input) in · \(output) out"
    }

}

private var chatDeveloperDiagnosticsEnabled: Bool {
    let env = ProcessInfo.processInfo.environment
    for key in ["FG_DEVELOPER_DIAGNOSTICS", "FG_LEGACY_TABS"] {
        if let raw = env[key]?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
           ["1", "true", "yes", "on"].contains(raw) {
            return true
        }
    }
    return false
}

private struct RichMessageText: View {
    let text: String
    let foreground: Color
    let alignment: TextAlignment
    let isStreaming: Bool

    var body: some View {
        let model = ChatMarkdownRenderModel.make(text: text, isStreaming: isStreaming)
        switch model.kind {
        case .plainText:
            Text(text)
                .font(Theme.body())
                .foregroundStyle(foreground)
                .lineSpacing(5)
                .multilineTextAlignment(alignment)
                .textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
        case .markdown:
            if let document = model.documentBox?.document {
                ChatMarkdownDocumentView(
                    document: document,
                    foreground: foreground,
                    alignment: alignment
                )
            } else {
                Text(text)
                    .font(Theme.body())
                    .foregroundStyle(foreground)
                    .lineSpacing(5)
                    .multilineTextAlignment(alignment)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

private struct HermesPendingAttachment: Identifiable, Equatable {
    let id = UUID()
    let url: URL

    var label: String { url.lastPathComponent }

    var agentAttachment: AgentAttachment {
        AgentAttachment(kind: kind, path: url, label: label)
    }

    var systemImage: String {
        switch kind {
        case .imageFile: return "photo"
        case .audioFile: return "waveform"
        case .documentFile: return "doc"
        }
    }

    private var kind: AgentAttachment.Kind {
        switch url.pathExtension.lowercased() {
        case "png", "jpg", "jpeg", "webp", "heic", "gif":
            return .imageFile
        case "wav", "mp3", "m4a", "aac", "aiff":
            return .audioFile
        default:
            return .documentFile
        }
    }
}


// ============================================================
// Session list (sidebar in Hermes pane)
// ============================================================

/// Holds the surfaced agent_sessions list for the sidebar. Refreshes via
/// the AgentSessionAdapter on appearance and whenever a `session_updated`
/// stdio event lands.
@MainActor
final class SessionListModel: ObservableObject {
    @Published var sessions: [AgentSessionAdapter.SessionSummary] = []
    @Published var hiddenCount: Int = 0
    @Published var selected: String? = nil
    @Published var lastError: String? = nil
    @Published var showAll: Bool = false

    private let adapter = AgentSessionAdapter()
    var canShowAll: Bool { Self.developerDiagnosticsEnabled }

    /// Coalesce burst calls (daemon emits session_updated frequently —
    /// every helper.* call, every cron tick, every chat turn). Without
    /// this, refresh fires dozens of times/second during heartbeat or
    /// cron activity, each doing SQLite open + ~20 JSON parses + JSONL
    /// scan. Even off-main that's wasted work; back-pressure ensures we
    /// run at most one refresh per 400ms with the latest state.
    private var refreshTask: Task<Void, Never>?
    private var refreshInFlight = false
    private var refreshQueuedWhileInFlight = false

    func refresh() {
        if refreshInFlight {
            refreshQueuedWhileInFlight = true
            return
        }
        // Cancel any pending trailing refresh; we'll schedule a fresh one.
        refreshTask?.cancel()
        refreshTask = Task { [weak self] in
            // Tiny debounce. If multiple refresh() come in a burst, only
            // the LAST scheduled task survives the cancellation chain.
            try? await Task.sleep(nanoseconds: 80_000_000)   // 80 ms
            guard !Task.isCancelled, let self else { return }
            await self.runRefresh()
        }
    }

    /// Background-thread heavy lifting + main-thread @Published update.
    /// Keeps the UI runloop free of SQLite + filesystem work.
    private func runRefresh() async {
        if refreshInFlight {
            refreshQueuedWhileInFlight = true
            return
        }
        refreshInFlight = true
        defer {
            refreshInFlight = false
            if refreshQueuedWhileInFlight {
                refreshQueuedWhileInFlight = false
                refresh()
            }
        }

        if !Self.developerDiagnosticsEnabled && showAll {
            showAll = false
        }
        let surfaceOnlyFlag = !(Self.developerDiagnosticsEnabled && showAll)
        let adapter = self.adapter   // already non-isolated (Sendable)

        let result: (rows: [AgentSessionAdapter.SessionSummary], hidden: Int) =
            await Task.detached(priority: .userInitiated) {
                let r = adapter.listSessions(surfaceOnly: surfaceOnlyFlag, limit: 200)
                return (r.rows, r.hiddenCount)
            }.value

        // BACK ON MAIN — assign @Published.
        self.sessions = result.rows
        self.hiddenCount = Self.developerDiagnosticsEnabled ? result.hidden : 0
        self.lastError = nil
    }

    func toggleShowAll() {
        guard Self.developerDiagnosticsEnabled else {
            showAll = false
            return
        }
        showAll.toggle()
        refresh()
    }

    func delete(_ summary: AgentSessionAdapter.SessionSummary) {
        lastError = nil
        let adapter = self.adapter
        Task { [weak self] in
            let deleted = await Task.detached(priority: .userInitiated) {
                adapter.deleteSession(id: summary.sessionID, storageRef: summary.storageRef)
            }.value
            guard let self else { return }
            if deleted {
                sessions.removeAll { $0.sessionID == summary.sessionID }
                if selected == summary.sessionID {
                    selected = nil
                }
            } else {
                lastError = "删除失败"
            }
            refresh()
        }
    }

    private static var developerDiagnosticsEnabled: Bool {
        let env = ProcessInfo.processInfo.environment
        for key in ["FG_DEVELOPER_DIAGNOSTICS", "FG_LEGACY_TABS"] {
            if let raw = env[key]?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
               ["1", "true", "yes", "on"].contains(raw) {
                return true
            }
        }
        return false
    }
}

struct SessionListView: View {
    @ObservedObject var model: SessionListModel
    let onSelect: (AgentSessionAdapter.SessionSummary) -> Void
    let onNewChat: () -> Void
    let onDelete: (AgentSessionAdapter.SessionSummary) -> Void
    @State private var pendingDelete: AgentSessionAdapter.SessionSummary?

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            header
            Rectangle().fill(Theme.hairline).frame(height: 0.5)
            list
        }
        .confirmationDialog(
            "删除这条对话？",
            isPresented: deleteDialogPresented,
            titleVisibility: .visible,
            presenting: pendingDelete
        ) { row in
            Button("删除", role: .destructive) {
                pendingDelete = nil
                onDelete(row)
            }
            Button("取消", role: .cancel) {
                pendingDelete = nil
            }
        } message: { _ in
            Text("这会从本机历史记录中移除。")
        }
    }

    private var deleteDialogPresented: Binding<Bool> {
        Binding(
            get: { pendingDelete != nil },
            set: { isPresented in
                if !isPresented {
                    pendingDelete = nil
                }
            }
        )
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Text("最近对话")
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkTertiary)
                Spacer()
                if model.canShowAll && model.hiddenCount > 0 && !model.showAll {
                    Button(action: model.toggleShowAll) {
                        Text("+\(model.hiddenCount) 隐藏")
                            .font(Theme.tiny())
                            .foregroundStyle(Theme.inkTertiary)
                    }
                    .buttonStyle(.plain)
                    .help("显示所有会话（包含被 KAIROS 抑制的、entity 抽取等）")
                } else if model.canShowAll && model.showAll {
                    Button(action: model.toggleShowAll) {
                        Text("收起")
                            .font(Theme.tiny())
                            .foregroundStyle(Theme.inkTertiary)
                    }
                    .buttonStyle(.plain)
                }
            }
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
    }

    private var list: some View {
        Group {
            if model.sessions.isEmpty {
                emptyState
            } else {
                List {
                    ForEach(model.sessions) { row in
                        SessionRow(
                            summary: row,
                            selected: model.selected == row.sessionID,
                            onTap: { onSelect(row) },
                            onDelete: { pendingDelete = row }
                        )
                        .listRowSeparator(.hidden)
                        .listRowBackground(Color.clear)
                        .listRowInsets(EdgeInsets(top: 0, leading: 0, bottom: 1, trailing: 0))
                    }
                    if let err = model.lastError {
                        Text(err)
                            .font(Theme.tiny())
                            .foregroundStyle(Theme.drift)
                            .padding(.top, 10)
                            .listRowSeparator(.hidden)
                            .listRowBackground(Color.clear)
                            .listRowInsets(EdgeInsets(top: 0, leading: 12, bottom: 0, trailing: 12))
                    }
                    Color.clear.frame(height: 8)
                        .listRowSeparator(.hidden)
                        .listRowBackground(Color.clear)
                        .listRowInsets(EdgeInsets())
                }
                .listStyle(.plain)
                .scrollContentBackground(.hidden)
            }
        }
    }

    private var emptyState: some View {
        VStack(spacing: 10) {
            Spacer().frame(height: 60)
            Text("还没有对话")
                .font(Theme.caption())
                .foregroundStyle(Theme.inkSecondary)
            Text("在对话页或今日页发送后会出现在这里")
                .font(Theme.tiny())
                .foregroundStyle(Theme.inkTertiary)
                .multilineTextAlignment(.center)
                .lineSpacing(2)
            Spacer()
        }
        .frame(maxWidth: .infinity)
    }

}

private struct SessionRow: View {
    let summary: AgentSessionAdapter.SessionSummary
    let selected: Bool
    let onTap: () -> Void
    let onDelete: () -> Void

    @State private var hovering = false

    var body: some View {
        HStack(spacing: 4) {
            Button(action: onTap) {
                HStack(spacing: 8) {
                    Image(systemName: summary.displayKind.symbolName)
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(selected ? Theme.ink : Theme.inkTertiary)
                        .frame(width: 14, alignment: .center)
                    VStack(alignment: .leading, spacing: 1) {
                        HStack(alignment: .top, spacing: 6) {
                            Text(title)
                                .font(.system(size: 12, weight: selected ? .semibold : .regular))
                                .foregroundStyle(selected ? Theme.ink : Theme.inkSecondary)
                                .lineLimit(3)
                            if let badge = triggerBadge {
                                Text(badge)
                                    .font(.system(size: 9))
                                    .padding(.horizontal, 4)
                                    .padding(.vertical, 1)
                                    .background(Theme.surfaceHover)
                                    .cornerRadius(3)
                                    .foregroundStyle(Theme.inkTertiary)
                            }
                        }
                        Text(metadataLabel)
                            .font(Theme.tiny())
                            .foregroundStyle(Theme.inkTertiary)
                            .lineLimit(1)
                    }
                    Spacer()
                }
                .contentShape(Rectangle())
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .buttonStyle(.plain)
            Button(action: onDelete) {
                Image(systemName: "trash")
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(Theme.inkTertiary)
                    .frame(width: 22, height: 22)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .opacity(hovering || selected ? 1 : 0)
            .disabled(!hovering && !selected)
            .help("删除对话")
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(
            RoundedRectangle(cornerRadius: 6, style: .continuous)
                .fill(selected ? Theme.canvas : (hovering ? Theme.surfaceHover : .clear))
        )
        .contextMenu {
            Button("删除对话", role: .destructive, action: onDelete)
        }
        .onHover { hovering = $0 }
    }

    private var title: String {
        if let explicit = summary.title?.trimmingCharacters(in: .whitespacesAndNewlines),
           !explicit.isEmpty {
            return explicit
        }
        switch summary.displayKind {
        case .heartbeat:
            return "Heartbeat"
        case .dreamHourly:
            return "Hourly Dream"
        case .dreamDaily:
            return "Daily Dream"
        case .voiceHotkey:
            // Pointing voice flow session.
            return "语音"
        case .cronOther(let t):
            return t
        case .userDialog:
            return "对话"
        case .other(let t):
            return t
        }
    }

    private var triggerBadge: String? {
        // Trigger outcomes are intentionally omitted from the sidebar.
        nil
    }

    private var metadataLabel: String {
        let f = DateFormatter()
        let cal = Calendar.current
        if cal.isDateInToday(summary.lastActiveAt) {
            f.dateFormat = "HH:mm"
        } else {
            f.dateFormat = "M/d HH:mm"
        }
        return f.string(from: summary.lastActiveAt)
    }
}
