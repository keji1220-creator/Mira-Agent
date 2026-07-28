import SwiftUI

/// New three-layer timeline:
///   A — Heat strip: minute bins for the whole session (one glance)
///   B — App segments: continuous (bundle, title) chunks with duration bars
///   C — Per-segment drilldown: tap a segment, expand its raw activity
struct TimelinePaneView: View {
    @ObservedObject var appState: AppState
    @State private var captures: [CaptureRecord] = []
    @State private var blocks: [TimelineBlock] = []
    @State private var session: SessionRecord? = nil
    @State private var refreshTimer: Timer?
    @State private var hoveredBin: TimelineAggregator.HeatBin? = nil
    @State private var expandedSegmentId: String? = nil

    var body: some View {
        ScrollView(showsIndicators: false) {
            HStack(spacing: 0) {
                Spacer(minLength: 0)
                VStack(alignment: .leading, spacing: 0) {
                    header
                        .padding(.bottom, 24)

                    if let s = session {
                        heatStripSection(session: s)
                            .padding(.bottom, 28)

                        sectionHeader("活动段", subtitle: "按 (app, 窗口) 连续聚合 · 点开展开实际事件")
                            .padding(.bottom, 12)

                        segmentsList
                            .padding(.bottom, 24)

                        sectionHeader("分钟凝练", subtitle: "由模型每 60 秒压缩成一段")
                            .padding(.bottom, 12)

                        blocksList
                    } else {
                        emptyState
                    }
                }
                .frame(maxWidth: 820, alignment: .leading)
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 32)
            .padding(.top, 36)
            .padding(.bottom, 40)
        }
        .onAppear { reload(); start() }
        .onDisappear { refreshTimer?.invalidate() }
    }

    // MARK: - Top header

    private var header: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Text("时间线")
                    .font(Theme.display())
                    .foregroundStyle(Theme.ink)
                Spacer()
                if let s = session {
                    HStack(spacing: 6) {
                        Circle()
                            .fill(s.status == "active" ? Theme.onTrack : Theme.inkQuat)
                            .frame(width: 5, height: 5)
                        Text(sessionLabel(s))
                            .font(Theme.mono(11))
                            .foregroundStyle(Theme.inkSecondary)
                    }
                }
            }
            Text("一条会话的形状一眼可见。下方按活动段聚合，点开能看具体事件。")
                .font(Theme.body())
                .foregroundStyle(Theme.inkSecondary)
        }
    }

    private func sessionLabel(_ s: SessionRecord) -> String {
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let f = DateFormatter(); f.dateFormat = "MM-dd HH:mm"
        let start = parser.date(from: s.startTs).map { f.string(from: $0) } ?? "—"
        if s.status == "active" { return "进行中 · 自 \(start)" }
        return "已结束 · \(start)"
    }

    private var emptyState: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("还没有 active session")
                .font(Theme.body())
                .foregroundStyle(Theme.inkSecondary)
            Text("回到「会话」页面，定一个目标后开始守护。")
                .font(Theme.caption())
                .foregroundStyle(Theme.inkTertiary)
        }
        .padding(.top, 20)
    }

    // MARK: - Layer A: heat strip

    private func heatStripSection(session: SessionRecord) -> some View {
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let start = parser.date(from: session.startTs) ?? Date()
        let end: Date = {
            if let e = session.endTs, let d = parser.date(from: e) { return d }
            return Date()
        }()
        let bins = TimelineAggregator.buildHeatStrip(
            sessionStart: start, sessionEnd: end, captures: captures
        )

        return VStack(alignment: .leading, spacing: 14) {
            sectionHeader("会话热力", subtitle: "每格 1 分钟 · 颜色 = 那一分钟的状态")

            HeatStripView(
                bins: bins,
                hovered: $hoveredBin,
                sessionStart: start,
                sessionEnd: end
            )

            // Legend + summary on its own row, with reserved space for the
            // hover detail card BELOW it (so they never overlap).
            HStack(spacing: 16) {
                legendItem(color: Theme.onTrack, label: "在做正事")
                legendItem(color: Theme.borderline, label: "混合")
                legendItem(color: Theme.drift, label: "漂走")
                legendItem(color: Theme.inkQuat.opacity(0.5), label: "无活动")
                Spacer()
                Text(summaryLine(bins: bins))
                    .font(Theme.mono(11))
                    .foregroundStyle(Theme.inkTertiary)
            }

            // Dedicated row for the hover card. Always present so the layout
            // height is stable; placeholder when nothing is hovered.
            HoverDetailCard(bin: hoveredBin, blocks: blocks)
        }
    }

    private func legendItem(color: Color, label: String) -> some View {
        HStack(spacing: 5) {
            RoundedRectangle(cornerRadius: 2, style: .continuous)
                .fill(color)
                .frame(width: 10, height: 10)
            Text(label).font(Theme.tiny()).foregroundStyle(Theme.inkSecondary)
        }
    }

    private func summaryLine(bins: [TimelineAggregator.HeatBin]) -> String {
        let onTrack = bins.filter { $0.verdict == .onTrack }.count
        let drift = bins.filter { $0.verdict == .drift }.count
        let total = bins.count
        return "\(total) min · \(onTrack) 专注 · \(drift) 漂走"
    }

    // MARK: - Layer B: app segments

    private var segmentsList: some View {
        let segs = TimelineAggregator.buildSegments(captures: captures)
        let maxDuration = max(1, segs.map { $0.duration }.max() ?? 1)

        return VStack(alignment: .leading, spacing: 4) {
            if segs.isEmpty {
                Text("暂无活动段。")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkTertiary)
            } else {
                ForEach(segs) { s in
                    AppSegmentRow(
                        seg: s,
                        maxDuration: maxDuration,
                        expanded: expandedSegmentId == s.id,
                        onTap: {
                            withAnimation(.easeInOut(duration: 0.18)) {
                                expandedSegmentId = (expandedSegmentId == s.id) ? nil : s.id
                            }
                        }
                    )
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    // MARK: - 分钟凝练 (kept for completeness)

    private var blocksList: some View {
        VStack(alignment: .leading, spacing: 0) {
            if blocks.isEmpty {
                Text("还没有分钟凝练。")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkTertiary)
                    .padding(.vertical, 8)
            } else {
                ForEach(Array(blocks.enumerated()), id: \.element.id) { idx, b in
                    CompactBlockRow(
                        block: b,
                        isFirst: idx == 0,
                        isLast: idx == blocks.count - 1
                    )
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    // MARK: - Reusable section header

    private func sectionHeader(_ title: String, subtitle: String) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(title).sectionLabel()
            Text(subtitle)
                .font(Theme.caption())
                .foregroundStyle(Theme.inkTertiary)
        }
    }

    // MARK: - Reload

    private func reload() {
        let s = Store.shared.currentActiveSession()
            ?? lastEndedSession()
        session = s
        guard let s = s else {
            captures = []; blocks = []; return
        }
        let endTs = s.endTs ?? ISO8601.now()
        captures = Store.shared.capturesBetween(start: s.startTs, end: endTs)
        blocks = Store.shared.recentTimelineBlocks(limit: 200)
            .filter { $0.sessionId == s.id }
            .reversed()
    }

    private func lastEndedSession() -> SessionRecord? {
        // Show the most recent ended session if there's no active one.
        // Lightweight: re-query blocks-by-session via what's already in DB.
        // We don't add a new SQL for now; capturesBetween + sessionContaining
        // exist but listing isn't. So we cheat: use recentTimelineBlocks to
        // find the latest session_id, then sessionContaining.
        let blocks = Store.shared.recentTimelineBlocks(limit: 5)
        guard let sid = blocks.compactMap({ $0.sessionId }).first else { return nil }
        // sessionContaining isn't quite right (it needs a ts), so we use the
        // first block's window_start as a probe.
        return Store.shared.sessionContaining(timestamp: blocks.first?.windowStart ?? ISO8601.now())
            ?? Store.shared.sessionContaining(timestamp: ISO8601.now()) // fallback
            ?? nil  // sid is intentionally unused since sessionContaining takes ts
    }

    private func start() {
        refreshTimer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { _ in reload() }
    }
}

// MARK: - Heat strip

/// HeatStripView — only the colored bar + axis labels.
/// The hover detail card is rendered separately by the parent so it doesn't
/// fight with the legend / summary line for vertical space.
struct HeatStripView: View {
    let bins: [TimelineAggregator.HeatBin]
    @Binding var hovered: TimelineAggregator.HeatBin?
    let sessionStart: Date
    let sessionEnd: Date

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            stripBar
            axisLabels
        }
    }

    @ViewBuilder
    private var stripBar: some View {
        if bins.isEmpty {
            RoundedRectangle(cornerRadius: 5, style: .continuous)
                .fill(Theme.canvas)
                .overlay(
                    RoundedRectangle(cornerRadius: 5, style: .continuous)
                        .strokeBorder(Theme.hairline, lineWidth: 0.5)
                )
                .frame(height: 24)
        } else {
            HStack(spacing: 1) {
                ForEach(bins) { bin in
                    HeatBinCell(bin: bin, hovered: $hovered)
                }
            }
            .frame(height: 24)
            .clipShape(RoundedRectangle(cornerRadius: 5, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 5, style: .continuous)
                    .strokeBorder(Theme.hairline, lineWidth: 0.5)
            )
        }
    }

    private var axisLabels: some View {
        HStack {
            Text(timeFmt(sessionStart))
                .font(Theme.mono(10))
                .foregroundStyle(Theme.inkTertiary)
            Spacer()
            if !bins.isEmpty {
                Text("\(bins.count) 分钟")
                    .font(Theme.mono(10))
                    .foregroundStyle(Theme.inkTertiary)
            }
            Spacer()
            Text(timeFmt(sessionEnd))
                .font(Theme.mono(10))
                .foregroundStyle(Theme.inkTertiary)
        }
    }

    private func timeFmt(_ d: Date) -> String {
        let f = DateFormatter(); f.dateFormat = "HH:mm"
        return f.string(from: d)
    }
}

/// HoverDetailCard — separate component so the parent can place it below the
/// legend / summary line, with proper reserved space.
struct HoverDetailCard: View {
    let bin: TimelineAggregator.HeatBin?
    let blocks: [TimelineBlock]

    var body: some View {
        Group {
            if let h = bin {
                content(h)
            } else {
                placeholder
            }
        }
        // Reserved height: ~ 64px for placeholder, expands when hovered.
        .frame(maxWidth: .infinity, minHeight: 60, alignment: .topLeading)
    }

    private var placeholder: some View {
        Text("点一格看那一分钟的详情 · 再点一下取消")
            .font(Theme.tiny())
            .foregroundStyle(Theme.inkTertiary)
            .padding(.horizontal, 12)
            .padding(.vertical, 12)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                RoundedRectangle(cornerRadius: 7, style: .continuous)
                    .fill(Theme.canvas.opacity(0.5))
                    .overlay(
                        RoundedRectangle(cornerRadius: 7, style: .continuous)
                            .strokeBorder(Theme.hairline.opacity(0.6), lineWidth: 0.5)
                    )
            )
    }

    @ViewBuilder
    private func content(_ h: TimelineAggregator.HeatBin) -> some View {
        let block = blocks.first(where: { matchesBlock($0, bin: h) })
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text("\(timeFmt(h.windowStart)) — \(timeFmt(h.windowEnd))")
                    .font(Theme.mono(11))
                    .foregroundStyle(Theme.inkSecondary)
                Circle().fill(verdictColor(h.verdict)).frame(width: 5, height: 5)
                Text(verdictLabel(h.verdict))
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkSecondary)
                Text("·").foregroundStyle(Theme.inkQuat)
                Text("打字 \(h.typingEvents) 次 · 切窗 \(h.switchCount) 次")
                    .font(Theme.mono(10))
                    .foregroundStyle(Theme.inkTertiary)
                Spacer()
            }
            if let b = block, !b.content.isEmpty {
                Text(b.content)
                    .font(Theme.caption())
                    .foregroundStyle(Theme.ink)
                    .lineSpacing(3)
                    .lineLimit(3)
                    .fixedSize(horizontal: false, vertical: true)
            } else if let app = h.dominantApp {
                Text("主要在 \(app)")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkSecondary)
            }
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 7, style: .continuous)
                .fill(Theme.canvas)
                .overlay(
                    RoundedRectangle(cornerRadius: 7, style: .continuous)
                        .strokeBorder(verdictColor(h.verdict).opacity(0.25), lineWidth: 1)
                )
        )
    }

    private func matchesBlock(_ b: TimelineBlock, bin: TimelineAggregator.HeatBin) -> Bool {
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        guard let bStart = parser.date(from: b.windowStart) else { return false }
        return abs(bStart.timeIntervalSince(bin.windowStart)) < 30
    }

    private func timeFmt(_ d: Date) -> String {
        let f = DateFormatter(); f.dateFormat = "HH:mm"
        return f.string(from: d)
    }
}

/// Shared verdict → color mapping used by every row in the timeline.
fileprivate func verdictColor(_ v: TimelineAggregator.Verdict) -> Color {
    switch v {
    case .onTrack: return Theme.onTrack
    case .borderline: return Theme.borderline
    case .drift: return Theme.drift
    case .sparse: return Theme.inkQuat.opacity(0.4)
    }
}

private func verdictLabel(_ v: TimelineAggregator.Verdict) -> String {
    switch v {
    case .onTrack: return "在做正事"
    case .borderline: return "混合"
    case .drift: return "漂走"
    case .sparse: return "无活动"
    }
}

private struct HeatBinCell: View {
    let bin: TimelineAggregator.HeatBin
    /// Now click-driven: tap toggles selection, the detail card stays put
    /// until the user taps another cell or taps this one again.
    @Binding var hovered: TimelineAggregator.HeatBin?
    @State private var localHover = false

    var body: some View {
        let selected = hovered?.id == bin.id
        Rectangle()
            .fill(verdictColor(bin.verdict))
            .opacity(selected ? 1.0 : (localHover ? 0.95 : 0.85))
            .overlay(
                Rectangle()
                    .stroke(selected ? Theme.ink.opacity(0.6) : .clear, lineWidth: 1.4)
            )
            .contentShape(Rectangle())
            .onTapGesture {
                if selected {
                    hovered = nil
                } else {
                    hovered = bin
                }
            }
            .onHover { inside in
                localHover = inside
                if inside {
                    NSCursor.pointingHand.push()
                } else {
                    NSCursor.pop()
                }
            }
    }
}

// MARK: - App segment row

struct AppSegmentRow: View {
    let seg: TimelineAggregator.AppSegment
    let maxDuration: TimeInterval
    let expanded: Bool
    let onTap: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Button(action: onTap) {
                HStack(alignment: .center, spacing: 14) {
                    // Time + duration column
                    VStack(alignment: .leading, spacing: 2) {
                        Text(timeRange)
                            .font(Theme.mono(11))
                            .foregroundStyle(Theme.inkSecondary)
                        Text(durationLabel)
                            .font(Theme.mono(10))
                            .foregroundStyle(Theme.inkTertiary)
                    }
                    .frame(width: 92, alignment: .leading)

                    // Verdict dot
                    Circle()
                        .fill(verdictColor(seg.verdict))
                        .frame(width: 6, height: 6)

                    // App + title
                    VStack(alignment: .leading, spacing: 2) {
                        HStack(spacing: 6) {
                            Text(seg.app)
                                .font(Theme.bodyEmphasis())
                                .foregroundStyle(Theme.ink)
                                .lineLimit(1)
                            if let doc = seg.documentName {
                                Text("· \(doc)")
                                    .font(Theme.caption())
                                    .foregroundStyle(Theme.inkSecondary)
                                    .lineLimit(1)
                            }
                        }
                        Text(secondaryLine)
                            .font(Theme.caption())
                            .foregroundStyle(Theme.inkTertiary)
                            .lineLimit(1)
                    }
                    Spacer(minLength: 12)

                    // Duration bar
                    durationBar
                        .frame(width: 90, height: 5)

                    // Activity intensity — one human-readable number.
                    // Typing-event count is the most useful "how engaged were
                    // they here" signal. Capture count is implementation
                    // detail; we hide it from the main row and show it in
                    // the drilldown.
                    Text(intensityLabel)
                        .font(.system(size: 11, weight: .regular))
                        .foregroundStyle(Theme.inkSecondary)
                        .frame(width: 96, alignment: .trailing)

                    Image(systemName: expanded ? "chevron.up" : "chevron.down")
                        .font(.system(size: 9, weight: .semibold))
                        .foregroundStyle(Theme.inkTertiary)
                        .frame(width: 12)
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 9)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            if expanded {
                drilldown
                    .padding(.horizontal, 10)
                    .padding(.bottom, 10)
            }
        }
        .background(
            RoundedRectangle(cornerRadius: 7, style: .continuous)
                .fill(expanded ? Theme.canvas : .clear)
        )
        .overlay(alignment: .bottom) {
            if !expanded {
                Rectangle().fill(Theme.hairline).frame(height: 0.5)
            }
        }
    }

    private var durationBar: some View {
        GeometryReader { geo in
            ZStack(alignment: .leading) {
                RoundedRectangle(cornerRadius: 2, style: .continuous)
                    .fill(Theme.surfaceHover)
                RoundedRectangle(cornerRadius: 2, style: .continuous)
                    .fill(verdictColor(seg.verdict).opacity(0.7))
                    .frame(width: max(2, geo.size.width * CGFloat(seg.duration / maxDuration)))
            }
        }
    }

    private var drilldown: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let url = seg.url {
                kvRow("URL", url, mono: true)
            }
            if let web = seg.dominantWebText, !web.isEmpty {
                kvRow("Web", String(web.prefix(280)))
            } else if let ocr = seg.dominantOcr, !ocr.isEmpty {
                kvRow("OCR", String(ocr.prefix(280)))
            }
            kvRow("数据", "打字 \(seg.typingEvents) 次 · 操作事件 \(seg.axEventCount) · 截图 \(seg.screenshotCount) 张", mono: true)

            // Last 6 raw captures of this segment
            if !seg.captures.isEmpty {
                Text("最近事件").sectionLabel()
                    .padding(.top, 4)
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(Array(seg.captures.suffix(8).enumerated()), id: \.offset) { _, c in
                        capLine(c)
                    }
                }
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 6, style: .continuous)
                .fill(Theme.panel)
                .overlay(
                    RoundedRectangle(cornerRadius: 6, style: .continuous)
                        .strokeBorder(Theme.hairline, lineWidth: 0.5)
                )
        )
    }

    private func kvRow(_ k: String, _ v: String, mono: Bool = false) -> some View {
        HStack(alignment: .top, spacing: 10) {
            Text(k)
                .font(.system(size: 10, weight: .medium))
                .foregroundStyle(Theme.inkTertiary)
                .textCase(.uppercase)
                .tracking(0.5)
                .frame(width: 36, alignment: .leading)
            Text(v)
                .font(mono ? Theme.mono(11) : Theme.caption())
                .foregroundStyle(Theme.inkSecondary)
                .lineSpacing(3)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func capLine(_ c: CaptureRecord) -> some View {
        HStack(spacing: 8) {
            Text(String(c.timestamp.suffix(13).prefix(8)))
                .font(Theme.mono(10))
                .foregroundStyle(Theme.inkTertiary)
                .frame(width: 60, alignment: .leading)
            Text(eventLabel(c))
                .font(.system(size: 10, weight: .medium))
                .foregroundStyle(eventColor(c))
                .frame(width: 60, alignment: .leading)
            Text(eventDetail(c))
                .font(Theme.caption())
                .foregroundStyle(Theme.inkSecondary)
                .lineLimit(1)
                .truncationMode(.tail)
            Spacer()
        }
    }

    private func eventLabel(_ c: CaptureRecord) -> String {
        if c.eventType == "screenshot_tick" { return "截图" }
        let stripped = c.eventType
            .replacingOccurrences(of: "AX", with: "")
            .replacingOccurrences(of: "Notification", with: "")
            .replacingOccurrences(of: "Changed", with: "")
        return String(stripped.prefix(10))
    }

    private func eventColor(_ c: CaptureRecord) -> Color {
        if c.eventType.contains("ValueChanged") { return Color(.sRGB, red: 0.78, green: 0.55, blue: 0.30, opacity: 1) }
        if c.eventType.contains("SelectedText") { return Color(.sRGB, red: 0.40, green: 0.62, blue: 0.62, opacity: 1) }
        if c.eventType.contains("FocusedWindow") { return Theme.onTrack }
        if c.eventType == "screenshot_tick" { return Color(.sRGB, red: 0.40, green: 0.52, blue: 0.78, opacity: 1) }
        return Theme.inkTertiary
    }

    private func eventDetail(_ c: CaptureRecord) -> String {
        if let v = c.focusedValue, !v.isEmpty, v != "[REDACTED]" {
            return "\"\(v.prefix(80))\""
        }
        if let sel = c.selectedText, !sel.isEmpty { return "选: \(sel.prefix(60))" }
        if let web = c.webText, !web.isEmpty { return String(web.prefix(80)) }
        if let ocr = c.ocrText, !ocr.isEmpty { return String(ocr.prefix(80)) }
        return c.windowTitle
    }

    private var secondaryLine: String {
        if let url = seg.url, !url.isEmpty {
            return shortenURL(url)
        }
        return seg.windowTitle
    }

    /// One-line "what was the user doing here" label, derived from typing
    /// events / duration. Plain Chinese, no jargon.
    private var intensityLabel: String {
        let mins = max(1, Int(seg.duration / 60))
        let typingPerMin = Double(seg.typingEvents) / Double(mins)
        if seg.typingEvents == 0 {
            // No typing — either reading or just open in foreground
            return seg.duration < 60 ? "短停留" : "在看"
        }
        if typingPerMin >= 60 {
            return "在写 · \(seg.typingEvents) 次"
        }
        if typingPerMin >= 15 {
            return "断续打字 · \(seg.typingEvents) 次"
        }
        return "偶尔输入 · \(seg.typingEvents) 次"
    }

    private func shortenURL(_ s: String) -> String {
        if s.count <= 80 { return s }
        return String(s.prefix(78)) + "…"
    }

    private var timeRange: String {
        let f = DateFormatter(); f.dateFormat = "HH:mm:ss"
        return "\(f.string(from: seg.startTs)) →"
    }

    private var durationLabel: String {
        let s = Int(seg.duration)
        if s < 60 { return "\(s)s" }
        let m = s / 60
        let r = s % 60
        if m < 60 { return "\(m)m \(r)s" }
        return "\(m / 60)h \(m % 60)m"
    }
}

// MARK: - Compact block row (for the "by-minute" section, kept lightweight)

struct CompactBlockRow: View {
    let block: TimelineBlock
    let isFirst: Bool
    let isLast: Bool

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            // simple rail (no offset hacks now that the section has its own scope)
            ZStack(alignment: .top) {
                Rectangle()
                    .fill(Theme.hairline)
                    .frame(width: 1)
                    .frame(maxHeight: .infinity)
                    .opacity(isFirst && isLast ? 0 : 1)
                Circle()
                    .fill(Theme.canvas)
                    .overlay(Circle().stroke(Theme.inkTertiary, lineWidth: 1.4))
                    .frame(width: 7, height: 7)
                    .offset(y: 5)
            }
            .frame(width: 14)

            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 6) {
                    Text(timeRange)
                        .font(Theme.mono(10))
                        .foregroundStyle(Theme.inkSecondary)
                    if !block.apps.isEmpty {
                        Text("·").foregroundStyle(Theme.inkQuat)
                        Text(block.apps)
                            .font(Theme.tiny())
                            .foregroundStyle(Theme.inkTertiary)
                            .lineLimit(1)
                    }
                }
                Text(block.content)
                    .font(.system(size: 13))
                    .foregroundStyle(Theme.ink)
                    .lineSpacing(4)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
            .padding(.bottom, 16)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var timeRange: String {
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let f = DateFormatter(); f.dateFormat = "HH:mm"
        let s = parser.date(from: block.windowStart).map { f.string(from: $0) } ?? block.windowStart
        let e = parser.date(from: block.windowEnd).map { f.string(from: $0) } ?? block.windowEnd
        return "\(s) — \(e)"
    }
}
