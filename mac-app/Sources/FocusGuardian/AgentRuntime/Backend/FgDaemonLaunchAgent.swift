import Foundation

// =============================================================================
// FgDaemonLaunchAgent — manage the FG hermes daemon as a launchd user agent.
// =============================================================================
//
// The daemon runs as a long-lived launchd-managed process so mac-app crash
// and reboot don't tear
// it down, and so cron / heartbeat / dream tick paths keep firing while
// the user's mac-app is offline.
//
// Plist lives at ~/Library/LaunchAgents/<label>.plist.  At app launch, mac-app:
//   1. Re-renders the plist (non-sensitive env may have changed: paths moved,
//      provider/model/base URL updated)
//   2. `launchctl load` it (idempotent — bootstrap if not loaded; reload if changed)
//   3. Connects via DaemonSocketClient to ~/.focusguardian/runtime/macapp.sock
//
// Plist `KeepAlive=true` means launchd brings the daemon back if it crashes.
// `RunAtLoad=true` starts it immediately on load (so first connect is fast).
//
// This is a lightweight Swift wrapper around `launchctl`; user-domain agents
// do not need root.

struct FgDaemonLaunchAgent: Sendable {

    /// Reverse-DNS-style label. Used as the plist filename + the
    /// LaunchAgent's `Label` key. Must be globally unique per user.
    let label: String

    /// Absolute path to the python interpreter that has hermes-agent installed.
    let pythonInterpreter: String

    /// Absolute path to the agent-runtime/ directory (for PYTHONPATH).
    let pythonPath: String

    /// FG data root (~/.focusguardian/). Daemon's HERMES_HOME + FG_DATA_ROOT.
    let dataRoot: URL

    /// Non-sensitive LLM runtime metadata forwarded into the launchd environment.
    /// Provider secrets must never be persisted into this plist; the daemon
    /// resolves keys from macOS Keychain or its runtime environment.
    let provider: String

    /// LLM model + base URL forwarded into the env (FG_LLM_MODEL / FG_LLM_BASE_URL).
    let model: String
    let baseURL: String

    /// Socket path the daemon binds (mac-app DaemonSocketClient connects).
    let socketPath: String

    /// Optional proxy URLs forwarded into the daemon's process env so
    /// LLM HTTP traffic from the launchd-spawned daemon can route through
    /// the user's VPN. Without this, daemon inherits no shell env and
    /// Cloudflare may route to a geo-blocking edge. Empty = no proxy.
    let httpProxy: String
    let httpsProxy: String
    let noProxy: String

    // -------------------------------------------------------------------------

    static let defaultLabel = "ai.proactive.focusguardian.gateway"

    var plistURL: URL {
        let home = FileManager.default.homeDirectoryForCurrentUser
        return home.appendingPathComponent("Library/LaunchAgents/\(label).plist")
    }

    /// Stable target the launchd job logs to (separate from mac-app's app.log
    /// so `launchctl print` directs users at the right file).
    var stdoutLog: URL {
        dataRoot.appendingPathComponent("logs/gateway.stdout.log")
    }
    var stderrLog: URL {
        dataRoot.appendingPathComponent("logs/gateway.stderr.log")
    }

    // MARK: - Plist generation

    /// Build the plist XML body. We construct it deterministically rather
    /// than using PropertyListSerialization on a [String: Any] dict so a
    /// human reading the file sees fields in the canonical order.
    func renderPlist() -> String {
        let envXML = env.map { (k, v) in
            "\t\t<key>\(escape(k))</key>\n\t\t<string>\(escape(v))</string>"
        }.joined(separator: "\n")

        let argsXML = arguments.map {
            "\t\t<string>\(escape($0))</string>"
        }.joined(separator: "\n")

        return """
        <?xml version="1.0" encoding="UTF-8"?>
        <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
        <plist version="1.0">
        <dict>
        \t<key>Label</key>
        \t<string>\(escape(label))</string>
        \t<key>ProgramArguments</key>
        \t<array>
        \(argsXML)
        \t</array>
        \t<key>EnvironmentVariables</key>
        \t<dict>
        \(envXML)
        \t</dict>
        \t<key>WorkingDirectory</key>
        \t<string>\(escape(dataRoot.path))</string>
        \t<key>RunAtLoad</key>
        \t<true/>
        \t<key>KeepAlive</key>
        \t<true/>
        \t<key>StandardOutPath</key>
        \t<string>\(escape(stdoutLog.path))</string>
        \t<key>StandardErrorPath</key>
        \t<string>\(escape(stderrLog.path))</string>
        \t<key>ProcessType</key>
        \t<string>Background</string>
        </dict>
        </plist>
        """
    }

    private var arguments: [String] {
        [pythonInterpreter, "-m", "gateway.run"]
    }

    /// Resolved PYTHONPATH for the daemon process.
    ///
    /// The launchd-spawned daemon does NOT inherit the user's shell env, so
    /// PYTHONPATH must be written into the plist explicitly.
    ///
    /// Resolution order:
    ///   1. A caller-supplied path that exists and is not a stale worktree.
    ///   2. Runtime embedded in an installed app.
    ///   3. A repo-relative ``agent-runtime`` directory for source builds.
    ///   4. The user-managed runtime directory under the app data root.
    var resolvedPythonPath: String {
        Self.resolveAgentRuntimePath(candidatePath: pythonPath)
    }

    /// Resolved PATH for the daemon process.
    ///
    /// Mirrors the `lark-cli` install location (npm-global) + Homebrew +
    /// system paths. Without this, the daemon's subprocess.run("lark-cli ...")
    /// calls (feishu listener / agent tools) fail with NOT_INSTALLED because
    /// launchd-spawned processes have a near-empty PATH by default.
    var resolvedPATH: String {
        Self.defaultDaemonPATH()
    }

    var resolvedBaseURL: String {
        Self.canonicalBaseURL(baseURL, provider: provider)
    }

    var resolvedRuntimeStamp: String {
        Self.runtimeStamp(for: resolvedPythonPath)
    }

    static func canonicalBaseURL(_ baseURL: String, provider: String) -> String {
        let trimmed = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        let normalized = trimmed.trimmingCharacters(in: CharacterSet(charactersIn: "/")).lowercased()
        if provider.lowercased() == "kimi-coding" ||
            normalized == "https://api.kimi.com/coding" ||
            normalized == "https://api.kimi.com/coding/v1" {
            return "https://api.moonshot.cn/v1"
        }
        if ["kimi-coding-cn", "moonshot-cn", "kimi-cn", "kimi-open-platform", "kimi-platform"].contains(provider.lowercased()) && trimmed.isEmpty {
            return "https://api.moonshot.cn/v1"
        }
        return trimmed
    }

    /// Build the daemon's `~/.npm-global/bin:/opt/homebrew/bin:...` PATH
    /// from the running user's home directory.
    static func defaultDaemonPATH() -> String {
        let home = NSHomeDirectory()
        return [
            "\(home)/.npm-global/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ].joined(separator: ":")
    }

    static func userInstalledAgentRuntimePath(home: String = NSHomeDirectory()) -> String {
        "\(home)/Applications/Mira.app/Contents/Resources/agent-runtime"
    }

    static func systemInstalledAgentRuntimePath() -> String {
        "/Applications/Mira.app/Contents/Resources/agent-runtime"
    }

    static func userInstalledLegacyAgentRuntimePath(home: String = NSHomeDirectory()) -> String {
        "\(home)/Applications/FocusGuardian.app/Contents/Resources/agent-runtime"
    }

    static func systemInstalledLegacyAgentRuntimePath() -> String {
        "/Applications/FocusGuardian.app/Contents/Resources/agent-runtime"
    }

    static func managedAgentRuntimePath(home: String = NSHomeDirectory()) -> String {
        "\(home)/.focusguardian/runtime/hermes/agent-runtime"
    }

    static func developmentAgentRuntimePaths(
        cwd: String = FileManager.default.currentDirectoryPath
    ) -> [String] {
        [
            URL(fileURLWithPath: cwd)
                .appendingPathComponent("agent-runtime").standardized.path,
            URL(fileURLWithPath: cwd)
                .appendingPathComponent("../agent-runtime").standardized.path,
        ]
    }

    /// Preferred runtime path used when the caller-supplied value is empty,
    /// missing, or known-stale.
    static func defaultAgentRuntimePath(
        home: String = NSHomeDirectory(),
        cwd: String = FileManager.default.currentDirectoryPath,
        exists: (String) -> Bool = { FileManager.default.fileExists(atPath: $0) }
    ) -> String {
        let userInstalled = userInstalledAgentRuntimePath(home: home)
        if exists(userInstalled) {
            return userInstalled
        }
        let systemInstalled = systemInstalledAgentRuntimePath()
        if exists(systemInstalled) {
            return systemInstalled
        }
        let legacyUserInstalled = userInstalledLegacyAgentRuntimePath(home: home)
        if exists(legacyUserInstalled) {
            return legacyUserInstalled
        }
        let legacySystemInstalled = systemInstalledLegacyAgentRuntimePath()
        if exists(legacySystemInstalled) {
            return legacySystemInstalled
        }
        for candidate in developmentAgentRuntimePaths(cwd: cwd) where exists(candidate) {
            return candidate
        }
        return managedAgentRuntimePath(home: home)
    }

    static func resolveAgentRuntimePath(
        candidatePath: String,
        home: String = NSHomeDirectory(),
        cwd: String = FileManager.default.currentDirectoryPath,
        exists: (String) -> Bool = { FileManager.default.fileExists(atPath: $0) }
    ) -> String {
        let trimmed = candidatePath.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty,
           exists(trimmed),
           !isKnownStaleAgentRuntimePath(trimmed, home: home, exists: exists) {
            return trimmed
        }
        return defaultAgentRuntimePath(home: home, cwd: cwd, exists: exists)
    }

    static func isKnownStaleAgentRuntimePath(
        _ path: String,
        home: String = NSHomeDirectory(),
        exists: (String) -> Bool = { FileManager.default.fileExists(atPath: $0) }
    ) -> Bool {
        if path.contains("/.claude/worktrees/") {
            return true
        }
        if path.contains("/dist/Mira.app/") ||
            path.contains("/dist/FocusGuardian.app/") {
            return true
        }
        if (path.contains("/mac-app/build/") || path.contains("/mac-app/.build/")) &&
            (path.contains("/Mira.app/") || path.contains("/FocusGuardian.app/")) {
            return true
        }
        return false
    }

    static func runtimeStamp(for runtimePath: String) -> String {
        let runtime = URL(fileURLWithPath: runtimePath).standardized
        var candidates: [URL] = [runtime]
        if let app = enclosingAppBundle(for: runtime) {
            candidates.append(app)
            candidates.append(app.appendingPathComponent("Contents/Info.plist"))
        }
        candidates.append(contentsOf: [
            runtime.appendingPathComponent("gateway/run.py"),
            runtime.appendingPathComponent("gateway/run.pyc"),
            runtime.appendingPathComponent("gateway/platforms/macapp_stdio.py"),
            runtime.appendingPathComponent("gateway/platforms/macapp_stdio.pyc"),
            runtime.appendingPathComponent("agent/prompt_builder.py"),
            runtime.appendingPathComponent("agent/prompt_builder.pyc"),
        ])

        let fm = FileManager.default
        var parts: [String] = []
        for url in candidates {
            guard let attrs = try? fm.attributesOfItem(atPath: url.path) else { continue }
            let mtime = (attrs[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
            let size = (attrs[.size] as? NSNumber)?.int64Value ?? 0
            parts.append("\(url.lastPathComponent):\(Int64(mtime * 1000)):\(size)")
        }
        if parts.isEmpty {
            return "missing:\(runtime.path)"
        }
        return "\(runtime.path)|\(parts.joined(separator: ","))"
    }

    private static func enclosingAppBundle(for url: URL) -> URL? {
        var current = url
        while current.path != "/" {
            if current.pathExtension == "app" {
                return current
            }
            current.deleteLastPathComponent()
        }
        return nil
    }

    private var env: [(String, String)] {
        // Order matches HermesBackend's legacy spawn env so log readers can
        // diff old vs new and see only the transport differences.
        //
        // PATH + PYTHONPATH are mandatory and computed via resolved* getters
        // so the plist is never written with an empty / stale value. The
        // launchd-spawned daemon does NOT inherit shell env,
        // so omitting these silently breaks lark-cli (missing from PATH) and
        // the agent-runtime import path (PYTHONPATH pointing nowhere).
        var entries: [(String, String)] = [
            ("FG_DATA_ROOT", dataRoot.path),
            ("HERMES_HOME", dataRoot.path),
            ("PATH", resolvedPATH),
            ("PYTHONPATH", resolvedPythonPath),
            // Force launchd to reload the daemon when the packaged app/runtime
            // changes even if the runtime path string itself stayed stable.
            ("FG_RUNTIME_STAMP", resolvedRuntimeStamp),
            ("PYTHONUNBUFFERED", "1"),
            ("FG_DAEMON_MODE", "1"),
            ("FG_LLM_PROVIDER", provider),
            ("FG_LLM_MODEL", model),
            ("FG_LLM_BASE_URL", resolvedBaseURL),
            // The launchd daemon is a background process; it must never pop
            // the login-keychain password dialog while trying to resolve a
            // model key. If credentials are unavailable non-interactively, the
            // app surfaces a normal runtime-readiness error instead.
            ("FG_DISABLE_MACOS_KEYCHAIN_PROMPT", "1"),
            // Enable the mac-app socket adapter.
            ("FG_MACAPP_STDIO_SOCKET", socketPath),
            // Daemon ships its own UN delivery via trigger_result events;
            // suppress osascript fallback so we don't double-fire banners.
            ("FG_DISABLE_OSASCRIPT_NOTIFY", "1"),
        ]
        // Emit proxy entries only when configured, avoiding empty values
        // while keeping the generated plist aligned with runtime config.
        if !httpProxy.isEmpty {
            entries.append(("HTTP_PROXY", httpProxy))
        }
        if !httpsProxy.isEmpty {
            entries.append(("HTTPS_PROXY", httpsProxy))
        }
        if !noProxy.isEmpty {
            entries.append(("NO_PROXY", noProxy))
        }
        return entries
    }

    // MARK: - Install / load / unload

    /// Atomically render the plist + (re)load via launchctl. Returns the
    /// PID launchd reports for the running daemon, or 0 if not yet started.
    /// Idempotent: safe to call on every app launch — re-renders + reloads
    /// only when the plist content actually changed.
    @discardableResult
    func installAndLoad() throws -> Int {
        // Ensure parent dir + log dir exist.
        try FileManager.default.createDirectory(
            at: plistURL.deletingLastPathComponent(),
            withIntermediateDirectories: true,
        )
        try FileManager.default.createDirectory(
            at: stdoutLog.deletingLastPathComponent(),
            withIntermediateDirectories: true,
        )

        // Diff against any existing plist; re-write only on change so launchd
        // doesn't re-launch the daemon every app start when nothing changed.
        let new = renderPlist()
        let existing = (try? String(contentsOf: plistURL, encoding: .utf8)) ?? ""
        let changed = existing != new
        if changed {
            // Atomic write via tmp + rename so a half-written plist can't be
            // observed by launchctl.
            let tmp = plistURL.appendingPathExtension("tmp")
            try new.data(using: .utf8)?.write(to: tmp, options: .atomic)
            _ = try? FileManager.default.replaceItemAt(plistURL, withItemAt: tmp)
            // If replaceItemAt failed (e.g. plistURL didn't exist), move directly.
            if !FileManager.default.fileExists(atPath: plistURL.path) {
                try FileManager.default.moveItem(at: tmp, to: plistURL)
            }
        }

        // (Re)load the agent. `bootout` is the modern equivalent of `unload`;
        // `bootstrap` is the modern equivalent of `load`. Both accept the
        // gui/<uid> domain spec. Fall back to legacy verbs if the modern
        // ones aren't available (older macOS).
        if changed || !isLoaded {
            _ = runLaunchctl(["bootout", "gui/\(getuid())", plistURL.path])
            // Best-effort — first bootout may fail if not loaded; that's fine.
            let bootOut = runLaunchctl(["bootstrap", "gui/\(getuid())", plistURL.path])
            if bootOut.status != 0 {
                NSLog("[FG.LaunchAgent] bootstrap returned status %d: %@",
                      bootOut.status, bootOut.combined)
                throw FgLaunchAgentError.launchctlFailed("bootstrap", bootOut.combined)
            }
        }
        return runningPID
    }

    /// `launchctl unload` then remove the plist file. Used when uninstalling
    /// FG or switching to a non-launchd-managed daemon path (e.g. dev mode).
    func uninstall() throws {
        if isLoaded {
            _ = runLaunchctl(["bootout", "gui/\(getuid())", plistURL.path])
        }
        if FileManager.default.fileExists(atPath: plistURL.path) {
            try FileManager.default.removeItem(at: plistURL)
        }
    }

    /// True if launchd reports the agent loaded (regardless of whether the
    /// daemon process is currently up — it might be between respawns).
    var isLoaded: Bool {
        let result = runLaunchctl(["list", label])
        return result.status == 0
    }

    /// Current PID launchd records for the daemon, or 0 if not running.
    var runningPID: Int {
        let result = runLaunchctl(["list", label])
        guard result.status == 0 else { return 0 }
        // `launchctl list <label>` outputs a plist-ish dict. The "PID" key is
        // present iff the daemon is currently running.
        for line in result.stdout.split(separator: "\n") {
            let s = line.trimmingCharacters(in: .whitespaces)
            if s.hasPrefix("\"PID\" =") {
                let parts = s.split(separator: "=", maxSplits: 1)
                if parts.count == 2 {
                    let raw = parts[1].trimmingCharacters(
                        in: CharacterSet(charactersIn: " ;\""),
                    )
                    return Int(raw) ?? 0
                }
            }
        }
        return 0
    }

    // MARK: - Helpers

    private struct ShellResult {
        let status: Int32
        let stdout: String
        let stderr: String
        var combined: String { stderr.isEmpty ? stdout : "\(stdout)\n\(stderr)" }
    }

    private func runLaunchctl(_ args: [String]) -> ShellResult {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        proc.arguments = args
        let outPipe = Pipe(); let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe
        do {
            try proc.run()
            proc.waitUntilExit()
        } catch {
            return ShellResult(
                status: -1, stdout: "",
                stderr: "spawn failed: \(error.localizedDescription)",
            )
        }
        let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
        let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
        return ShellResult(
            status: proc.terminationStatus,
            stdout: String(data: outData, encoding: .utf8) ?? "",
            stderr: String(data: errData, encoding: .utf8) ?? "",
        )
    }

    private func escape(_ s: String) -> String {
        s.replacingOccurrences(of: "&", with: "&amp;")
         .replacingOccurrences(of: "<", with: "&lt;")
         .replacingOccurrences(of: ">", with: "&gt;")
         .replacingOccurrences(of: "\"", with: "&quot;")
    }
}


enum FgLaunchAgentError: Error, CustomStringConvertible {
    case launchctlFailed(String, String)
    var description: String {
        switch self {
        case let .launchctlFailed(cmd, msg): return "launchctl \(cmd) failed: \(msg)"
        }
    }
}
