import Foundation

/// `AgentBackend` for Doubao (火山方舟 / Volcengine ARK) — the China-region
/// default backend.
///
/// **Endpoint**: `https://ark.cn-beijing.volces.com/api/v3/chat/completions`
/// **Wire format**: server-sent events (SSE) with OpenAI Chat Completions
///                  delta shape:  `data: {"choices":[{"delta":{"content":...}}]}`
///                  `data: [DONE]` terminator.
///
/// **Tool calls**: OpenAI-compatible providers stream tool calls as
/// `delta.tool_calls[i].function.{name, arguments}` — arguments are
/// streamed incrementally and we accumulate per `index`.
///
/// **Multimodal images**: Doubao Vision (Doubao-Seed-1.8) accepts image
/// attachments via the `image_url` content block (data URLs are fine).
/// We convert any `AgentAttachment(kind: .imageFile)` to base64 inline
/// data URL.
final class DoubaoBackend: AgentBackend, @unchecked Sendable {

    let displayName: String = "Doubao"
    let supportsStreaming: Bool = true

    // Configuration
    let baseURL: String
    let apiKey: String
    let model: String

    var modelID: String { model }

    init(baseURL: String, apiKey: String, model: String) {
        self.baseURL = baseURL.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        self.apiKey = apiKey
        self.model = model
    }

    /// Convenience: build from existing AppConfig.Volc.Vision (since the
    /// vision config already carries an ARK key + base URL the user has
    /// authorized).
    convenience init?(visionConfig vc: AppConfig.Volc.Vision?) {
        guard let vc, !vc.apiKey.isEmpty, !vc.baseURL.isEmpty else { return nil }
        self.init(baseURL: vc.baseURL, apiKey: vc.apiKey, model: vc.model)
    }

    // MARK: - AgentBackend

    func sendStreaming(
        request: AgentBackendRequest
    ) -> AsyncThrowingStream<AgentBackendChunk, Error> {
        AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    try await self.runStream(request, continuation: continuation)
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { @Sendable _ in
                task.cancel()
            }
        }
    }

    // MARK: - SSE streaming

    private func runStream(
        _ request: AgentBackendRequest,
        continuation: AsyncThrowingStream<AgentBackendChunk, Error>.Continuation
    ) async throws {
        let url = URL(string: "\(baseURL)/chat/completions")!
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
        req.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        req.timeoutInterval = 120

        let body = try buildRequestBody(request)
        req.httpBody = body

        let (bytes, response) = try await URLSession.shared.bytes(for: req)
        guard let http = response as? HTTPURLResponse else {
            throw BackendError.network("no response")
        }
        if http.statusCode >= 400 {
            // Drain body for diagnostics
            var buf = ""
            for try await line in bytes.lines { buf += line + "\n"; if buf.count > 4096 { break } }
            throw BackendError.http(http.statusCode, buf)
        }

        // Tool call accumulator: provider streams tool_calls in chunks
        // keyed by `index`. We assemble until the stream signals stop_reason
        // = "tool_calls", then emit one .toolCall chunk per index.
        var toolCallsByIndex: [Int: PartialToolCall] = [:]

        // Final input/output tokens if provider sends usage in stream.
        var inputTokens = 0
        var outputTokens = 0

        for try await line in bytes.lines {
            if Task.isCancelled { break }
            guard line.hasPrefix("data: ") else { continue }
            let payload = line.dropFirst(6)
            if payload == "[DONE]" {
                // Flush any buffered tool calls
                for (_, partial) in toolCallsByIndex.sorted(by: { $0.key < $1.key }) {
                    if let call = partial.complete() {
                        continuation.yield(.toolCall(call))
                    }
                }
                if inputTokens > 0 || outputTokens > 0 {
                    continuation.yield(.usage(input: inputTokens, output: outputTokens))
                }
                continuation.yield(.done(reason: toolCallsByIndex.isEmpty ? .stop : .toolUse))
                return
            }
            // Each non-[DONE] line is a JSON object
            guard let data = payload.data(using: .utf8),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
            else { continue }

            if let usage = obj["usage"] as? [String: Any] {
                inputTokens = (usage["prompt_tokens"] as? Int) ?? inputTokens
                outputTokens = (usage["completion_tokens"] as? Int) ?? outputTokens
            }

            guard let choices = obj["choices"] as? [[String: Any]],
                  let choice = choices.first else { continue }
            let delta = (choice["delta"] as? [String: Any]) ?? [:]

            // Text delta
            if let chunk = delta["content"] as? String, !chunk.isEmpty {
                continuation.yield(.textDelta(chunk))
            }

            // Tool call delta(s)
            if let toolDeltas = delta["tool_calls"] as? [[String: Any]] {
                for td in toolDeltas {
                    let idx = (td["index"] as? Int) ?? 0
                    var partial = toolCallsByIndex[idx] ?? PartialToolCall()
                    if let id = td["id"] as? String, !id.isEmpty {
                        partial.id = id
                    }
                    if let fn = td["function"] as? [String: Any] {
                        if let name = fn["name"] as? String, !name.isEmpty {
                            partial.name = name
                        }
                        if let argsChunk = fn["arguments"] as? String, !argsChunk.isEmpty {
                            partial.argsBuffer += argsChunk
                        }
                    }
                    toolCallsByIndex[idx] = partial
                }
            }
        }

        // Stream ended without [DONE] — still flush partial state
        for (_, partial) in toolCallsByIndex.sorted(by: { $0.key < $1.key }) {
            if let call = partial.complete() {
                continuation.yield(.toolCall(call))
            }
        }
        continuation.yield(.done(reason: toolCallsByIndex.isEmpty ? .stop : .toolUse))
    }

    // MARK: - Request body construction

    private func buildRequestBody(_ request: AgentBackendRequest) throws -> Data {
        var openAIMessages: [[String: Any]] = []

        // System prompt as the first message
        if !request.systemPrompt.isEmpty {
            openAIMessages.append([
                "role": "system",
                "content": request.systemPrompt
            ])
        }

        for msg in request.messages {
            openAIMessages.append(buildOpenAIMessage(msg))
        }

        var body: [String: Any] = [
            "model": model,
            "messages": openAIMessages,
            "temperature": request.temperature,
            "stream": true,
            "stream_options": ["include_usage": true]
        ]

        if let mt = request.maxTokens {
            body["max_tokens"] = mt
        }

        if !request.tools.isEmpty {
            body["tools"] = request.tools.map { schema -> [String: Any] in
                let params = (try? JSONSerialization.jsonObject(with: schema.parametersJSON.data(using: .utf8) ?? Data())) ?? [:]
                return [
                    "type": "function",
                    "function": [
                        "name": schema.name,
                        "description": schema.description,
                        "parameters": params
                    ]
                ]
            }
        }

        return try JSONSerialization.data(withJSONObject: body, options: [])
    }

    private func buildOpenAIMessage(_ msg: AgentMessage) -> [String: Any] {
        switch msg.role {
        case .user:
            // Multimodal: if there are image attachments, the content is
            // an array of blocks; otherwise just a string.
            if msg.attachments.contains(where: { $0.kind == .imageFile }) {
                var blocks: [[String: Any]] = []
                if !msg.content.isEmpty {
                    blocks.append(["type": "text", "text": msg.content])
                }
                for att in msg.attachments where att.kind == .imageFile {
                    if let inline = inlineImageBlock(att) {
                        blocks.append(inline)
                    }
                }
                return ["role": "user", "content": blocks]
            }
            return ["role": "user", "content": msg.content]

        case .assistant:
            var d: [String: Any] = ["role": "assistant", "content": msg.content]
            if !msg.toolCalls.isEmpty {
                d["tool_calls"] = msg.toolCalls.map { tc -> [String: Any] in
                    return [
                        "id": tc.id,
                        "type": "function",
                        "function": [
                            "name": tc.name,
                            "arguments": tc.argsJSON
                        ]
                    ]
                }
            }
            return d

        case .tool:
            return [
                "role": "tool",
                "tool_call_id": msg.toolCallID ?? "",
                "content": msg.content
            ]

        case .system:
            return ["role": "system", "content": msg.content]
        }
    }

    private func inlineImageBlock(_ att: AgentAttachment) -> [String: Any]? {
        guard let data = try? Data(contentsOf: att.path) else { return nil }
        let b64 = data.base64EncodedString()
        let mime: String
        switch att.path.pathExtension.lowercased() {
        case "jpg", "jpeg": mime = "image/jpeg"
        case "gif":         mime = "image/gif"
        case "webp":        mime = "image/webp"
        default:            mime = "image/png"
        }
        return [
            "type": "image_url",
            "image_url": [
                "url": "data:\(mime);base64,\(b64)"
            ]
        ]
    }

    // MARK: - Internal types

    private struct PartialToolCall {
        var id: String = ""
        var name: String = ""
        var argsBuffer: String = ""

        func complete() -> AgentToolCall? {
            guard !name.isEmpty else { return nil }
            return AgentToolCall(
                id: id.isEmpty ? "call-\(UUID().uuidString.prefix(8))" : id,
                name: name,
                argsJSON: argsBuffer.isEmpty ? "{}" : argsBuffer
            )
        }
    }

    enum BackendError: LocalizedError {
        case network(String)
        case http(Int, String)

        var errorDescription: String? {
            switch self {
            case .network(let m): return "Doubao backend network error: \(m)"
            case .http(let code, let body): return "Doubao backend HTTP \(code): \(body.prefix(200))"
            }
        }
    }
}
