import SwiftUI
import AppKit

/// Memory pane — paper-white dashboard. Left column is grouped/collapsible
/// navigation with kind-based hierarchy. Right column shows the file as a
/// "card stack" of entries with proper timeline references.
struct MemoryPaneView: View {
    @ObservedObject var appState: AppState
    @State private var selected: String?
    @State private var content: String = ""
    @State private var collapsedKinds: Set<String> = []

    var body: some View {
        HStack(spacing: 0) {
            sidebar
                .frame(width: 252)
                .background(Theme.canvas)

            Rectangle().fill(Theme.hairline).frame(width: 0.5)

            detail
                .frame(maxWidth: .infinity)
                .background(Theme.panel)
        }
        .onAppear { appState.refreshMemoryFiles(); selectFirstIfNeeded() }
        .onReceive(appState.$memoryFiles) { _ in selectFirstIfNeeded() }
    }

    // MARK: - Sidebar

    private var sidebar: some View {
        VStack(alignment: .leading, spacing: 0) {
            sidebarHeader
                .padding(.horizontal, 16)
                .padding(.top, 28)
                .padding(.bottom, 14)

            if appState.memoryFiles.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    Text("还没有记忆")
                        .font(Theme.body())
                        .foregroundStyle(Theme.inkSecondary)
                    Text("同步连接器或 Dream 生成记忆后会显示在这里。")
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkTertiary)
                }
                .padding(.horizontal, 16)
            } else {
                ScrollView(showsIndicators: false) {
                    VStack(alignment: .leading, spacing: 12) {
                        ForEach(orderedKinds, id: \.self) { kind in
                            KindGroup(
                                kind: kind,
                                files: filesByKind[kind] ?? [],
                                selected: selected,
                                collapsed: collapsedKinds.contains(kind),
                                onToggleCollapse: {
                                    if collapsedKinds.contains(kind) {
                                        collapsedKinds.remove(kind)
                                    } else {
                                        collapsedKinds.insert(kind)
                                    }
                                },
                                onSelect: { name in
                                    selected = name
                                    loadContent()
                                }
                            )
                        }
                    }
                    .padding(.horizontal, 10)
                    .padding(.bottom, 12)
                }
            }
            Spacer()
            Rectangle().fill(Theme.hairline).frame(height: 0.5)
            Button {
                NSWorkspace.shared.open(ConfigLoader.memoryDir)
            } label: {
                HStack(spacing: 6) {
                    Image(systemName: "folder")
                        .font(.system(size: 11))
                    Text("在 Finder 中打开")
                        .font(Theme.caption())
                }
                .foregroundStyle(Theme.inkSecondary)
            }
            .buttonStyle(.plain)
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
        }
    }

    private var sidebarHeader: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("记忆")
                .font(Theme.title())
                .foregroundStyle(Theme.ink)
            HStack(spacing: 6) {
                Text("\(appState.memoryFiles.count) 个文件")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkTertiary)
                Text("·").foregroundStyle(Theme.inkQuat)
                Text("\(orderedKinds.count) 类")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkTertiary)
            }
        }
    }

    /// Kind 排序：按重要性，不是字母序
    private var orderedKinds: [String] {
        let kinds: [String] = ["user", "project", "topic", "tool", "person", "org", "event"]
        return kinds.filter { (filesByKind[$0]?.isEmpty == false) }
    }

    private var filesByKind: [String: [String]] {
        var dict: [String: [String]] = [:]
        for f in appState.memoryFiles {
            let k = kindOf(f) ?? "其他"
            dict[k, default: []].append(f)
        }
        return dict
    }

    // MARK: - Detail

    private var detail: some View {
        ScrollView(showsIndicators: false) {
            HStack(spacing: 0) {
                Spacer(minLength: 0)
                VStack(alignment: .leading, spacing: 0) {
                    if selected != nil {
                        MemoryFileView(filename: selected ?? "", text: content)
                    } else {
                        emptyDetail
                    }
                }
                .frame(maxWidth: 760, alignment: .leading)
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 32)
            .padding(.top, 36)
            .padding(.bottom, 40)
        }
    }

    private var emptyDetail: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("选一个记忆文件")
                .font(Theme.body())
                .foregroundStyle(Theme.inkSecondary)
            Text("左侧选择要查看的文件。")
                .font(Theme.caption())
                .foregroundStyle(Theme.inkTertiary)
        }
        .padding(.top, 60)
    }

    private func selectFirstIfNeeded() {
        if selected == nil, let first = orderedFirstFile() {
            selected = first
            loadContent()
        }
    }

    private func orderedFirstFile() -> String? {
        // Prefer user > project > topic > ...
        for k in orderedKinds {
            if let files = filesByKind[k], let first = files.first {
                return first
            }
        }
        return appState.memoryFiles.first
    }

    private func loadContent() {
        guard let s = selected else { content = ""; return }
        content = (try? String(contentsOf: ConfigLoader.memoryDir.appendingPathComponent(s))) ?? ""
    }
}

// MARK: - Kind helpers

func kindOf(_ filename: String) -> String? {
    let prefixes = ["user", "project", "tool", "topic", "person", "org", "event"]
    for p in prefixes where filename.hasPrefix("\(p)-") { return p }
    return nil
}

func kindLabel(_ kind: String) -> String {
    switch kind {
    case "event": return "日志"
    case "user": return "用户"
    case "project": return "项目"
    case "tool": return "工具"
    case "topic": return "话题"
    case "person": return "人物"
    case "org": return "组织"
    default: return kind
    }
}

func kindTint(_ kind: String) -> Color {
    switch kind {
    case "event": return Color(.sRGB, red: 0.40, green: 0.52, blue: 0.78, opacity: 1)
    case "user": return Color(.sRGB, red: 0.60, green: 0.45, blue: 0.70, opacity: 1)
    case "project": return Color(.sRGB, red: 0.78, green: 0.55, blue: 0.30, opacity: 1)
    case "tool": return Theme.onTrack
    case "topic": return Color(.sRGB, red: 0.78, green: 0.45, blue: 0.50, opacity: 1)
    case "person": return Color(.sRGB, red: 0.45, green: 0.55, blue: 0.65, opacity: 1)
    case "org": return Color(.sRGB, red: 0.55, green: 0.45, blue: 0.30, opacity: 1)
    default: return Theme.inkTertiary
    }
}

// MARK: - Sidebar group

private struct KindGroup: View {
    let kind: String
    let files: [String]
    let selected: String?
    let collapsed: Bool
    let onToggleCollapse: () -> Void
    let onSelect: (String) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Button(action: onToggleCollapse) {
                HStack(spacing: 6) {
                    Image(systemName: collapsed ? "chevron.right" : "chevron.down")
                        .font(.system(size: 9, weight: .semibold))
                        .foregroundStyle(Theme.inkTertiary)
                        .frame(width: 10)
                    Text(kindLabel(kind))
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(Theme.inkSecondary)
                        .textCase(.uppercase)
                        .tracking(0.6)
                    Text("\(files.count)")
                        .font(Theme.mono(10))
                        .foregroundStyle(Theme.inkQuat)
                    Spacer()
                }
                .padding(.horizontal, 6)
                .padding(.vertical, 4)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            if !collapsed {
                VStack(spacing: 1) {
                    ForEach(files, id: \.self) { name in
                        MemoryFileRow(
                            name: name,
                            kind: kind,
                            selected: selected == name,
                            onSelect: { onSelect(name) }
                        )
                    }
                }
            }
        }
    }
}

private struct MemoryFileRow: View {
    let name: String
    let kind: String
    let selected: Bool
    let onSelect: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: onSelect) {
            HStack(spacing: 9) {
                Circle()
                    .fill(kindTint(kind))
                    .frame(width: 6, height: 6)
                Text(displayName)
                    .font(.system(size: 12, weight: selected ? .medium : .regular))
                    .foregroundStyle(selected ? Theme.ink : Theme.inkSecondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                Spacer()
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .background(
                RoundedRectangle(cornerRadius: 6, style: .continuous)
                    .fill(selected ? Theme.surfaceActive
                                  : (hovering ? Theme.surfaceHover : .clear))
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
    }

    private var displayName: String {
        var s = name
        if s.hasSuffix(".md") { s = String(s.dropLast(3)) }
        for p in ["user-", "project-", "tool-", "topic-", "person-", "org-", "event-"] {
            if s.hasPrefix(p) {
                s = String(s.dropFirst(p.count))
                break
            }
        }
        return s
    }
}

// MARK: - File detail (the right column, paper-card style)

struct MemoryFileView: View {
    let filename: String
    let text: String

    var body: some View {
        let parsed = parseMemoryDoc(text)
        let kind = kindOf(filename) ?? "其他"

        VStack(alignment: .leading, spacing: 24) {
            fileHeader(parsed: parsed, kind: kind)
            statsBar(parsed: parsed, kind: kind)
            entriesStream(parsed: parsed, kind: kind)
        }
    }

    private func fileHeader(parsed: ParsedMemoryDoc, kind: String) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                Text(kindLabel(kind))
                    .font(.system(size: 9, weight: .semibold))
                    .foregroundStyle(kindTint(kind))
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(
                        RoundedRectangle(cornerRadius: 3, style: .continuous)
                            .fill(kindTint(kind).opacity(0.10))
                    )
                Text(parsed.title ?? cleanFilename(filename))
                    .font(Theme.display())
                    .foregroundStyle(Theme.ink)
            }
            if let desc = parsed.description, !desc.isEmpty {
                Text(desc)
                    .font(Theme.body())
                    .foregroundStyle(Theme.inkSecondary)
                    .lineSpacing(5)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    /// Quick stats card: counts, all tags ever used in this file, last update.
    private func statsBar(parsed: ParsedMemoryDoc, kind: String) -> some View {
        let tagsAll = Set(parsed.entries.flatMap { $0.tags }).sorted()
        let firstTs = parsed.entries.first?.timestamp ?? "—"
        let lastTs = parsed.entries.last?.timestamp ?? "—"
        return VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 22) {
                statCell("条目数", "\(parsed.entries.count)")
                statCell("最早", shortTs(firstTs))
                statCell("最近", shortTs(lastTs))
                Spacer()
            }
            if !tagsAll.isEmpty {
                FlowLayout(spacing: 6) {
                    ForEach(tagsAll, id: \.self) { t in
                        Text(t)
                            .font(Theme.tiny())
                            .foregroundStyle(kindTint(kind))
                            .padding(.horizontal, 7)
                            .padding(.vertical, 2)
                            .background(
                                RoundedRectangle(cornerRadius: 4, style: .continuous)
                                    .fill(kindTint(kind).opacity(0.08))
                                    .overlay(
                                        RoundedRectangle(cornerRadius: 4, style: .continuous)
                                            .strokeBorder(kindTint(kind).opacity(0.20), lineWidth: 0.5)
                                    )
                            )
                    }
                }
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 13)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 9, style: .continuous)
                .fill(Theme.canvas)
                .overlay(
                    RoundedRectangle(cornerRadius: 9, style: .continuous)
                        .strokeBorder(Theme.hairline, lineWidth: 0.5)
                )
        )
    }

    private func statCell(_ label: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(label)
                .font(Theme.tiny())
                .foregroundStyle(Theme.inkTertiary)
                .textCase(.uppercase)
                .tracking(0.6)
            Text(value)
                .font(.system(size: 16, weight: .semibold))
                .foregroundStyle(Theme.ink)
                .monospacedDigit()
        }
    }

    private func entriesStream(parsed: ParsedMemoryDoc, kind: String) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("条目").sectionLabel()
            if parsed.entries.isEmpty {
                Text("（暂无条目）")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkTertiary)
            } else {
                VStack(spacing: 12) {
                    ForEach(Array(parsed.entries.enumerated()), id: \.offset) { _, entry in
                        EntryCard(entry: entry, tint: kindTint(kind))
                    }
                }
            }
        }
    }

    private func cleanFilename(_ s: String) -> String {
        var out = s
        if out.hasSuffix(".md") { out = String(out.dropLast(3)) }
        for p in ["user-", "project-", "tool-", "topic-", "person-", "org-", "event-"] {
            if out.hasPrefix(p) { out = String(out.dropFirst(p.count)); break }
        }
        return out
    }

    private func shortTs(_ ts: String) -> String {
        // ISO timestamp with fractional seconds and timezone offset
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = parser.date(from: ts) {
            let f = DateFormatter()
            f.dateFormat = "MM-dd"
            return f.string(from: d)
        }
        return "—"
    }
}

private struct EntryCard: View {
    let entry: ParsedEntryFull
    let tint: Color

    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack(spacing: 8) {
                Text(entryDate)
                    .font(Theme.mono(11))
                    .foregroundStyle(Theme.inkSecondary)
                Text(entryClock)
                    .font(Theme.mono(11))
                    .foregroundStyle(Theme.inkTertiary)
                Spacer()
                ForEach(Array(entry.tags.prefix(4).enumerated()), id: \.offset) { _, tag in
                    Text(tag)
                        .font(.system(size: 9, weight: .medium))
                        .foregroundStyle(tint)
                        .padding(.horizontal, 5)
                        .padding(.vertical, 1.5)
                        .background(
                            RoundedRectangle(cornerRadius: 3, style: .continuous)
                                .fill(tint.opacity(0.10))
                        )
                }
            }
            ForEach(Array(entry.body.enumerated()), id: \.offset) { _, paragraph in
                paragraphView(paragraph)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 9, style: .continuous)
                .fill(Theme.canvas)
                .overlay(
                    RoundedRectangle(cornerRadius: 9, style: .continuous)
                        .strokeBorder(Theme.hairline, lineWidth: 0.5)
                )
        )
    }

    private var entryDate: String {
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = parser.date(from: entry.timestamp) {
            let f = DateFormatter()
            f.dateFormat = "MM-dd"
            return f.string(from: d)
        }
        return entry.timestamp.prefix(10).description
    }

    private var entryClock: String {
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = parser.date(from: entry.timestamp) {
            let f = DateFormatter()
            f.dateFormat = "HH:mm"
            return f.string(from: d)
        }
        return ""
    }

    private func paragraphView(_ s: String) -> some View {
        let parts = splitStrikethrough(s)
        return parts.reduce(Text("")) { acc, run in
            let t = run.struck
                ? Text(run.text).strikethrough().foregroundStyle(Theme.inkTertiary)
                : Text(run.text).foregroundStyle(Theme.ink)
            return acc + t
        }
        .font(.system(size: 14))
        .lineSpacing(5)
        .frame(maxWidth: .infinity, alignment: .leading)
        .fixedSize(horizontal: false, vertical: true)
        .textSelection(.enabled)
    }

    private struct Run { let text: String; let struck: Bool }

    private func splitStrikethrough(_ s: String) -> [Run] {
        var out: [Run] = []
        var cur = ""
        var i = s.startIndex
        while i < s.endIndex {
            if s.distance(from: i, to: s.endIndex) >= 2,
               s[i] == "~", s[s.index(after: i)] == "~" {
                if !cur.isEmpty { out.append(Run(text: cur, struck: false)); cur = "" }
                i = s.index(i, offsetBy: 2)
                var struck = ""
                while i < s.endIndex {
                    if s.distance(from: i, to: s.endIndex) >= 2,
                       s[i] == "~", s[s.index(after: i)] == "~" {
                        i = s.index(i, offsetBy: 2); break
                    }
                    struck.append(s[i]); i = s.index(after: i)
                }
                out.append(Run(text: struck, struck: true))
            } else {
                cur.append(s[i]); i = s.index(after: i)
            }
        }
        if !cur.isEmpty { out.append(Run(text: cur, struck: false)) }
        return out.isEmpty ? [Run(text: s, struck: false)] : out
    }
}

// MARK: - Parser (replaces old MarkdownView's logic, with description extraction)

struct ParsedMemoryDoc {
    let title: String?
    let description: String?
    let updated: String?
    let entries: [ParsedEntryFull]
}

struct ParsedEntryFull {
    let timestamp: String
    let id: String
    let tags: [String]
    let body: [String]
}

func parseMemoryDoc(_ md: String) -> ParsedMemoryDoc {
    var lines = md.components(separatedBy: "\n")

    // Frontmatter
    var description: String? = nil
    var updated: String? = nil
    if lines.first == "---" {
        var i = 1
        while i < lines.count, lines[i] != "---" {
            let l = lines[i]
            if let colon = l.firstIndex(of: ":") {
                let k = String(l[..<colon]).trimmingCharacters(in: .whitespaces)
                let v = String(l[l.index(after: colon)...]).trimmingCharacters(in: .whitespaces)
                if k == "description" { description = v }
                if k == "updated" { updated = v }
            }
            i += 1
        }
        if i < lines.count { i += 1 }
        lines = Array(lines.dropFirst(i))
    }

    // Title
    var title: String? = nil
    if let firstNonBlank = lines.firstIndex(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty }) {
        let cand = lines[firstNonBlank]
        if cand.hasPrefix("# ") {
            title = String(cand.dropFirst(2))
            lines = Array(lines.dropFirst(firstNonBlank + 1))
        }
    }

    // Entries
    var entries: [ParsedEntryFull] = []
    var idx = 0
    while idx < lines.count {
        let line = lines[idx]
        if line.hasPrefix("## ") {
            let header = String(line.dropFirst(3))
            let (ts, id, tags) = parseEntryHeaderTuple(header)
            idx += 1
            var body: [String] = []
            var current = ""
            while idx < lines.count, !lines[idx].hasPrefix("## ") {
                let l = lines[idx]
                if l.trimmingCharacters(in: .whitespaces).isEmpty {
                    if !current.isEmpty { body.append(current); current = "" }
                } else {
                    current = current.isEmpty ? l : current + "\n" + l
                }
                idx += 1
            }
            if !current.isEmpty { body.append(current) }
            entries.append(ParsedEntryFull(timestamp: ts, id: id, tags: tags, body: body))
        } else {
            idx += 1
        }
    }

    return ParsedMemoryDoc(title: title, description: description, updated: updated, entries: entries)
}

private func parseEntryHeaderTuple(_ s: String) -> (String, String, [String]) {
    var ts = ""
    var id = ""
    var tags: [String] = []
    if let lb = s.firstIndex(of: "["), let rb = s[lb...].firstIndex(of: "]") {
        ts = String(s[s.index(after: lb)..<rb])
    }
    if let lc = s.range(of: "{id:"), let rc = s[lc.upperBound...].firstIndex(of: "}") {
        id = String(s[lc.upperBound..<rc]).trimmingCharacters(in: .whitespaces)
    }
    let tagPattern = "#[\\w\\-:\\u4e00-\\u9fa5]+"
    if let regex = try? NSRegularExpression(pattern: tagPattern) {
        let range = NSRange(location: 0, length: s.utf16.count)
        regex.enumerateMatches(in: s, options: [], range: range) { match, _, _ in
            if let m = match, let r = Range(m.range, in: s) {
                tags.append(String(s[r]))
            }
        }
    }
    return (ts, id, tags)
}

// MARK: - FlowLayout (for tag chips)

/// Wrapping horizontal layout — used to render tag chips that wrap when wide.
struct FlowLayout: Layout {
    var spacing: CGFloat = 6

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout Void) -> CGSize {
        let maxWidth = proposal.width ?? .infinity
        var rowWidth: CGFloat = 0
        var rowHeight: CGFloat = 0
        var totalHeight: CGFloat = 0
        var maxRowWidth: CGFloat = 0
        for v in subviews {
            let s = v.sizeThatFits(.unspecified)
            if rowWidth + s.width > maxWidth, rowWidth > 0 {
                totalHeight += rowHeight + spacing
                maxRowWidth = max(maxRowWidth, rowWidth - spacing)
                rowWidth = 0; rowHeight = 0
            }
            rowWidth += s.width + spacing
            rowHeight = max(rowHeight, s.height)
        }
        totalHeight += rowHeight
        maxRowWidth = max(maxRowWidth, rowWidth - spacing)
        return CGSize(width: maxRowWidth, height: totalHeight)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout Void) {
        var x = bounds.minX
        var y = bounds.minY
        var rowHeight: CGFloat = 0
        for v in subviews {
            let s = v.sizeThatFits(.unspecified)
            if x + s.width > bounds.maxX, x > bounds.minX {
                x = bounds.minX
                y += rowHeight + spacing
                rowHeight = 0
            }
            v.place(at: CGPoint(x: x, y: y), proposal: ProposedViewSize(s))
            x += s.width + spacing
            rowHeight = max(rowHeight, s.height)
        }
    }
}
