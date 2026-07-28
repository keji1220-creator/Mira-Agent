import Cocoa

// The same binary serves two roles:
//
//   1. Default — full SwiftUI app: launch with no extra args.
//
//   2. `--mcp-stdio` — stand-alone MCP (Model Context Protocol) JSON-RPC
//      server over stdio. Spawned by the bundled `claude` CLI when it
//      needs to call Focus Guardian's custom tools (ask_doubao_vision,
//      query_timeline, query_memory). No UI, no AppKit, no NSApplication.
//      Reads JSON-RPC requests on stdin, writes responses on stdout.
//
// Dispatching here (rather than two separate executables) keeps the .app
// bundle a single binary — claude finds us via an absolute path that
// stays valid as the app moves around.
let argv = CommandLine.arguments

if argv.count >= 2, argv[1] == "--mcp-stdio" {
    // MCP server mode: pure stdio I/O, no Cocoa.
    // Set the runtime flag so computer-use tool invocations know to
    // forward over the IPC socket back to the GUI app rather than
    // attempting ScreenCaptureKit / AX calls in this process (which
    // would SIGABRT — no Window Server connection here).
    RuntimeMode.isMCPChild = true
    MCPStdioServer.runForever()
    exit(0)
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
LaunchLocationGuard.enforceBeforeAppLaunch()
let delegate = AppDelegate()
app.delegate = delegate
app.run()
