import Foundation

/// Process-level runtime mode flag.
///
/// The Focus Guardian binary serves THREE roles depending on argv:
///   - normal launch (no flag) — full GUI app, owns the WindowServer
///                                connection.
///   - `--mcp-stdio`           — MCP stdio server child. Spawned by
///                                `claude` CLI. Reads stdin / writes
///                                stdout in JSON-RPC. NO GUI.
///
/// Tool invocations behave differently depending on which side of the
/// IPC boundary we're on. Computer-use tools detect MCP-child mode and
/// forward over the unix socket to the GUI process; in GUI mode they
/// execute the engine directly.
enum RuntimeMode {

    /// Set by `main.swift` before any tool is constructed. Other code
    /// reads this flag to decide whether to forward over CUBridge.
    nonisolated(unsafe) static var isMCPChild: Bool = false
}
