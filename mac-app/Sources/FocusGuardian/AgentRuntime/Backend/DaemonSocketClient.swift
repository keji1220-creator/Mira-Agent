import Foundation
import Darwin

// =============================================================================
// DaemonSocketClient — Unix domain socket client for the FG hermes daemon.
// =============================================================================
//
// Replaces the legacy `Process + Pipe(stdin/stdout)` channel between mac-app
// and `python -m hermes_cli.serve_stdio` with a connection to
// the launchd-managed `python -m gateway.run` daemon's Unix socket adapter
// (`gateway/platforms/macapp_stdio.py`).
//
// Wire protocol is identical: line-delimited JSON envelopes
//   { "id", "direction", "from", "method"|"type", "params"|"result"|... }
// — only the transport changes. HermesBackend.swift's request/response
// dispatch + streaming callbacks survive intact.
//
// Lifecycle:
//   - daemon ownership: launchd (~/Library/LaunchAgents/<label>.plist)
//   - mac-app: reconnect-on-disconnect; if the socket isn't there yet
//     (first launch / launchd hasn't started the job), retry with backoff
//   - mac-app crash: daemon survives; reconnect on relaunch
//   - daemon crash: launchd respawns; reconnect-loop picks it up
//
// Threading:
//   - One serial write queue (`writeQueue`) for `write()` syscalls
//   - One DispatchSourceRead drives inbound; emits one `onMessage` callback
//     per `\n`-terminated frame
//   - Both queues are non-main; callers serialize their own state if needed
//
// Auto-reconnect:
//   If `enableAutoReconnect()` has been called (HermesBackend turns it on
//   after the first successful connect), an EOF transitions to
//   `.reconnecting(attempt:)` and a backoff loop runs:
//
//       attempt 1 → 1s   attempt 4 → 8s
//       attempt 2 → 2s   attempt 5 → 16s
//       attempt 3 → 4s   attempt 6+ → 30s (cap)
//
//   Each attempt issues a fresh `connect()`. TCP-level connect against a
//   half-restarted daemon can succeed against a stale socket inode + then
//   EOF immediately ("zombie reconnect"): the daemon process is gone but
//   launchd hasn't rebound the socket file yet. To guard against accepting
//   a zombie, we treat a reconnect as "really done" only after the daemon
//   sends its `ready` event (the very first event on every fresh connect,
//   per the wire protocol in the runtime contract). If `confirmReady()` isn't
//   called within 5s of TCP-level connect, the attempt is failed and the
//   backoff continues.
//
//   An explicit `disconnect()` call (user-requested shutdown, backend
//   switch) cancels the backoff loop — auto-reconnect is for transparent
//   daemon-side bounces, NOT an infinite retry button.

final class DaemonSocketClient: @unchecked Sendable {

    /// Local connection state.
    ///
    /// Linear progression: `idle → connecting → connected`.
    /// Auto-reconnect path: `connected → reconnecting → connected`.
    /// Terminal: explicit `disconnect()` lands in `.disconnected(...)`.
    enum State: Equatable {
        case idle
        case connecting
        case connected
        /// Auto-reconnect in flight after EOF/read error. `attempt` is 1-based.
        case reconnecting(attempt: Int)
        case disconnected(reason: String)
    }

    // MARK: - Public API

    /// Path to the daemon's Unix socket. Set once before `connect()`.
    let socketPath: String

    /// Fired once per inbound JSON line. Caller owns parsing.
    var onMessage: ((Data) -> Void)?

    /// Fired on EVERY disconnect (transient or terminal). Callers MUST
    /// inspect `state` to distinguish: if `state` is `.reconnecting(...)`
    /// it's a transient bounce — the client is auto-reconnecting and
    /// `onReconnected` will fire when it succeeds. If `state` is
    /// `.disconnected(...)` it's terminal — caller should drop its
    /// reference and call `connect()` again to start a fresh session.
    /// (We fire on transient too because in-flight protocol state — chat
    /// continuations, tool-call buffers, request id maps — is lost on
    /// EOF regardless of whether we reconnect; protocol layers need to
    /// clean up either way.)
    var onDisconnect: ((String) -> Void)?

    /// Fired on first successful TCP-level connect of each connection
    /// attempt — i.e. as soon as `connect()` returns successfully. Note:
    /// this is BEFORE the daemon `ready` handshake. For auto-reconnect the
    /// "really alive" signal is ``onReconnected`` instead.
    var onConnect: (() -> Void)?

    /// Fired when an auto-reconnect attempt completes the daemon `ready`
    /// handshake. Carries the attempt count so callers can log it. Use
    /// this (not `onConnect`) when you need to know the daemon is back
    /// and ready to serve requests after a kickstart / crash.
    var onReconnected: ((Int) -> Void)?

    /// Current state; lock-protected, safe to read from any thread.
    var state: State {
        stateLock.lock(); defer { stateLock.unlock() }
        return _state
    }

    // MARK: - Internal state

    private let writeQueue = DispatchQueue(
        label: "ai.proactive.focusguardian.daemonSocket.write", qos: .userInitiated,
    )
    private let readQueue = DispatchQueue(
        label: "ai.proactive.focusguardian.daemonSocket.read", qos: .userInitiated,
    )
    /// Dedicated queue for the auto-reconnect backoff loop. Uses
    /// DispatchWorkItem so cancellation propagates cleanly when the user
    /// calls `disconnect()` mid-backoff.
    private let reconnectQueue = DispatchQueue(
        label: "ai.proactive.focusguardian.daemonSocket.reconnect", qos: .utility,
    )
    private let stateLock = NSLock()
    private var _state: State = .idle

    private var fd: Int32 = -1
    private var readSource: DispatchSourceRead?
    /// Inbound byte buffer; we split on `\n`. Daemon never embeds raw newlines
    /// in JSON output (encoded as `\n` escape inside strings) so this is safe.
    private var readBuffer = Data()

    // MARK: - Auto-reconnect state
    //
    // All mutated under `stateLock` to keep the state-machine atomic.

    /// User has opted into auto-reconnect; toggled on by
    /// `enableAutoReconnect()` after the first successful connect.
    private var autoReconnectEnabled: Bool = false
    /// The current backoff work item. Holding a reference lets
    /// `disconnect()` cancel a sleeping backoff cleanly.
    private var reconnectWorkItem: DispatchWorkItem?
    /// Number of failed reconnect attempts since the last `.connected`
    /// state was confirmed via `ready`. Drives the backoff schedule.
    private var reconnectAttempt: Int = 0
    /// Pending ready-handshake watchdog. We schedule this after each
    /// auto-reconnect TCP-level connect; if it fires, the daemon never
    /// said `ready` within the timeout — treat as zombie + retry.
    private var readyWatchdog: DispatchWorkItem?
    /// Set true between TCP-level connect and `confirmReady()` during an
    /// auto-reconnect cycle. Used to decide whether to fire `onReconnected`.
    private var awaitingReady: Bool = false

    /// Backoff schedule for auto-reconnect, in seconds. Indexed by
    /// `attempt - 1`; last entry is the cap and reused indefinitely.
    private static let backoffSchedule: [TimeInterval] = [1, 2, 4, 8, 16, 30]
    /// How long to wait for the daemon's `ready` event after TCP connect
    /// during an auto-reconnect cycle. Daemon's `ready` is sent before
    /// any other event on every fresh connect (the runtime contract), so a
    /// 5s ceiling is generous against cold-start Python imports.
    private static let readyTimeoutSeconds: TimeInterval = 5.0

    // MARK: - Init

    init(socketPath: String) {
        self.socketPath = socketPath
    }

    deinit {
        // Best effort cleanup. Real shutdown should call disconnect() first.
        if fd >= 0 { Darwin.close(fd) }
    }

    // MARK: - Connect / disconnect

    /// Attempt to connect to the Unix socket. Throws on failure (e.g. socket
    /// file missing, permission denied, ECONNREFUSED). Caller decides backoff.
    /// Idempotent: calling on a connected client is a no-op.
    func connect() throws {
        stateLock.lock()
        if _state == .connected || _state == .connecting {
            stateLock.unlock()
            return
        }
        _state = .connecting
        stateLock.unlock()

        try performConnect()
    }

    /// Internal worker that does the actual socket + connect + startReading
    /// work. Used by both the public `connect()` (first connect) and the
    /// auto-reconnect path. Assumes `_state` was set to `.connecting` by the
    /// caller; on success sets `.connected` and fires `onConnect`. On failure
    /// leaves `_state` as `.disconnected(reason:)` and throws so the caller
    /// can decide whether to retry.
    private func performConnect() throws {
        let sock = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard sock >= 0 else {
            let err = String(cString: strerror(errno))
            setState(.disconnected(reason: "socket() failed: \(err)"))
            throw DaemonSocketError.systemCall("socket()", err)
        }

        // sun_path is fixed-size (108 bytes on macOS). The path must fit.
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = socketPath.utf8CString
        let maxPathLen = MemoryLayout.size(ofValue: addr.sun_path) - 1  // leave NUL
        guard pathBytes.count <= maxPathLen + 1 else {  // pathBytes includes the NUL already
            Darwin.close(sock)
            setState(.disconnected(reason: "socket path too long: \(socketPath)"))
            throw DaemonSocketError.pathTooLong(socketPath, maxPathLen)
        }
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: CChar.self, capacity: maxPathLen + 1) { rebound in
                _ = pathBytes.withUnsafeBufferPointer { src in
                    memcpy(rebound, src.baseAddress, src.count)
                }
            }
        }

        var addrCopy = addr
        let result = withUnsafePointer(to: &addrCopy) { ptr -> Int32 in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                Darwin.connect(sock, sa, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        if result < 0 {
            let err = String(cString: strerror(errno))
            Darwin.close(sock)
            setState(.disconnected(reason: "connect() failed: \(err) (\(socketPath))"))
            throw DaemonSocketError.connectFailed(socketPath, err)
        }

        // Non-blocking I/O on the read side so we don't burn a thread.
        let flags = fcntl(sock, F_GETFL, 0)
        _ = fcntl(sock, F_SETFL, flags | O_NONBLOCK)

        stateLock.lock()
        self.fd = sock
        stateLock.unlock()
        startReading()
        setState(.connected)
        onConnect?()
        NSLog("[FG.DaemonSocket] connected fd=%d path=%@", sock, socketPath)
    }

    /// Close the socket cleanly and mark the client terminal — auto-reconnect
    /// (if enabled) is cancelled. Use this when the user requested shutdown
    /// or the backend is switching. Multiple calls are idempotent.
    func disconnect(reason: String = "explicit") {
        stateLock.lock()
        if case .disconnected = _state {
            stateLock.unlock()
            return
        }
        // Mark terminal up front so any racing read-EOF callback sees the
        // state change and doesn't try to start a reconnect.
        _state = .disconnected(reason: reason)
        // Disable auto-reconnect so even a queued backoff work item that
        // somehow slipped past cancellation can't restart us.
        autoReconnectEnabled = false
        let oldFd = self.fd
        self.fd = -1
        let pendingWork = reconnectWorkItem
        reconnectWorkItem = nil
        let pendingWatchdog = readyWatchdog
        readyWatchdog = nil
        reconnectAttempt = 0
        awaitingReady = false
        stateLock.unlock()

        pendingWork?.cancel()
        pendingWatchdog?.cancel()

        readSource?.cancel()
        readSource = nil
        if oldFd >= 0 {
            Darwin.shutdown(oldFd, SHUT_RDWR)
            Darwin.close(oldFd)
        }
        onDisconnect?(reason)
    }

    /// Turn on auto-reconnect for this client. After this is called, an EOF
    /// or read error on the socket triggers an exponential-backoff reconnect
    /// loop instead of a terminal `.disconnected` state.
    ///
    /// Call this AFTER the first successful `connect()` returns — initial
    /// connect failures still surface synchronously to the caller (which
    /// owns prerequisite checks like "did launchd start the daemon at all").
    /// Auto-reconnect is purely for handling daemon bounces while we WERE
    /// connected.
    ///
    /// Idempotent. Cleared automatically by `disconnect()`.
    func enableAutoReconnect() {
        stateLock.lock()
        autoReconnectEnabled = true
        stateLock.unlock()
        NSLog("[FG.DaemonSocket] auto-reconnect enabled")
    }

    /// Called by the protocol layer (HermesBackend) when it observes the
    /// daemon's `ready` event. Confirms an in-flight auto-reconnect attempt:
    /// cancels the ready-watchdog, resets the backoff counter, and fires
    /// `onReconnected(attempt)` once.
    ///
    /// Safe to call on the very first connect (when no auto-reconnect is in
    /// flight) — it's a no-op in that case.
    func confirmReady() {
        stateLock.lock()
        guard awaitingReady else {
            stateLock.unlock()
            return
        }
        let attempt = reconnectAttempt
        awaitingReady = false
        reconnectAttempt = 0
        let watchdog = readyWatchdog
        readyWatchdog = nil
        // Flip state from .reconnecting(attempt:) back to .connected if we
        // were mid-reconnect. (Initial connect already set .connected.)
        if case .reconnecting = _state {
            _state = .connected
        }
        stateLock.unlock()

        watchdog?.cancel()
        if attempt > 0 {
            NSLog("[FG.DaemonSocket] SOCKET: reconnected after %d attempts", attempt)
            onReconnected?(attempt)
        }
    }

    // MARK: - Send

    /// Encode a JSON object and write one line. Throws if not connected or on
    /// write error. Thread-safe (serialized on writeQueue).
    func sendLine(_ obj: [String: Any]) throws {
        let data: Data
        do {
            data = try JSONSerialization.data(withJSONObject: obj, options: [])
        } catch {
            throw DaemonSocketError.encodeFailed(error.localizedDescription)
        }
        var line = data
        line.append(0x0A)  // '\n'
        let lineCopy = line  // capture for the closure
        var sendErr: Error?
        let group = DispatchGroup()
        group.enter()
        writeQueue.async { [weak self] in
            defer { group.leave() }
            guard let self else {
                sendErr = DaemonSocketError.notConnected; return
            }
            self.stateLock.lock()
            let s = self._state
            let writeFd = self.fd
            self.stateLock.unlock()
            guard s == .connected, writeFd >= 0 else {
                sendErr = DaemonSocketError.notConnected
                return
            }
            var off = 0
            lineCopy.withUnsafeBytes { (buf: UnsafeRawBufferPointer) in
                let base = buf.baseAddress!.assumingMemoryBound(to: UInt8.self)
                while off < lineCopy.count {
                    let n = Darwin.write(writeFd, base + off, lineCopy.count - off)
                    if n < 0 {
                        if errno == EINTR { continue }
                        if errno == EAGAIN || errno == EWOULDBLOCK {
                            // Should not happen in practice — kernel buffer
                            // for AF_UNIX SOCK_STREAM is generous. If it does,
                            // brief spin then retry once.
                            usleep(1000)
                            continue
                        }
                        sendErr = DaemonSocketError.systemCall(
                            "write()", String(cString: strerror(errno)),
                        )
                        return
                    }
                    if n == 0 { break }
                    off += n
                }
            }
        }
        group.wait()
        if let err = sendErr {
            // Only treat ACTUAL syscall failures as disconnect — `.notConnected`
            // means we were already disconnected when the caller tried to send,
            // so we shouldn't re-trigger the disconnect machinery (would double-
            // count the reconnect attempt under auto-reconnect). Real
            // write errors (EPIPE, ECONNRESET, etc.) DO go through
            // `handleDisconnectEvent` so auto-reconnect can pick them up.
            if case DaemonSocketError.notConnected = err {
                throw err
            }
            handleDisconnectEvent(reason: "write error: \(err)")
            throw err
        }
    }

    // MARK: - Read loop

    private func startReading() {
        guard fd >= 0 else { return }
        let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: readQueue)
        source.setEventHandler { [weak self] in
            self?.handleReadable()
        }
        source.setCancelHandler { [weak self] in
            self?.readBuffer.removeAll()
        }
        readSource = source
        source.resume()
    }

    private func handleReadable() {
        // Read into a chunk buffer, append to readBuffer, drain complete lines.
        var chunk = [UInt8](repeating: 0, count: 8192)
        while true {
            stateLock.lock()
            let readFd = self.fd
            stateLock.unlock()
            guard readFd >= 0 else { return }
            let n = chunk.withUnsafeMutableBufferPointer { buf -> Int in
                Darwin.read(readFd, buf.baseAddress, buf.count)
            }
            if n > 0 {
                readBuffer.append(contentsOf: chunk[0..<n])
                drainLines()
            } else if n == 0 {
                // EOF — daemon closed the socket. Route through the
                // reconnect-aware tear-down path.
                handleDisconnectEvent(reason: "daemon closed socket (EOF)")
                return
            } else {
                // n < 0
                if errno == EINTR { continue }
                if errno == EAGAIN || errno == EWOULDBLOCK { return }
                handleDisconnectEvent(
                    reason: "read error: \(String(cString: strerror(errno)))"
                )
                return
            }
        }
    }

    // MARK: - Auto-reconnect machinery

    /// Common entry point for involuntary socket teardown (EOF / read /
    /// write error). If auto-reconnect is enabled, this routes into the
    /// backoff loop. Otherwise it falls through to the legacy terminal
    /// `disconnect()` path so any external consumer still sees the same
    /// shutdown semantics.
    private func handleDisconnectEvent(reason: String) {
        stateLock.lock()
        if case .disconnected = _state {
            // Already terminal (user called disconnect()); nothing to do.
            stateLock.unlock()
            return
        }
        // Auto-reconnect path: tear down the dead socket but keep the
        // client object alive so the caller's reference (and callbacks)
        // survives the bounce. We still fire onDisconnect — in-flight
        // protocol state (chat continuations, tool-call buffers, request
        // id maps) is gone regardless of whether we reconnect.
        if autoReconnectEnabled {
            let nextAttempt = reconnectAttempt + 1
            reconnectAttempt = nextAttempt
            _state = .reconnecting(attempt: nextAttempt)
            let oldFd = self.fd
            self.fd = -1
            // Drop any half-read frame from the dead socket — daemon will
            // resend its `ready` on reconnect; any in-flight chat is gone.
            readBuffer.removeAll()
            stateLock.unlock()

            readSource?.cancel()
            readSource = nil
            if oldFd >= 0 {
                Darwin.shutdown(oldFd, SHUT_RDWR)
                Darwin.close(oldFd)
            }

            NSLog("[FG.DaemonSocket] SOCKET: EOF (%@); scheduling reconnect", reason)
            // Tell the protocol layer that pending requests are toast.
            // HermesBackend distinguishes transient vs terminal by reading
            // `client.state` from the callback — we've already set it to
            // `.reconnecting` above, so it knows to keep the client alive.
            onDisconnect?(reason)
            scheduleNextReconnect(attempt: nextAttempt)
            return
        }
        stateLock.unlock()
        // Legacy path: no auto-reconnect → terminal.
        disconnect(reason: reason)
    }

    /// Schedule the next reconnect attempt after backoff. The work item is
    /// stored so an explicit `disconnect()` can cancel it.
    private func scheduleNextReconnect(attempt: Int) {
        let delay = backoffDelay(forAttempt: attempt)
        NSLog(
            "[FG.DaemonSocket] SOCKET: reconnect attempt %d (delay %dms)",
            attempt, Int(delay * 1000),
        )
        let work = DispatchWorkItem { [weak self] in
            self?.attemptReconnect(attempt: attempt)
        }
        stateLock.lock()
        reconnectWorkItem = work
        stateLock.unlock()
        reconnectQueue.asyncAfter(deadline: .now() + delay, execute: work)
    }

    private func backoffDelay(forAttempt attempt: Int) -> TimeInterval {
        let schedule = Self.backoffSchedule
        let idx = max(0, attempt - 1)
        return idx < schedule.count ? schedule[idx] : schedule.last!
    }

    /// Run a single reconnect attempt: TCP-level connect, arm the
    /// ready-handshake watchdog, leave the state machine in
    /// `.reconnecting(attempt:)` until `confirmReady()` flips it or the
    /// watchdog fires.
    private func attemptReconnect(attempt: Int) {
        // If user disconnected us while the work item was waiting, bail.
        // Also arm the ready-handshake watch BEFORE doing the syscalls —
        // the daemon's `ready` event can arrive in startReading()'s
        // DispatchSource event handler before performConnect() returns,
        // so `awaitingReady` must already be true when confirmReady()
        // races us.
        stateLock.lock()
        guard autoReconnectEnabled, case .reconnecting = _state else {
            stateLock.unlock()
            return
        }
        reconnectWorkItem = nil
        // attemptReconnect runs on reconnectQueue; flip state to
        // .connecting under the lock then drop the lock for the syscalls.
        _state = .connecting
        awaitingReady = true
        stateLock.unlock()

        do {
            try performConnect()
        } catch {
            NSLog(
                "[FG.DaemonSocket] reconnect attempt %d connect() failed: %@",
                attempt, "\(error)",
            )
            // Roll back to .reconnecting(attempt:) and schedule next.
            stateLock.lock()
            awaitingReady = false
            if case .disconnected = _state {
                // User killed us mid-attempt; honour it.
                stateLock.unlock()
                return
            }
            _state = .reconnecting(attempt: attempt)
            stateLock.unlock()
            scheduleNextReconnect(attempt: attempt + 1)
            return
        }

        // TCP-level connect succeeded. Arm the ready watchdog: if the
        // daemon doesn't send us a `ready` event within the timeout, this
        // is a zombie — close + try again. (If confirmReady() already
        // fired between performConnect returning and now, awaitingReady
        // is false and we should NOT arm the watchdog.)
        stateLock.lock()
        guard awaitingReady else {
            // ready already arrived during performConnect — confirmReady
            // has already done its work.
            stateLock.unlock()
            return
        }
        // performConnect set us to `.connected` (matching the first-connect
        // semantics for callers polling state) — but for auto-reconnect we
        // gate "really connected" on `ready`. Override under the lock so
        // any in-flight confirmReady sees a consistent state.
        _state = .reconnecting(attempt: attempt)
        let watchdog = DispatchWorkItem { [weak self] in
            self?.readyTimedOut(attempt: attempt)
        }
        readyWatchdog = watchdog
        stateLock.unlock()

        reconnectQueue.asyncAfter(
            deadline: .now() + Self.readyTimeoutSeconds,
            execute: watchdog,
        )
    }

    /// Watchdog: the daemon didn't say `ready` after we reconnected.
    /// Tear down the half-connection and continue backoff.
    private func readyTimedOut(attempt: Int) {
        stateLock.lock()
        // Could race with confirmReady(); if we're no longer awaiting,
        // bail.
        guard awaitingReady else {
            stateLock.unlock()
            return
        }
        guard autoReconnectEnabled else {
            stateLock.unlock()
            return
        }
        awaitingReady = false
        readyWatchdog = nil
        let oldFd = self.fd
        self.fd = -1
        stateLock.unlock()

        NSLog(
            "[FG.DaemonSocket] reconnect attempt %d: no ready event within %.0fs " +
            "(zombie daemon?), retrying",
            attempt, Self.readyTimeoutSeconds,
        )
        readSource?.cancel()
        readSource = nil
        if oldFd >= 0 {
            Darwin.shutdown(oldFd, SHUT_RDWR)
            Darwin.close(oldFd)
        }
        // Notify protocol layer in case it kept any half-state from the
        // zombie connection.
        onDisconnect?("reconnect zombie: no ready within \(Int(Self.readyTimeoutSeconds))s")
        stateLock.lock()
        _state = .reconnecting(attempt: attempt)
        stateLock.unlock()
        scheduleNextReconnect(attempt: attempt + 1)
    }

    private func drainLines() {
        // Split on 0x0A. Multiple lines may arrive in a single read.
        while let nlIdx = readBuffer.firstIndex(of: 0x0A) {
            let line = readBuffer.subdata(in: 0..<nlIdx)
            readBuffer.removeSubrange(0...nlIdx)
            // Strip a stray CR if the daemon ever writes \r\n (it doesn't, but defensive).
            var clean = line
            if clean.last == 0x0D { clean.removeLast() }
            if clean.isEmpty { continue }
            onMessage?(clean)
        }
    }

    // MARK: - State helper

    private func setState(_ new: State) {
        stateLock.lock()
        _state = new
        stateLock.unlock()
    }
}


// MARK: - Errors

enum DaemonSocketError: Error, CustomStringConvertible {
    case systemCall(String, String)
    case pathTooLong(String, Int)
    case connectFailed(String, String)
    case encodeFailed(String)
    case notConnected

    var description: String {
        switch self {
        case let .systemCall(name, err): return "\(name) failed: \(err)"
        case let .pathTooLong(path, max):
            return "socket path too long (\(path.utf8.count) > \(max)): \(path)"
        case let .connectFailed(path, err): return "connect failed (\(path)): \(err)"
        case let .encodeFailed(msg): return "JSON encode failed: \(msg)"
        case .notConnected: return "daemon socket not connected"
        }
    }
}
