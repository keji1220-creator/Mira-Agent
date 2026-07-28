import Foundation
import Compression

/// Streaming ASR via Volcengine SAUC bigmodel (豆包流式语音识别 2.0).
///
/// Uses WebSocket with a custom binary protocol documented at
/// https://www.volcengine.com/docs/6561/1354869 (双向流式模式).
///
/// Frame layout (big-endian for size fields):
///
///   byte 0: [protoVersion:4 | headerSize:4]   = 0x11   (v1, 4-byte header)
///   byte 1: [messageType:4 | flags:4]
///   byte 2: [serialization:4 | compression:4]
///   byte 3: 0x00  (reserved)
///   [optional 4-byte sequence number, big-endian, present when flags include 0b0001 or 0b0011]
///   payload size (4 bytes, big-endian uint32)
///   payload (compressed/raw)
///
/// Message types:
///   0b0001 = full client request (initial JSON config)
///   0b0010 = audio-only client request (PCM chunks)
///   0b1001 = full server response (JSON results)
///   0b1111 = error
///
/// Flags (lower 4 bits of byte 1):
///   0b0000 = no sequence (terminal/single-shot)
///   0b0001 = positive sequence (audio chunk in stream)
///   0b0010 = last packet, no sequence
///   0b0011 = last packet, sequence < 0 (typically -1)
///
/// We use sequence numbers throughout: 1, 2, 3, ... for positive chunks; -1 for the final chunk.
// IO/concurrency contract (see ARCHITECTURE.md):
//
// VolcASRClient runs ALL state mutation, WS callbacks, and protocol
// decode on a serial background queue (`workDQ`). Public methods are
// safe from any thread and bounce work onto workDQ. Caller-facing
// callbacks (`onPartial` / `onFinal` / `onError`) are dispatched to
// MainActor before invocation so SwiftUI consumers can update UI
// directly.
//
// Audio-recognition partial results arrive frequently during recording.
// Keeping their JSON parsing off the main runloop prevents contention
// with SwiftUI layout. The same contract applies to VolcTTSClient.
final class VolcASRClient: NSObject {

    // MARK: - Public surface

    /// Recognition result delivered as text accumulates.
    var onPartial: ((String) -> Void)?
    /// Recognition complete (server signaled finalized result OR last packet processed).
    var onFinal: ((String) -> Void)?
    /// Connection / protocol errors. Caller decides what to do.
    var onError: ((String) -> Void)?

    /// Read from any thread; backed by `_isOpen` mutated only on workDQ.
    var isOpen: Bool { workDQ.sync { _isOpen } }
    private var _isOpen: Bool = false

    /// Read from any thread.
    var lastText: String { workDQ.sync { _lastText } }
    private var _lastText: String = ""

    // MARK: - Concurrency

    /// Serial background queue for state + WS callbacks. See
    /// VolcTTSClient for the same pattern.
    private let workDQ = DispatchQueue(
        label: "ai.proactive.focusguardian.asr-ws",
        qos: .userInitiated,
    )

    private lazy var workOpQueue: OperationQueue = {
        let q = OperationQueue()
        q.maxConcurrentOperationCount = 1
        q.underlyingQueue = workDQ
        q.name = "ai.proactive.focusguardian.asr-ws.opq"
        return q
    }()

    private func onMain(_ block: @escaping () -> Void) {
        if Thread.isMainThread { block() }
        else { DispatchQueue.main.async(execute: block) }
    }

    // MARK: - Config

    struct Config {
        /// X-Api-App-Key (or X-Api-Key on the new console — the docs say
        /// the new console uses a single X-Api-Key header instead of the
        /// app+access pair).
        let appKey: String
        /// X-Api-Access-Key — only required on the old console. Pass nil
        /// to use new-console single-header auth.
        let accessKey: String?
        /// X-Api-Resource-Id, e.g. "volc.seedasr.sauc.concurrent"
        let resourceID: String
        /// e.g. "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
        ///
        /// Per docs:
        ///   - bigmodel        = bidirectional streaming (per-packet response)
        ///   - bigmodel_async  = bidirectional streaming (only emit on change — preferred)
        ///   - bigmodel_nostream = streaming-input + non-streaming output (highest quality)
        ///
        /// We use bigmodel_async as the recommended default.
        let endpoint: URL

        static func make(appKey: String,
                         accessKey: String?,
                         resourceID: String,
                         endpoint: URL = URL(string: "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async")!) -> Config {
            return Config(appKey: appKey, accessKey: accessKey,
                          resourceID: resourceID, endpoint: endpoint)
        }
    }

    private let config: Config

    init(config: Config) {
        self.config = config
        super.init()
    }

    // MARK: - WebSocket

    private var session: URLSession?
    private var task: URLSessionWebSocketTask?
    private var nextSequence: Int32 = 1
    /// Accumulator for partial UTF-8 results — server can send the whole
    /// transcript or only the new tail; we let the most recent text win.
    private var endedFromServer: Bool = false
    private var finalDelivered: Bool = false

    /// Connect + send the initial config frame. Caller follows up with
    /// `sendAudio(_:)` chunks and finally `finishAudio()`.
    func start() {
        workDQ.async { [weak self] in self?._start_onWorkQueue() }
    }

    private func _start_onWorkQueue() {
        assertOffMain()
        Log.i(Log.session, "VolcASR: start, endpoint=\(config.endpoint.absoluteString)")
        nextSequence = 1
        endedFromServer = false
        finalDelivered = false
        _lastText = ""

        var req = URLRequest(url: config.endpoint)
        req.timeoutInterval = 30
        req.setValue(config.appKey, forHTTPHeaderField: "X-Api-App-Key")
        req.setValue(config.appKey, forHTTPHeaderField: "X-Api-Key")  // new console
        if let ak = config.accessKey, !ak.isEmpty {
            req.setValue(ak, forHTTPHeaderField: "X-Api-Access-Key")
        }
        req.setValue(config.resourceID, forHTTPHeaderField: "X-Api-Resource-Id")
        req.setValue(UUID().uuidString, forHTTPHeaderField: "X-Api-Request-Id")
        req.setValue("-1", forHTTPHeaderField: "X-Api-Sequence")
        req.setValue(UUID().uuidString, forHTTPHeaderField: "X-Api-Connect-Id")

        let cfg = URLSessionConfiguration.default
        cfg.timeoutIntervalForRequest = 30
        // CRITICAL: WS callbacks land on workOpQueue, not main.
        let s = URLSession(configuration: cfg, delegate: self, delegateQueue: workOpQueue)
        let t = s.webSocketTask(with: req)
        self.session = s
        self.task = t
        t.resume()
        _isOpen = true

        // Send the initial full client request with audio + request config.
        sendInitialConfig()
        // Start receive loop.
        receiveLoop()
    }

    func sendAudio(_ pcm: Data) {
        workDQ.async { [weak self] in self?._sendAudio_onWorkQueue(pcm) }
    }

    private func _sendAudio_onWorkQueue(_ pcm: Data) {
        assertOffMain()
        guard _isOpen, let t = task else { return }
        // audio-only request, positive sequence, raw serialization, gzip compression
        let seq = nextSequence
        nextSequence &+= 1
        if seq <= 5 || seq % 20 == 0 {
            Log.i(Log.session, "VolcASR: sendAudio seq=\(seq) bytes=\(pcm.count)")
        }
        let frame = makeFrame(messageType: 0b0010,
                              flags: 0b0001,
                              serialization: 0b0000,
                              compression: 0b0001,
                              sequence: seq,
                              payload: gzip(pcm))
        t.send(.data(frame)) { [weak self] err in
            if let err = err {
                // URLSession completion handlers fire on the URLSession
                // delegate queue (workOpQueue → workDQ) when one is set.
                Log.e(Log.session, "VolcASR: send audio chunk failed seq=\(seq): \(err.localizedDescription)")
                self?._fail_onWorkQueue("send audio: \(err.localizedDescription)")
            }
        }
    }

    /// Send the trailing zero-length audio packet with a negative sequence,
    /// flags=0b0011. Server interprets this as "user is done speaking".
    ///
    /// IMPORTANT: the negative sequence number MUST be the negation of the
    /// next-expected positive sequence (== whatever `nextSequence` currently
    /// holds). So if we sent positives 1..N, the terminal sequence is
    /// -(N+1). Server cross-checks this; mismatch yields error 45000000
    /// "autoAssignedSequence (-X) mismatch sequence in request (-Y)".
    func finishAudio() {
        workDQ.async { [weak self] in self?._finishAudio_onWorkQueue() }
    }

    private func _finishAudio_onWorkQueue() {
        assertOffMain()
        guard _isOpen, let t = task else { return }
        let terminalSeq = -nextSequence
        Log.i(Log.session, "VolcASR: finishAudio (terminal seq=\(terminalSeq))")
        let frame = makeFrame(messageType: 0b0010,
                              flags: 0b0011,
                              serialization: 0b0000,
                              compression: 0b0001,
                              sequence: terminalSeq,
                              payload: gzip(Data()))
        t.send(.data(frame)) { [weak self] err in
            if let err = err {
                Log.e(Log.session, "VolcASR: send terminal failed: \(err.localizedDescription)")
                self?._fail_onWorkQueue("send terminal: \(err.localizedDescription)")
            }
        }
    }

    func close() {
        workDQ.async { [weak self] in self?._close_onWorkQueue() }
    }

    private func _close_onWorkQueue() {
        assertOffMain()
        guard _isOpen else { return }
        _isOpen = false
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        session?.invalidateAndCancel()
        session = nil
    }

    // MARK: - Protocol

    private func sendInitialConfig() {
        guard let t = task else { return }
        // Per docs: full client request, message_type=0b0001, flags=0b0001
        // (positive sequence), JSON serialization 0b0001, gzip 0b0001.
        let payload: [String: Any] = [
            "user": ["uid": "focusguardian"],
            "audio": [
                "format": "pcm",
                "rate": 16000,
                "bits": 16,
                "channel": 1,
                "codec": "raw",
                "language": "zh-CN"
            ],
            "request": [
                "model_name": "bigmodel",
                "enable_punc": true,
                "enable_itn": true,
                "show_utterances": false,
                // Force a stop after 800ms of silence so we don't wait on
                // server VAD when the user already pressed the hotkey to stop.
                "end_window_size": 800
            ]
        ]
        guard let json = try? JSONSerialization.data(withJSONObject: payload, options: []) else {
            _fail_onWorkQueue("failed to encode initial config")
            return
        }
        let seq = nextSequence
        nextSequence &+= 1
        let frame = makeFrame(messageType: 0b0001,
                              flags: 0b0001,
                              serialization: 0b0001,
                              compression: 0b0001,
                              sequence: seq,
                              payload: gzip(json))
        Log.i(Log.session, "VolcASR: sending initial config (seq=\(seq), payload=\(json.count)B)")
        t.send(.data(frame)) { [weak self] err in
            if let err = err {
                Log.e(Log.session, "VolcASR: send initial config failed: \(err.localizedDescription)")
                self?._fail_onWorkQueue("send initial config: \(err.localizedDescription)")
            }
        }
    }

    private func receiveLoop() {
        guard let t = task else { return }
        t.receive { [weak self] result in
            guard let self else { return }
            // Already on workDQ via delegateQueue=workOpQueue.
            assertOffMain()
            switch result {
            case .success(let msg):
                switch msg {
                case .data(let d):
                    self.handleFrame(d)
                case .string(let s):
                    Log.i(Log.session, "VolcASR: unexpected string frame: \(s.prefix(200))")
                @unknown default:
                    break
                }
                if self._isOpen { self.receiveLoop() }
            case .failure(let err):
                Log.e(Log.session, "VolcASR: receive error: \(err.localizedDescription)")
                if self._isOpen { self._fail_onWorkQueue("receive: \(err.localizedDescription)") }
            }
        }
    }

    private func handleFrame(_ data: Data) {
        guard data.count >= 4 else { return }
        let b0 = data[0]
        let b1 = data[1]
        let b2 = data[2]
        let _ = b0   // protoVersion + headerSize, always 0x11

        let messageType = (b1 >> 4) & 0x0F
        let flags = b1 & 0x0F
        let serialization = (b2 >> 4) & 0x0F
        let compression = b2 & 0x0F

        var p = 4
        var sequence: Int32 = 0
        // sequence present iff flags & 0x01 (i.e. 0b0001 or 0b0011)
        if (flags & 0b0001) != 0 {
            guard data.count >= p + 4 else { return }
            sequence = Int32(bigEndianBytes: data, at: p)
            p += 4
        }

        // Error frame has its own structure with error code first.
        if messageType == 0b1111 {
            guard data.count >= p + 4 else { return }
            let errCode = UInt32(bigEndianBytes: data, at: p)
            p += 4
            guard data.count >= p + 4 else { return }
            let payloadSize = UInt32(bigEndianBytes: data, at: p)
            p += 4
            let payload = data.subdata(in: p..<min(data.count, p + Int(payloadSize)))
            let body = decodeText(payload, compression: compression, serialization: serialization)
            Log.e(Log.session, "VolcASR: server error code=\(errCode) body=\(body)")
            _fail_onWorkQueue("server error \(errCode): \(body)")
            return
        }

        // Normal payload
        guard data.count >= p + 4 else { return }
        let payloadSize = UInt32(bigEndianBytes: data, at: p)
        p += 4
        let raw = data.subdata(in: p..<min(data.count, p + Int(payloadSize)))
        let body = decodeText(raw, compression: compression, serialization: serialization)

        // Last-packet flag tells us this is the final chunk.
        let isTerminal = (flags & 0b0010) != 0

        if messageType == 0b1001 {
            // full server response — body is JSON with result
            handleServerResponseJSON(body, isTerminal: isTerminal, sequence: sequence)
        }
    }

    private func handleServerResponseJSON(_ body: String, isTerminal: Bool, sequence: Int32) {
        assertOffMain()
        guard !body.isEmpty,
              let data = body.data(using: .utf8),
              let any = try? JSONSerialization.jsonObject(with: data),
              let dict = any as? [String: Any] else {
            if isTerminal { deliverFinalIfNeeded() }
            return
        }
        // Path: result.text
        if let result = dict["result"] as? [String: Any] {
            if let text = result["text"] as? String {
                _lastText = text
                let captured = text
                onMain { [weak self] in self?.onPartial?(captured) }
            }
        }
        if isTerminal {
            endedFromServer = true
            deliverFinalIfNeeded()
        }
    }

    private func deliverFinalIfNeeded() {
        assertOffMain()
        guard !finalDelivered else { return }
        finalDelivered = true
        Log.i(Log.session, "VolcASR: deliverFinal('\(_lastText)')")
        let captured = _lastText
        onMain { [weak self] in self?.onFinal?(captured) }
    }

    /// Renamed (and bg-queue-only) version of the old `fail`. Caller
    /// must already be on workDQ. Schedules `onError` on main.
    private func _fail_onWorkQueue(_ msg: String) {
        assertOffMain()
        guard _isOpen else { return }
        _isOpen = false
        onMain { [weak self] in self?.onError?(msg) }
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        session?.invalidateAndCancel()
        session = nil
    }

    // MARK: - Frame builder

    /// Builds a complete binary frame (header + optional sequence + payloadSize + payload).
    private func makeFrame(messageType: UInt8,
                           flags: UInt8,
                           serialization: UInt8,
                           compression: UInt8,
                           sequence: Int32?,
                           payload: Data) -> Data {
        var frame = Data()
        // byte 0: proto v1, header size 1*4=4 bytes
        frame.append(0x11)
        // byte 1: messageType<<4 | flags
        frame.append((messageType << 4) | (flags & 0x0F))
        // byte 2: serialization<<4 | compression
        frame.append((serialization << 4) | (compression & 0x0F))
        // byte 3: reserved
        frame.append(0x00)
        // optional sequence
        if let seq = sequence, (flags & 0b0001) != 0 {
            frame.append(seq.bigEndianBytes)
        }
        // payload size (uint32 BE)
        let size = UInt32(payload.count)
        frame.append(size.bigEndianBytes)
        frame.append(payload)
        return frame
    }

    // MARK: - Compression

    private func gzip(_ data: Data) -> Data {
        // SAUC accepts gzip-compressed payloads when compression bit = 0b0001.
        // Use Apple's `Compression` framework with COMPRESSION_ZLIB and wrap
        // with a gzip header/trailer to be safe — but in practice volcengine
        // accepts raw zlib; we use deflate + gzip framing.
        return GzipCompressor.compress(data) ?? data
    }

    private func decodeText(_ data: Data, compression: UInt8, serialization: UInt8) -> String {
        var raw = data
        if compression == 0b0001 {
            if let dec = GzipCompressor.decompress(data) { raw = dec }
        }
        return String(data: raw, encoding: .utf8) ?? ""
    }
}

// MARK: - URLSessionWebSocketDelegate

extension VolcASRClient: URLSessionWebSocketDelegate {
    func urlSession(_ session: URLSession,
                    webSocketTask: URLSessionWebSocketTask,
                    didOpenWithProtocol protocol: String?) {
        let response = webSocketTask.response as? HTTPURLResponse
        let logId = response?.value(forHTTPHeaderField: "X-Tt-Logid") ?? "?"
        Log.i(Log.session, "VolcASR: ws open, logid=\(logId)")
    }
    func urlSession(_ session: URLSession,
                    webSocketTask: URLSessionWebSocketTask,
                    didCloseWith closeCode: URLSessionWebSocketTask.CloseCode,
                    reason: Data?) {
        let reasonStr = (reason.flatMap { String(data: $0, encoding: .utf8) }) ?? ""
        Log.i(Log.session, "VolcASR: ws close code=\(closeCode.rawValue) reason=\(reasonStr)")
        if !finalDelivered { deliverFinalIfNeeded() }
    }
}

// MARK: - Endian helpers (shared with VolcTTSClient)

extension Int32 {
    init(bigEndianBytes data: Data, at offset: Int) {
        var v: UInt32 = 0
        v |= UInt32(data[offset]) << 24
        v |= UInt32(data[offset + 1]) << 16
        v |= UInt32(data[offset + 2]) << 8
        v |= UInt32(data[offset + 3])
        self = Int32(bitPattern: v)
    }
    var bigEndianBytes: Data {
        var v = UInt32(bitPattern: self).bigEndian
        return Data(bytes: &v, count: 4)
    }
}

extension UInt32 {
    init(bigEndianBytes data: Data, at offset: Int) {
        var v: UInt32 = 0
        v |= UInt32(data[offset]) << 24
        v |= UInt32(data[offset + 1]) << 16
        v |= UInt32(data[offset + 2]) << 8
        v |= UInt32(data[offset + 3])
        self = v
    }
    var bigEndianBytes: Data {
        var v = self.bigEndian
        return Data(bytes: &v, count: 4)
    }
}
