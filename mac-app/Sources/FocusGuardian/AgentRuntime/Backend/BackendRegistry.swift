import Foundation

/// Single entry point for picking which `AgentBackend` is currently
/// active. Settings UI / hot-key path / dialog tab all read from this
/// instead of hard-coding `ClaudeCLIBridge`.
///
/// Beta resolution order:
///   1. Mira runtime is the product backend.
///   2. Legacy backends are debug-only behind `FG_ENABLE_LEGACY_BACKENDS=1`.
///
/// Adding a new backend = adding one case here + one source file. Call
/// sites never change.
@MainActor
final class BackendRegistry: ObservableObject {

    static let shared = BackendRegistry()

    enum BackendKind: String, CaseIterable, Codable {
        case claudeCLI = "claude_cli"
        case doubao
        case claudeAPI = "claude_api"
        case openAI = "openai"
        // Compatibility key for Mira's Hermes Agent-derived Python runtime.
        case hermes

        var displayName: String {
            switch self {
            case .claudeCLI: return "Claude CLI (本地)"
            case .doubao:    return "Doubao (火山方舟)"
            case .claudeAPI: return "Claude API"
            case .openAI:    return "OpenAI / Compatible"
            case .hermes:    return "Mira"
            }
        }
    }

    @Published private(set) var activeKind: BackendKind = .hermes

    private var instances: [BackendKind: any AgentBackend] = [:]

    private init() {
        // Resolve initial backend lazily — first .active access triggers
        // construction. We don't construct ALL backends at boot because
        // some need network credentials we may not have yet.
        self.activeKind = Self.resolveDefaultKind()
    }

    static var availableKinds: [BackendKind] {
        legacyBackendsEnabled ? BackendKind.allCases : [.hermes]
    }

    /// Currently-active backend, lazily constructed. Returns nil if the Mira
    /// runtime cannot be built; callers must surface that as a visible error
    /// instead of silently falling back to legacy CLI paths.
    var active: (any AgentBackend)? {
        if let cached = instances[activeKind] {
            return cached
        }
        if let new = makeBackend(activeKind) {
            instances[activeKind] = new
            return new
        }
        return nil
    }

    /// Programmatic switch (called from settings UI). Validates by trying
    /// to construct the backend; returns nil error string on success.
    @discardableResult
    func setActive(_ kind: BackendKind) -> String? {
        guard Self.isAllowed(kind) else {
            return "\(kind.displayName) 是 debug-only backend；默认产品路径只允许 Mira runtime。"
        }
        guard let backend = makeBackend(kind) else {
            return "无法构造 \(kind.displayName)（凭证未配置或不完整）"
        }
        instances[kind] = backend
        activeKind = kind
        Log.i(Log.session, "BackendRegistry: switched to \(kind.rawValue)")
        return nil
    }

    /// Whether a given backend kind can be constructed right now (i.e.
    /// has all the credentials it needs in config.json or env).
    func canConstruct(_ kind: BackendKind) -> Bool {
        guard Self.isAllowed(kind) else { return false }
        return makeBackend(kind) != nil
    }

    // MARK: - Construction

    private func makeBackend(_ kind: BackendKind) -> (any AgentBackend)? {
        guard Self.isAllowed(kind) else { return nil }
        switch kind {
        case .claudeCLI:
            // Always constructible — falls back to user-PATH lookup of `claude` binary
            return ClaudeCLIBackend()

        case .doubao:
            // Use the Volc Vision config if present (it carries the ARK
            // base URL + bearer key + a model id). Falls back to env.
            if let cfg = ConfigLoader.load(),
               let backend = DoubaoBackend(visionConfig: cfg.volc?.vision) {
                return backend
            }
            if let url = ProcessInfo.processInfo.environment["VOLC_BASE_URL"],
               let key = ProcessInfo.processInfo.environment["VOLC_API_KEY"],
               let model = ProcessInfo.processInfo.environment["VOLC_MODEL"] {
                return DoubaoBackend(baseURL: url, apiKey: key, model: model)
            }
            return nil

        case .claudeAPI:
            return nil

        case .openAI:
            if let url = ProcessInfo.processInfo.environment["OPENAI_BASE_URL"],
               let key = ProcessInfo.processInfo.environment["OPENAI_API_KEY"] {
                let model = ProcessInfo.processInfo.environment["OPENAI_MODEL"] ?? "gpt-4o"
                return DoubaoBackend(baseURL: url, apiKey: key, model: model)
            }
            return nil

        case .hermes:
            // Mira's Hermes Agent-derived Python daemon. Required: provider API key +
            // resolvable python interpreter + runtime script. If any of
            // those is missing, product UI surfaces a visible error rather
            // than falling back to legacy CLI paths.
            guard let cfg = HermesBackend.Config.resolve() else {
                Log.i(Log.session, "BackendRegistry: cannot construct .hermes — missing LLM API key or runtime script")
                return nil
            }
            let dispatcher = DefaultFgToolDispatcher()
            return HermesBackend(config: cfg, dispatcher: dispatcher)
        }
    }

    // MARK: - Default resolution

    private static func resolveDefaultKind() -> BackendKind {
        // 1. Env override
        if let raw = ProcessInfo.processInfo.environment["FG_AGENT_BACKEND"],
           let kind = BackendKind(rawValue: raw),
           isAllowed(kind) {
            return kind
        }
        // 2. config.json
        if let data = try? Data(contentsOf: ConfigLoader.dataRoot.appendingPathComponent("config.json")),
           let dict = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let agentDict = dict["agent"] as? [String: Any],
           let raw = agentDict["default_backend"] as? String,
           let kind = BackendKind(rawValue: raw),
           isAllowed(kind) {
            return kind
        }
        return .hermes
    }

    private static var legacyBackendsEnabled: Bool {
        ProcessInfo.processInfo.environment["FG_ENABLE_LEGACY_BACKENDS"] == "1"
    }

    private static func isAllowed(_ kind: BackendKind) -> Bool {
        kind == .hermes || legacyBackendsEnabled
    }
}
