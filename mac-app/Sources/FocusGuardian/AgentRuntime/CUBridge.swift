import Foundation
import Darwin

/// Computer-use IPC bridge.
///
/// **Why this exists**: ScreenCaptureKit (SCContentFilter / SCStream)
/// and AX APIs require a process connected to macOS Window Server.
/// The MCP stdio child is **not** such a process — it's spawned by
/// `claude` CLI without an NSApplication, without WindowServer, with
/// no TCC affordances. When it tries to call SCContentFilter directly,
/// `SLSGetDisplaysWithRect` inside ScreenCaptureKit hits an internal
/// assertion and SIGABRT's the child (visible to claude as
/// `MCP error -32000: Connection closed`).
///
/// Solution: the **main FocusGuardian app process** opens a Unix-domain
/// socket at `~/.focusguardian/cu.sock`. The MCP child connects to
/// that socket and forwards every computer-use request as a JSON
/// line. The main process executes the request (it has WindowServer
/// access) and writes a JSON response back.
///
/// **Wire format** (one JSON object per `\n`-terminated line):
///
///     →  {"id": "uuid", "tool": "take_ui_snapshot", "args": {...}}
///     ←  {"id": "uuid", "ok": true,  "text": "..."}
///     ←  {"id": "uuid", "ok": false, "error": "..."}
enum CUBridge {

    static var socketURL: URL {
        ConfigLoader.dataRoot.appendingPathComponent("cu.sock")
    }

    /// Tool names that MUST be routed through the bridge (i.e. cannot
    /// run in the MCP child process). These all touch ScreenCaptureKit
    /// or the AX API.
    static let routedToolNames: Set<String> = [
        // Industrial set-of-mark
        "take_ui_snapshot",
        "click_element",
        "type_in_element",
        "scroll_element",
        "wait_for_change",
        "verify_state",
        // Legacy coordinate-based
        "capture_screen",
        "list_windows",
        "list_ax_elements",
        "click",
        "type_text",
        "scroll",
        "key_press",
        "move_mouse"
    ]
}

// MARK: - Server (runs in main app process)

/// Listens on the unix socket; accepts MCP child connections; invokes
/// the requested tool **in this process** on the main thread (which
/// has Window Server access) and writes the result back.
@MainActor
final class CUBridgeServer {

    static let shared = CUBridgeServer()
    private var listenFD: Int32 = -1
    private init() {}

    /// Idempotent. Removes any stale socket file, binds, listens, and
    /// kicks off a background accept loop.
    func start() {
        guard listenFD < 0 else { return }

        try? FileManager.default.createDirectory(at: ConfigLoader.dataRoot, withIntermediateDirectories: true)
        try? FileManager.default.removeItem(at: CUBridge.socketURL)

        let path = CUBridge.socketURL.path
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else {
            Log.e(Log.session, "CUBridgeServer: socket() failed errno=\(errno)")
            return
        }
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(path.utf8)
        precondition(pathBytes.count < MemoryLayout.size(ofValue: addr.sun_path),
                     "socket path too long: \(path)")
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: CChar.self, capacity: 104) { cptr in
                for (i, b) in pathBytes.enumerated() { cptr[i] = CChar(bitPattern: b) }
                cptr[pathBytes.count] = 0
            }
        }
        let addrLen = socklen_t(MemoryLayout<sockaddr_un>.size)
        let bindRes = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, addrLen)
            }
        }
        guard bindRes == 0 else {
            Log.e(Log.session, "CUBridgeServer: bind() failed errno=\(errno) path=\(path)")
            close(fd)
            return
        }
        // Tighten permissions to the current user only — sockets default
        // to 0666 which would let any process on this Mac trigger
        // computer-use actions.
        chmod(path, 0o600)

        guard listen(fd, 8) == 0 else {
            Log.e(Log.session, "CUBridgeServer: listen() failed errno=\(errno)")
            close(fd)
            return
        }
        self.listenFD = fd
        Log.i(Log.session, "CUBridgeServer: listening on \(path)")

        DispatchQueue.global(qos: .userInitiated).async { [fd] in
            while true {
                let client = accept(fd, nil, nil)
                if client < 0 { continue }
                Self.handleClient(client)
            }
        }
    }

    /// Read line-delimited JSON requests from one MCP child, dispatch
    /// each onto the main thread, write response back. One request per
    /// connection in practice (MCP child opens fresh per tool call) but
    /// loop tolerates pipelining.
    private static func handleClient(_ fd: Int32) {
        DispatchQueue.global(qos: .userInitiated).async {
            var buffer = Data()
            var readBuf = [UInt8](repeating: 0, count: 8192)
            while true {
                let n = read(fd, &readBuf, readBuf.count)
                if n <= 0 { close(fd); return }
                buffer.append(readBuf, count: n)

                while let nl = buffer.firstIndex(of: 0x0A) {
                    let lineData = Data(buffer[buffer.startIndex..<nl])
                    buffer.removeSubrange(buffer.startIndex...nl)
                    Self.handleRequest(lineData, fd: fd)
                }
            }
        }
    }

    private static func handleRequest(_ data: Data, fd: Int32) {
        guard let req = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = req["id"] as? String,
              let tool = req["tool"] as? String
        else {
            writeResponse(["id": "?", "ok": false, "error": "malformed request"], to: fd)
            return
        }
        let args = (req["args"] as? [String: Any]) ?? [:]

        // Default path: dispatch to main thread (ScreenCaptureKit + AX
        // require it). Block this background worker on a semaphore
        // until main produced a response, then write it.
        //
        // Wire format (response):
        //   • Multi-content tool — emits a `content` array of blocks
        //     mirroring MCP's shape (text + image inline as base64),
        //     plus a flat `text` mirror of any text blocks for legacy
        //     callers that haven't been upgraded.
        //   • Text-only tool — emits both `content: [{type:text}]` AND
        //     `text: "..."` so old + new callers both work.
        let sema = DispatchSemaphore(value: 0)
        nonisolated(unsafe) var localResponse: [String: Any] = ["id": id]
        DispatchQueue.main.async {
            do {
                let blocks = try Self.dispatchOnMainMulti(tool: tool, args: args)
                localResponse["ok"] = true
                localResponse["content"] = blocks.map { $0.mcpDict }
                // Legacy mirror: concatenate any text blocks so
                // existing IPC callers that read `text` keep working.
                let textParts = blocks.compactMap { block -> String? in
                    if case .text(let s) = block { return s }
                    return nil
                }
                localResponse["text"] = textParts.joined(separator: "\n")
            } catch {
                localResponse["ok"] = false
                localResponse["error"] = error.localizedDescription
            }
            sema.signal()
        }
        sema.wait()
        writeResponse(localResponse, to: fd)
    }

    /// Look up the tool by name in the in-process registry and invoke
    /// directly. This is safe because `RuntimeMode.isMCPChild == false`
    /// in the main app, so the routing logic in MCPStdioServer's
    /// handleToolCall doesn't kick in (no infinite forward loop).
    /// Returns a list of `ToolContent` blocks. Tools that only produce
    /// text (the common case) return a single `.text(...)` block.
    /// Tools that embed an image (currently just `take_ui_snapshot`)
    /// return one `.text(...)` plus one `.image(...)`.
    @MainActor
    private static func dispatchOnMainMulti(
        tool: String, args: [String: Any]
    ) throws -> [MCPStdioServer.ToolContent] {
        // Special: health check (cheap; can run on main).
        if tool == "ping" {
            return [.text("pong")]
        }
        guard let t = MCPStdioServer.Tool.all.first(where: { $0.name == tool }) else {
            throw NSError(domain: "cu", code: 1, userInfo: [
                NSLocalizedDescriptionKey: "unknown tool: \(tool)"
            ])
        }
        if let multi = t.invokeMulti {
            return try multi(args)
        }
        return [.text(try t.invoke(args))]
    }

    private static func writeResponse(_ obj: [String: Any], to fd: Int32) {
        guard var data = try? JSONSerialization.data(withJSONObject: obj, options: []) else {
            return
        }
        data.append(0x0A)
        data.withUnsafeBytes { buf in
            _ = write(fd, buf.baseAddress, buf.count)
        }
    }
}

// MARK: - Client (runs in MCP child process)

/// Forward a tool call to the running main FG app via the Unix socket.
/// Synchronous: blocks until the response comes back. Used inside MCP
/// tool `invoke` closures that want to delegate to the main process.
enum CUBridgeClient {

    /// Forward a tool call and return the full multi-content response.
    /// Used by `MCPStdioServer.handleToolCall` so an inline image from
    /// `take_ui_snapshot` reaches Opus as an actual `image` block, not
    /// a stringified path.
    ///
    /// Wire compatibility: if the bridge replies in the legacy
    /// `{"text": "..."}` shape (e.g. an older main-app version), this
    /// wraps that into a single `.text(...)` block.
    static func callMulti(tool: String, args: [String: Any]) throws -> [MCPStdioServer.ToolContent] {
        let resp = try sendAndReceive(tool: tool, args: args)
        if let arr = resp["content"] as? [[String: Any]] {
            return arr.compactMap { MCPStdioServer.ToolContent.parse($0) }
        }
        if let text = resp["text"] as? String {
            return [.text(text)]
        }
        throw NSError(domain: "cu", code: 11, userInfo: [
            NSLocalizedDescriptionKey: "bridge response had neither content nor text"
        ])
    }

    /// Internal: open socket, write request, read one JSON line back,
    /// return the parsed dict. Throws on socket / encoding errors and
    /// on `ok=false` server responses.
    private static func sendAndReceive(tool: String, args: [String: Any]) throws -> [String: Any] {
        let path = CUBridge.socketURL.path
        guard FileManager.default.fileExists(atPath: path) else {
            throw NSError(domain: "cu", code: 2, userInfo: [
                NSLocalizedDescriptionKey: "Mira main app is not running, or its IPC socket is missing at \(path). Open Mira first, then retry the tool."
            ])
        }
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else {
            throw NSError(domain: "cu", code: 3, userInfo: [NSLocalizedDescriptionKey: "socket() failed"])
        }
        defer { close(fd) }

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(path.utf8)
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: CChar.self, capacity: 104) { cptr in
                for (i, b) in pathBytes.enumerated() { cptr[i] = CChar(bitPattern: b) }
                cptr[pathBytes.count] = 0
            }
        }
        let addrLen = socklen_t(MemoryLayout<sockaddr_un>.size)
        let connectRes = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(fd, $0, addrLen)
            }
        }
        guard connectRes == 0 else {
            throw NSError(domain: "cu", code: 4, userInfo: [
                NSLocalizedDescriptionKey: "could not connect to FG main process at \(path) (errno=\(errno)). Open the FG app first."
            ])
        }

        let id = UUID().uuidString.prefix(8).description
        let req: [String: Any] = ["id": id, "tool": tool, "args": args]
        guard var reqData = try? JSONSerialization.data(withJSONObject: req, options: []) else {
            throw NSError(domain: "cu", code: 5, userInfo: [NSLocalizedDescriptionKey: "encode failed"])
        }
        reqData.append(0x0A)
        let writeRes = reqData.withUnsafeBytes { buf in
            write(fd, buf.baseAddress, buf.count)
        }
        if writeRes < 0 {
            throw NSError(domain: "cu", code: 6, userInfo: [NSLocalizedDescriptionKey: "write failed"])
        }

        var tv = timeval(tv_sec: 30, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

        // Larger read buffer: take_ui_snapshot now embeds an inline
        // base64 PNG (~500KB encoded). At 4KB/read that was 125+ syscalls
        // per snapshot; 64KB makes it ~10.
        var buffer = Data()
        var readBuf = [UInt8](repeating: 0, count: 65536)
        while true {
            let n = read(fd, &readBuf, readBuf.count)
            if n <= 0 {
                throw NSError(domain: "cu", code: 7, userInfo: [
                    NSLocalizedDescriptionKey: "no response from FG main (read returned \(n) errno=\(errno))"
                ])
            }
            buffer.append(readBuf, count: n)
            if buffer.contains(0x0A) { break }
        }
        guard let nl = buffer.firstIndex(of: 0x0A) else {
            throw NSError(domain: "cu", code: 8, userInfo: [NSLocalizedDescriptionKey: "incomplete response"])
        }
        let lineData = Data(buffer[buffer.startIndex..<nl])
        guard let resp = try? JSONSerialization.jsonObject(with: lineData) as? [String: Any] else {
            throw NSError(domain: "cu", code: 9, userInfo: [NSLocalizedDescriptionKey: "malformed response"])
        }
        if let ok = resp["ok"] as? Bool, ok {
            return resp
        }
        let errMsg = (resp["error"] as? String) ?? "tool call failed"
        throw NSError(domain: "cu", code: 10, userInfo: [NSLocalizedDescriptionKey: errMsg])
    }
}
