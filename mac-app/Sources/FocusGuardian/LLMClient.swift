import Foundation

struct ChatMessage: Codable {
    let role: String
    let content: String
}

struct ChatRequest: Codable {
    let model: String
    let messages: [ChatMessage]
    let temperature: Double
    let maxTokens: Int?
    let responseFormat: ResponseFormat?

    enum CodingKeys: String, CodingKey {
        case model, messages, temperature
        case maxTokens = "max_tokens"
        case responseFormat = "response_format"
    }

    struct ResponseFormat: Codable {
        let type: String
    }
}

struct ChatResponse: Codable {
    struct Choice: Codable {
        let message: ChatMessage
        let finishReason: String?
        enum CodingKeys: String, CodingKey {
            case message
            case finishReason = "finish_reason"
        }
    }
    let choices: [Choice]
}

enum LLMError: Error {
    case noConfig
    case http(Int, String)
    case decode(String)
}

final class LLMClient {
    let config: AppConfig.LLM

    init(config: AppConfig.LLM) {
        self.config = config
    }

    func chat(model: String, system: String, user: String, temperature: Double = 0.3, jsonMode: Bool = false, maxTokens: Int? = 1500) async throws -> String {
        let url = URL(string: "\(config.baseURL)/chat/completions")!
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("Bearer \(config.apiKey)", forHTTPHeaderField: "Authorization")
        // For Kimi Code (sk-kimi- keys), the API requires a Coding Agent identifier.
        // Set FG_KIMI_UA=1 in env to send the Claude Code UA. Off by default per Kimi ToS.
        if ProcessInfo.processInfo.environment["FG_KIMI_UA"] == "1" {
            req.setValue("claude-cli/1.0.0 (external, cli)", forHTTPHeaderField: "User-Agent")
        }
        req.timeoutInterval = 90

        let body = ChatRequest(
            model: model,
            messages: [
                ChatMessage(role: "system", content: system),
                ChatMessage(role: "user", content: user)
            ],
            temperature: temperature,
            maxTokens: maxTokens,
            responseFormat: jsonMode ? ChatRequest.ResponseFormat(type: "json_object") : nil
        )
        req.httpBody = try JSONEncoder().encode(body)

        let (data, resp) = try await URLSession.shared.data(for: req)
        guard let http = resp as? HTTPURLResponse else { throw LLMError.http(0, "no response") }
        if http.statusCode >= 400 {
            let s = String(data: data, encoding: .utf8) ?? ""
            throw LLMError.http(http.statusCode, s)
        }
        let decoded = try JSONDecoder().decode(ChatResponse.self, from: data)
        guard let content = decoded.choices.first?.message.content else {
            throw LLMError.decode("empty content")
        }
        return content
    }

    // MARK: - Vision (multi-part user message: text + images)

    /// Image attached to a vision-capable user message.
    /// `pngData` is base64-encoded as `data:image/png;base64,...` URL.
    struct VisionImage {
        let pngData: Data
        /// Optional descriptive label sent inline before the image, e.g.
        /// "cursor crop (≈600×400 around pointer)".
        let label: String?
    }

    /// Call a vision-capable model with one system text, one user text,
    /// plus N images (sent as base64 data URLs in the OpenAI multi-part
    /// message schema). Returns assistant text.
    ///
    /// We hand-build the JSON body because `ChatMessage.content` is `String`
    /// in our schema; the multi-part array form is only used for vision.
    func chatVision(model: String,
                    system: String,
                    user: String,
                    images: [VisionImage],
                    temperature: Double = 0.4,
                    maxTokens: Int? = 800) async throws -> String {

        let url = URL(string: "\(config.baseURL)/chat/completions")!
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("Bearer \(config.apiKey)", forHTTPHeaderField: "Authorization")
        if ProcessInfo.processInfo.environment["FG_KIMI_UA"] == "1" {
            req.setValue("claude-cli/1.0.0 (external, cli)", forHTTPHeaderField: "User-Agent")
        }
        req.timeoutInterval = 60

        // Build user content array: optional labels interleaved with images,
        // then the speech text last so it reads "[image of X][image of Y]
        // user_question".
        var userContent: [[String: Any]] = []
        for img in images {
            if let label = img.label, !label.isEmpty {
                userContent.append(["type": "text", "text": "[\(label)]"])
            }
            let b64 = img.pngData.base64EncodedString()
            userContent.append([
                "type": "image_url",
                "image_url": ["url": "data:image/png;base64,\(b64)"]
            ])
        }
        userContent.append(["type": "text", "text": user])

        var body: [String: Any] = [
            "model": model,
            "temperature": temperature,
            "messages": [
                ["role": "system", "content": system],
                ["role": "user", "content": userContent]
            ]
        ]
        if let m = maxTokens { body["max_tokens"] = m }

        req.httpBody = try JSONSerialization.data(withJSONObject: body, options: [])

        let (data, resp) = try await URLSession.shared.data(for: req)
        guard let http = resp as? HTTPURLResponse else { throw LLMError.http(0, "no response") }
        if http.statusCode >= 400 {
            let s = String(data: data, encoding: .utf8) ?? ""
            throw LLMError.http(http.statusCode, s)
        }
        // Best-effort decode: same shape as text completions.
        let decoded = try JSONDecoder().decode(ChatResponse.self, from: data)
        guard let content = decoded.choices.first?.message.content else {
            throw LLMError.decode("empty content")
        }
        return content
    }
}
