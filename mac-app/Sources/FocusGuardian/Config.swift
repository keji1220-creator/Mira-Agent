import Foundation

struct AppConfig: Codable {
    struct LLM: Codable {
        let provider: String
        let baseURL: String
        let modelTimeline: String
        let modelReduce: String
        let modelClassify: String
        let apiKey: String

        enum CodingKeys: String, CodingKey {
            case provider
            case baseURL = "base_url"
            case modelTimeline = "model_timeline"
            case modelReduce = "model_reduce"
            case modelClassify = "model_classify"
            case apiKey = "api_key"
        }
    }
    struct Capture: Codable {
        let minCaptureGapSeconds: Double
        let sameWindowDedupSeconds: Double

        enum CodingKeys: String, CodingKey {
            case minCaptureGapSeconds = "min_capture_gap_seconds"
            case sameWindowDedupSeconds = "same_window_dedup_seconds"
        }
    }
    struct Session: Codable {
        let gapMinutes: Int
        let maxSessionHours: Int
        let flushMinutes: Int

        enum CodingKeys: String, CodingKey {
            case gapMinutes = "gap_minutes"
            case maxSessionHours = "max_session_hours"
            case flushMinutes = "flush_minutes"
        }
    }
    /// Volcengine credentials for the new ASR + Vision + TTS pipeline.
    /// Optional: when missing, the app falls back to whatever legacy path
    /// (LLMClient / SFSpeechRecognizer) is wired — though SFSpeech doesn't
    /// actually work on macOS 26 with self-signed bundles, so realistically
    /// `volc` should be present for voice features.
    struct Volc: Codable {
        struct ASR: Codable {
            let appKey: String           // X-Api-App-Key (or X-Api-Key on new console)
            let accessKey: String?       // X-Api-Access-Key (only if old console; nil on new)
            let resourceID: String       // e.g. volc.seedasr.sauc.concurrent

            enum CodingKeys: String, CodingKey {
                case appKey = "app_key"
                case accessKey = "access_key"
                case resourceID = "resource_id"
            }
        }
        struct Vision: Codable {
            let apiKey: String           // ARK Bearer token
            let model: String            // e.g. doubao-seed-1-8-251228
            let baseURL: String          // https://ark.cn-beijing.volces.com/api/v3

            enum CodingKeys: String, CodingKey {
                case apiKey = "api_key"
                case model
                case baseURL = "base_url"
            }
        }
        struct TTS: Codable {
            /// Realtime API uses appID + accessKey (X-Api-App-ID + X-Api-Access-Key)
            let appID: String
            let accessKey: String
            /// Voice (speaker) name — e.g. "zh_female_vv_jupiter_bigtts"
            let speaker: String?

            enum CodingKeys: String, CodingKey {
                case appID = "app_id"
                case accessKey = "access_key"
                case speaker
            }
        }
        let asr: ASR?
        let vision: Vision?
        let tts: TTS?
    }

    /// Hermes Python daemon configuration. Optional: when missing, the
    /// hermes backend resolves config from env (MOONSHOT_API_KEY /
    /// KIMI_CN_API_KEY) +
    /// auto-detect (which python3 / repo-relative fg_runtime.py).
    /// Used by `HermesBackend.Config.resolve()`.
    struct Hermes: Codable {
        /// Absolute path to the Python interpreter that has hermes-agent
        /// installed. Default: try common venv paths then system python3.
        let pythonInterpreter: String?
        /// Absolute path to the hermes-fg repo (agent-runtime/). The daemon
        /// is launched as `python -m hermes_cli.serve_stdio` with this dir
        /// as cwd, so all package imports resolve against the FG fork.
        /// Default: <repo>/agent-runtime, then <dataRoot>/runtime/hermes/agent-runtime.
        let hermesRepoPath: String?
        /// Provider id used by the Python daemon. Preferred product value:
        /// "moonshot-cn" (Kimi / Moonshot Open Platform). "kimi-coding"
        /// remains available only for explicit Kimi Code developer-agent use.
        /// Legacy configs may omit this and still carry only
        /// openrouter_api_key/base_url/model.
        let provider: String?
        /// Generic API key for non-legacy providers. Env override depends on
        /// provider (MOONSHOT_API_KEY for moonshot-cn; legacy providers
        /// only work behind explicit debug flags).
        let apiKey: String?
        /// Kimi / Moonshot API key. Stored separately so we can migrate away
        /// from the legacy OpenRouter-only field without overloading names.
        let kimiAPIKey: String?
        /// OpenRouter API key. Env override: `OPENROUTER_API_KEY`.
        let openRouterAPIKey: String?
        /// LLM model. Default: "anthropic/claude-opus-4-7".
        let model: String?
        /// API base URL. Product default: "https://api.moonshot.cn/v1".
        let baseURL: String?

        /// HTTP/HTTPS proxy config — forwarded into the daemon plist's
        /// EnvironmentVariables so the launchd-managed daemon can use the
        /// user's configured network proxy. launchd does not inherit the
        /// interactive shell's proxy environment.
        let proxy: Proxy?

        struct Proxy: Codable {
            let http: String?
            let https: String?
            let noProxy: String?

            enum CodingKeys: String, CodingKey {
                case http
                case https
                case noProxy = "no_proxy"
            }
        }

        enum CodingKeys: String, CodingKey {
            case pythonInterpreter = "python_interpreter"
            case hermesRepoPath = "hermes_repo_path"
            case provider
            case apiKey = "api_key"
            case kimiAPIKey = "kimi_api_key"
            case openRouterAPIKey = "openrouter_api_key"
            case model
            case baseURL = "base_url"
            case proxy
        }
    }

    /// Agent backend selection. Optional: when missing, defaults to region
    /// preset (zh → hermes, otherwise → claudeCLI). See `BackendRegistry`.
    struct Agent: Codable {
        let defaultBackend: String?       // "claude_cli" | "doubao" | "claude_api" | "openai" | "hermes"

        enum CodingKeys: String, CodingKey {
            case defaultBackend = "default_backend"
        }
    }

    let llm: LLM
    let capture: Capture
    let session: Session
    let volc: Volc?
    let hermes: Hermes?
    let agent: Agent?
}

enum ConfigLoader {
    static let configURL: URL = {
        let home = FileManager.default.homeDirectoryForCurrentUser
        return home.appendingPathComponent(".focusguardian/config.json")
    }()

    static let dataRoot: URL = {
        let home = FileManager.default.homeDirectoryForCurrentUser
        return home.appendingPathComponent(".focusguardian")
    }()

    static let captureBuffer: URL = dataRoot.appendingPathComponent("capture-buffer")
    static let memoryDir: URL = dataRoot.appendingPathComponent("memory")
    static let logsDir: URL = dataRoot.appendingPathComponent("logs")
    static let dbURL: URL = dataRoot.appendingPathComponent("index.db")

    static func ensureDirs() {
        for url in [dataRoot, captureBuffer, memoryDir, logsDir] {
            try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        }
    }

    static func load() -> AppConfig? {
        ensureDirs()
        guard let data = try? Data(contentsOf: configURL) else { return nil }
        return try? JSONDecoder().decode(AppConfig.self, from: data)
    }
}
