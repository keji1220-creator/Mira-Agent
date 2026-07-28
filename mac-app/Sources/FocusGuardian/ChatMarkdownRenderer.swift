import SwiftUI
import AppKit

private enum ChatMarkdownStyle {
    static let ink = Color.primary
    static let inkSecondary = Color.secondary
    static let inkTertiary = Color.secondary.opacity(0.72)
    static let hairline = Color.secondary.opacity(0.18)
    static let surfaceHover = Color.secondary.opacity(0.08)

    static func body() -> Font { .system(size: 15, weight: .regular) }
    static func bodyEmphasis() -> Font { .system(size: 15, weight: .semibold) }
    static func title() -> Font { .system(size: 15, weight: .semibold) }
    static func tiny() -> Font { .system(size: 12, weight: .regular) }
}

enum ChatMarkdownInline: Equatable {
    case text(String)
    case bold(String)
    case italic(String)
    case code(String)
    case link(text: String, url: String)
}

enum ChatMarkdownBlock: Equatable {
    case heading(level: Int, text: String)
    case paragraph([ChatMarkdownInline])
    case image(alt: String, source: String)
    case table(headers: [String], rows: [[String]])
    case list(ordered: Bool, items: [[ChatMarkdownInline]])
    case quote([ChatMarkdownInline])
    case codeBlock(language: String?, code: String)
    case divider
}

struct ChatMarkdownDocument: Equatable {
    let blocks: [ChatMarkdownBlock]
}

enum ChatMarkdownRenderKind: Equatable {
    case plainText
    case markdown
}

enum ChatMarkdownSafeLink {
    static func url(from raw: String) -> URL? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              let components = URLComponents(string: trimmed),
              let scheme = components.scheme?.lowercased(),
              ["http", "https"].contains(scheme),
              components.host?.isEmpty == false,
              let url = components.url else {
            return nil
        }
        return url
    }
}

final class ChatMarkdownDocumentBox {
    let document: ChatMarkdownDocument

    init(document: ChatMarkdownDocument) {
        self.document = document
    }
}

enum ChatMarkdownRenderCache {
    private static let cache = NSCache<NSString, ChatMarkdownDocumentBox>()

    static func document(for text: String) -> ChatMarkdownDocumentBox {
        let key = NSString(string: text)
        if let cached = cache.object(forKey: key) {
            return cached
        }
        let box = ChatMarkdownDocumentBox(document: ChatMarkdownParser.parse(text))
        cache.setObject(box, forKey: key)
        return box
    }
}

struct ChatMarkdownRenderModel {
    let kind: ChatMarkdownRenderKind
    let text: String
    let documentBox: ChatMarkdownDocumentBox?

    static func make(text: String, isStreaming: Bool) -> ChatMarkdownRenderModel {
        if isStreaming {
            return ChatMarkdownRenderModel(kind: .plainText, text: text, documentBox: nil)
        }
        return ChatMarkdownRenderModel(
            kind: .markdown,
            text: text,
            documentBox: ChatMarkdownRenderCache.document(for: text)
        )
    }
}

enum ChatMarkdownParser {
    static func parse(_ raw: String) -> ChatMarkdownDocument {
        let normalized = raw.replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
        let lines = normalized.components(separatedBy: "\n")
        var blocks: [ChatMarkdownBlock] = []
        var i = 0

        while i < lines.count {
            let line = lines[i]
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.isEmpty {
                i += 1
                continue
            }
            if isFenceStart(trimmed) {
                let fence = fenceLanguage(trimmed)
                var codeLines: [String] = []
                i += 1
                while i < lines.count {
                    let current = lines[i]
                    if current.trimmingCharacters(in: .whitespaces).hasPrefix("```") {
                        i += 1
                        break
                    }
                    codeLines.append(current)
                    i += 1
                }
                blocks.append(.codeBlock(language: fence, code: codeLines.joined(separator: "\n")))
                continue
            }
            if isDivider(trimmed) {
                blocks.append(.divider)
                i += 1
                continue
            }
            if let heading = headingBlock(trimmed) {
                blocks.append(heading)
                i += 1
                continue
            }
            if let image = imageBlock(trimmed) {
                blocks.append(image)
                i += 1
                continue
            }
            if let table = tableBlock(lines: lines, index: i) {
                blocks.append(table.block)
                i = table.nextIndex
                continue
            }
            if let item = listItem(line) {
                let ordered = item.ordered
                var items: [[ChatMarkdownInline]] = [parseInline(item.text)]
                i += 1
                while i < lines.count, let next = listItem(lines[i]), next.ordered == ordered {
                    items.append(parseInline(next.text))
                    i += 1
                }
                blocks.append(.list(ordered: ordered, items: items))
                continue
            }
            if trimmed.hasPrefix(">") {
                var quoteLines: [String] = []
                while i < lines.count {
                    let quote = lines[i].trimmingCharacters(in: .whitespaces)
                    guard quote.hasPrefix(">") else { break }
                    let body = String(quote.dropFirst())
                        .trimmingCharacters(in: .whitespaces)
                    quoteLines.append(body)
                    i += 1
                }
                blocks.append(.quote(parseInline(quoteLines.joined(separator: "\n"))))
                continue
            }

            var paragraphLines: [String] = [line.trimmingCharacters(in: .whitespaces)]
            i += 1
            while i < lines.count {
                let next = lines[i]
                let nextTrimmed = next.trimmingCharacters(in: .whitespaces)
                if nextTrimmed.isEmpty
                    || isFenceStart(nextTrimmed)
                    || isDivider(nextTrimmed)
                    || headingBlock(nextTrimmed) != nil
                    || imageBlock(nextTrimmed) != nil
                    || tableBlock(lines: lines, index: i) != nil
                    || listItem(next) != nil
                    || nextTrimmed.hasPrefix(">") {
                    break
                }
                paragraphLines.append(nextTrimmed)
                i += 1
            }
            blocks.append(.paragraph(parseInline(paragraphLines.joined(separator: "\n"))))
        }

        return ChatMarkdownDocument(blocks: blocks)
    }

    private static func fenceLanguage(_ trimmed: String) -> String? {
        let language = String(trimmed.dropFirst(3))
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return language.isEmpty ? nil : language
    }

    private static func isFenceStart(_ trimmed: String) -> Bool {
        trimmed.hasPrefix("```")
    }

    private static func isDivider(_ trimmed: String) -> Bool {
        guard trimmed.count >= 3 else { return false }
        let chars = Set(trimmed)
        return chars.count == 1 && (chars.contains("-") || chars.contains("*") || chars.contains("_"))
    }

    private static func headingBlock(_ trimmed: String) -> ChatMarkdownBlock? {
        var level = 0
        for char in trimmed {
            if char == "#" {
                level += 1
            } else {
                break
            }
        }
        guard level >= 1, level <= 6 else { return nil }
        let rest = trimmed.dropFirst(level)
        guard rest.first == " " else { return nil }
        let text = String(rest).trimmingCharacters(in: .whitespaces)
        return text.isEmpty ? nil : .heading(level: level, text: text)
    }

    private static func imageBlock(_ trimmed: String) -> ChatMarkdownBlock? {
        guard trimmed.hasPrefix("!["),
              let closeBracket = trimmed.firstIndex(of: "]") else {
            return nil
        }
        let afterBracket = trimmed.index(after: closeBracket)
        guard afterBracket < trimmed.endIndex,
              trimmed[afterBracket] == "(",
              trimmed.last == ")" else {
            return nil
        }
        let altStart = trimmed.index(trimmed.startIndex, offsetBy: 2)
        let alt = String(trimmed[altStart..<closeBracket])
        let sourceStart = trimmed.index(after: afterBracket)
        let sourceEnd = trimmed.index(before: trimmed.endIndex)
        let source = String(trimmed[sourceStart..<sourceEnd])
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard ChatMarkdownImageSource.resolved(from: source) != nil else {
            return nil
        }
        return .image(alt: alt, source: source)
    }

    private static func tableBlock(
        lines: [String],
        index: Int
    ) -> (block: ChatMarkdownBlock, nextIndex: Int)? {
        guard index + 1 < lines.count else { return nil }
        let headerCells = splitTableRow(lines[index])
        let delimiterCells = splitTableRow(lines[index + 1])
        guard headerCells.count >= 2,
              delimiterCells.count == headerCells.count,
              delimiterCells.allSatisfy(isTableDelimiterCell) else {
            return nil
        }

        var rows: [[String]] = []
        var i = index + 2
        while i < lines.count {
            let cells = splitTableRow(lines[i])
            guard cells.count >= 2 else { break }
            rows.append(normalizeTableRow(cells, columnCount: headerCells.count))
            i += 1
        }
        guard !rows.isEmpty else { return nil }
        return (.table(headers: headerCells, rows: rows), i)
    }

    private static func splitTableRow(_ line: String) -> [String] {
        var text = line.trimmingCharacters(in: .whitespaces)
        guard text.contains("|") else { return [] }
        if text.hasPrefix("|") {
            text.removeFirst()
        }
        if text.hasSuffix("|") {
            text.removeLast()
        }
        return text
            .split(separator: "|", omittingEmptySubsequences: false)
            .map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }
    }

    private static func isTableDelimiterCell(_ cell: String) -> Bool {
        let trimmed = cell.trimmingCharacters(in: .whitespaces)
        guard trimmed.count >= 3 else { return false }
        let core = trimmed.trimmingCharacters(in: CharacterSet(charactersIn: ":"))
        return core.count >= 3 && core.allSatisfy { $0 == "-" }
    }

    private static func normalizeTableRow(_ cells: [String], columnCount: Int) -> [String] {
        if cells.count == columnCount { return cells }
        if cells.count > columnCount { return Array(cells.prefix(columnCount)) }
        return cells + Array(repeating: "", count: columnCount - cells.count)
    }

    private static func listItem(_ line: String) -> (ordered: Bool, text: String)? {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        for marker in ["- ", "* ", "+ "] where trimmed.hasPrefix(marker) {
            return (false, String(trimmed.dropFirst(marker.count)))
        }
        var digitCount = 0
        for char in trimmed {
            if char.isNumber {
                digitCount += 1
            } else {
                break
            }
        }
        guard digitCount > 0, trimmed.count > digitCount + 1 else { return nil }
        let markerIndex = trimmed.index(trimmed.startIndex, offsetBy: digitCount)
        let marker = trimmed[markerIndex]
        guard marker == "." || marker == ")" else { return nil }
        let afterMarker = trimmed.index(after: markerIndex)
        guard trimmed.indices.contains(afterMarker), trimmed[afterMarker] == " " else { return nil }
        return (true, String(trimmed[trimmed.index(after: afterMarker)...]))
    }

    private static func parseInline(_ raw: String) -> [ChatMarkdownInline] {
        var runs: [ChatMarkdownInline] = []
        let chars = Array(raw)
        var textBuffer = ""
        var i = 0

        func appendText(_ text: String) {
            guard !text.isEmpty else { return }
            if case .text(let previous) = runs.last {
                runs.removeLast()
                runs.append(.text(previous + text))
            } else {
                runs.append(.text(text))
            }
        }

        func flushText() {
            appendText(textBuffer)
            textBuffer = ""
        }

        func sliceString(_ range: Range<Int>) -> String {
            String(chars[range])
        }

        func findChar(_ target: Character, from start: Int) -> Int? {
            guard start < chars.count else { return nil }
            var j = start
            while j < chars.count {
                if chars[j] == target {
                    return j
                }
                j += 1
            }
            return nil
        }

        func findDoubleAsterisk(from start: Int) -> Int? {
            guard start + 1 < chars.count else { return nil }
            var j = start
            while j + 1 < chars.count {
                if chars[j] == "*", chars[j + 1] == "*" {
                    return j
                }
                j += 1
            }
            return nil
        }

        while i < chars.count {
            if chars[i] == "`",
               let end = findChar("`", from: i + 1) {
                flushText()
                runs.append(.code(sliceString((i + 1)..<end)))
                i = end + 1
                continue
            }
            if chars[i] == "*",
               i + 1 < chars.count,
               chars[i + 1] == "*",
               let end = findDoubleAsterisk(from: i + 2) {
                guard end > i + 2 else {
                    textBuffer.append(chars[i])
                    i += 1
                    continue
                }
                flushText()
                runs.append(.bold(sliceString((i + 2)..<end)))
                i = end + 2
                continue
            }
            if chars[i] == "*",
               (i == 0 || chars[i - 1] != "*"),
               i + 1 < chars.count,
               chars[i + 1] != "*",
               let end = findChar("*", from: i + 1),
               end > i + 1 {
                flushText()
                runs.append(.italic(sliceString((i + 1)..<end)))
                i = end + 1
                continue
            }
            if chars[i] == "[",
               let closeBracket = findChar("]", from: i + 1),
               closeBracket + 1 < chars.count,
               chars[closeBracket + 1] == "(",
               let closeParen = findChar(")", from: closeBracket + 2) {
                let text = sliceString((i + 1)..<closeBracket)
                let url = sliceString((closeBracket + 2)..<closeParen)
                if !text.isEmpty, ChatMarkdownSafeLink.url(from: url) != nil {
                    flushText()
                    runs.append(.link(text: text, url: url))
                    i = closeParen + 1
                    continue
                }
                textBuffer += sliceString(i..<(closeParen + 1))
                i = closeParen + 1
                continue
            }

            textBuffer.append(chars[i])
            i += 1
        }

        flushText()
        return runs.isEmpty ? [.text(raw)] : runs
    }
}

struct ChatMarkdownDocumentView: View {
    let document: ChatMarkdownDocument
    let foreground: Color
    let alignment: TextAlignment

    private var hAlignment: HorizontalAlignment {
        alignment == .trailing ? .trailing : .leading
    }

    var body: some View {
        VStack(alignment: hAlignment, spacing: 12) {
            ForEach(Array(document.blocks.enumerated()), id: \.offset) { _, block in
                blockView(block)
            }
        }
        .foregroundStyle(foreground)
        .multilineTextAlignment(alignment)
        .textSelection(.enabled)
        .fixedSize(horizontal: false, vertical: true)
    }

    @ViewBuilder
    private func blockView(_ block: ChatMarkdownBlock) -> some View {
        switch block {
        case .heading(let level, let text):
            Text(text)
                .font(headingFont(level))
                .fontWeight(.semibold)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: frameAlignment)
        case .paragraph(let runs):
            selectableInlineText(runs)
                .font(ChatMarkdownStyle.body())
                .lineSpacing(6)
                .frame(maxWidth: .infinity, alignment: frameAlignment)
        case .image(let alt, let source):
            ChatMarkdownImageView(alt: alt, source: source)
                .frame(maxWidth: .infinity, alignment: frameAlignment)
        case .table(let headers, let rows):
            ChatMarkdownTableView(headers: headers, rows: rows)
                .frame(maxWidth: .infinity, alignment: frameAlignment)
        case .list(let ordered, let items):
            VStack(alignment: hAlignment, spacing: 7) {
                ForEach(Array(items.enumerated()), id: \.offset) { index, runs in
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text(ordered ? "\(index + 1)." : "•")
                            .font(ChatMarkdownStyle.body())
                            .foregroundStyle(ChatMarkdownStyle.inkTertiary)
                            .frame(width: ordered ? 24 : 14, alignment: .trailing)
                        selectableInlineText(runs)
                            .font(ChatMarkdownStyle.body())
                            .lineSpacing(6)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
        case .quote(let runs):
            HStack(alignment: .top, spacing: 10) {
                Rectangle()
                    .fill(ChatMarkdownStyle.hairline)
                    .frame(width: 2)
                selectableInlineText(runs)
                    .font(ChatMarkdownStyle.body())
                    .foregroundStyle(ChatMarkdownStyle.inkSecondary)
                    .lineSpacing(6)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        case .codeBlock(let language, let code):
            ChatMarkdownCodeBlockView(language: language, code: code)
        case .divider:
            Rectangle()
                .fill(ChatMarkdownStyle.hairline)
                .frame(height: 0.5)
                .padding(.vertical, 2)
        }
    }

    private var frameAlignment: Alignment {
        alignment == .trailing ? .trailing : .leading
    }

    private func headingFont(_ level: Int) -> Font {
        ChatMarkdownStyle.title()
    }

    private func inlineText(_ runs: [ChatMarkdownInline]) -> Text {
        runs.reduce(Text("")) { partial, run in
            partial + inlineRun(run)
        }
    }

    private func selectableInlineText(_ runs: [ChatMarkdownInline]) -> some View {
        SelectableMarkdownText(
            attributedString: attributedInlineText(runs),
            alignment: alignment == .trailing ? .right : .left,
            lineSpacing: 6
        )
    }

    private func inlineRun(_ run: ChatMarkdownInline) -> Text {
        switch run {
        case .text(let text):
            return Text(text)
        case .bold(let text):
            return Text(text).bold()
        case .italic(let text):
            return Text(text).italic()
        case .code(let text):
            return Text(text).font(.system(.body, design: .monospaced))
        case .link(let text, let url):
            if let safeURL = ChatMarkdownSafeLink.url(from: url) {
                var attributed = AttributedString(text)
                attributed.link = safeURL
                return Text(attributed).underline()
            }
            return Text(text)
        }
    }

    private func attributedInlineText(_ runs: [ChatMarkdownInline]) -> NSAttributedString {
        let output = NSMutableAttributedString()
        for run in runs {
            output.append(attributedInlineRun(run))
        }
        return output
    }

    private func attributedInlineRun(_ run: ChatMarkdownInline) -> NSAttributedString {
        let bodyFont = NSFont.systemFont(ofSize: 15, weight: .regular)
        let attrs: [NSAttributedString.Key: Any]
        let string: String

        switch run {
        case .text(let text):
            string = text
            attrs = [
                .font: bodyFont,
                .foregroundColor: NSColor.labelColor,
            ]
        case .bold(let text):
            string = text
            attrs = [
                .font: NSFont.systemFont(ofSize: 15, weight: .semibold),
                .foregroundColor: NSColor.labelColor,
            ]
        case .italic(let text):
            string = text
            let italic = NSFontManager.shared.convert(bodyFont, toHaveTrait: .italicFontMask)
            attrs = [
                .font: italic,
                .foregroundColor: NSColor.labelColor,
            ]
        case .code(let text):
            string = text
            attrs = [
                .font: NSFont.monospacedSystemFont(ofSize: 14, weight: .regular),
                .foregroundColor: NSColor.labelColor,
            ]
        case .link(let text, let url):
            string = text
            var linkAttrs: [NSAttributedString.Key: Any] = [
                .font: bodyFont,
                .foregroundColor: NSColor.labelColor,
                .underlineStyle: NSUnderlineStyle.single.rawValue,
            ]
            if let safeURL = ChatMarkdownSafeLink.url(from: url) {
                linkAttrs[.link] = safeURL
            }
            attrs = linkAttrs
        }
        return NSAttributedString(string: string, attributes: attrs)
    }
}

enum ChatMarkdownImageSource {
    static func resolved(from raw: String) -> URL? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        if let remote = ChatMarkdownSafeLink.url(from: trimmed) {
            return remote
        }
        if trimmed.hasPrefix("file://"),
           let url = URL(string: trimmed),
           url.isFileURL {
            return url
        }
        if trimmed.hasPrefix("/") || trimmed.hasPrefix("~/") {
            let path = NSString(string: trimmed).expandingTildeInPath
            return URL(fileURLWithPath: path)
        }
        return nil
    }
}

private struct SelectableMarkdownText: NSViewRepresentable {
    let attributedString: NSAttributedString
    let alignment: NSTextAlignment
    let lineSpacing: CGFloat

    func makeNSView(context: Context) -> NSTextField {
        let label = NSTextField(labelWithAttributedString: renderedString())
        label.isSelectable = true
        label.isEditable = false
        label.isBordered = false
        label.drawsBackground = false
        label.allowsEditingTextAttributes = true
        label.maximumNumberOfLines = 0
        label.lineBreakMode = .byWordWrapping
        label.cell?.wraps = true
        label.cell?.isScrollable = false
        label.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        label.setContentHuggingPriority(.defaultLow, for: .horizontal)
        return label
    }

    func updateNSView(_ nsView: NSTextField, context: Context) {
        nsView.attributedStringValue = renderedString()
        nsView.alignment = alignment
    }

    private func renderedString() -> NSAttributedString {
        let mutable = NSMutableAttributedString(attributedString: attributedString)
        let paragraph = NSMutableParagraphStyle()
        paragraph.alignment = alignment
        paragraph.lineSpacing = lineSpacing
        let range = NSRange(location: 0, length: mutable.length)
        if range.length > 0 {
            mutable.addAttribute(.paragraphStyle, value: paragraph, range: range)
        }
        return mutable
    }
}

private struct ChatMarkdownImageView: View {
    let alt: String
    let source: String

    var body: some View {
        if let url = ChatMarkdownImageSource.resolved(from: source) {
            Button {
                NSWorkspace.shared.open(url)
            } label: {
                if url.isFileURL {
                    localImage(url)
                } else {
                    remoteImage(url)
                }
            }
            .buttonStyle(.plain)
            .help("打开图片")
        } else {
            fallbackLabel
        }
    }

    @ViewBuilder
    private func localImage(_ url: URL) -> some View {
        if let image = NSImage(contentsOf: url) {
            Image(nsImage: image)
                .resizable()
                .scaledToFit()
                .frame(maxHeight: 260)
                .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
        } else {
            fallbackLabel
        }
    }

    private func remoteImage(_ url: URL) -> some View {
        AsyncImage(url: url) { phase in
            switch phase {
            case .empty:
                fallbackLabel
            case .success(let image):
                image
                    .resizable()
                    .scaledToFit()
                    .frame(maxHeight: 260)
                    .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
            case .failure:
                fallbackLabel
            @unknown default:
                fallbackLabel
            }
        }
    }

    private var fallbackLabel: some View {
        Text(alt.isEmpty ? source : alt)
            .font(ChatMarkdownStyle.tiny())
            .foregroundStyle(ChatMarkdownStyle.inkTertiary)
            .lineLimit(2)
    }
}

private struct ChatMarkdownTableView: View {
    let headers: [String]
    let rows: [[String]]

    var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            VStack(alignment: .leading, spacing: 0) {
                tableRow(headers, isHeader: true)
                Rectangle()
                    .fill(ChatMarkdownStyle.hairline)
                    .frame(height: 0.5)
                ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                    tableRow(row, isHeader: false)
                    Rectangle()
                        .fill(ChatMarkdownStyle.hairline.opacity(0.7))
                        .frame(height: 0.5)
                }
            }
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(ChatMarkdownStyle.surfaceHover.opacity(0.45))
            )
            .overlay(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .strokeBorder(ChatMarkdownStyle.hairline, lineWidth: 0.5)
            )
        }
    }

    private func tableRow(_ cells: [String], isHeader: Bool) -> some View {
        HStack(alignment: .top, spacing: 0) {
            ForEach(Array(cells.enumerated()), id: \.offset) { _, cell in
                Text(cell.isEmpty ? " " : cell)
                    .font(isHeader ? ChatMarkdownStyle.bodyEmphasis() : ChatMarkdownStyle.body())
                    .foregroundStyle(isHeader ? ChatMarkdownStyle.ink : ChatMarkdownStyle.inkSecondary)
                    .lineSpacing(4)
                    .textSelection(.enabled)
                    .frame(minWidth: 108, maxWidth: 220, alignment: .leading)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 8)
            }
        }
    }
}

private struct ChatMarkdownCodeBlockView: View {
    let language: String?
    let code: String

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let language, !language.isEmpty {
                Text(language)
                    .font(ChatMarkdownStyle.tiny())
                    .foregroundStyle(ChatMarkdownStyle.inkTertiary)
            }
            Text(code)
                .font(.system(size: 13, weight: .regular, design: .monospaced))
                .foregroundStyle(ChatMarkdownStyle.ink)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(12)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(ChatMarkdownStyle.surfaceHover)
                .overlay(
                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                        .strokeBorder(ChatMarkdownStyle.hairline, lineWidth: 0.5)
                )
        )
    }
}
