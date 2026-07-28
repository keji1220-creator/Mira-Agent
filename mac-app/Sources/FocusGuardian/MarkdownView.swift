import SwiftUI
import AppKit

/// Renders memory markdown into Claude-Desktop-style content flow.
/// Pure sans, no decoration. Frontmatter as a discreet metadata strip,
/// title as 18pt regular, entries as paragraph blocks with hairline divider.
struct MarkdownView: View {
    let text: String

    var body: some View {
        let parsed = parse(text)
        VStack(alignment: .leading, spacing: 16) {
            if let title = parsed.title {
                Text(title)
                    .font(Theme.title())
                    .foregroundStyle(Theme.ink)
            }
            if let fm = parsed.frontmatter {
                FrontmatterStrip(items: fm)
                    .padding(.bottom, 4)
            }
            ForEach(Array(parsed.entries.enumerated()), id: \.offset) { _, entry in
                EntryBlock(entry: entry)
            }
            if parsed.entries.isEmpty {
                Text("（暂无条目）")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkTertiary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .textSelection(.enabled)
    }
}

private struct FrontmatterStrip: View {
    let items: [(key: String, value: String)]
    var body: some View {
        let summary = items
            .filter { ["description", "tags", "status", "updated"].contains($0.key) }
            .map { "\($0.key): \($0.value)" }
            .joined(separator: "  ·  ")
        Text(summary)
            .font(Theme.tiny())
            .foregroundStyle(Theme.inkTertiary)
            .lineLimit(2)
    }
}

private struct EntryBlock: View {
    let entry: ParsedEntry
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                if !entry.timestamp.isEmpty {
                    Text(entry.timestamp)
                        .font(Theme.mono(11))
                        .foregroundStyle(Theme.inkTertiary)
                }
                ForEach(Array(entry.tags.enumerated()), id: \.offset) { _, tag in
                    Text(tag)
                        .font(Theme.tiny())
                        .foregroundStyle(Theme.inkSecondary)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 1.5)
                        .background(
                            RoundedRectangle(cornerRadius: 4, style: .continuous)
                                .fill(Theme.pill)
                        )
                }
                Spacer()
            }
            ForEach(Array(entry.body.enumerated()), id: \.offset) { _, paragraph in
                paragraphView(paragraph)
            }
        }
        .padding(.vertical, 8)
        .overlay(alignment: .bottom) {
            Rectangle().fill(Theme.hairline).frame(height: 0.5)
        }
    }

    private func paragraphView(_ s: String) -> some View {
        let parts = splitStrikethrough(s)
        return parts.reduce(Text("")) { acc, run in
            let t = run.struck
                ? Text(run.text).strikethrough().foregroundStyle(Theme.inkTertiary)
                : Text(run.text).foregroundStyle(Theme.ink)
            return acc + t
        }
        .font(Theme.body())
        .lineSpacing(4)
        .frame(maxWidth: .infinity, alignment: .leading)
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

struct ParsedEntry {
    let timestamp: String
    let id: String
    let tags: [String]
    let body: [String]
}

struct ParsedDoc {
    let frontmatter: [(key: String, value: String)]?
    let title: String?
    let entries: [ParsedEntry]
}

private func parse(_ md: String) -> ParsedDoc {
    var lines = md.components(separatedBy: "\n")
    var fm: [(String, String)]? = nil

    if lines.first == "---" {
        var fmItems: [(String, String)] = []
        var i = 1
        while i < lines.count, lines[i] != "---" {
            let l = lines[i]
            if let colon = l.firstIndex(of: ":") {
                let k = String(l[..<colon]).trimmingCharacters(in: .whitespaces)
                let v = String(l[l.index(after: colon)...]).trimmingCharacters(in: .whitespaces)
                if !k.isEmpty { fmItems.append((k, v)) }
            }
            i += 1
        }
        if i < lines.count { i += 1 }
        lines = Array(lines.dropFirst(i))
        fm = fmItems
    }

    var title: String? = nil
    if let firstNonBlank = lines.firstIndex(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty }) {
        let cand = lines[firstNonBlank]
        if cand.hasPrefix("# ") {
            title = String(cand.dropFirst(2))
            lines = Array(lines.dropFirst(firstNonBlank + 1))
        }
    }

    var entries: [ParsedEntry] = []
    var idx = 0
    while idx < lines.count {
        let line = lines[idx]
        if line.hasPrefix("## ") {
            let header = String(line.dropFirst(3))
            let (ts, id, tags) = parseEntryHeader(header)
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
            entries.append(ParsedEntry(timestamp: ts, id: id, tags: tags, body: body))
        } else {
            idx += 1
        }
    }

    return ParsedDoc(frontmatter: fm, title: title, entries: entries)
}

private func parseEntryHeader(_ s: String) -> (String, String, [String]) {
    var ts = ""
    var id = ""
    var tags: [String] = []

    if let lb = s.firstIndex(of: "["), let rb = s[lb...].firstIndex(of: "]") {
        ts = String(s[s.index(after: lb)..<rb])
    }
    if let lc = s.range(of: "{id:"), let rc = s[lc.upperBound...].firstIndex(of: "}") {
        id = String(s[lc.upperBound..<rc]).trimmingCharacters(in: .whitespaces)
    }
    let tagPattern = "#[\\w\\-:]+"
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
