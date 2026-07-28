import Foundation

enum MiraOnboardingProfileStore {
    private static let startMarker = "<!-- mira:onboarding-profile:start -->"
    private static let endMarker = "<!-- mira:onboarding-profile:end -->"

    static func profileBlock(preferredName: String, profession: String, updatedAt: Date = Date()) -> String {
        let name = preferredName.trimmingCharacters(in: .whitespacesAndNewlines)
        let role = profession.trimmingCharacters(in: .whitespacesAndNewlines)
        var lines: [String] = [
            startMarker,
            "## Mira onboarding profile",
        ]
        if !name.isEmpty {
            lines.append("- Preferred name: \(escapeMarkdownValue(name))")
        }
        if !role.isEmpty {
            lines.append("- Profession / role: \(escapeMarkdownValue(role))")
        }
        lines.append("- Updated at: \(iso8601String(updatedAt))")
        lines.append(endMarker)
        return lines.joined(separator: "\n")
    }

    static func upsertProfileBlock(in existing: String, block: String) -> String {
        let trimmedBlock = block.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedBlock.isEmpty else { return existing }
        guard let startRange = existing.range(of: startMarker),
              let endRange = existing.range(of: endMarker, range: startRange.upperBound..<existing.endIndex)
        else {
            let prefix = existing.trimmingCharacters(in: .whitespacesAndNewlines)
            if prefix.isEmpty {
                return "# USER.md\n\n\(trimmedBlock)\n"
            }
            return "\(prefix)\n\n\(trimmedBlock)\n"
        }
        var result = existing
        result.replaceSubrange(startRange.lowerBound..<endRange.upperBound, with: trimmedBlock)
        return result.trimmingCharacters(in: .whitespacesAndNewlines) + "\n"
    }

    @discardableResult
    static func writeProfile(
        preferredName: String,
        profession: String,
        memoryDir: URL = ConfigLoader.memoryDir,
        updatedAt: Date = Date()
    ) -> Bool {
        let name = preferredName.trimmingCharacters(in: .whitespacesAndNewlines)
        let role = profession.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty || !role.isEmpty else { return true }

        let userURL = memoryDir.appendingPathComponent("USER.md")
        do {
            try FileManager.default.createDirectory(
                at: memoryDir,
                withIntermediateDirectories: true
            )
            let existing = (try? String(contentsOf: userURL, encoding: .utf8)) ?? ""
            let block = profileBlock(preferredName: name, profession: role, updatedAt: updatedAt)
            let next = upsertProfileBlock(in: existing, block: block)
            try next.write(to: userURL, atomically: true, encoding: .utf8)
            return true
        } catch {
            NSLog("[FG.OnboardingProfile] failed to write USER.md profile: %@", error.localizedDescription)
            return false
        }
    }

    private static func escapeMarkdownValue(_ value: String) -> String {
        value.replacingOccurrences(of: "\n", with: " ")
            .replacingOccurrences(of: "\r", with: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private static func iso8601String(_ date: Date) -> String {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter.string(from: date)
    }
}
