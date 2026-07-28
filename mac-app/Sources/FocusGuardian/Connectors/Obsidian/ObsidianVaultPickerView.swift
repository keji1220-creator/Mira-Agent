import SwiftUI
import AppKit

// =============================================================================
// ObsidianVaultPickerView — settings UI 里的 obsidian vault 管理面板.
//
// 让 user:
//   - 看当前配置了哪些 vault (id / name / path / 目录是否存在)
//   - 加新 vault: 点 "Add Vault" 弹 NSOpenPanel 选目录, 自动赋 id (basename) + name
//   - 删 vault: 每行有 "Remove" 按钮
//
// 写完 config 后调 NotificationCenter.post(.fgObsidianVaultsChanged), AppDelegate
// 接到通知 → emitter.restart() 重起 FSEvents stream.
// =============================================================================

extension Notification.Name {
    /// 通知 AppDelegate (跟 emitter) vault config 变了, 该 restart 了。
    static let fgObsidianVaultsChanged = Notification.Name("FGObsidianVaultsChanged")
}

struct ObsidianVaultPickerView: View {
    @State private var vaults: [ObsidianVault] = []
    @State private var errorMessage: String? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("Obsidian Vaults")
                    .font(.system(size: 16, weight: .semibold))
                Spacer()
                Button(action: addVault) {
                    Label("添加 Vault", systemImage: "folder.badge.plus")
                }
                .buttonStyle(.borderedProminent)
            }

            if let err = errorMessage {
                Text(err)
                    .font(.caption)
                    .foregroundStyle(.red)
            }

            if vaults.isEmpty {
                Text("还没配置 vault。点上方按钮选一个 obsidian vault 目录开始。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .padding(.vertical, 8)
            } else {
                VStack(spacing: 8) {
                    ForEach(vaults, id: \.id) { v in
                        vaultRow(v)
                    }
                }
            }

            Text("Vault 配置变化会立即重启 FSEvents 监听 — 不需要重启 app.")
                .font(.caption2)
                .foregroundStyle(.secondary)
                .padding(.top, 4)
        }
        .padding(16)
        .background(Color.gray.opacity(0.05))
        .cornerRadius(12)
        .onAppear { reload() }
    }

    private func vaultRow(_ v: ObsidianVault) -> some View {
        HStack(spacing: 12) {
            Image(systemName: v.existsOnDisk ? "folder.fill" : "folder.badge.questionmark")
                .foregroundStyle(v.existsOnDisk ? .green : .orange)
                .font(.title3)
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 6) {
                    Text(v.name).font(.system(size: 13, weight: .medium))
                    Text("[\(v.id)]")
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(.secondary)
                }
                Text(v.path)
                    .font(.system(size: 11, design: .monospaced))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                if !v.existsOnDisk {
                    Text("目录不存在 — 外置盘没挂载或 vault 被移走。")
                        .font(.caption2)
                        .foregroundStyle(.orange)
                }
            }
            Spacer()
            Button("移除") {
                removeVault(v)
            }
            .buttonStyle(.borderless)
            .foregroundStyle(.red)
        }
        .padding(.vertical, 8)
        .padding(.horizontal, 12)
        .background(Color.white.opacity(0.5))
        .cornerRadius(8)
    }

    // MARK: - Actions

    private func reload() {
        vaults = ObsidianConfigManager.loadVaults()
        errorMessage = nil
    }

    private func addVault() {
        let panel = NSOpenPanel()
        panel.title = "选择 Obsidian Vault 目录"
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        panel.canCreateDirectories = false

        guard panel.runModal() == .OK, let url = panel.url else { return }
        let path = url.resolvingSymlinksInPath().path
        let basename = url.lastPathComponent

        // 避免重复添加同路径
        if vaults.contains(where: { $0.path == path }) {
            errorMessage = "这个 vault 已经在列表里了。"
            return
        }

        // 生成 id: 用 basename slugify; 冲突时加数字后缀
        let baseID = slugify(basename)
        var id = baseID
        var counter = 2
        while vaults.contains(where: { $0.id == id }) {
            id = "\(baseID)\(counter)"
            counter += 1
        }

        let new = ObsidianVault(id: id, path: path, name: basename)
        var updated = vaults
        updated.append(new)
        if ObsidianConfigManager.saveVaults(updated) {
            vaults = updated
            errorMessage = nil
            NotificationCenter.default.post(name: .fgObsidianVaultsChanged, object: nil)
        } else {
            errorMessage = "保存 config.json 失败 (可能 JSON 损坏)。请检查 ~/.focusguardian/config.json"
        }
    }

    private func removeVault(_ v: ObsidianVault) {
        let updated = vaults.filter { $0.id != v.id }
        if ObsidianConfigManager.saveVaults(updated) {
            vaults = updated
            errorMessage = nil
            NotificationCenter.default.post(name: .fgObsidianVaultsChanged, object: nil)
        } else {
            errorMessage = "保存 config.json 失败"
        }
    }

    private func slugify(_ s: String) -> String {
        let lower = s.lowercased()
        let allowed = Set("abcdefghijklmnopqrstuvwxyz0123456789-_")
        var out = ""
        for ch in lower {
            if allowed.contains(ch) {
                out.append(ch)
            } else if ch == " " || ch == "." || ch == "/" {
                out.append("-")
            }
            // 其它字符 (中文 / emoji / 标点) 直接跳过
        }
        // 多个连续 `-` 收成一个; 去掉首尾 `-`
        while out.contains("--") { out = out.replacingOccurrences(of: "--", with: "-") }
        out = out.trimmingCharacters(in: CharacterSet(charactersIn: "-_"))
        return out.isEmpty ? "vault" : out
    }
}
