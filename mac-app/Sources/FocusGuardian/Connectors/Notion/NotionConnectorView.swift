import SwiftUI

// =============================================================================
// NotionConnectorView — Settings 面板里的 Notion 卡片 UI。
//
// 当前连接流程:
//
//   1. 用户打开 Settings → 看 "Notion" 卡片
//   2. 卡片显示当前状态 (未安装 / 未连接 / 已连接 + workspace 名)
//   3. 未连接 → 用户点 "连接 Notion" → mac-app spawn `ntn login` → 跳浏览器
//   4. login 成功 → 卡片显示 "已连接 (workspace=XXX, user=YYY)"
//
// 设计依据:
//
//   - 跟 Obsidian / MacosPim 的 Settings 卡片 visually 对齐 — Theme.* 颜色,
//     圆角 8, padding 14。但 layout 上偏向 ObsidianVaultPickerView 的 "single
//     status + 一两个 action button" 模式 (Obsidian 是 list, 我们是 single
//     connector — 不一样)。
//
//   - 状态颜色:
//       灰   .notInstalled / .needsLogin
//       橙   .loggingIn (in-flight)
//       绿   .connected
//       红   .error
//
//   - "连接 Notion" / "断开" 按钮根据状态显示 (不要堆 6 个按钮让用户选):
//       .notInstalled  → 显示 "安装指南" (展开 box 给 install 命令)
//       .needsLogin    → "连接 Notion" 按钮
//       .loggingIn     → "取消" + progress text "请在浏览器处理 Notion 登录..."
//       .connected     → "断开" 按钮
//       .error         → "重试" 按钮 + 错误文案
//
//   - Onboarding 文案故意短 — 把详细 install / share 说明留给 Settings
//     "查看文档" 链接 (点开打开 the public README and architecture overview)。
// =============================================================================

struct NotionConnectorView: View {
    @StateObject private var flow: NotionConnectFlow

    /// 默认构造 — MainActor only。SwiftUI 自身保证 View 在 MainActor 上创建,
    /// 这里显式标注 helps Swift 5.9 actor isolation 推断 (NotionConnectFlow.init
    /// 是 @MainActor)。
    @MainActor
    init() {
        _flow = StateObject(wrappedValue: NotionConnectFlow())
    }

    /// 单测 / SwiftUI preview 注入路径: caller 显式传一个 flow instance。
    @MainActor
    init(flow: NotionConnectFlow) {
        _flow = StateObject(wrappedValue: flow)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                Text("Notion")
                    .font(.system(size: 16, weight: .semibold))
                Text("通过 Notion 官方 CLI 连接你的 workspace — 点 ‘连接 Notion’ 跳浏览器完成登录。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            cardBody
        }
        .padding(16)
        .background(Color.gray.opacity(0.05))
        .cornerRadius(12)
        .onAppear {
            Task { await flow.refresh() }
        }
    }

    @ViewBuilder
    private var cardBody: some View {
        VStack(alignment: .leading, spacing: 10) {
            statusRow
            actionRow
        }
    }

    @ViewBuilder
    private var statusRow: some View {
        HStack(alignment: .center, spacing: 10) {
            Circle()
                .fill(statusColor)
                .frame(width: 8, height: 8)
            Text(flow.status.displayLabel)
                .font(.system(size: 13))
                .foregroundStyle(.primary)
                .lineLimit(2)
            Spacer()
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .background(Color.white.opacity(0.5))
        .cornerRadius(8)
    }

    @ViewBuilder
    private var actionRow: some View {
        HStack(spacing: 12) {
            switch flow.status {
            case .notInstalled:
                installGuide
            case .needsLogin:
                Button("连接 Notion") {
                    Task { await flow.connect() }
                }
                .buttonStyle(.borderedProminent)
            case .loggingIn:
                ProgressView()
                    .controlSize(.small)
                Text("请在浏览器处理 Notion 登录...")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Spacer()
                Button("取消") {
                    flow.cancelLogin()
                }
                .buttonStyle(.bordered)
            case .connected(let ws, let user):
                VStack(alignment: .leading, spacing: 2) {
                    Text("workspace: \(ws)")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    Text("user: \(user)")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button("断开") {
                    Task { await flow.disconnect() }
                }
                .buttonStyle(.bordered)
                .foregroundStyle(.red)
            case .error(let msg):
                Text(msg)
                    .font(.caption)
                    .foregroundStyle(.red)
                    .lineLimit(3)
                Spacer()
                Button("重试") {
                    Task { await flow.refresh() }
                }
                .buttonStyle(.bordered)
            }
        }
        .padding(.horizontal, 4)
    }

    @ViewBuilder
    private var installGuide: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("Notion CLI (ntn) 未安装。在终端运行:")
                .font(.caption)
                .foregroundStyle(.secondary)
            Text("curl -fsSL https://ntn.dev | bash")
                .font(.system(size: 11, design: .monospaced))
                .padding(6)
                .background(Color.black.opacity(0.05))
                .cornerRadius(4)
                .textSelection(.enabled)
            Text("安装完成后点下方 ‘重新检测’。")
                .font(.caption2)
                .foregroundStyle(.secondary)
            Button("重新检测") {
                Task { await flow.refresh() }
            }
            .buttonStyle(.bordered)
            .padding(.top, 4)
        }
    }

    private var statusColor: Color {
        switch flow.status {
        case .notInstalled, .needsLogin: return .gray
        case .loggingIn: return .orange
        case .connected: return .green
        case .error: return .red
        }
    }
}
