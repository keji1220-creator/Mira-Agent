import SwiftUI
import AppKit

/// AppKit-backed TextEditor with proper IME-safe placeholder handling
/// and forced serif font. SwiftUI's TextEditor leaks ZStack placeholder
/// during IME composition (Pinyin candidates), so we use NSTextView directly.
struct SerifTextEditor: NSViewRepresentable {
    @Binding var text: String
    let placeholder: String
    var fontSize: CGFloat = 19
    var minHeight: CGFloat = 110

    func makeCoordinator() -> Coordinator {
        Coordinator(self)
    }

    func makeNSView(context: Context) -> NSScrollView {
        let scroll = NSTextView.scrollableTextView()
        scroll.borderType = .noBorder
        scroll.hasVerticalScroller = false
        scroll.drawsBackground = false

        let textView = scroll.documentView as! NSTextView
        textView.delegate = context.coordinator
        textView.isRichText = false
        textView.allowsUndo = true
        textView.drawsBackground = false
        textView.backgroundColor = .clear
        textView.font = NSFont(name: "New York", size: fontSize)
            ?? NSFont(name: "Times New Roman", size: fontSize)
            ?? NSFont.systemFont(ofSize: fontSize)
        textView.textContainerInset = NSSize(width: 12, height: 12)
        textView.textContainer?.lineFragmentPadding = 0
        textView.textColor = NSColor.labelColor
        textView.insertionPointColor = NSColor.labelColor
        textView.string = text
        context.coordinator.textView = textView
        context.coordinator.applyPlaceholderIfNeeded()
        return scroll
    }

    func updateNSView(_ nsView: NSScrollView, context: Context) {
        let textView = nsView.documentView as! NSTextView
        if textView.string != text {
            textView.string = text
        }
        context.coordinator.parent = self
        context.coordinator.applyPlaceholderIfNeeded()
    }

    final class Coordinator: NSObject, NSTextViewDelegate {
        var parent: SerifTextEditor
        weak var textView: NSTextView?
        private var placeholderLayer: CATextLayer?

        init(_ parent: SerifTextEditor) {
            self.parent = parent
        }

        func textDidChange(_ notification: Notification) {
            guard let tv = notification.object as? NSTextView else { return }
            // Wait until IME marked text is committed before propagating —
            // when there's a marked range, .string still contains the
            // composing text but we DO want to hide the placeholder.
            DispatchQueue.main.async {
                self.parent.text = tv.string
                self.applyPlaceholderIfNeeded()
            }
        }

        /// Use NSTextView's marked text + actual string to decide whether
        /// to show placeholder. Marked text (during IME composition) is
        /// part of the visible content, so placeholder should hide.
        func applyPlaceholderIfNeeded() {
            guard let tv = textView else { return }
            let hasComposingText = (tv.markedRange().length > 0)
            let isEmpty = tv.string.isEmpty && !hasComposingText

            if isEmpty {
                showPlaceholder(in: tv)
            } else {
                hidePlaceholder()
            }
        }

        private func showPlaceholder(in tv: NSTextView) {
            if placeholderLayer != nil { return }
            tv.wantsLayer = true
            let layer = CATextLayer()
            layer.string = parent.placeholder
            layer.foregroundColor = NSColor.tertiaryLabelColor.cgColor
            let font = NSFont(name: "New York Italic", size: parent.fontSize - 1)
                ?? NSFontManager.shared.font(withFamily: "New York", traits: .italicFontMask, weight: 5, size: parent.fontSize - 1)
                ?? NSFont(name: "Times New Roman Italic", size: parent.fontSize - 1)
                ?? NSFont.systemFont(ofSize: parent.fontSize - 1)
            layer.font = font
            layer.fontSize = font.pointSize
            layer.contentsScale = NSScreen.main?.backingScaleFactor ?? 2
            layer.isWrapped = true
            layer.alignmentMode = .left
            layer.frame = CGRect(x: 12, y: 12, width: tv.bounds.width - 24, height: tv.bounds.height - 24)
            tv.layer?.addSublayer(layer)
            placeholderLayer = layer
        }

        private func hidePlaceholder() {
            placeholderLayer?.removeFromSuperlayer()
            placeholderLayer = nil
        }
    }
}
