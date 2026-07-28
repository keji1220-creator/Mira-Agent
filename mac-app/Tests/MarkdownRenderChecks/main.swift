import Foundation

var failures: [String] = []
var passed = 0

func check(_ condition: @autoclosure () -> Bool, _ name: String, _ msg: String) {
    if condition() {
        passed += 1
        print("  PASS  \(name)")
    } else {
        failures.append("\(name): \(msg)")
        print("  FAIL  \(name) - \(msg)")
    }
}

print("==> MarkdownRenderChecks")
print("")

let sample = """
# 标题

这是一段 **重要** 内容，带 `inline code` 和 [链接](https://example.com)。

![截图](https://example.com/screen.png)

- 第一项
- 第二项有 *斜体*

> 引用内容

```swift
let answer = 42
print(answer)
```

---
"""

let doc = ChatMarkdownParser.parse(sample)

check(
    doc.blocks.contains(.heading(level: 1, text: "标题")),
    "parses-heading",
    "Markdown parser should produce a heading block"
)
check(
    doc.blocks.contains(.image(alt: "截图", source: "https://example.com/screen.png")),
    "parses-markdown-image",
    "Markdown parser should produce an image block for safe markdown image syntax"
)
check(
    doc.blocks.contains { block in
        if case .paragraph(let runs) = block {
            return runs.contains(.bold("重要")) &&
                runs.contains(.code("inline code")) &&
                runs.contains(.link(text: "链接", url: "https://example.com"))
        }
        return false
    },
    "parses-inline-runs",
    "Paragraph should parse bold, inline code, and link runs"
)
check(
    doc.blocks.contains(.list(ordered: false, items: [
        [.text("第一项")],
        [.text("第二项有 "), .italic("斜体")],
    ])),
    "parses-unordered-list",
    "Markdown parser should group adjacent bullet lines into one list block"
)
check(
    doc.blocks.contains(.quote([.text("引用内容")])),
    "parses-blockquote",
    "Markdown parser should produce blockquote blocks"
)
check(
    doc.blocks.contains(.codeBlock(language: "swift", code: "let answer = 42\nprint(answer)")),
    "parses-fenced-code",
    "Markdown parser should preserve fenced code content and language"
)
check(
    doc.blocks.contains(.divider),
    "parses-divider",
    "Markdown parser should parse horizontal rules"
)

let tableMarkdown = """
| 工具 | 状态 |
| --- | --- |
| web_search | ready |
| image_generate | missing |
"""
let tableDoc = ChatMarkdownParser.parse(tableMarkdown)
check(
    tableDoc.blocks.contains(.table(
        headers: ["工具", "状态"],
        rows: [
            ["web_search", "ready"],
            ["image_generate", "missing"],
        ]
    )),
    "parses-pipe-table",
    "Markdown parser should produce a table block for GitHub-style pipe tables"
)

let cachedA = ChatMarkdownRenderCache.document(for: sample)
let cachedB = ChatMarkdownRenderCache.document(for: sample)
check(
    cachedA === cachedB,
    "cache-reuses-document-box",
    "Finished non-streaming turns should reuse cached parsed markdown by content hash"
)

let streaming = ChatMarkdownRenderModel.make(text: sample, isStreaming: true)
let finished = ChatMarkdownRenderModel.make(text: sample, isStreaming: false)
check(
    streaming.kind == .plainText && finished.kind == .markdown,
    "streaming-uses-plain-finished-uses-markdown",
    "Streaming turns should avoid markdown parsing while finished turns use cached markdown"
)

let unclosedBold = ChatMarkdownParser.parse("使用 **kwargs 和 2 * 3")
check(
    unclosedBold.blocks.contains { block in
        guard case .paragraph(let runs) = block else { return false }
        return runs == [.text("使用 **kwargs 和 2 * 3")]
    },
    "unclosed-markdown-markers-fall-back-to-text",
    "Unclosed bold or lonely star markers should stay literal instead of swallowing text or creating empty italic runs"
)

let unsafeLink = ChatMarkdownParser.parse("[bad](javascript:alert(1)) and [file](file:///tmp/secret)")
check(
    unsafeLink.blocks.contains { block in
        guard case .paragraph(let runs) = block else { return false }
        return runs == [.text("[bad](javascript:alert(1)) and [file](file:///tmp/secret)")]
    },
    "unsafe-link-schemes-stay-literal",
    "Unsafe markdown link schemes should render as literal text instead of becoming clickable"
)

let safeLink = ChatMarkdownParser.parse("[官网](https://example.com/path?q=1)")
check(
    safeLink.blocks.contains { block in
        guard case .paragraph(let runs) = block else { return false }
        return runs == [.link(text: "官网", url: "https://example.com/path?q=1")]
    },
    "safe-http-links-parse",
    "HTTP(S) markdown links should remain link runs so the renderer can make them clickable"
)

let imageMarkdown = ChatMarkdownParser.parse("![布偶猫](/tmp/ragdoll.png)\n\n![远程图](https://example.com/ragdoll.png)")
check(
    imageMarkdown.blocks.contains(.image(alt: "布偶猫", source: "/tmp/ragdoll.png")) &&
        imageMarkdown.blocks.contains(.image(alt: "远程图", source: "https://example.com/ragdoll.png")),
    "markdown-images-parse-as-image-blocks",
    "Markdown image syntax should render as image blocks instead of plain links or text"
)

let unsafeImage = ChatMarkdownParser.parse("![bad](javascript:alert(1))")
check(
    unsafeImage.blocks.contains { block in
        guard case .paragraph(let runs) = block else { return false }
        return runs == [.text("![bad](javascript:alert(1))")]
    },
    "unsafe-image-schemes-stay-literal",
    "Unsafe markdown image schemes should stay literal instead of becoming image blocks"
)

let denseInline = (0..<6_000)
    .map { "`token\($0)`" }
    .joined(separator: " ")
let denseStart = DispatchTime.now().uptimeNanoseconds
let denseDoc = ChatMarkdownParser.parse(denseInline)
let denseElapsedMs = Double(DispatchTime.now().uptimeNanoseconds - denseStart) / 1_000_000.0
let denseCodeRuns = denseDoc.blocks.reduce(0) { count, block in
    guard case .paragraph(let runs) = block else { return count }
    return count + runs.filter {
        if case .code = $0 { return true }
        return false
    }.count
}
check(
    denseCodeRuns == 6_000 && denseElapsedMs < 750,
    "parses-dense-inline-markdown-linearly",
    "Dense inline code should parse without a first-render stall; got \(denseCodeRuns) code runs in \(denseElapsedMs)ms"
)

print("")
if failures.isEmpty {
    print("==> PASS (\(passed) assertions)")
    exit(0)
} else {
    print("==> FAIL (\(failures.count) failures / \(passed) passed)")
    for failure in failures {
        print("  - \(failure)")
    }
    exit(1)
}
