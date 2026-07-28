import Foundation

enum MemoryKind: String, CaseIterable {
    case event, user, project, tool, topic, person, org

    var prefix: String { rawValue }
}

struct MemoryEntry {
    let timestamp: Date
    let id: String
    let tags: [String]
    let body: String
}

final class MemoryStore {
    let dir: URL = ConfigLoader.memoryDir

    init() {
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    }

    /// Append an entry to event-YYYY-MM-DD.md (creates file with frontmatter on first call of the day).
    @discardableResult
    func appendEvent(date: Date, content: String, tags: [String]) -> URL {
        let df = DateFormatter()
        df.dateFormat = "yyyy-MM-dd"
        df.timeZone = TimeZone.current
        let fname = "event-\(df.string(from: date)).md"
        let url = dir.appendingPathComponent(fname)

        if !FileManager.default.fileExists(atPath: url.path) {
            let header = """
            ---
            description: \(df.string(from: date)) 当日活动记录
            tags: [event, daily]
            status: active
            created: \(ISO8601.from(date))
            updated: \(ISO8601.from(date))
            entry_count: 0
            ---

            # 活动日志 · \(df.string(from: date))


            """
            try? header.write(to: url, atomically: true, encoding: .utf8)
        }
        let entry = makeEntryHeading(timestamp: date, tags: tags) + "\n" + content + "\n\n"
        if let handle = try? FileHandle(forWritingTo: url) {
            handle.seekToEndOfFile()
            handle.write(entry.data(using: .utf8) ?? Data())
            try? handle.close()
        }
        bumpUpdated(url: url)
        return url
    }

    /// Upsert a kind file (e.g. user-profile.md, project-focus-guardian.md).
    @discardableResult
    func appendKindEntry(kind: MemoryKind, slug: String, description: String, tags: [String], body: String) -> URL {
        let fname = "\(kind.prefix)-\(slugify(slug)).md"
        let url = dir.appendingPathComponent(fname)
        if !FileManager.default.fileExists(atPath: url.path) {
            let header = """
            ---
            description: \(description)
            tags: [\(tags.joined(separator: ", "))]
            status: active
            created: \(ISO8601.now())
            updated: \(ISO8601.now())
            entry_count: 0
            ---

            # \(slug)


            """
            try? header.write(to: url, atomically: true, encoding: .utf8)
        }
        let entry = makeEntryHeading(timestamp: Date(), tags: tags) + "\n" + body + "\n\n"
        if let handle = try? FileHandle(forWritingTo: url) {
            handle.seekToEndOfFile()
            handle.write(entry.data(using: .utf8) ?? Data())
            try? handle.close()
        }
        bumpUpdated(url: url)
        return url
    }

    /// Read all kind files of a given kind, returning their bodies as one string (for injection into prompts).
    func summarizeKind(_ kind: MemoryKind, maxBytes: Int = 8000) -> String {
        guard let entries = try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil) else { return "" }
        var out = ""
        for url in entries where url.lastPathComponent.hasPrefix("\(kind.prefix)-") && url.pathExtension == "md" {
            if let s = try? String(contentsOf: url) {
                out += "\n\n## \(url.lastPathComponent)\n\n" + s.suffix(2000)
                if out.count > maxBytes { break }
            }
        }
        return String(out.prefix(maxBytes))
    }

    func listFiles() -> [(url: URL, kind: MemoryKind)] {
        guard let entries = try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil) else { return [] }
        var out: [(URL, MemoryKind)] = []
        for url in entries where url.pathExtension == "md" {
            for k in MemoryKind.allCases {
                if url.lastPathComponent.hasPrefix("\(k.prefix)-") {
                    out.append((url, k))
                    break
                }
            }
        }
        return out.sorted(by: { $0.0.lastPathComponent < $1.0.lastPathComponent })
    }

    private func makeEntryHeading(timestamp: Date, tags: [String]) -> String {
        let ts = ISO8601.from(timestamp)
        let id = makeId(at: timestamp)
        let tagStr = tags.map { "#\($0)" }.joined(separator: " ")
        return "## [\(ts)] {id: \(id)} \(tagStr)"
    }

    private func makeId(at date: Date) -> String {
        let f = DateFormatter()
        f.dateFormat = "yyyyMMdd-HHmm"
        f.timeZone = TimeZone.current
        let prefix = f.string(from: date)
        var bytes = [UInt8](repeating: 0, count: 3)
        _ = SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes)
        let suffix = bytes.map { String(format: "%02x", $0) }.joined()
        return "\(prefix)-\(suffix)"
    }

    private func slugify(_ s: String) -> String {
        let lowered = s.lowercased()
        let allowed = CharacterSet.lowercaseLetters.union(.decimalDigits)
        var out = ""
        for ch in lowered.unicodeScalars {
            if allowed.contains(ch) {
                out.append(Character(ch))
            } else if ch == " " || ch == "-" || ch == "_" {
                out.append("-")
            }
        }
        // collapse repeated dashes
        while out.contains("--") { out = out.replacingOccurrences(of: "--", with: "-") }
        return out.trimmingCharacters(in: CharacterSet(charactersIn: "-"))
    }

    private func bumpUpdated(url: URL) {
        // Lightweight: rewrite frontmatter `updated:` line
        guard var content = try? String(contentsOf: url) else { return }
        let now = ISO8601.now()
        if let range = content.range(of: "updated: [^\n]+", options: .regularExpression) {
            content.replaceSubrange(range, with: "updated: \(now)")
            try? content.write(to: url, atomically: true, encoding: .utf8)
        }
    }
}
