import Foundation

/// Vision-grounded chat via Volcengine ARK Doubao-Seed-1.8 (`responses` endpoint).
///
/// Uses ARK's "Responses API" — different from the `chat/completions` shape:
///
///     POST {baseURL}/responses
///     Authorization: Bearer {api_key}
///     {
///       "model": "doubao-seed-1-8-251228",
///       "input": [
///         { "role": "system", "content": "..." },
///         {
///           "role": "user",
///           "content": [
///             { "type": "input_image", "image_url": "https://..."  } | { "image_url": "data:image/png;base64,..."  },
///             { "type": "input_text",  "text": "用户的问题" }
///           ]
///         }
///       ]
///     }
///
/// Response shape (subset we need):
///
///     {
///       "id": "...",
///       "output": [
///         { "type": "message", "role": "assistant",
///           "content": [ { "type": "output_text", "text": "答复…" } ] }
///       ],
///       "usage": { ... }
///     }
final class VolcVisionClient {

    let config: AppConfig.Volc.Vision

    init(config: AppConfig.Volc.Vision) {
        self.config = config
    }

    /// Per-stream scratch state — populated by `handleSSEEvent` while the
    /// stream is alive and consumed by `answerStream` when it finishes.
    /// Single-stream-at-a-time is fine because `answerStream` always
    /// resets these at the start of a new stream.
    private var lastCompletedText: String = ""
    private var deltaCount: Int = 0

    struct Image {
        let pngData: Data
        let label: String?
    }

    struct Answer {
        let text: String
        let elapsedMs: Int
    }

    /// Single multi-modal turn: system + user(text + N images).
    func answer(system: String,
                userText: String,
                images: [Image],
                temperature: Double = 0.4,
                maxTokens: Int = 700) async throws -> Answer {

        let started = Date()
        var req = try buildRequest(system: system,
                                   userText: userText,
                                   images: images,
                                   temperature: temperature,
                                   maxTokens: maxTokens,
                                   stream: false)
        req.timeoutInterval = 60

        let (data, resp) = try await URLSession.shared.data(for: req)
        guard let http = resp as? HTTPURLResponse else { throw LLMError.http(0, "no response") }
        if http.statusCode >= 400 {
            let s = String(data: data, encoding: .utf8) ?? ""
            Log.e(Log.llm, "VolcVision: HTTP \(http.statusCode) — \(s.prefix(500))")
            throw LLMError.http(http.statusCode, s)
        }

        guard let any = try? JSONSerialization.jsonObject(with: data),
              let dict = any as? [String: Any] else {
            throw LLMError.decode("not JSON")
        }

        // Pull the first assistant text from output[].content[].
        let text = Self.extractAssistantText(from: dict)
        guard !text.isEmpty else {
            let raw = String(data: data, encoding: .utf8) ?? ""
            Log.e(Log.llm, "VolcVision: empty output, raw=\(raw.prefix(800))")
            throw LLMError.decode("empty assistant text")
        }
        let elapsed = Int(Date().timeIntervalSince(started) * 1000)
        return Answer(text: text, elapsedMs: elapsed)
    }

    /// Streamed version of `answer(...)`. Returns text deltas as they arrive
    /// from the Responses API SSE feed. The stream completes when we see
    /// `response.completed`. The caller can accumulate the deltas to get
    /// the full answer (we do NOT do that here; this is a pure pass-through).
    ///
    /// We disable Doubao reasoning (`thinking: disabled`) so the model goes
    /// straight to the answer — no chain-of-thought delay before the first
    /// audible token.
    func answerStream(system: String,
                      userText: String,
                      images: [Image],
                      temperature: Double = 0.4,
                      maxTokens: Int = 700) -> AsyncThrowingStream<String, Error> {

        return AsyncThrowingStream { continuation in
            // Reset per-stream scratch state.
            self.lastCompletedText = ""
            self.deltaCount = 0
            let task = Task {
                do {
                    var req = try self.buildRequest(system: system,
                                                    userText: userText,
                                                    images: images,
                                                    temperature: temperature,
                                                    maxTokens: maxTokens,
                                                    stream: true)
                    req.setValue("text/event-stream", forHTTPHeaderField: "Accept")
                    req.timeoutInterval = 120

                    let (bytes, resp) = try await URLSession.shared.bytes(for: req)
                    guard let http = resp as? HTTPURLResponse else {
                        throw LLMError.http(0, "no response")
                    }
                    if http.statusCode >= 400 {
                        // Drain a small body for a useful error message.
                        var body = ""
                        for try await byte in bytes.prefix(800) {
                            body.append(Character(UnicodeScalar(byte)))
                        }
                        Log.e(Log.llm, "VolcVision stream: HTTP \(http.statusCode) — \(body.prefix(500))")
                        throw LLMError.http(http.statusCode, body)
                    }

                    // Parse SSE manually byte-by-byte. We deliberately do
                    // NOT use `bytes.lines` here — it batches whole frames
                    // together when the server flushes a chunk that
                    // contains multiple events, which collapses our
                    // event-by-event streaming into a single big blob
                    // delivered at connection close.
                    //
                    // The SSE spec is line-oriented with `\n` (or `\r\n`)
                    // separators and `\n\n` (blank line) as event
                    // terminator. We accumulate raw bytes, split on `\n`
                    // ourselves, and dispatch on every blank line.
                    var byteBuf: [UInt8] = []
                    var currentEvent = ""
                    var dataBuf = ""

                    func processLine(_ raw: String) {
                        let line = raw.hasSuffix("\r") ? String(raw.dropLast()) : raw
                        if line.isEmpty {
                            // Dispatch the buffered event
                            if !dataBuf.isEmpty {
                                self.handleSSEEvent(event: currentEvent,
                                                    data: dataBuf,
                                                    continuation: continuation)
                            }
                            currentEvent = ""
                            dataBuf = ""
                            return
                        }
                        if line.hasPrefix("event:") {
                            currentEvent = String(line.dropFirst("event:".count))
                                .trimmingCharacters(in: .whitespaces)
                        } else if line.hasPrefix("data:") {
                            let chunk = String(line.dropFirst("data:".count))
                                .trimmingCharacters(in: .whitespaces)
                            if dataBuf.isEmpty { dataBuf = chunk }
                            else { dataBuf += "\n" + chunk }
                        }
                        // ignore other SSE fields (id:, retry:, comments)
                    }

                    for try await byte in bytes {
                        if byte == 0x0A { // '\n'
                            let line = String(decoding: byteBuf, as: UTF8.self)
                            byteBuf.removeAll(keepingCapacity: true)
                            processLine(line)
                        } else {
                            byteBuf.append(byte)
                        }
                    }
                    // Flush any unterminated tail
                    if !byteBuf.isEmpty {
                        let line = String(decoding: byteBuf, as: UTF8.self)
                        processLine(line)
                    }
                    if !dataBuf.isEmpty {
                        self.handleSSEEvent(event: currentEvent,
                                            data: dataBuf,
                                            continuation: continuation)
                    }
                    // If we never saw any output_text deltas but the
                    // server did finish with a completed event carrying
                    // final text, surface it once. This is the rare
                    // "non-streaming despite stream=true" case some ARK
                    // models exhibit; we'd rather speak a slightly-late
                    // answer than be silent.
                    if self.deltaCount == 0, !self.lastCompletedText.isEmpty {
                        Log.i(Log.llm, "VolcVision SSE: zero deltas — yielding completed text as fallback (\(self.lastCompletedText.count) chars)")
                        continuation.yield(self.lastCompletedText)
                    }
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }

    // MARK: - Helpers

    private func buildRequest(system: String,
                              userText: String,
                              images: [Image],
                              temperature: Double,
                              maxTokens: Int,
                              stream: Bool) throws -> URLRequest {
        let url = URL(string: "\(config.baseURL)/responses")!
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("Bearer \(config.apiKey)", forHTTPHeaderField: "Authorization")

        // Build user content array. Order: images first (anchored visual
        // context), then the question text — Doubao's vision seems to
        // attend better when the image precedes the text question.
        var userContent: [[String: Any]] = []
        for img in images {
            if let label = img.label, !label.isEmpty {
                userContent.append(["type": "input_text", "text": "[\(label)]"])
            }
            let b64 = img.pngData.base64EncodedString()
            userContent.append([
                "type": "input_image",
                "image_url": "data:image/png;base64,\(b64)"
            ])
        }
        userContent.append(["type": "input_text", "text": userText])

        var body: [String: Any] = [
            "model": config.model,
            "input": [
                ["role": "system", "content": system],
                ["role": "user", "content": userContent]
            ],
            "temperature": temperature,
            "max_output_tokens": maxTokens
        ]
        // Disable Doubao-Seed-1.8 reasoning by default. With thinking on,
        // we burn ~1s on `response.reasoning_summary_text.delta` events
        // before any user-visible token appears — point+speak is a
        // latency-critical interaction so we'd rather have a slightly
        // less-considered answer that starts speaking immediately. Set
        // FG_ENABLE_THINKING=1 to opt back in for harder visual
        // reasoning questions.
        let enableThinking = ProcessInfo.processInfo
            .environment["FG_ENABLE_THINKING"] == "1"
        if !enableThinking {
            body["thinking"] = ["type": "disabled"]
        }
        if stream { body["stream"] = true }
        req.httpBody = try JSONSerialization.data(withJSONObject: body, options: [])
        return req
    }

    /// Handle one parsed SSE event. Only `response.output_text.delta` produces
    /// a forwarded token; everything else is observability noise.
    private func handleSSEEvent(event: String,
                                data: String,
                                continuation: AsyncThrowingStream<String, Error>.Continuation) {
        // OpenAI-style "[DONE]" terminator — not JSON, just signals
        // end-of-stream. Drop quietly.
        if data == "[DONE]" { return }

        guard let payload = data.data(using: .utf8),
              let any = try? JSONSerialization.jsonObject(with: payload),
              let dict = any as? [String: Any] else {
            Log.e(Log.llm, "VolcVision SSE: unparseable event=\(event) (len=\(data.count)) head=\(data.prefix(160))")
            return
        }

        // ARK's SSE sometimes mismatches the `event:` header against the
        // payload's `type` field — we've seen `event: response.completed`
        // arrive with a payload whose `type` is actually
        // `response.created`, which throws our routing off. The payload
        // type is the source of truth; only fall back to the header if
        // the payload doesn't carry one.
        let payloadType = (dict["type"] as? String) ?? ""
        let type = !payloadType.isEmpty ? payloadType : event

        switch type {
        case "response.output_text.delta":
            if let delta = dict["delta"] as? String, !delta.isEmpty {
                Log.i(Log.llm, "VolcVision SSE: delta '\(delta.prefix(40))'")
                deltaCount += 1
                continuation.yield(delta)
            } else {
                Log.i(Log.llm, "VolcVision SSE: empty delta in event")
            }
        case "response.failed", "response.error", "response.incomplete":
            let msg = (dict["error"] as? [String: Any])?["message"] as? String
                ?? (dict["message"] as? String)
                ?? data
            Log.e(Log.llm, "VolcVision SSE: \(type) — \(msg.prefix(400))")
            continuation.finish(throwing: LLMError.decode("ARK SSE \(type): \(msg)"))
        case "response.completed":
            // Terminal success event. Carries the full Response object;
            // log a tiny summary so we can see in the trace whether the
            // model produced any text at all (helps debug the
            // "stream done but zero deltas" failure mode). The fallback
            // (yield the completed text if we never saw any deltas)
            // lives in the answerStream() task, which tracks delta
            // count — yielding here would double-emit on the happy path.
            if let response = dict["response"] as? [String: Any] {
                let outText = Self.extractAssistantText(from: response)
                let usage = response["usage"] as? [String: Any]
                Log.i(Log.llm, "VolcVision SSE: completed, outputChars=\(outText.count), usage=\(usage ?? [:])")
                lastCompletedText = outText
            } else {
                Log.i(Log.llm, "VolcVision SSE: completed (no response payload)")
            }
        default:
            // response.created / .in_progress / .output_item.added /
            // .content_part.added / .output_text.done / etc. Log at INFO
            // for now while we're still bringing this online — once we're
            // confident in the flow, drop these.
            Log.i(Log.llm, "VolcVision SSE: \(type)")
        }
    }

    private static func extractAssistantText(from obj: [String: Any]) -> String {
        guard let output = obj["output"] as? [[String: Any]] else { return "" }
        var parts: [String] = []
        for item in output {
            // Each "message" item has content: [{type, text}]
            guard (item["type"] as? String) == "message" else { continue }
            guard let content = item["content"] as? [[String: Any]] else { continue }
            for c in content {
                let t = (c["type"] as? String) ?? ""
                if t == "output_text", let s = c["text"] as? String, !s.isEmpty {
                    parts.append(s)
                }
            }
        }
        return parts.joined(separator: "\n")
    }
}
