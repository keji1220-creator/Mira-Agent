import Foundation

// =============================================================================
// NotionConnectFlow — 把 daemon 侧的 `ntn login` OAuth 流程嵌进 mac-app。
// 用户在 Settings 点“连接 Notion”后，mac-app 启动 `ntn login`，由浏览器
// 完成 OAuth，并由 ntn 管理凭据。
//
// 实现关键:
//
//   1. **PATH 解析** — `ntn` 通过 `curl -fsSL https://ntn.dev | bash` 或
//      `npm install -g @notionhq/cli` 装, binary 落 `~/.npm-global/bin/ntn`
//      或 `/usr/local/bin/ntn`。这里与 FgDaemonLaunchAgent 使用同一套 PATH
//      (NSHomeDirectory() + npm-global + opt/homebrew + ...)
//      来 lookup, 这样 mac-app 跑 ntn 跟 daemon 跑 ntn 同一个 binary,
//      凭据放同一个 Keychain entry。
//
//   2. **不替 ntn 管 token** — Keychain 由 ntn 自己写 (Service 名为 "Notion"
//      或 ntn 自己定的)。我们 mac-app 只观察 ntn 子进程的 exit code +
//      `ntn whoami` 结果来推断 connection state, 不读 Keychain。
//      这是设计契约 — 跟 lark-cli pattern 严格一致。
//
//   3. **fire-and-forget UX 上的 await pattern** — `ntn login` 是 long-running
//      (用户要在浏览器点 Authorize), 我们用 async/await 在 background queue
//      跑 subprocess, UI 走 `@MainActor` callback 更新 status 文案 (e.g.
//      "正在跳转浏览器..." → "已连接 Notion (workspace=My Notes)")。
//
//   4. **service_notice 通知 daemon** — login 成功后 emit 一个 `service_notice`
//      给 daemon, 让 daemon 重新调 `ntn whoami` 确认 + register driver。
//      (daemon 启动时也会自查, 这只是个 nudge — 让用户不需要重启 mac-app
//      就看到 connector active 状态变化。)
//
// 状态机 (NotionConnectStatus):
//
//     .notInstalled     ← ntn binary 不在 PATH
//        ↓ install ntn
//     .needsLogin       ← ntn 装了但 whoami fail (未登录 / token 撤销)
//        ↓ user clicks "连接 Notion"
//     .loggingIn        ← `ntn login` 子进程跑中, 浏览器开
//        ↓ subprocess exit 0
//     .connected(workspace, user)  ← whoami 返结果
//
//   .loggingIn 阶段如果 user 关掉浏览器 / ntn 子进程报错 / 超时 (90s) →
//   .needsLogin (或 .error + 文案)。
// =============================================================================

/// `ntn` connector 当前状态。Settings UI + daemon 都读这个值决定显示什么 +
/// 是否启用 Notion driver。
enum NotionConnectStatus: Equatable {
    /// `ntn` binary 不在 PATH。用户没装 / npm-global 没在 PATH。
    case notInstalled
    /// `ntn` 装了但未登录 — `ntn whoami` 返 AUTH_EXPIRED 之类。
    case needsLogin
    /// `ntn login` 正在跑 — 浏览器开着等用户授权。
    case loggingIn
    /// 已 connected — workspace + user 名拿到了。
    case connected(workspace: String, userName: String)
    /// 临时错误状态 — 显示错误文案 + 让用户重试。
    case error(String)

    /// 给 UI 显示的人类可读 label。
    var displayLabel: String {
        switch self {
        case .notInstalled: return "未安装 ntn CLI"
        case .needsLogin: return "未连接"
        case .loggingIn: return "正在连接..."
        case .connected(let ws, _): return "已连接 (\(ws))"
        case .error(let msg): return "出错: \(msg)"
        }
    }

    /// 是否表示 "connector 可用" — daemon 据此决定是否注册 driver。
    var isReady: Bool {
        if case .connected = self { return true }
        return false
    }
}

/// `NotionConnectFlow` 的回调签名 — UI 通过它收到状态变化。所有 callback
/// 都 dispatch 回 main queue, UI 直接 set state 即可。
typealias NotionConnectStatusHandler = (NotionConnectStatus) -> Void

/// 单例式协调 `ntn` subprocess 调用。SwiftUI View 拿一个实例作 @StateObject
/// 显示 status + 触发 connect / disconnect 动作。
@MainActor
final class NotionConnectFlow: ObservableObject {

    /// 当前 UI-observable 状态。任何变更都通过 `updateStatus(...)` 走 (确保
    /// 在 MainActor 上单点改写, 避免 SwiftUI 跨线程 set state 警告)。
    @Published private(set) var status: NotionConnectStatus = .needsLogin

    /// 上次成功 `ntn whoami` 返回的原始 JSON (debug 用; UI 不消费)。
    private(set) var lastWhoamiPayload: [String: Any] = [:]

    /// 当前 `ntn login` 子进程 (only set when `.loggingIn`)。stop() 时能 kill。
    private var loginProcess: Process?

    /// 监听 daemon-side connector state 的 service_notice 发送通道。
    /// 注入式 closure 让单测注入 mock — 生产代码绑到 HermesBackend.serviceNotice。
    private let notifyDaemon: ((String, String) -> Void)?

    init(notifyDaemon: ((String, String) -> Void)? = nil) {
        self.notifyDaemon = notifyDaemon
    }

    // MARK: - Public API

    /// app 启动时 / Settings UI onAppear 时调一次, refresh 当前 status。
    /// **不**阻塞 — async 跑 ntn whoami, UI 显示 "检查中..." 直到拿到答案。
    func refresh() async {
        // 1. 检测 binary
        guard Self.ntnBinaryPath() != nil else {
            updateStatus(.notInstalled)
            return
        }
        // 2. whoami
        await runWhoami()
    }

    /// 用户点 "连接 Notion" 按钮触发。
    ///
    /// 行为:
    ///   - 如果 binary 不在 PATH → no-op + 提示 (UI 自己显示 install 指南)。
    ///   - 否则 spawn `ntn login` → 状态走 `.loggingIn` → 完成后再 whoami
    ///     → `.connected` 或 `.needsLogin`。
    ///
    /// 多次调用安全 — 已经在 `.loggingIn` 时返回 (idempotent)。
    func connect() async {
        if case .loggingIn = status {
            return  // 已经在跑, 不要 race
        }
        guard let ntnPath = Self.ntnBinaryPath() else {
            updateStatus(.notInstalled)
            return
        }
        updateStatus(.loggingIn)

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: ntnPath)
        proc.arguments = ["login"]
        // 给 subprocess 一个干净的 env (跟 daemon 同一套 PATH); 这样浏览器
        // OAuth 跳转能找到默认浏览器。
        proc.environment = Self.cleanEnvForNtn()
        // 标准输出 / 错误 — capture 给 debug 用; ntn login 主要走 stderr 打印
        // "Opening browser..." 之类。
        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe

        loginProcess = proc

        // 跑子进程 — 在 detached Task 里跑, 不阻塞 main。完成后 dispatch 回
        // MainActor 更新 status。
        Task.detached(priority: .userInitiated) { [weak self] in
            guard let self = self else { return }
            do {
                try proc.run()
            } catch {
                await self.updateStatus(.error("启动 ntn login 失败: \(error.localizedDescription)"))
                await self.clearLoginProcess()
                return
            }

            // 等 subprocess 退出 — 90s timeout 兜底 (用户走开 / 浏览器没点)。
            // Foundation 没原生 timeout, 我们 race 一个 sleep。
            let exitTimeout: TimeInterval = 90.0
            let exitDeadline = Date().addingTimeInterval(exitTimeout)
            while proc.isRunning {
                if Date() > exitDeadline {
                    proc.terminate()
                    try? await Task.sleep(nanoseconds: 500_000_000)
                    if proc.isRunning { proc.interrupt() }
                    await self.updateStatus(.error("登录超时 (90s) — 浏览器没完成登录"))
                    await self.clearLoginProcess()
                    return
                }
                try? await Task.sleep(nanoseconds: 200_000_000) // 200ms poll
            }

            let exitCode = proc.terminationStatus
            await self.clearLoginProcess()

            if exitCode != 0 {
                // 抓 stderr 给用户看
                let stderr = (try? errPipe.fileHandleForReading.readToEnd()).flatMap {
                    String(data: $0, encoding: .utf8)
                } ?? ""
                let snippet = String(stderr.prefix(200))
                await self.updateStatus(.error("ntn login 退出 \(exitCode): \(snippet)"))
                return
            }

            // login 成功 — 跑 whoami 确认 + 拿 workspace 名
            await self.runWhoami()

            // 通知 daemon: connector 已 ready, 重新调 register_driver 路径
            if case .connected = await self.status {
                await self.fireDaemonReady()
            }
        }
    }

    /// 用户点 "断开连接" 按钮触发。spawn `ntn logout`, 完成后 status = .needsLogin。
    func disconnect() async {
        guard let ntnPath = Self.ntnBinaryPath() else {
            updateStatus(.notInstalled)
            return
        }
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: ntnPath)
        proc.arguments = ["logout"]
        proc.environment = Self.cleanEnvForNtn()
        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe

        do {
            try proc.run()
        } catch {
            updateStatus(.error("断开失败: \(error.localizedDescription)"))
            return
        }
        proc.waitUntilExit()
        // 不管 exit code 如何, 都 refresh whoami 看实际状态。
        await runWhoami()
    }

    /// 停掉当前 in-flight login (Settings UI dismiss 时调; 也用作单测清理)。
    func cancelLogin() {
        guard let proc = loginProcess else { return }
        if proc.isRunning {
            proc.terminate()
        }
        loginProcess = nil
        // 不直接 updateStatus —— `connect()` 的 Task 看到 exit 会自己更新。
    }

    // MARK: - Status helpers

    private func updateStatus(_ next: NotionConnectStatus) {
        // 已经在 main actor (整 class 是 @MainActor); 单点写入。
        status = next
    }

    private func clearLoginProcess() {
        loginProcess = nil
    }

    /// 跑 `ntn whoami` → 解析 JSON → 更新 status。
    ///
    /// 失败 (exit != 0 / 输出非 JSON) 时根据 stderr 内容分 needsLogin / error。
    private func runWhoami() async {
        guard let ntnPath = Self.ntnBinaryPath() else {
            updateStatus(.notInstalled)
            return
        }
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: ntnPath)
        proc.arguments = ["whoami"]
        proc.environment = Self.cleanEnvForNtn()
        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe

        do {
            try proc.run()
        } catch {
            updateStatus(.error("调 ntn whoami 失败: \(error.localizedDescription)"))
            return
        }
        // whoami 应该秒级返回 — 给 10s timeout
        let deadline = Date().addingTimeInterval(10)
        while proc.isRunning {
            if Date() > deadline {
                proc.terminate()
                updateStatus(.error("ntn whoami 超时"))
                return
            }
            try? await Task.sleep(nanoseconds: 100_000_000)
        }

        let exitCode = proc.terminationStatus
        let stdout = (try? outPipe.fileHandleForReading.readToEnd())
            .flatMap { String(data: $0, encoding: .utf8) } ?? ""
        let stderr = (try? errPipe.fileHandleForReading.readToEnd())
            .flatMap { String(data: $0, encoding: .utf8) } ?? ""

        if exitCode != 0 {
            // 看 stderr 内容判分 needsLogin vs 真错误
            let s = stderr.lowercased()
            if s.contains("not authenticated") ||
               s.contains("not logged in") ||
               s.contains("login required") ||
               s.contains("ntn login") {
                updateStatus(.needsLogin)
            } else {
                let snippet = String(stderr.prefix(200))
                updateStatus(.error("ntn whoami exit \(exitCode): \(snippet)"))
            }
            return
        }

        // 解析 JSON
        guard let data = stdout.data(using: .utf8),
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            updateStatus(.error("ntn whoami 输出无法解析 JSON"))
            return
        }
        lastWhoamiPayload = json

        // 兼容多种 shape — 优先 workspace.name + user.name, fallback name 字段
        let workspace: String = {
            if let ws = json["workspace"] as? [String: Any],
               let name = ws["name"] as? String, !name.isEmpty {
                return name
            }
            if let name = json["workspace_name"] as? String, !name.isEmpty { return name }
            return "未知 workspace"
        }()
        let userName: String = {
            if let u = json["user"] as? [String: Any],
               let name = u["name"] as? String, !name.isEmpty {
                return name
            }
            if let name = json["name"] as? String, !name.isEmpty { return name }
            return "未知用户"
        }()
        updateStatus(.connected(workspace: workspace, userName: userName))
    }

    /// 通知 daemon: connector 已 ready (login 成功之后)。daemon 收到
    /// service_notice 可以走 register driver 路径。
    private func fireDaemonReady() {
        notifyDaemon?("info", "notion connector ready — register drivers")
    }

    // MARK: - Static helpers
    //
    // 这些 helper 不触碰任何 instance state, 标 `nonisolated` 让单测从
    // non-MainActor 同步 context 调 (Swift 5.9 actor isolation 推断会把
    // @MainActor class 里的 static func 也算 MainActor-isolated, 但纯
    // 函数不需要)。

    /// 使用与 daemon 一致的 PATH (NSHomeDirectory + npm-global + Homebrew + 系统)
    /// 查 `ntn` 可执行文件。返回绝对路径; 找不到返 nil。
    ///
    /// 不依赖 `ProcessInfo.processInfo.environment["PATH"]` — mac-app 自己
    /// launch 时的 PATH 跟用户 shell 不一定一致 (打开方式有: Finder, dock,
    /// launchctl, etc), `which` 会被早期 mac-app launch context 影响。我们
    /// 自己拼路径列表更可靠。
    nonisolated static func ntnBinaryPath() -> String? {
        for dir in pathDirectories() {
            let candidate = "\(dir)/ntn"
            if FileManager.default.isExecutableFile(atPath: candidate) {
                return candidate
            }
        }
        return nil
    }

    /// PATH 目录列表 — 跟 `FgDaemonLaunchAgent.defaultDaemonPATH()` 同步,
    /// 让 daemon 端 + mac-app 端 spawn ntn 时 binary 解析一致。
    nonisolated static func pathDirectories() -> [String] {
        let home = NSHomeDirectory()
        return [
            "\(home)/.npm-global/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
    }

    /// 跑 ntn subprocess 时使用的 env。
    ///
    /// 关键差异 vs `ProcessInfo.processInfo.environment`:
    ///   - PATH 强制注入 `pathDirectories()` (mac-app 跑 ntn 时 PATH 跟 shell
    ///     不一定一致)
    ///   - daemon namespace var (HERMES_HOME / OPENCLAW_HOME / LARK_CHANNEL)
    ///     strip — 我们是 mac-app 不是 daemon, 但保险 (跟 daemon 的 _ntn.py
    ///     行为一致)
    ///   - Notion 特定 token env (NOTION_TOKEN / NOTION_API_KEY /
    ///     NOTION_INTEGRATION_TOKEN) strip — 防 user shell 里的旧 token
    ///     抢占 Keychain-based 凭据路径
    nonisolated static func cleanEnvForNtn() -> [String: String] {
        var env = ProcessInfo.processInfo.environment

        // strip daemon namespace var (复用 daemon 端 _subprocess_env 列表)
        for key in ["HERMES_HOME", "OPENCLAW_HOME", "LARK_CHANNEL"] {
            env.removeValue(forKey: key)
        }
        // strip Notion 特定 namespace var
        for key in ["NOTION_TOKEN", "NOTION_API_KEY", "NOTION_INTEGRATION_TOKEN"] {
            env.removeValue(forKey: key)
        }

        // 强制 PATH 用我们自己的 (mac-app launch context 的 PATH 不可靠)
        env["PATH"] = pathDirectories().joined(separator: ":")

        return env
    }
}
