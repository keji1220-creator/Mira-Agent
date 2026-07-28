import SwiftUI
import AppKit

enum MiraComposerStyle: Equatable {
    case floating
    case docked
}

struct MiraComposerBar: View {
    @Binding var text: String
    let placeholder: String
    var notice: String? = nil
    var isBusy: Bool = false
    var canSubmit: Bool = false
    var plusEnabled: Bool = true
    var voiceEnabled: Bool = true
    var showsVoiceButton: Bool = true
    var plusHelp: String = "添加"
    var voiceHelp: String = "语音"
    var style: MiraComposerStyle = .floating
    var onPlus: () -> Void
    var onVoice: () -> Void
    var onSubmit: () -> Void
    var onStop: (() -> Void)? = nil

    @State private var textViewHasVisibleContent = false
    private var composerInputHeight: CGFloat { style == .docked ? 40 : 42 }
    private var composerToolbarHeight: CGFloat { 30 }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let notice, !notice.isEmpty {
                Text(notice)
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkTertiary)
                    .padding(.horizontal, 18)
            }

            VStack(alignment: .leading, spacing: 10) {
                ZStack(alignment: .topLeading) {
                    if text.isEmpty && !textViewHasVisibleContent {
                        Text(placeholder)
                            .font(.system(size: 14, weight: .regular))
                            .foregroundStyle(Theme.inkTertiary)
                            .frame(maxWidth: .infinity, alignment: .topLeading)
                            .allowsHitTesting(false)
                    }

                    MiraComposerTextView(
                        text: $text,
                        hasVisibleContent: $textViewHasVisibleContent,
                        canSubmit: canSubmit,
                        isBusy: isBusy,
                        onSubmit: onSubmit,
                        onStop: { onStop?() }
                    )
                    .frame(height: composerInputHeight)
                }
                .frame(height: composerInputHeight)
                .frame(maxWidth: .infinity, alignment: .leading)

                HStack(alignment: .center, spacing: 8) {
                    iconButton("plus", help: plusHelp, isEnabled: plusEnabled, action: onPlus)

                    if showsVoiceButton {
                        iconButton("waveform", help: voiceHelp, isEnabled: voiceEnabled, action: onVoice)
                    }

                    Spacer(minLength: 12)

                    Button(action: {
                        if isBusy {
                            onStop?()
                        } else if canSubmit {
                            onSubmit()
                        }
                    }) {
                        Image(systemName: isBusy ? "stop.fill" : "arrow.up")
                            .font(.system(size: 16, weight: .semibold))
                            .foregroundStyle(canSubmit || isBusy ? Theme.panel : Theme.inkQuat)
                            .frame(width: 30, height: 30)
                            .background(
                                Circle()
                                    .fill(canSubmit || isBusy ? Theme.ink : Theme.surfaceHover)
                            )
                            .contentShape(Circle())
                    }
                    .buttonStyle(.plain)
                    .disabled(!canSubmit && !isBusy)
                    .help(isBusy ? "停止" : "发送")
                }
                .frame(height: composerToolbarHeight)
            }
            .padding(.horizontal, 16)
            .padding(.top, style == .docked ? 13 : 15)
            .padding(.bottom, style == .docked ? 11 : 12)
            .background(
                RoundedRectangle(cornerRadius: Theme.radiusComposer, style: .continuous)
                    .fill(Theme.field)
                    .shadow(
                        color: .black.opacity(style == .docked ? 0.018 : 0.045),
                        radius: style == .docked ? 5 : 12,
                        y: style == .docked ? 1 : 4
                    )
                    .overlay(
                        RoundedRectangle(cornerRadius: Theme.radiusComposer, style: .continuous)
                            .strokeBorder(Theme.elevatedBorder.opacity(0.78), lineWidth: 0.8)
                    )
            )
        }
        .frame(maxWidth: 820)
        .frame(maxWidth: .infinity, alignment: .center)
    }

    private func iconButton(
        _ systemImage: String,
        help: String,
        isEnabled: Bool = true,
        action: @escaping () -> Void
    ) -> some View {
        ComposerIconButton(
            systemImage: systemImage,
            help: help,
            height: composerToolbarHeight,
            isEnabled: isEnabled,
            action: action
        )
    }
}

private struct ComposerIconButton: View {
    let systemImage: String
    let help: String
    let height: CGFloat
    let isEnabled: Bool
    let action: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            Image(systemName: systemImage)
                .font(.system(size: 15, weight: .semibold))
                .foregroundStyle(isEnabled ? Theme.inkSecondary : Theme.inkQuat)
                .frame(width: 30, height: height)
                .background(
                    RoundedRectangle(cornerRadius: 7, style: .continuous)
                        .fill(hovering && isEnabled ? Theme.surfaceHover : .clear)
                )
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!isEnabled)
        .opacity(isEnabled ? 1 : 0.55)
        .help(help)
        .onHover { hovering = $0 }
    }
}

private final class MiraComposerNSTextView: NSTextView {
    override func performKeyEquivalent(with event: NSEvent) -> Bool {
        guard event.type == .keyDown else {
            return super.performKeyEquivalent(with: event)
        }
        let flags = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
        guard flags == .command || flags == [.command, .shift],
              let key = event.charactersIgnoringModifiers?.lowercased() else {
            return super.performKeyEquivalent(with: event)
        }
        switch key {
        case "v":
            return tryToPerform(#selector(NSText.paste(_:)), with: nil)
        case "c":
            return tryToPerform(#selector(NSText.copy(_:)), with: nil)
        case "x":
            return tryToPerform(#selector(NSText.cut(_:)), with: nil)
        case "a":
            return tryToPerform(#selector(NSText.selectAll(_:)), with: nil)
        default:
            return super.performKeyEquivalent(with: event)
        }
    }
}

private struct MiraComposerTextView: NSViewRepresentable {
    @Binding var text: String
    @Binding var hasVisibleContent: Bool
    let canSubmit: Bool
    let isBusy: Bool
    let onSubmit: () -> Void
    let onStop: () -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator(self)
    }

    func makeNSView(context: Context) -> NSScrollView {
        let scroll = NSScrollView()
        scroll.drawsBackground = false
        scroll.hasVerticalScroller = false
        scroll.hasHorizontalScroller = false
        scroll.borderType = .noBorder

        let storage = NSTextStorage()
        let layoutManager = NSLayoutManager()
        storage.addLayoutManager(layoutManager)
        let textContainer = NSTextContainer(
            containerSize: NSSize(width: 0, height: CGFloat.greatestFiniteMagnitude)
        )
        textContainer.widthTracksTextView = true
        textContainer.heightTracksTextView = false
        textContainer.lineFragmentPadding = 0
        layoutManager.addTextContainer(textContainer)

        let textView = MiraComposerNSTextView(frame: .zero, textContainer: textContainer)
        textView.delegate = context.coordinator
        textView.drawsBackground = false
        textView.isRichText = false
        textView.importsGraphics = false
        textView.isEditable = true
        textView.isSelectable = true
        textView.allowsUndo = true
        textView.font = NSFont.systemFont(ofSize: 14)
        textView.textColor = .labelColor
        textView.insertionPointColor = .labelColor
        textView.textContainerInset = NSSize(width: 0, height: 0)
        textView.textContainer?.lineFragmentPadding = 0
        textView.textContainer?.widthTracksTextView = true
        textView.textContainer?.heightTracksTextView = false
        textView.isHorizontallyResizable = false
        textView.isVerticallyResizable = true
        textView.minSize = NSSize(width: 0, height: 0)
        textView.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        textView.autoresizingMask = [.width]
        textView.string = text
        scroll.documentView = textView
        context.coordinator.updateVisibleContent(textView)
        return scroll
    }

    func updateNSView(_ scroll: NSScrollView, context: Context) {
        guard let textView = scroll.documentView as? NSTextView else { return }
        context.coordinator.parent = self
        let isComposingMarkedText = textView.markedRange().length > 0
        if !isComposingMarkedText && textView.string != text {
            textView.string = text
        }
        textView.font = NSFont.systemFont(ofSize: 14)
        textView.textColor = .labelColor
        context.coordinator.updateVisibleContent(textView)
    }

    final class Coordinator: NSObject, NSTextViewDelegate {
        var parent: MiraComposerTextView

        init(_ parent: MiraComposerTextView) {
            self.parent = parent
        }

        func textDidChange(_ notification: Notification) {
            guard let textView = notification.object as? NSTextView else { return }
            parent.text = textView.string
            updateVisibleContent(textView)
        }

        func textViewDidChangeSelection(_ notification: Notification) {
            guard let textView = notification.object as? NSTextView else { return }
            updateVisibleContent(textView)
        }

        func updateVisibleContent(_ textView: NSTextView) {
            let hasCommittedText = !textView.string.isEmpty
            let hasMarkedText = textView.markedRange().length > 0
            parent.hasVisibleContent = hasCommittedText || hasMarkedText
        }

        func textView(
            _ textView: NSTextView,
            doCommandBy commandSelector: Selector
        ) -> Bool {
            guard commandSelector == #selector(NSResponder.insertNewline(_:)) else {
                return false
            }
            if textView.markedRange().length > 0 {
                return false
            }

            let flags = (NSApp.currentEvent?.modifierFlags ?? [])
                .intersection(.deviceIndependentFlagsMask)
            if flags.contains(.shift) || flags.contains(.option) {
                return false
            }
            if parent.isBusy {
                parent.onStop()
                return true
            }
            guard parent.canSubmit else { return true }
            parent.onSubmit()
            return true
        }
    }
}
