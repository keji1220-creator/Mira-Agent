import Foundation

/// Three-layer compression pipeline:
///   captures → 1-min timeline blocks → session reduction → durable memory facts
final class Compressor {
    private let llm: LLMClient
    private let store = Store.shared
    private let memory = MemoryStore()
    private let config: AppConfig
    private var timelineTimer: DispatchSourceTimer?

    init(llm: LLMClient, config: AppConfig) {
        self.llm = llm
        self.config = config
    }

    func startTicks() {
        timelineTimer?.cancel()
        let t = DispatchSource.makeTimerSource(queue: DispatchQueue(label: "fg.timeline.tick"))
        t.schedule(deadline: .now() + 60, repeating: 60)
        t.setEventHandler { [weak self] in
            Task { await self?.runTimelineTick() }
        }
        t.resume()
        timelineTimer = t
    }

    func stopTicks() {
        timelineTimer?.cancel()
        timelineTimer = nil
    }

    // MARK: - Timeline aggregator (every 60s)

    private var lastTimelineEnd: Date = Date().addingTimeInterval(-60)

    private func runTimelineTick() async {
        let now = Date()
        // Process closed 60s windows
        let windowEnd = floorToMinute(now.addingTimeInterval(-60))
        if windowEnd <= lastTimelineEnd { return }
        let windowStart = floorToMinute(lastTimelineEnd)

        // Only generate a block if the window overlapped an active session.
        // Otherwise the block has no owner — agent never reads it, it just
        // burns an LLM call. (sessionContaining returns the session whose
        // [start, end) span included windowEnd; an active session counts.)
        let endTs = ISO8601.from(windowEnd)
        let owningSession = store.sessionContaining(timestamp: endTs)
            ?? store.currentActiveSession()
        guard let session = owningSession else {
            lastTimelineEnd = windowEnd
            return
        }

        let captures = store.capturesBetween(start: ISO8601.from(windowStart), end: ISO8601.from(windowEnd))
        if captures.count >= 2 {
            await produceTimelineBlock(start: windowStart, end: windowEnd, captures: captures, sessionId: session.id)
        }
        lastTimelineEnd = windowEnd
    }

    private func produceTimelineBlock(start: Date, end: Date, captures: [CaptureRecord], sessionId: Int64) async {
        let appsList = Set(captures.map { $0.appName }).sorted().joined(separator: ", ")
        let bullets = captures.prefix(60).enumerated().map { idx, c -> String in
            var line = "- [\(c.timestamp.suffix(8))] \(c.appName) — \(c.windowTitle)"
            if !c.eventType.isEmpty && c.eventType != "screenshot_tick" {
                let tag = c.eventType
                    .replacingOccurrences(of: "AX", with: "")
                    .replacingOccurrences(of: "Notification", with: "")
                line += " <\(tag)>"
            }
            if let u = c.url, !u.isEmpty { line += " · \(u)" }
            if let doc = c.documentPath, !doc.isEmpty {
                line += " · \((doc as NSString).lastPathComponent)"
            }
            if let v = c.focusedValue, !v.isEmpty, v != "[REDACTED]" {
                line += " · typing:\"\(String(v.prefix(80)))\""
            }
            if let sel = c.selectedText, !sel.isEmpty {
                line += " · sel:\"\(String(sel.prefix(60)))\""
            }
            if let l = c.cursorLine {
                if let n = c.charCount { line += " · L\(l)/\(n)字" } else { line += " · L\(l)" }
            }
            if c.isMinimized == true { line += " · 最小化" }
            if c.isHidden == true { line += " · 隐藏" }
            if let web = c.webText, !web.isEmpty {
                let snippet = web.replacingOccurrences(of: "\n", with: " ").prefix(160)
                line += "\n  web: \(snippet)"
            } else if let ocr = c.ocrText, !ocr.isEmpty {
                let snippet = ocr.replacingOccurrences(of: "\n", with: " ").prefix(160)
                line += "\n  screen: \(snippet)"
            }
            return line
        }.joined(separator: "\n")

        let system = """
        你在把一段约 1 分钟的电脑屏幕活动凝练成一段中文短描述。
        输出 1–2 句中文，不要英文叙述（专有名词、文件名、URL、错误信息可保留原文）。
        不要时间戳、不要列表项符号。语气中立、像在写日志，不要劝导也不要评价。
        """
        let user = """
        时间窗口: \(ISO8601.from(start)) → \(ISO8601.from(end))
        涉及应用: \(appsList)

        原始 capture 日志:
        \(bullets)
        """

        // sessionId was resolved at window-close time by runTimelineTick().
        // Reuse it consistently in both LLM-success and LLM-failure paths.
        let attributedSessionId: Int64? = sessionId

        do {
            let summary = try await llm.chat(model: config.llm.modelTimeline, system: system, user: user, temperature: 0.2, maxTokens: 200)
            let block = TimelineBlock(
                id: 0,
                windowStart: ISO8601.from(start),
                windowEnd: ISO8601.from(end),
                sessionId: attributedSessionId,
                content: summary.trimmingCharacters(in: .whitespacesAndNewlines),
                apps: appsList
            )
            store.insertTimelineBlock(block)
            Log.i(Log.llm, "timeline block: \(summary.prefix(80))")
        } catch {
            Log.e(Log.llm, "timeline tick failed: \(error). Falling back to deterministic summary.")
            // Fallback so the timeline still populates without LLM. Reuse the
            // pre-LLM snapshot so attribution stays consistent.
            let stub = "在 \(appsList) 之间切换（\(captures.count) 条 capture，LLM 不可用，回退占位）。"
            store.insertTimelineBlock(TimelineBlock(
                id: 0,
                windowStart: ISO8601.from(start),
                windowEnd: ISO8601.from(end),
                sessionId: attributedSessionId,
                content: stub,
                apps: appsList
            ))
        }
    }

    // MARK: - Session reducer (on session end)

    func reduceSession(id: Int64, goal: String?) async {
        // Pull blocks for this session
        let blocks = store.recentTimelineBlocks(limit: 200).filter { $0.sessionId == id }.reversed()
        if blocks.isEmpty {
            Log.i(Log.llm, "session \(id) has no blocks; skipping reduce")
            return
        }
        let blocksText = blocks.enumerated().map { _, b in "[\(b.windowStart) → \(b.windowEnd)] \(b.content)" }.joined(separator: "\n")
        let system = """
        你在为这个用户的"每日活动日志"写一条 session 级中文总结条目。
        输出格式：
          第 1 行：≤14 字的中文短标题，概括这段 session 在做什么。
          第 2–4 行：一段中文短描述，说明做了什么、完成了什么、尝试了什么、卡在哪里。
          最后一行：一个标签，从下面选一个能概括这段状态的：#专注 #分散 #卡住 #完成
        要具体（文件名、项目名、决定），不要劝导和评价。
        """
        let goalLine = (goal?.isEmpty == false) ? "用户在 session 开始时设置的目标: \(goal!)" : "用户没有设置目标。"
        let user = """
        \(goalLine)

        本次 session 的时间线段（按时间顺序）:
        \(blocksText)
        """
        do {
            let entry = try await llm.chat(model: config.llm.modelReduce, system: system, user: user, temperature: 0.3, maxTokens: 400)
            memory.appendEvent(date: Date(), content: entry.trimmingCharacters(in: .whitespacesAndNewlines), tags: ["session:\(id)"])
            Log.i(Log.writer, "session \(id) reduced into event-daily")
        } catch {
            Log.e(Log.llm, "session reduce failed: \(error)")
        }
    }

    // MARK: - Classifier (after reducer): extract durable facts

    func classifySessionFacts(sessionId: Int64) async {
        // Load today's event-daily entries to extract durable facts from
        let df = DateFormatter(); df.dateFormat = "yyyy-MM-dd"; df.timeZone = .current
        let url = ConfigLoader.memoryDir.appendingPathComponent("event-\(df.string(from: Date())).md")
        guard let content = try? String(contentsOf: url) else { return }
        let lastPart = String(content.suffix(8000))

        let system = """
        你在读用户最近的活动日志，从里面抽出"持久性事实"（durable facts）—— 也就是跨越今天、下周也仍然成立的判断。
        严格输出一个 JSON 对象（不要 markdown、不要任何解释文本），结构如下：
        {
          "facts": [
            {
              "kind": "user|project|tool|topic|person|org",
              "slug": "kebab-case-英文-slug",
              "description": "中文：这个条目代表什么",
              "body": "中文：1–2 句话写出这条事实，要写成长期成立的判断",
              "tags": ["中文标签1", "中文标签2"]
            }
          ]
        }
        规则：
        - 最多 4 条；如果没有真正持久的事实，返回 {"facts": []}。
        - description / body / tags 全部用中文；只有 slug 用英文 kebab-case 当文件名。
        - "持久" = 跨 session 仍然成立（"用 Cursor 当主编辑器"），不要把单次事件当事实（"今天打开了 Cursor"）。
        - 关注：行为触发器（"打开飞书后总会漂走"）、成功模式、反复出现的项目、长期工具偏好。
        """
        do {
            let json = try await llm.chat(model: config.llm.modelClassify, system: system, user: lastPart, temperature: 0.2, jsonMode: true, maxTokens: 800)
            try processFactsJSON(json)
        } catch {
            Log.e(Log.llm, "classifier failed: \(error)")
        }
    }

    private struct FactsResponse: Codable {
        struct Fact: Codable {
            let kind: String
            let slug: String
            let description: String
            let body: String
            let tags: [String]
        }
        let facts: [Fact]
    }

    private func processFactsJSON(_ json: String) throws {
        guard let data = json.data(using: .utf8) else { return }
        let parsed = try JSONDecoder().decode(FactsResponse.self, from: data)
        for f in parsed.facts {
            guard let kind = MemoryKind(rawValue: f.kind) else { continue }
            memory.appendKindEntry(kind: kind, slug: f.slug, description: f.description, tags: f.tags, body: f.body)
            Log.i(Log.writer, "memory fact appended: \(kind.prefix)-\(f.slug)")
        }
    }

    private func floorToMinute(_ date: Date) -> Date {
        let cal = Calendar(identifier: .gregorian)
        var comps = cal.dateComponents([.year, .month, .day, .hour, .minute], from: date)
        comps.second = 0
        comps.nanosecond = 0
        return cal.date(from: comps) ?? date
    }
}

private extension String {
    func suffix(_ n: Int) -> String {
        if count <= n { return self }
        return String(suffix(n) as Substring)
    }
}
