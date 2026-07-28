import Foundation

/// Glues `PointingAnchor` + transcribed speech into a single LLM call.
///
/// This is the core "point + speak → answer" agent. Unlike the proactive
/// loop (which decides whether to nudge), this one is invoked synchronously
/// by the user holding the talk key and asking a question.
///
/// Design:
///   - This legacy direct-vision path sends both text channels (AX chain text
///     dump + OCR neighborhood) and visual channels (cursor crop + full thumb).
///     The Hermes hotkey path in PointingCoordinator sends screenshot-only
///     attachments and does not inject the AX/OCR text into the main context.
///   - Optional session context: current goal + last few minutes of
///     activity. Short — we don't dump the whole timeline, just enough
///     to answer "is this on-task?" type questions.
///   - Returns a one-or-two sentence answer. The HUD has limited room.
final class PointingAgent {
    private let llm: LLMClient
    private let config: AppConfig
    /// Optional Volcengine ARK Doubao vision client. When configured (via
    /// `volc.vision` in config.json), the point+speak path uses this
    /// instead of the legacy LLMClient.chatVision (which routes to the
    /// generic Moonshot endpoint and doesn't accept inline images).
    private let vision: VolcVisionClient?

    /// Override the default vision model. When nil, uses
    /// `config.llm.modelTimeline` (the largest/most capable model in our
    /// stack). The user can swap in a vision-tuned model via env or config.
    var visionModelOverride: String?

    /// Session context provider — pulled at call time so we always see the
    /// latest goal / recent activity. Injected from AppDelegate.
    var sessionContextProvider: (() -> String)?

    init(llm: LLMClient, config: AppConfig) {
        self.llm = llm
        self.config = config
        if let v = config.volc?.vision {
            self.vision = VolcVisionClient(config: v)
        } else {
            self.vision = nil
        }
    }

    struct Answer {
        let text: String
        let usedImages: Bool
        let elapsedMs: Int
    }

    /// One unit of progress in a streamed answer.
    enum StreamEvent {
        /// A piece of new text from the LLM. Not necessarily a complete word
        /// or sentence — the caller is responsible for buffering / sentence
        /// detection if it cares about chunk boundaries.
        case delta(String)
        /// Stream finished. Carries the full accumulated text and elapsed
        /// time, equivalent to what `answer(...)` would return.
        case done(Answer)
    }

    /// Streaming version of `answer(...)`. Yields `.delta(piece)` events as
    /// the LLM produces text, ending with `.done(Answer)`. Throws on net
    /// errors or non-volc-vision configs (the legacy moonshot fallback
    /// is non-streaming, so we just don't expose a stream there — the
    /// caller should fall back to `answer(...)`).
    func answerStream(speech: String, anchor: PointingAnchor) -> AsyncThrowingStream<StreamEvent, Error> {
        return AsyncThrowingStream { continuation in
            let task = Task { [weak self] in
                guard let self else { continuation.finish(); return }
                let started = Date()

                let anchorBlock = anchor.textDescription()
                let session = (self.sessionContextProvider?() ?? "")
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                var userText = "[Pointing context]\n\(anchorBlock)\n\n"
                if !session.isEmpty {
                    userText += "[Session context]\n\(session)\n\n"
                }
                userText += "[User question, said while pointing]\n\(speech)"

                guard let vision = self.vision else {
                    // No volc.vision configured — caller must use the
                    // non-stream path. Surface an error so it's obvious.
                    continuation.finish(throwing: LLMError.decode(
                        "answerStream requires volc.vision config"))
                    return
                }

                var images: [VolcVisionClient.Image] = []
                if let crop = anchor.cursorCropPNG {
                    images.append(.init(pngData: crop,
                                        label: "cursor_crop（核心图，红色十字标记下面那个就是用户指的对象）"))
                }
                if let thumb = anchor.fullScreenThumbPNG {
                    images.append(.init(pngData: thumb,
                                        label: "full_screen_thumbnail（仅辅助上下文，不要当主信息源）"))
                }

                do {
                    var accumulated = ""
                    for try await delta in vision.answerStream(
                        system: PointingAgent.systemPrompt,
                        userText: userText,
                        images: images,
                        temperature: 0.4,
                        maxTokens: 700
                    ) {
                        try Task.checkCancellation()
                        accumulated += delta
                        continuation.yield(.delta(delta))
                    }
                    let elapsed = Int(Date().timeIntervalSince(started) * 1000)
                    let final = Answer(
                        text: accumulated.trimmingCharacters(in: .whitespacesAndNewlines),
                        usedImages: !images.isEmpty,
                        elapsedMs: elapsed
                    )
                    continuation.yield(.done(final))
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }

    /// Run a single point+speak query. Throws on network/decode errors —
    /// the caller (HUD) shows a graceful failure.
    func answer(speech: String, anchor: PointingAnchor) async throws -> Answer {
        let started = Date()

        // Build the user message text — anchor description first, then the
        // question. Putting structured anchor data first helps weaker
        // vision models orient before reading the user's words.
        let anchorBlock = anchor.textDescription()
        let session = (sessionContextProvider?() ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        var userText = "[Pointing context]\n\(anchorBlock)\n\n"
        if !session.isEmpty {
            userText += "[Session context]\n\(session)\n\n"
        }
        userText += "[User question, said while pointing]\n\(speech)"

        // Preferred path: Volcengine ARK Doubao-Seed-1.8 vision via the
        // /responses endpoint. This is the multimodal LLM the user
        // explicitly bought for this product. Fallback to legacy
        // LLMClient.chatVision (Moonshot) only if volc.vision wasn't set.
        if let vision = self.vision {
            var images: [VolcVisionClient.Image] = []
            if let crop = anchor.cursorCropPNG {
                images.append(.init(pngData: crop,
                                    label: "cursor_crop（核心图，红色十字标记下面那个就是用户指的对象）"))
            }
            if let thumb = anchor.fullScreenThumbPNG {
                images.append(.init(pngData: thumb,
                                    label: "full_screen_thumbnail（仅辅助上下文，不要当主信息源）"))
            }
            let answer = try await vision.answer(
                system: PointingAgent.systemPrompt,
                userText: userText,
                images: images,
                temperature: 0.4,
                maxTokens: 700
            )
            return Answer(text: answer.text.trimmingCharacters(in: .whitespacesAndNewlines),
                          usedImages: !images.isEmpty,
                          elapsedMs: Int(Date().timeIntervalSince(started) * 1000))
        }

        // Legacy fallback (Moonshot via LLMClient.chatVision)
        var images: [LLMClient.VisionImage] = []
        if let crop = anchor.cursorCropPNG {
            images.append(LLMClient.VisionImage(
                pngData: crop,
                label: "cursor_crop ≈600×400 around the user's pointer"
            ))
        }
        if let thumb = anchor.fullScreenThumbPNG {
            images.append(LLMClient.VisionImage(
                pngData: thumb,
                label: "full_screen_thumbnail (~1280px)"
            ))
        }

        let model = visionModelOverride
            ?? ProcessInfo.processInfo.environment["FG_VISION_MODEL"]
            ?? config.llm.modelTimeline

        let text: String
        if images.isEmpty {
            text = try await llm.chat(
                model: model,
                system: PointingAgent.systemPrompt,
                user: userText,
                temperature: 0.4,
                jsonMode: false,
                maxTokens: 600
            )
        } else {
            text = try await llm.chatVision(
                model: model,
                system: PointingAgent.systemPrompt,
                user: userText,
                images: images,
                temperature: 0.4,
                maxTokens: 600
            )
        }

        let elapsed = Int(Date().timeIntervalSince(started) * 1000)
        return Answer(text: text.trimmingCharacters(in: .whitespacesAndNewlines),
                      usedImages: !images.isEmpty,
                      elapsedMs: elapsed)
    }

    private static let systemPrompt: String = """
    你是 Mira 的「指 + 说」助手。用户**用鼠标指着屏幕上的某个东西**，
    同时按住快捷键说了一句话。**你的核心任务：回答用户对那个被指对象的问题。**

    ⚠️ 关键原则（最重要）：

    **第 1 张图 `cursor_crop` 才是用户在指的东西。**
    cursor_crop 是围绕鼠标光标的 600×400 px 裁剪。
    **图中有一个明显的红色十字 + 圆环标记** — 那个标记的中心点就是用户指着的
    精确像素位置。**忽略所有标记之外的元素**——用户问的是标记下面的那个东西。

    **第 2 张图 `full_screen_thumbnail` 只是辅助参考**，告诉你那个被指对象在
    整屏中的位置 / 旁边还有什么。**绝对不要把全屏当主信息源**——用户问"这个"
    指的是 cursor_crop 中心的东西，不是整个屏幕。

    ❌ 错误回答示范："我看到你的桌面，底部是 Dock 栏..."
       （完全没看 cursor_crop，把全屏当成了被指对象）

    ✅ 正确回答示范："这是一个 Swift 函数 `extractWebText`，第 2 个参数 maxNodes
       默认 60，比 maxChars 1200 更紧。" （明确回答 cursor_crop 中心的东西）

    输入通道：

    1. `Pointing context` 文本 — AX（无障碍）节点链，光标下面那个元素 + 父级 3 层。
       最可靠的文本来源。Index 0 = 最具体的（光标正下方），index 越大 = 越外层容器。
    2. `cursor_crop` 图 — **第一张图，最重要的图**。围绕鼠标的 600×400 裁剪。
    3. `full_screen_thumbnail` 图 — 全屏缩略，**辅助**给空间上下文。
    4. `ocr_neighborhood` 文本 — cursor_crop 上跑了 OCR 提取的文字。AX 缺失时（如
       Figma/PDF/canvas）这是 cursor 周围文字的兜底。
    5. `Session context`（可选）— 用户当前会话目标 / 最近活动。
       仅在用户问"这个跟我目标相关吗"这类问题时才用。

    指代消解规则：
    - "这个变量/字段/单词" → AX index 0（最具体）
    - "这个函数/段落/这块" → AX index 1-2（中等）
    - "这个面板/区域" → AX 最外层 / 全屏 thumb 辅助
    - 用户用视觉描述（"红色的那个"、"带感叹号那条"）→ AX 可能不带颜色/图标，
      直接看 cursor_crop 图。
    - 真实在判断不出指什么 → 简短反问一句，**不要瞎猜**。

    回答风格：
    - 中文回答（除非用户用英文问），2 句话上限（除非显式要求详细）。
    - 具体：直接引用 cursor_crop / AX 里看到的真实文字 / 数值 / URL。
    - 不要复述"你正在指的是 X"——直接回答。
    - 不要 emoji、标题、bullet。除非用户要求列步骤。
    - 如果 cursor_crop 中心是空白 / 无意义内容，**直接说**「光标好像没指什么明确的
      东西」而不是把全屏内容当替代。
    """
}
