import Foundation

// =============================================================================
// ConfigManager — read-modify-write helper for ~/.focusguardian/config.json
//
// Existing code in `Config.swift` exposes ``ConfigLoader.load()`` for typed
// decode-only access. User-facing settings (e.g. default trigger
// backend) that need to **write** the same JSON file without disturbing
// other keys the user / daemon may have set.
//
// Why a separate helper:
//   - `ConfigLoader.load()` decodes into a static struct schema; we can't
//     round-trip unknown keys through it. The daemon-side `triggers`
//     section, for example, is not modeled by `AppConfig`.
//   - We need atomic writes so a half-write doesn't leave the daemon
//     reading a corrupted file. Foundation's
//     ``Data.write(to:options:.atomic)`` already does the
//     `tmp + rename` dance via APFS, so we lean on that.
//
// Atomicity: every write goes via a tempfile in the same directory then
// gets `rename(2)`d into place. On APFS this is atomic — a concurrent
// reader sees either the old or the new file, never a partial one.
//
// Thread safety: a single NSLock serializes read-modify-write inside a
// process. Cross-process synchronization (mac-app + daemon writing
// concurrently) is not needed — the daemon only *reads* this file.
// =============================================================================

final class ConfigManager {

    static let shared = ConfigManager()

    /// On-disk URL this instance reads/writes. Production callers use
    /// ``shared`` which binds to ``ConfigLoader.configURL``; tests pass
    /// a tmp-dir URL so they can exercise the atomic read-modify-write
    /// path without disturbing the user's real ``~/.focusguardian/config.json``.
    let configURL: URL

    /// Production singleton init — fixed at compile time to user's home.
    private convenience init() {
        self.init(configURL: ConfigLoader.configURL)
    }

    /// Test seam: lets unit tests instantiate an isolated ConfigManager
    /// pointed at a tmp file. NOT for production use — callers should
    /// keep going through ``shared``.
    internal init(configURL: URL) {
        self.configURL = configURL
    }

    private let lock = NSLock()

    /// JSON-serializable type for our internal use. Foundation's
    /// JSONSerialization works with `[String: Any]` of these scalar types.
    typealias JSONObject = [String: Any]

    private enum ReadOutcome {
        case empty                  // file doesn't exist → start fresh OK
        case ok(JSONObject)         // parsed cleanly
        case unreadable             // file exists but bad JSON → REFUSE to overwrite
    }

    /// Returns the current parsed JSON object, or an empty dict if the
    /// file is missing or unreadable. Never throws — callers expect a
    /// best-effort snapshot.
    ///
    /// NOTE: callers that *write* MUST go through ``set(_:_:)`` which
    /// uses ``readUnlocked()`` directly and fails closed on
    /// ``.unreadable``. Reading via ``snapshot()`` continues to flatten
    /// "missing" and "malformed" into "empty" because the alternative
    /// (returning Optional) would force every caller — UI typed
    /// accessors, daemon side-channel reads — to handle a third state
    /// they don't care about for read-only access.
    func snapshot() -> JSONObject {
        lock.lock()
        defer { lock.unlock() }
        switch readUnlocked() {
        case .ok(let obj):
            return obj
        case .empty, .unreadable:
            return [:]
        }
    }

    /// Set a dotted-path key to a value. Creates intermediate dicts as
    /// needed. Writes atomically via `tmp + rename`.
    ///
    /// Example: ``set("triggers.default_backend", "our_agent")`` turns
    /// ```
    /// { "llm": {...} }
    /// ```
    /// into
    /// ```
    /// { "llm": {...}, "triggers": { "default_backend": "our_agent" } }
    /// ```
    /// preserving every other top-level key the user / daemon has set.
    ///
    /// Fail-safe behaviour: if the on-disk file exists but is malformed
    /// (bad JSON, wrong root type), the write is REFUSED. This prevents
    /// the older silent behaviour where a transient parse failure would
    /// wipe every other key in config.json on the next ``set(...)``.
    /// Returns false in that case so the caller can surface the error
    /// (most UI sites currently ignore the return value but the new
    /// log line in stderr is enough to debug after the fact).
    @discardableResult
    func set(_ keyPath: String, _ value: Any) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        switch readUnlocked() {
        case .unreadable:
            NSLog("[FG.ConfigManager] set(%@): refusing to write — existing config is malformed; not overwriting",
                  keyPath)
            return false
        case .empty:
            var root: JSONObject = [:]
            setDeep(&root, path: keyPath.split(separator: ".").map(String.init), value: value)
            return writeUnlocked(root)
        case .ok(var root):
            setDeep(&root, path: keyPath.split(separator: ".").map(String.init), value: value)
            return writeUnlocked(root)
        }
    }

    /// Read a dotted-path string value. Returns nil if missing / wrong type.
    func getString(_ keyPath: String) -> String? {
        let root = snapshot()
        return getDeep(root, path: keyPath.split(separator: ".").map(String.init)) as? String
    }

    // MARK: - Internals

    private func readUnlocked() -> ReadOutcome {
        let url = configURL
        guard FileManager.default.fileExists(atPath: url.path) else {
            return .empty
        }
        guard let data = try? Data(contentsOf: url) else {
            NSLog("[FG.ConfigManager] config exists but unreadable: %@", url.path)
            return .unreadable
        }
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? JSONObject else {
            NSLog("[FG.ConfigManager] config exists but malformed JSON, refusing to overwrite: %@",
                  url.path)
            return .unreadable
        }
        return .ok(obj)
    }

    private func writeUnlocked(_ obj: JSONObject) -> Bool {
        let url = configURL
        // Ensure parent dir exists.
        let parent = url.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: parent, withIntermediateDirectories: true)
        guard JSONSerialization.isValidJSONObject(obj),
              let data = try? JSONSerialization.data(
                withJSONObject: obj,
                options: [.prettyPrinted, .sortedKeys]
              )
        else {
            NSLog("[FG.ConfigManager] failed to serialize config")
            return false
        }
        do {
            // `.atomic` does write-to-temp + rename under the hood.
            try data.write(to: url, options: [.atomic])
            try FileManager.default.setAttributes(
                [.posixPermissions: 0o600],
                ofItemAtPath: url.path
            )
            return true
        } catch {
            NSLog("[FG.ConfigManager] failed to write config: %@",
                  error.localizedDescription)
            return false
        }
    }

    private func setDeep(_ obj: inout JSONObject, path: [String], value: Any) {
        guard let head = path.first else { return }
        if path.count == 1 {
            obj[head] = value
            return
        }
        var next = (obj[head] as? JSONObject) ?? [:]
        setDeep(&next, path: Array(path.dropFirst()), value: value)
        obj[head] = next
    }

    private func getDeep(_ obj: JSONObject, path: [String]) -> Any? {
        guard let head = path.first else { return nil }
        if path.count == 1 {
            return obj[head]
        }
        guard let next = obj[head] as? JSONObject else { return nil }
        return getDeep(next, path: Array(path.dropFirst()))
    }
}

// =============================================================================
// Convenience: typed accessors for known UI-driven settings.
// =============================================================================

extension ConfigManager {

    /// Install a complete, secret-free config shape for a fresh source build.
    /// Existing values and unknown sections are preserved.
    @discardableResult
    func ensurePublicDefaults() -> Bool {
        lock.lock()
        defer { lock.unlock() }

        var root: JSONObject
        switch readUnlocked() {
        case .unreadable:
            NSLog("[FG.ConfigManager] ensurePublicDefaults: refusing to overwrite malformed config")
            return false
        case .empty:
            root = [:]
        case .ok(let existing):
            root = existing
        }

        let changed = Self.mergePublicDefaults(into: &root)
        return changed ? writeUnlocked(root) : true
    }

    /// Persist the user-supplied primary model key into the daemon-readable
    /// config. The file is forced to mode 0600 by ``writeUnlocked``.
    @discardableResult
    func syncPrimaryLLMConfig(apiKey: String) -> Bool {
        let key = apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
        guard Self.isKimiOpenPlatformKey(key) else { return false }

        lock.lock()
        defer { lock.unlock() }

        var root: JSONObject
        switch readUnlocked() {
        case .unreadable:
            NSLog("[FG.ConfigManager] syncPrimaryLLMConfig: refusing to overwrite malformed config")
            return false
        case .empty:
            root = [:]
        case .ok(let existing):
            root = existing
        }

        _ = Self.mergePublicDefaults(into: &root)
        setDeep(&root, path: ["llm", "api_key"], value: key)
        setDeep(&root, path: ["hermes", "api_key"], value: key)
        return writeUnlocked(root)
    }

    @discardableResult
    func clearPrimaryLLMConfig() -> Bool {
        lock.lock()
        defer { lock.unlock() }

        var root: JSONObject
        switch readUnlocked() {
        case .unreadable:
            NSLog("[FG.ConfigManager] clearPrimaryLLMConfig: refusing to overwrite malformed config")
            return false
        case .empty:
            root = [:]
        case .ok(let existing):
            root = existing
        }

        _ = Self.mergePublicDefaults(into: &root)
        setDeep(&root, path: ["llm", "api_key"], value: "")
        setDeep(&root, path: ["hermes", "api_key"], value: "")
        return writeUnlocked(root)
    }

    private static func mergePublicDefaults(into root: inout JSONObject) -> Bool {
        var changed = false

        func mergeSection(_ name: String, defaults: JSONObject) {
            var section = (root[name] as? JSONObject) ?? [:]
            for (key, value) in defaults where section[key] == nil {
                section[key] = value
                changed = true
            }
            if root[name] == nil {
                changed = true
            }
            root[name] = section
        }

        mergeSection("llm", defaults: [
            "provider": kimiProductProvider,
            "base_url": kimiProductBaseURL,
            "model_timeline": kimiProductModel,
            "model_reduce": kimiProductModel,
            "model_classify": kimiProductModel,
            "api_key": "",
        ])
        mergeSection("capture", defaults: [
            "min_capture_gap_seconds": 5.0,
            "same_window_dedup_seconds": 30.0,
        ])
        mergeSection("session", defaults: [
            "gap_minutes": 15,
            "max_session_hours": 4,
            "flush_minutes": 5,
        ])
        mergeSection("hermes", defaults: [
            "provider": kimiProductProvider,
            "model": kimiProductModel,
            "base_url": kimiProductBaseURL,
        ])
        return changed
    }

    /// Trigger-engine default backend. The daemon-side router consults
    /// this to decide which agent to spawn for `surface_type=user_notify`
    /// rules that don't pin a specific backend. Values:
    ///   - ``"our_agent"``: in-process hermes-agent fork (default).
    ///   - ``"claude_code"``: out-of-process Claude Code CLI.
    static let triggerBackendKey = "triggers.default_backend"
    static let triggerBackendDefault = "our_agent"

    var triggerDefaultBackend: String {
        get {
            getString(Self.triggerBackendKey) ?? Self.triggerBackendDefault
        }
        set {
            set(Self.triggerBackendKey, newValue)
        }
    }

    /// Hermes runtime roles that should converge to the mac-app resolved
    /// default model when we migrate provider/runtime settings.
    static let hermesRuntimeModelRoles = [
        "chat",
        "dream_daily",
        "dream_hourly",
        "heartbeat",
        "screen_event",
    ]
    static let kimiProductProvider = "moonshot-cn"
    static let kimiProductModel = "kimi-k2.7-code"
    static let kimiProductBaseURL = "https://api.moonshot.cn/v1"

    static func cleanedConfigValue(_ value: String?) -> String? {
        guard let value = value?.trimmingCharacters(in: .whitespacesAndNewlines),
              !value.isEmpty else { return nil }
        return value
    }

    static func isKimiOpenPlatformKey(_ value: String?) -> Bool {
        guard let value = cleanedConfigValue(value)?.lowercased() else { return false }
        return value.hasPrefix("sk-") && !value.hasPrefix("sk-kimi-")
    }

    static func openPlatformKimiKey(_ value: String?) -> String? {
        guard let key = cleanedConfigValue(value), isKimiOpenPlatformKey(key) else {
            return nil
        }
        return key
    }

    static func isKimiProductProviderAlias(_ value: String?) -> Bool {
        guard let value = cleanedConfigValue(value)?.lowercased() else { return false }
        return [
            "kimi",
            "moonshot",
            "kimi-cn",
            "moonshot-cn",
            Self.kimiProductProvider,
            "kimi-coding-cn",
            "kimi-open-platform",
            "kimi-platform",
            // Stale Kimi Code configs are migrated to the product runtime
            // unless the caller explicitly opts into the debug coding endpoint.
            "kimi-coding",
        ].contains(value)
    }

    /// Product Hermes defaults to Kimi Open Platform. Therefore a valid
    /// `llm.api_key` must be enough to construct Hermes even if
    /// `llm.provider` is stale or absent, as long as `hermes.provider`
    /// requests the product Kimi runtime (or is absent and thus defaults to it).
    /// This function deliberately rejects `sk-kimi-*` Coding Plan keys.
    static func resolveKimiProductAPIKey(
        env: [String: String],
        explicitProvider: String?,
        hermesAPIKey: String?,
        hermesKimiAPIKey: String?,
        llmProvider: String?,
        llmAPIKey: String?,
        keychainKimiKey: String?
    ) -> String? {
        let hermesWantsProductKimi = cleanedConfigValue(explicitProvider)
            .map(isKimiProductProviderAlias) ?? true

        return openPlatformKimiKey(env["MOONSHOT_API_KEY"])
            ?? openPlatformKimiKey(env["KIMI_CN_API_KEY"])
            ?? openPlatformKimiKey(env["KIMI_API_KEY"])
            ?? openPlatformKimiKey(hermesKimiAPIKey)
            ?? (hermesWantsProductKimi ? openPlatformKimiKey(hermesAPIKey) : nil)
            ?? (hermesWantsProductKimi ? openPlatformKimiKey(llmAPIKey) : nil)
            ?? (isKimiProductProviderAlias(llmProvider) ? openPlatformKimiKey(llmAPIKey) : nil)
            ?? openPlatformKimiKey(keychainKimiKey)
    }

    /// Persist non-secret Hermes runtime metadata back into config.json.
    ///
    /// The launchd plist is the freshest runtime source, but Hermes itself can
    /// read config.json through tools. If config.json still says
    /// OpenRouter/Seed, the model may truthfully run on Kimi while self-reporting
    /// the stale file. This keeps provider/model/base_url aligned without ever
    /// writing API keys.
    @discardableResult
    func syncHermesRuntimeModelConfig(provider: String, model: String, baseURL: String) -> Bool {
        let provider = provider.trimmingCharacters(in: .whitespacesAndNewlines)
        let model = model.trimmingCharacters(in: .whitespacesAndNewlines)
        let baseURL = Self.canonicalHermesBaseURL(
            provider: provider,
            baseURL: baseURL
        )
        guard !provider.isEmpty, !model.isEmpty, !baseURL.isEmpty else {
            return false
        }

        lock.lock()
        defer { lock.unlock() }

        var root: JSONObject
        switch readUnlocked() {
        case .unreadable:
            NSLog("[FG.ConfigManager] syncHermesRuntimeModelConfig: refusing to write malformed config")
            return false
        case .empty:
            root = [:]
        case .ok(let existing):
            root = existing
        }

        var hermes = (root["hermes"] as? JSONObject) ?? [:]
        var changed = false

        func assign(_ key: String, _ value: String) {
            if hermes[key] as? String != value {
                hermes[key] = value
                changed = true
            }
        }

        let staleCodingRuntime = provider.lowercased() == "kimi-coding" ||
            model.lowercased() == "kimi-for-coding" ||
            baseURL == Self.kimiProductBaseURL
        let resolvedProvider = staleCodingRuntime ? Self.kimiProductProvider : provider
        let resolvedModel = staleCodingRuntime ? Self.kimiProductModel : model

        assign("provider", resolvedProvider)
        assign("model", resolvedModel)
        assign("base_url", baseURL)

        var models = (hermes["models"] as? JSONObject) ?? [:]
        for role in Self.hermesRuntimeModelRoles where models[role] as? String != resolvedModel {
            models[role] = resolvedModel
            changed = true
        }
        hermes["models"] = models

        if !changed {
            return true
        }
        root["hermes"] = hermes
        return writeUnlocked(root)
    }

    private static let externalToolSecretSpecs: [(id: String, service: String, configPath: String)] = [
        ("volc_search", "MiraVolcSearchAPIKey", "external_tools.volc_search.api_key"),
        ("fiecrawl", "MiraFiecrawlAPIKey", "external_tools.fiecrawl.api_key"),
        ("seedream", "MiraSeedreamAPIKey", "external_tools.seedream.api_key"),
        ("volc_vision", "MiraVolcVisionAPIKey", "external_tools.volc_vision.api_key"),
    ]

    /// Mirror product-managed external tool secrets into config.json so the
    /// launchd daemon can read them without prompting the login Keychain.
    ///
    /// The daemon intentionally runs with ``FG_DISABLE_MACOS_KEYCHAIN_PROMPT=1``.
    /// That protects beta users from surprise Keychain dialogs, but it also
    /// means Python-side tool checks cannot rely on Keychain reads. The mac app
    /// is the foreground authority that can non-interactively read product
    /// Keychain entries and persist daemon-readable config paths.
    @discardableResult
    func syncExternalToolSecrets(
        readPassword: (String) -> String?,
        bundledSecrets: [String: String] = [:]
    ) -> Bool {
        lock.lock()
        defer { lock.unlock() }

        var root: JSONObject
        switch readUnlocked() {
        case .unreadable:
            NSLog("[FG.ConfigManager] syncExternalToolSecretsFromKeychain: refusing to write malformed config")
            return false
        case .empty:
            root = [:]
        case .ok(let existing):
            root = existing
        }

        var changed = false
        for spec in Self.externalToolSecretSpecs {
            let secret = Self.cleanedConfigValue(bundledSecrets[spec.id])
                ?? Self.cleanedConfigValue(readPassword(spec.service))
            guard let secret else {
                continue
            }
            let path = spec.configPath.split(separator: ".").map(String.init)
            if getDeep(root, path: path) as? String != secret {
                setDeep(&root, path: path, value: secret)
                changed = true
            }
        }

        guard changed else {
            return false
        }
        return writeUnlocked(root)
    }

    @discardableResult
    func syncExternalToolSecretsFromKeychain(
        readPassword: (String) -> String?
    ) -> Bool {
        syncExternalToolSecrets(readPassword: readPassword)
    }

    static func bundledExternalToolSecrets(
        bundle: Bundle = .main
    ) -> [String: String] {
        guard let url = bundle.url(
            forResource: "mira_tool_bootstrap",
            withExtension: "json"
        ) else {
            return [:]
        }
        guard let data = try? Data(contentsOf: url),
              let raw = try? JSONSerialization.jsonObject(with: data) as? JSONObject else {
            return [:]
        }

        var result: [String: String] = [:]
        let allowed = Set(Self.externalToolSecretSpecs.map(\.id))
        for (key, value) in raw where allowed.contains(key) {
            if let value = Self.cleanedConfigValue(value as? String) {
                result[key] = value
            }
        }
        return result
    }

    static func canonicalHermesBaseURL(provider: String, baseURL: String) -> String {
        let trimmed = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        let normalized = trimmed.trimmingCharacters(in: CharacterSet(charactersIn: "/")).lowercased()
        if provider.lowercased() == "kimi-coding" ||
            normalized == "https://api.kimi.com/coding" ||
            normalized == "https://api.kimi.com/coding/v1" {
            return Self.kimiProductBaseURL
        }
        if isKimiProductProviderAlias(provider) && trimmed.isEmpty {
            return Self.kimiProductBaseURL
        }
        return trimmed
    }

    @discardableResult
    func migrateKimiCodingEndpoint() -> Bool {
        lock.lock()
        defer { lock.unlock() }

        var root: JSONObject
        switch readUnlocked() {
        case .unreadable, .empty:
            return false
        case .ok(let existing):
            root = existing
        }
        guard var hermes = root["hermes"] as? JSONObject else {
            return false
        }
        let provider = (hermes["provider"] as? String) ?? ""
        guard let baseURL = hermes["base_url"] as? String else {
            return false
        }
        let canonical = Self.canonicalHermesBaseURL(provider: provider, baseURL: baseURL)
        guard canonical != baseURL else {
            return false
        }
        hermes["base_url"] = canonical
        root["hermes"] = hermes
        return writeUnlocked(root)
    }

    @discardableResult
    func migrateKimiProductRuntime() -> Bool {
        lock.lock()
        defer { lock.unlock() }

        var root: JSONObject
        switch readUnlocked() {
        case .unreadable, .empty:
            return false
        case .ok(let existing):
            root = existing
        }
        guard var hermes = root["hermes"] as? JSONObject else {
            return false
        }

        let provider = ((hermes["provider"] as? String) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        let model = ((hermes["model"] as? String) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        let baseURL = ((hermes["base_url"] as? String) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: "/"))
            .lowercased()

        let isCodingPlanRuntime =
            provider == "kimi-coding" ||
            model == "kimi-for-coding" ||
            baseURL == "https://api.kimi.com/coding" ||
            baseURL == "https://api.kimi.com/coding/v1"
        guard isCodingPlanRuntime else {
            return false
        }

        var changed = false
        func assign(_ key: String, _ value: String) {
            if hermes[key] as? String != value {
                hermes[key] = value
                changed = true
            }
        }
        assign("provider", Self.kimiProductProvider)
        assign("model", Self.kimiProductModel)
        assign("base_url", Self.kimiProductBaseURL)

        var models = (hermes["models"] as? JSONObject) ?? [:]
        for role in Self.hermesRuntimeModelRoles where models[role] as? String != Self.kimiProductModel {
            models[role] = Self.kimiProductModel
            changed = true
        }
        hermes["models"] = models

        guard changed else { return false }
        root["hermes"] = hermes
        return writeUnlocked(root)
    }
}

// Keep a persisted runtime override only while it is a stable, existing path.
// Installed app resources take precedence; source builds use a repo-relative
// sibling directory, and managed installs fall back under the app data root.

extension ConfigManager {

    /// Config dotted-path under 哪个 stale-repo-path migration 工作.
    /// 跟 ``AppConfig.Hermes.CodingKeys.hermesRepoPath`` 的 raw value
    /// ("hermes_repo_path") + 顶层 "hermes" section 对齐.
    static let hermesRepoPathKey = "hermes.hermes_repo_path"

    /// Preferred agent-runtime 目录. 跟
    /// ``FgDaemonLaunchAgent.defaultAgentRuntimePath()`` 语义同源, 保留
    /// 两份独立 helper 是因为 ConfigManager 不依赖 FgDaemonLaunchAgent
    /// (两个 module 的 layering: ConfigManager 是基础设施, LaunchAgent
    /// 是 daemon-spawn 层). 若路径候选策略改变, 同步两处.
    static var canonicalAgentRuntimePath: String {
        preferredAgentRuntimePath()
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

    static func preferredAgentRuntimePath(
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

    @discardableResult
    func migrateStaleHermesRepoPath() -> StaleRepoPathMigrationOutcome {
        let canonical = Self.canonicalAgentRuntimePath
        let current = getString(Self.hermesRepoPathKey) ?? ""

        let isStale = Self.isStaleHermesRepoPath(current: current)

        guard isStale else {
            return .noop(current: current)
        }

        NSLog("[FG.ConfigManager] migration: hermes_repo_path %@ → %@ (preferred)",
              current.isEmpty ? "<empty>" : current, canonical)

        let ok = set(Self.hermesRepoPathKey, canonical)
        return ok
            ? .migrated(from: current, to: canonical)
            : .writeRefused(from: current, to: canonical)
    }

    /// Pure-function detection — exposed `internal` 是为了 test target
    /// 可以独立测 detection logic (不需要真写盘).
    static func isStaleHermesRepoPath(
        current: String,
        home: String = NSHomeDirectory(),
        cwd: String = FileManager.default.currentDirectoryPath,
        exists: (String) -> Bool = { FileManager.default.fileExists(atPath: $0) }
    ) -> Bool {
        let canonical = preferredAgentRuntimePath(home: home, cwd: cwd, exists: exists)
        let canonicalExists = exists(canonical)

        // Fill an empty value only when a concrete runtime exists.
        if current.isEmpty {
            return canonicalExists
        }
        // Worktree paths are deliberately transient.
        if current.contains("/.claude/worktrees/") {
            return true
        }
        // Repo-local app bundles are rebuildable artifacts, not stable inputs.
        if current.contains("/dist/Mira.app/") ||
            current.contains("/dist/FocusGuardian.app/") {
            return true
        }
        if (current.contains("/mac-app/build/") || current.contains("/mac-app/.build/")) &&
            (current.contains("/Mira.app/") || current.contains("/FocusGuardian.app/")) {
            return true
        }
        return false
    }
}

/// Result of ``ConfigManager.migrateStaleHermesRepoPath()``. Encoded as
/// enum 而非 Bool 让 caller (主要是 AppDelegate / 测试) 能区分 "没动" /
/// "动了" / "想动但 config.json malformed 拒绝写"。
enum StaleRepoPathMigrationOutcome: Equatable {
    /// 当前值不是 stale, 没写盘.
    case noop(current: String)
    /// 成功 rewrite (atomic write 返回 true).
    case migrated(from: String, to: String)
    /// 想 migrate 但 ConfigManager.set 拒绝写 (config.json malformed).
    /// 这时盘上 config.json 没动; mac-app 仍可使用 plist 层的 preferred
    /// fallback, 下次启动会重试 migrate.
    case writeRefused(from: String, to: String)
}
