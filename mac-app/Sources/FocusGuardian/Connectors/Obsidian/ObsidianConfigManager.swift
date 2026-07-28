import Foundation

// =============================================================================
// ObsidianConfigManager — 读 ~/.focusguardian/config.json::connectors.obsidian
// 把 vault 配置解析成 mac-app 端 Swift struct.
//
// 读侧只读, 不写; 写入由 ObsidianVaultPickerView 通过 ConfigManager.shared.set
// 走原子 + 校验路径 (那是 mac-app 一贯的 read-modify-write 习惯).
// =============================================================================

struct ObsidianVault: Equatable, Hashable {
    /// 唯一 id (e.g. "work" / "personal"). emitter 发 envelope 时这个值
    /// 会进 payload.vault_id; daemon 端 ObsidianResult.vault_id 拿同一个 id 找回。
    let id: String
    /// 展开 ~ 后的绝对路径。
    let path: String
    /// 给用户看的 display name。
    let name: String

    /// FileManager 视角下目录存不存在。Settings UI / emitter 用来给 user
    /// 反馈"路径配了但目录消失了" (vault 被移走 / 没挂载 ...).
    var existsOnDisk: Bool {
        var isDir: ObjCBool = false
        let exists = FileManager.default.fileExists(atPath: path, isDirectory: &isDir)
        return exists && isDir.boolValue
    }
}

enum ObsidianConfigManager {

    /// 读 config.json → 解析 vault 列表. 没配置 / 解析失败 → 返回 []。
    /// 同步调用 (config.json 几 KB, 没 IO 瓶颈)。
    static func loadVaults() -> [ObsidianVault] {
        let snap = ConfigManager.shared.snapshot()
        guard let connectors = snap["connectors"] as? [String: Any],
              let obs = connectors["obsidian"] as? [String: Any],
              let arr = obs["vaults"] as? [[String: Any]] else {
            return []
        }
        var out: [ObsidianVault] = []
        for item in arr {
            guard let id = (item["id"] as? String)?.trimmingCharacters(in: .whitespaces), !id.isEmpty,
                  let rawPath = (item["path"] as? String)?.trimmingCharacters(in: .whitespaces), !rawPath.isEmpty
            else { continue }
            let name = (item["name"] as? String)?.trimmingCharacters(in: .whitespaces) ?? id
            // 展开 ~ + 环境变量
            let expanded = NSString(string: rawPath).expandingTildeInPath
            // 解析 .. / symlink — 用 URL.resolvingSymlinksInPath
            let resolved = URL(fileURLWithPath: expanded).resolvingSymlinksInPath().path
            out.append(ObsidianVault(id: id, path: resolved, name: name.isEmpty ? id : name))
        }
        return out
    }

    /// 把 vault 列表写回 config.json. 走 ConfigManager.set 做原子写 + malformed
    /// 防护。返回 false 表示 config.json 损坏拒写 (mac-app UI 应 surface
    /// 一个错误 toast)。
    @discardableResult
    static func saveVaults(_ vaults: [ObsidianVault]) -> Bool {
        let arr: [[String: Any]] = vaults.map { v in
            [
                "id": v.id,
                "name": v.name,
                "path": v.path,
            ]
        }
        return ConfigManager.shared.set("connectors.obsidian.vaults", arr)
    }
}
