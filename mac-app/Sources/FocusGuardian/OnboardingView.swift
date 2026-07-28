import SwiftUI
import AppKit

/// Paper-white onboarding. No jitter (window size fixed at the AppDelegate
/// level), no big colorful icons, no system blue. Each step renders inside
/// the same canvas.
struct OnboardingView: View {
    @ObservedObject var state: OnboardingState

    var body: some View {
        ZStack {
            Theme.canvas.ignoresSafeArea()

            VStack(spacing: 0) {
                // Top: brand + step indicator
                topBar

                // Body: step content. Animate between steps.
                ZStack {
                    stepBody
                        .transition(.asymmetric(
                            insertion: .opacity.combined(with: .move(edge: .trailing)),
                            removal: .opacity.combined(with: .move(edge: .leading))
                        ))
                        .id(state.step)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .padding(.horizontal, 56)
                .padding(.top, 32)
                .padding(.bottom, 24)
                .animation(.easeInOut(duration: 0.28), value: state.step)

                footer
            }
        }
    }

    // MARK: - Top bar

    private var topBar: some View {
        VStack(spacing: 12) {
            HStack(spacing: 8) {
                appMark
                Text("Mira")
                    .font(Theme.bodyEmphasis())
                    .foregroundStyle(Theme.ink)
                    .lineLimit(1)
                    .fixedSize()
                Spacer(minLength: 12)
                Text("\(state.step.rawValue + 1) / \(OnboardingStep.total)")
                    .font(Theme.mono(11))
                    .foregroundStyle(Theme.inkTertiary)
                    .fixedSize()
            }
            .padding(.horizontal, 28)
            .padding(.top, 28)

            HStack(spacing: 5) {
                ForEach(0..<OnboardingStep.total, id: \.self) { i in
                    Circle()
                        .fill(i <= state.step.rawValue ? Theme.ink : Theme.hairline)
                        .frame(width: 5, height: 5)
                }
                Spacer()
            }
            .padding(.horizontal, 28)
        }
    }

    private var appMark: some View {
        Group {
            if let icon = NSImage(named: "AppIcon") ?? NSApplication.shared.applicationIconImage {
                Image(nsImage: icon)
                    .resizable()
                    .scaledToFit()
            } else {
                RoundedRectangle(cornerRadius: 6, style: .continuous)
                    .fill(Theme.ink)
            }
        }
        .frame(width: 24, height: 24)
        .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
    }

    // MARK: - Step body dispatch

    @ViewBuilder
    private var stepBody: some View {
        switch state.step {
        case .welcome: welcomeStep
        case .identity: identityStep
        case .permissions: contextPermissionsStep
        }
    }

    // MARK: - Steps

    private var welcomeStep: some View {
        VStack(alignment: .leading, spacing: 0) {
            Spacer()
            VStack(alignment: .leading, spacing: 18) {
                Text("欢迎来到 Mira。")
                    .font(.system(size: 26, weight: .semibold))
                    .foregroundStyle(Theme.ink)
                    .lineSpacing(6)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: 560, alignment: .leading)

                Text("Mira 是一位全天候的私人助理：你可以主动问它问题，它也会在被授权的数据源里安静整理上下文，主动发现值得推进的工作。")
                    .font(.system(size: 15))
                    .foregroundStyle(Theme.inkSecondary)
                    .lineSpacing(6)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: 540, alignment: .leading)
            }

            Spacer().frame(height: 32)
            Rectangle().fill(Theme.hairline).frame(height: 0.5)
                .frame(maxWidth: 540, alignment: .leading)
            Spacer().frame(height: 24)

            VStack(alignment: .leading, spacing: 14) {
                bullet("告诉 Mira 怎么称呼你，以及你的工作角色")
                bullet("按需开启屏幕、日历、提醒事项和其他连接器")
                bullet("所有权限都由 macOS 控制，可随时在系统设置里撤销")
            }
            Spacer()
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
    }

    private var identityStep: some View {
        VStack(alignment: .leading, spacing: 24) {
            Spacer().frame(height: 4)
            Text("Mira 怎么称呼你")
                .font(Theme.display())
                .foregroundStyle(Theme.ink)
            Text("让 Mira 更自然地称呼你、理解你的工作角色和当下责任。")
                .font(.system(size: 14))
                .foregroundStyle(Theme.inkSecondary)
                .lineSpacing(6)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: 500, alignment: .leading)

            VStack(alignment: .leading, spacing: 14) {
                inputField(
                    title: "怎么称呼你",
                    placeholder: "",
                    text: $state.displayName
                )
                inputField(
                    title: "Mira 应该如何理解你的角色",
                    placeholder: "",
                    text: $state.roleContext
                )
            }
            .frame(maxWidth: 520, alignment: .leading)
            Spacer()
        }
    }

    private var contextPermissionsStep: some View {
        VStack(alignment: .leading, spacing: 22) {
            Spacer().frame(height: 4)
            Text("授权 Mira 可用的上下文")
                .font(Theme.display())
                .foregroundStyle(Theme.ink)

            ConnectorsPermissionSection(onboarding: state, includeMicrophone: false)
                .frame(maxWidth: 620, alignment: .leading)

            Spacer()
        }
    }

    private var sourcesStep: some View {
        VStack(alignment: .leading, spacing: 28) {
            Spacer().frame(height: 4)
            stepHeader("Mira 的上下文从哪里来", "来源")
            VStack(alignment: .leading, spacing: 22) {
                howItem("01", "明确授权的系统权限", "屏幕、麦克风、输入监控、日历、提醒事项等都由你逐项开启；不开也不会阻断基础聊天。")
                howItem("02", "你连接的数据源", "飞书、Mac PIM 和之后的连接器会标明来源和状态；不可用的数据源会清楚说明原因。")
                howItem("03", "你主动给出的请求", "在聊天里输入，或用全局语音带着当前屏幕截图唤醒 Mira，让它基于真实上下文回答。")
            }
            Spacer()
        }
    }

    private var notificationsStep: some View {
        permissionStep(
            title: "通知",
            why: "用于显示语音唤醒、后台任务、权限失败和连接器异常。Mira 不会把通知当成新的待办真相源；它只是让需要你看见的状态不丢失。",
            granted: state.notificationsGranted,
            primary: state.notificationsGranted ? "已开启" : "请求通知权限",
            primaryAction: { state.requestNotifications { _ in } }
        )
    }

    private var accessibilityStep: some View {
        permissionStep(
            title: "辅助功能",
            why: "用于系统快捷键、前台窗口状态和少量本地诊断。Mira 的主上下文仍以截图附件和显式消息为准，不把 AX/OCR 文本塞进语音唤醒 prompt。",
            granted: state.accessibilityGranted,
            primary: state.accessibilityGranted ? "已开启" : "打开系统设置",
            primaryAction: { Permissions.openAccessibilityPane() },
            secondary: state.accessibilityGranted ? nil : "重新检查",
            secondaryAction: { state.refreshPermissionStatus() },
            footnote: state.accessibilityGranted ? nil : "如果系统设置里已勾选但这里仍未识别：把那一条删掉，重新添加这个 .app，再回来点「重新检查」。"
        )
    }

    private var screenRecordingStep: some View {
        permissionStep(
            title: "屏幕录制",
            why: "用于全局语音唤醒的当前截图、screen summary 和调试诊断。它不是连续录像；图片只在你触发语音唤醒或后台 summary 按配置运行时交给当前 provider 解析，trace 只记录文件路径和校验值。",
            granted: state.screenRecordingGranted,
            primary: state.screenRecordingGranted ? "已开启" : "请求权限",
            primaryAction: {
                Permissions.requestScreenRecording()
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                    state.refreshScreenRecordingDeep()
                }
            },
            secondary: state.screenRecordingGranted ? nil : "重新检查",
            // Deep recheck — user just came back from System Settings.
            // Will trigger one prompt if still not granted (single, on-demand).
            secondaryAction: { state.refreshScreenRecordingDeep() }
        )
    }

    private var sensorsStep: some View {
        multiPermissionStep(
            kicker: "传感器",
            title: "更多观察通道",
            why: "这些权限让 Mira 理解更完整的本地环境。不开也不影响基础聊天；开启后，memory 和连接器状态会更准确。",
            rows: [
                .init(name: "输入监控",
                      desc: "击键节奏 + 鼠标活动；以及「按住右 ⌘」的 push-to-talk 触发。绝不记录键值。",
                      granted: state.inputMonitoringGranted,
                      onAction: { state.requestInputMonitoring() },
                      required: true),
                .init(name: "摄像头",
                      desc: "可选的在场状态信号；基础聊天不依赖它。",
                      granted: state.cameraGranted,
                      onAction: { state.requestCamera() },
                      required: false),
                .init(name: "日历",
                      desc: "知道你现在在哪个会议 / 时间块里，避免误判「漂走」。",
                      granted: state.calendarGranted,
                      onAction: { state.requestCalendar() },
                      required: false),
                .init(name: "提醒事项",
                      desc: "读取未完成提醒事项，让 agent 理解今天的待办和截止时间。",
                      granted: state.remindersGranted,
                      onAction: { state.requestReminders() },
                      required: false),
                .init(name: "位置",
                      desc: "仅读取当前 Wi-Fi 名，区分「在公司 / 在家 / 在咖啡馆」。不获取经纬度。",
                      granted: state.locationGranted,
                      onAction: { state.requestLocation() },
                      required: false),
            ]
        )
    }

    private var voiceStep: some View {
        VStack(alignment: .leading, spacing: 22) {
            Spacer().frame(height: 4)
            stepHeader("按一下右 ⌘ 说话", "对它说话")
            Text("把鼠标停在屏幕某处，**按一下** 右 ⌘ 开始录音；说完 **再按一下** 右 ⌘ 提交。屏幕底部会出现录音条。提交时，Mira 会把转写文本和当前屏幕截图一起交给本地运行时。")
                .font(.system(size: 14))
                .foregroundStyle(Theme.inkSecondary)
                .lineSpacing(6)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: 500, alignment: .leading)

            // macOS 26+ requires Dictation to be ON for on-device speech
            // recognition. We can't detect the toggle ourselves; surface a
            // proactive "open Settings" affordance.
            HStack(alignment: .top, spacing: 10) {
                Image(systemName: "exclamationmark.circle")
                    .font(.system(size: 12))
                    .foregroundStyle(Theme.borderline)
                    .padding(.top, 1)
                VStack(alignment: .leading, spacing: 5) {
                    Text("一次性前置：开启系统「听写」")
                        .font(Theme.bodyEmphasis())
                        .foregroundStyle(Theme.ink)
                    Text("macOS 要求系统级听写打开后，本机语音识别才能工作（与 Siri 无关，关掉 Siri 也行）。系统设置 › 键盘 › 听写。")
                        .font(Theme.caption())
                        .foregroundStyle(Theme.inkSecondary)
                        .lineSpacing(3)
                        .fixedSize(horizontal: false, vertical: true)
                    Button(action: { Permissions.openDictationPane() }) {
                        HStack(spacing: 5) {
                            Image(systemName: "arrow.up.right.square")
                            Text("打开听写设置")
                        }
                        .font(Theme.caption())
                        .foregroundStyle(Color.white)
                        .padding(.horizontal, 12)
                        .padding(.vertical, 6)
                        .background(
                            RoundedRectangle(cornerRadius: 6)
                                .fill(Theme.ink)
                        )
                    }
                    .buttonStyle(.plain)
                    .padding(.top, 2)
                }
                Spacer()
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 12)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(Theme.borderline.opacity(0.10))
                    .overlay(
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .strokeBorder(Theme.borderline.opacity(0.3), lineWidth: 0.5)
                    )
            )

            // Visual demo of the hotkey
            HStack(spacing: 14) {
                kbdKey("⌘", subtitle: "按一下：开始")
                Text("→")
                    .font(.system(size: 16))
                    .foregroundStyle(Theme.inkTertiary)
                    .padding(.bottom, 14)
                Text("说话")
                    .font(Theme.body())
                    .foregroundStyle(Theme.inkSecondary)
                    .padding(.bottom, 14)
                Text("→")
                    .font(.system(size: 16))
                    .foregroundStyle(Theme.inkTertiary)
                    .padding(.bottom, 14)
                kbdKey("⌘", subtitle: "再按一下：提交")
                Spacer()
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 12)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(Theme.canvas)
                    .overlay(
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .strokeBorder(Theme.hairline, lineWidth: 0.5)
                    )
            )

            VStack(spacing: 10) {
                permSubRowView(.init(
                    name: "麦克风",
                    desc: "用于把你说的话转成一次 Agent 请求；失败时会在界面显示明确错误。",
                    granted: state.microphoneGranted,
                    onAction: { state.requestMicrophone() },
                    required: true
                ))
                permSubRowView(.init(
                    name: "语音识别",
                    desc: "把你说的话转成文字。强制本机识别。",
                    granted: state.speechRecognitionGranted,
                    onAction: { state.requestSpeechRecognition() },
                    required: true
                ))
            }

            fallbackHint

            Spacer()
        }
    }

    private func kbdKey(_ glyph: String, subtitle: String? = nil) -> some View {
        VStack(spacing: 4) {
            Text(glyph)
                .font(.system(size: 22, weight: .medium))
                .foregroundStyle(Theme.ink)
                .frame(width: 38, height: 38)
                .background(
                    RoundedRectangle(cornerRadius: 7, style: .continuous)
                        .fill(Theme.panel)
                        .overlay(
                            RoundedRectangle(cornerRadius: 7, style: .continuous)
                                .strokeBorder(Theme.hairline, lineWidth: 0.5)
                        )
                        .shadow(color: Color.black.opacity(0.06), radius: 1, x: 0, y: 1)
                )
            if let s = subtitle {
                Text(s)
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkTertiary)
            }
        }
    }

    // MARK: - Footer

    private var footer: some View {
        HStack(spacing: 12) {
            if state.step != .welcome {
                Button(action: { state.back() }) {
                    Text("返回")
                        .font(Theme.body())
                        .foregroundStyle(Theme.inkSecondary)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 8)
                }
                .buttonStyle(.plain)
            }
            Spacer()
            primaryButton
        }
        .padding(.horizontal, 28)
        .padding(.vertical, 18)
        .overlay(alignment: .top) {
            Rectangle().fill(Theme.hairline).frame(height: 0.5)
        }
    }

    private var primaryButton: some View {
        let label: String = {
            switch state.step {
            case .welcome: return "开始"
            case .identity: return "继续"
            case .permissions: return "开始使用"
            }
        }()
        return Button(action: {
            if state.step == .permissions { state.finish() }
            else { state.advance() }
        }) {
            HStack(spacing: 6) {
                Text(label)
                Image(systemName: "arrow.right")
                    .font(.system(size: 11, weight: .semibold))
            }
            .font(Theme.bodyEmphasis())
            .foregroundStyle(Color.white)
            .padding(.horizontal, 18)
            .padding(.vertical, 9)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(Theme.ink)
            )
        }
        .buttonStyle(.plain)
        .keyboardShortcut(.return, modifiers: [])
        .disabled(!state.canAdvance)
        .opacity(state.canAdvance ? 1.0 : 0.42)
    }

    // MARK: - Reusable

    private func stepHeader(_ title: String, _ subtitle: String) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(subtitle)
                .sectionLabel()
            Text(title)
                .font(Theme.display())
                .foregroundStyle(Theme.ink)
        }
    }

    private func inputField(title: String, placeholder: String, text: Binding<String>) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title)
                .font(Theme.caption())
                .foregroundStyle(Theme.inkSecondary)
            PasteFriendlyTextField(text: text, placeholder: placeholder)
                .frame(height: 22)
                .padding(.horizontal, 14)
                .padding(.vertical, 11)
                .background(
                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                        .fill(Theme.panel)
                        .overlay(
                            RoundedRectangle(cornerRadius: 8, style: .continuous)
                                .strokeBorder(Theme.hairline, lineWidth: 0.5)
                        )
                )
        }
    }

    private func bullet(_ text: String) -> some View {
        HStack(alignment: .top, spacing: 12) {
            Circle()
                .fill(Theme.ink)
                .frame(width: 4, height: 4)
                .padding(.top, 8)
            Text(text)
                .font(Theme.body())
                .foregroundStyle(Theme.ink)
            Spacer()
        }
    }

    private func howItem(_ num: String, _ title: String, _ desc: String) -> some View {
        HStack(alignment: .top, spacing: 18) {
            Text(num)
                .font(Theme.mono(13))
                .foregroundStyle(Theme.inkTertiary)
                .frame(width: 22, alignment: .leading)
            VStack(alignment: .leading, spacing: 5) {
                Text(title)
                    .font(Theme.bodyEmphasis())
                    .foregroundStyle(Theme.ink)
                Text(desc)
                    .font(Theme.body())
                    .foregroundStyle(Theme.inkSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .lineSpacing(4)
            }
            Spacer()
        }
    }

    @ViewBuilder
    private func permissionStep(
        title: String,
        why: String,
        granted: Bool,
        primary: String,
        primaryAction: @escaping () -> Void,
        secondary: String? = nil,
        secondaryAction: (() -> Void)? = nil,
        footnote: String? = nil
    ) -> some View {
        VStack(alignment: .leading, spacing: 22) {
            Spacer().frame(height: 4)
            HStack(spacing: 10) {
                Circle()
                    .fill(granted ? Theme.onTrack : Theme.borderline)
                    .frame(width: 6, height: 6)
                Text(granted ? "已开启" : "未开启")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkSecondary)
            }
            Text(title)
                .font(Theme.display())
                .foregroundStyle(Theme.ink)
            Text(why)
                .font(.system(size: 14))
                .foregroundStyle(Theme.inkSecondary)
                .lineSpacing(6)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: 460, alignment: .leading)

            HStack(spacing: 10) {
                Button(action: primaryAction) {
                    Text(primary)
                        .font(Theme.bodyEmphasis())
                        .foregroundStyle(granted ? Theme.inkSecondary : Color.white)
                        .padding(.horizontal, 16)
                        .padding(.vertical, 8)
                        .background(
                            RoundedRectangle(cornerRadius: 7, style: .continuous)
                                .fill(granted ? Theme.surfaceHover : Theme.ink)
                        )
                }
                .buttonStyle(.plain)
                .disabled(granted)

                if let secondary, let secondaryAction {
                    Button(action: secondaryAction) {
                        Text(secondary)
                            .font(Theme.body())
                            .foregroundStyle(Theme.inkSecondary)
                            .padding(.horizontal, 14)
                            .padding(.vertical, 8)
                            .overlay(
                                RoundedRectangle(cornerRadius: 7, style: .continuous)
                                    .strokeBorder(Theme.hairline, lineWidth: 1)
                            )
                    }
                    .buttonStyle(.plain)
                }
            }

            if let footnote {
                Text(footnote)
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkTertiary)
                    .lineSpacing(4)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: 460, alignment: .leading)
                    .padding(.top, 4)
            }

            Spacer()
        }
    }

    /// Row inside `multiPermissionStep` — describes one permission with its
    /// own action button.
    struct PermSubRow {
        let name: String
        let desc: String
        let granted: Bool
        let onAction: () -> Void
        /// `false` = optional (gray dot when missing). Just visual.
        let required: Bool
    }

    @ViewBuilder
    private func multiPermissionStep(
        kicker: String,
        title: String,
        why: String,
        rows: [PermSubRow]
    ) -> some View {
        VStack(alignment: .leading, spacing: 22) {
            Spacer().frame(height: 4)
            stepHeader(title, kicker)
            Text(why)
                .font(.system(size: 14))
                .foregroundStyle(Theme.inkSecondary)
                .lineSpacing(6)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: 500, alignment: .leading)

            VStack(spacing: 10) {
                ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                    permSubRowView(row)
                }
            }

            // Fallback hint: if user opens System Settings and Mira
            // isn't in the list, they need to drag the .app into the list.
            // macOS only auto-registers an app once the relevant API has been
            // called at least once in this session — for some perms (e.g.
            // Input Monitoring) the binary location must also be referenced.
            fallbackHint

            Spacer()
        }
    }

    private var fallbackHint: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: "info.circle")
                .font(.system(size: 11))
                .foregroundStyle(Theme.inkTertiary)
                .padding(.top, 1)
            VStack(alignment: .leading, spacing: 6) {
                Text("没看到 Mira 在列表里？")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkSecondary)
                Text("点开下面这个按钮，会在 Finder 里高亮 Mira app。把它拖到「输入监控」/「摄像头」等系统设置面板的列表里，再勾上即可。")
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkTertiary)
                    .lineSpacing(3)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: 460, alignment: .leading)
                Button(action: { Permissions.revealAppInFinder() }) {
                    HStack(spacing: 5) {
                        Image(systemName: "folder")
                        Text("在 Finder 中显示")
                    }
                    .font(Theme.tiny())
                    .foregroundStyle(Theme.inkSecondary)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 5)
                    .overlay(
                        RoundedRectangle(cornerRadius: 5, style: .continuous)
                            .strokeBorder(Theme.hairline, lineWidth: 0.5)
                    )
                }
                .buttonStyle(.plain)
                .padding(.top, 2)
            }
            Spacer()
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .background(
            RoundedRectangle(cornerRadius: 7, style: .continuous)
                .fill(Theme.surfaceHover)
        )
    }

    private func permSubRowView(_ row: PermSubRow) -> some View {
        let dotColor: Color = row.granted
            ? Theme.onTrack
            : (row.required ? Theme.borderline : Theme.inkQuat)
        return HStack(alignment: .top, spacing: 12) {
            Circle().fill(dotColor)
                .frame(width: 6, height: 6)
                .padding(.top, 7)
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 8) {
                    Text(row.name)
                        .font(Theme.bodyEmphasis())
                        .foregroundStyle(Theme.ink)
                    if !row.required {
                        Text("可选")
                            .font(Theme.tiny())
                            .foregroundStyle(Theme.inkTertiary)
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(
                                RoundedRectangle(cornerRadius: 4)
                                    .fill(Theme.surfaceHover)
                            )
                    }
                }
                Text(row.desc)
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkSecondary)
                    .lineSpacing(4)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: 460, alignment: .leading)
            }
            Spacer(minLength: 12)
            if row.granted {
                Text("已开启")
                    .font(Theme.caption())
                    .foregroundStyle(Theme.inkSecondary)
                    .padding(.top, 4)
            } else {
                Button(action: row.onAction) {
                    Text("开启")
                        .font(Theme.caption())
                        .foregroundStyle(Color.white)
                        .padding(.horizontal, 12)
                        .padding(.vertical, 6)
                        .background(
                            RoundedRectangle(cornerRadius: 6)
                                .fill(Theme.ink)
                        )
                }
                .buttonStyle(.plain)
                .padding(.top, 2)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(Theme.panel)
                .overlay(
                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                        .strokeBorder(Theme.hairline, lineWidth: 0.5)
                )
        )
    }

    private func permissionRow(_ name: String, granted: Bool, optional: Bool = false) -> some View {
        HStack(spacing: 10) {
            Circle()
                .fill(granted ? Theme.onTrack : (optional ? Theme.inkQuat : Theme.borderline))
                .frame(width: 6, height: 6)
            Text(name)
                .font(Theme.body())
                .foregroundStyle(Theme.ink)
            Spacer()
            Text(granted ? "已开启" : (optional ? "已跳过" : "未开启"))
                .font(Theme.caption())
                .foregroundStyle(Theme.inkSecondary)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .background(
            RoundedRectangle(cornerRadius: 7, style: .continuous)
                .fill(Theme.panel)
                .overlay(
                    RoundedRectangle(cornerRadius: 7, style: .continuous)
                        .strokeBorder(Theme.hairline, lineWidth: 0.5)
                )
        )
        .frame(maxWidth: 420, alignment: .leading)
    }
}

private struct PasteFriendlyTextField: NSViewRepresentable {
    @Binding var text: String
    let placeholder: String

    func makeCoordinator() -> Coordinator {
        Coordinator(text: $text)
    }

    func makeNSView(context: Context) -> NSTextField {
        let field = NSTextField()
        field.delegate = context.coordinator
        field.isBordered = false
        field.drawsBackground = false
        field.focusRingType = .none
        field.font = NSFont.systemFont(ofSize: 14)
        field.textColor = NSColor.labelColor
        field.placeholderString = placeholder
        field.lineBreakMode = .byTruncatingTail
        field.usesSingleLineMode = true
        field.cell?.wraps = false
        return field
    }

    func updateNSView(_ field: NSTextField, context: Context) {
        if field.stringValue != text {
            field.stringValue = text
        }
        field.placeholderString = placeholder
    }

    final class Coordinator: NSObject, NSTextFieldDelegate {
        @Binding var text: String

        init(text: Binding<String>) {
            _text = text
        }

        func controlTextDidChange(_ notification: Notification) {
            guard let field = notification.object as? NSTextField else { return }
            text = field.stringValue
        }
    }
}
