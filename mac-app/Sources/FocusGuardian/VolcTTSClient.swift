import Foundation
import AVFoundation

/// Text-to-speech via Volcengine "Bidirectional Stream TTS"
/// (双向流式 TTS).
///
/// Endpoint: `wss://openspeech.bytedance.com/api/v3/tts/bidirection`
/// Resource:  `volc.service_type.10029`  (DuplexSynthesizeResourceStandard)
///
/// Wire format is the same 4-byte binary header used by VolcASRClient:
///
///   byte 0: 0x11             (version=1, header_size=4)
///   byte 1: messageType<<4 | flags
///   byte 2: serialization<<4 | compression
///   byte 3: 0x00 (reserved)
///   [optional 4-byte event id when flags & 0b0100]
///   [optional 4-byte session-id-size + session_id when in a session]
///   payload size (4 bytes BE)
///   payload (JSON or raw binary depending on messageType)
///
/// Client events (we send):
///   1   StartConnection             {}
///   100 StartSession                BidirectionalTTS namespace + speaker
///   200 TaskRequest                 one per text chunk — server begins
///                                   synthesizing immediately
///   102 FinishSession               {}
///   2   FinishConnection            {}
///
/// Server messages we receive:
///   50  ConnectionStarted
///   51  ConnectionFailed
///   150 SessionStarted
///   152 SessionFinished
///   153 SessionFailed
///   350 TTSSentenceStart            (informational, JSON metadata)
///   351 TTSSentenceEnd
///   359 TTSEnded
///   ---- AudioOnlyServer (msgType=0b1011) — raw PCM bytes in payload.
///        This is the audio. NOT a JSON event.
///   599 ServerError
///
/// Public API:
///   beginStream()            — open a fresh WS session
///   appendChunk(text)        — push another text chunk; server starts
///                              streaming audio back as soon as it has
///                              the first chunk.
///   endStream()              — signal "no more text coming"; server
///                              will finish synthesizing and send
///                              SessionFinished.
///   speak(text)              — convenience: begin + append + end.
///   cancel()                 — tear everything down immediately.
// IO/concurrency contract (see ARCHITECTURE.md):
//
// VolcTTSClient is NOT @MainActor. The websocket delegate, every state
// mutation, and every per-frame decode runs on a serial background
// queue (`workDQ` — see below). Public methods are safe to call from
// any thread; they bounce work onto workDQ. Caller-facing callbacks
// (`onError` / `onSpeakStart` / `onSpeakEnd`) are dispatched to
// MainActor before invocation so SwiftUI consumers can update UI
// directly without re-bridging.
//
// Keeping websocket work off the main actor prevents receive callbacks
// (one per audio frame during TTS streaming) from decoding gzip and PCM
// inline on the main runloop, where they would contend with UI updates.
final class VolcTTSClient: NSObject {

    // MARK: - Public

    var onError: ((String) -> Void)?
    var onSpeakStart: (() -> Void)?
    var onSpeakEnd: (() -> Void)?

    /// Read from any thread. Backed by `_isSpeaking` which is mutated
    /// only on workDQ; reads use a brief sync to workDQ to avoid
    /// torn reads. Cheap (microseconds) — fine for callers.
    var isSpeaking: Bool {
        workDQ.sync { _isSpeaking }
    }
    private var _isSpeaking: Bool = false

    // MARK: - Concurrency

    /// Serial background queue: ALL state mutation + WS callback
    /// handling + audio decode happens here. Class is non-isolated;
    /// public methods bounce onto this queue so caller doesn't care.
    private let workDQ = DispatchQueue(
        label: "ai.proactive.focusguardian.tts-ws",
        qos: .userInitiated,
    )

    /// OperationQueue wrapper for URLSession.delegateQueue (which
    /// requires OperationQueue, not DispatchQueue). Backed by workDQ
    /// so all WS callbacks land on the same serial queue as our state.
    private lazy var workOpQueue: OperationQueue = {
        let q = OperationQueue()
        q.maxConcurrentOperationCount = 1
        q.underlyingQueue = workDQ
        q.name = "ai.proactive.focusguardian.tts-ws.opq"
        return q
    }()

    /// Bridge a caller callback to MainActor. Public callbacks are
    /// expected to update UI state, so we always invoke them on main.
    private func onMain(_ block: @escaping () -> Void) {
        if Thread.isMainThread { block() }
        else { DispatchQueue.main.async(execute: block) }
    }

    // MARK: - Config

    struct Config {
        let appID: String
        let accessKey: String
        /// e.g. "zh_female_vv_jupiter_bigtts"
        let speaker: String
        let endpoint: URL

        static func make(appID: String, accessKey: String, speaker: String?) -> Config {
            return Config(appID: appID,
                          accessKey: accessKey,
                          speaker: speaker ?? "zh_female_vv_uranus_bigtts",
                          endpoint: URL(
                            string: "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
                          )!)
        }
    }

    private let config: Config
    init(config: Config) {
        self.config = config
        super.init()
    }

    // MARK: - State

    private var session: URLSession?
    private var task: URLSessionWebSocketTask?
    private var sessionID: String = ""
    private var connectID: String = ""
    /// True once 150 SessionStarted has been observed; before that, any
    /// chunks the caller pushes need to be queued in `queuedChunks`.
    private var sessionReady: Bool = false
    /// Chunks pushed via `appendChunk` while we were still waiting for
    /// SessionStarted.
    private var queuedChunks: [String] = []
    /// True if the caller called endStream() before SessionStarted —
    /// once SessionStarted arrives we drain queuedChunks then send the
    /// FinishSession frame.
    private var pendingFinishAfterDrain: Bool = false
    /// Sum of PCM samples (per channel) scheduled into the player so
    /// far. Drives the teardown delay — we don't tear the engine down
    /// until enough wall-clock has passed for the queue to drain.
    private var totalScheduledSamples: Int = 0
    /// Wall-clock time at which the last buffer was scheduled. Combined
    /// with `totalScheduledSamples` → estimated end-of-playback.
    private var lastScheduleAt: Date = .distantPast
    /// True after server's ConnectionFinished (52) — the recv loop is
    /// expected to see a socket-close error any moment; we should NOT
    /// route that into fail() because fail() kills the player while
    /// audio is still draining.
    private var gracefulShutdown: Bool = false

    // MARK: - Audio output

    private let audioEngine = AVAudioEngine()
    private let player = AVAudioPlayerNode()
    /// PCM s16le, 24kHz, mono — matches the format we ask the server for.
    private let serverAudioFormat: AVAudioFormat = AVAudioFormat(
        commonFormat: .pcmFormatInt16,
        sampleRate: 24000,
        channels: 1,
        interleaved: true)!
    /// AVAudioEngine player wants Float32; we convert each chunk on receive.
    private let playbackFormat: AVAudioFormat = AVAudioFormat(
        commonFormat: .pcmFormatFloat32,
        sampleRate: 24000,
        channels: 1,
        interleaved: false)!

    // MARK: - Public speak API

    /// One-shot: speak the entire text. Internally just begins a stream,
    /// pushes one chunk, and ends.
    func speak(_ text: String) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        // Single dispatch — the three sub-calls each go through
        // workDQ.async themselves, but we batch here so they enqueue
        // back-to-back without re-hopping.
        workDQ.async { [weak self] in
            self?._beginStream_onWorkQueue()
            self?._appendChunk_onWorkQueue(trimmed)
            self?._endStream_onWorkQueue()
        }
    }

    /// Open a WS session and prepare to receive incremental text chunks.
    /// Use with `appendChunk(_:)` and `endStream()` to stream a long
    /// answer — the server begins synthesizing audio as soon as the
    /// first chunk arrives, so playback starts before the LLM is done
    /// generating.
    func beginStream() {
        workDQ.async { [weak self] in
            self?._beginStream_onWorkQueue()
        }
    }

    private func _beginStream_onWorkQueue() {
        assertOffMain()
        _cancel_onWorkQueue()     // tear down anything in flight
        Log.i(Log.session, "TTS: beginStream")
        sessionReady = false
        queuedChunks.removeAll()
        pendingFinishAfterDrain = false
        totalScheduledSamples = 0
        lastScheduleAt = .distantPast
        gracefulShutdown = false
        sessionID = UUID().uuidString
        connectID = UUID().uuidString

        do {
            try setupAudioEngine()
        } catch {
            Log.e(Log.session, "TTS: audio engine setup failed: \(error.localizedDescription)")
            let msg = "音频引擎启动失败：\(error.localizedDescription)"
            onMain { [weak self] in self?.onError?(msg) }
            return
        }

        var req = URLRequest(url: config.endpoint)
        req.timeoutInterval = 30
        req.setValue(config.appID, forHTTPHeaderField: "X-Api-App-Id")
        req.setValue(config.accessKey, forHTTPHeaderField: "X-Api-Access-Key")
        let resourceID = ProcessInfo.processInfo
            .environment["FG_TTS_RESOURCE_ID"] ?? "seed-tts-2.0"
        req.setValue(resourceID, forHTTPHeaderField: "X-Api-Resource-Id")
        req.setValue(connectID, forHTTPHeaderField: "X-Api-Connect-Id")

        let cfg = URLSessionConfiguration.default
        cfg.timeoutIntervalForRequest = 30
        // CRITICAL: delegateQueue = workOpQueue (NOT .main). All WS
        // callbacks (didOpen, didReceive, didClose) will land on our
        // serial background queue → no main-thread blocking.
        let s = URLSession(configuration: cfg, delegate: self, delegateQueue: workOpQueue)
        let t = s.webSocketTask(with: req)
        self.session = s
        self.task = t
        _isSpeaking = true
        t.resume()

        sendStartConnection()
        receiveLoop()
    }

    /// Push another text chunk into the active stream. Auto-opens a
    /// session on the first chunk if `beginStream()` hasn't been called
    /// — important for bidirection TTS, which kicks the session if it
    /// stays silent for too long after SessionStarted. Holding the WS
    /// open while waiting for the LLM's first token is unsafe; we
    /// instead let the first chunk be the trigger so the handshake and
    /// first TaskRequest happen back-to-back.
    func appendChunk(_ text: String) {
        workDQ.async { [weak self] in
            self?._appendChunk_onWorkQueue(text)
        }
    }

    private func _appendChunk_onWorkQueue(_ text: String) {
        assertOffMain()
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        if !_isSpeaking {
            // Lazy open on first content. Caller can still call
            // beginStream() explicitly if it wants WS warm-up to
            // happen earlier (e.g. for sounds it knows are coming
            // imminently), but for the LLM-streaming path the
            // safest pattern is just-in-time open.
            _beginStream_onWorkQueue()
        }
        if sessionReady {
            sendTaskRequest(trimmed)
        } else {
            queuedChunks.append(trimmed)
        }
    }

    /// Mark the end of the streamed text. The server will finish synthesizing
    /// any remaining chunks and emit TTSEnded → SessionFinished, after which
    /// we close the connection.
    func endStream() {
        workDQ.async { [weak self] in
            self?._endStream_onWorkQueue()
        }
    }

    private func _endStream_onWorkQueue() {
        assertOffMain()
        guard _isSpeaking else { return }
        if sessionReady {
            sendStreamTerminator()
        } else {
            pendingFinishAfterDrain = true
        }
    }

    private func sendStreamTerminator() {
        sendFinishSession()
    }

    func cancel() {
        workDQ.async { [weak self] in
            self?._cancel_onWorkQueue()
        }
    }

    private func _cancel_onWorkQueue() {
        assertOffMain()
        if _isSpeaking {
            Log.i(Log.session, "TTS: cancel")
        }
        _isSpeaking = false
        sessionReady = false
        queuedChunks.removeAll()
        pendingFinishAfterDrain = false
        gracefulShutdown = false
        if player.isPlaying { player.stop() }
        if audioEngine.isRunning { audioEngine.stop() }
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        session?.invalidateAndCancel()
        session = nil
    }

    private func setupAudioEngine() throws {
        if audioEngine.attachedNodes.contains(player) {
            audioEngine.detach(player)
        }
        audioEngine.attach(player)
        audioEngine.connect(player, to: audioEngine.mainMixerNode, format: playbackFormat)
        audioEngine.prepare()
        try audioEngine.start()
        player.play()
    }

    // MARK: - Sending events

    private func sendStartConnection() {
        let frame = makeFrame(messageType: 0b0001,
                              flags: 0b0100,
                              serialization: 0b0001,
                              compression: 0b0000,
                              eventID: 1,
                              sessionID: nil,
                              payload: "{}".data(using: .utf8)!)
        send(frame, label: "StartConnection")
    }

    private func sendStartSession() {
        let body: [String: Any] = [
            "user": ["uid": "mira-agent"],
            "event": 100,
            "req_params": [
                "speaker": config.speaker,
                "audio_params": [
                    "format": "pcm",
                    "sample_rate": 24000,
                    "speech_rate": 0,
                    "loudness_rate": 0
                ]
            ]
        ]
        let payload = try! JSONSerialization.data(withJSONObject: body, options: [])
        let frame = makeFrame(messageType: 0b0001,
                              flags: 0b0100,
                              serialization: 0b0001,
                              compression: 0b0000,
                              eventID: 100,
                              sessionID: sessionID,
                              payload: payload)
        send(frame, label: "StartSession")
    }

    /// Push one text chunk. Server starts synthesizing immediately and
    /// streams TTSResponse (event=352, msgType=0b1011) audio frames back.
    /// Multiple TaskRequests in a row append text to the same session;
    /// the doc explicitly recommends streaming token-fragments straight
    /// in (no client-side sentence batching) — the server handles
    /// glueing fragments into sentences for synthesis.
    private func sendTaskRequest(_ text: String) {
        let body: [String: Any] = [
            "event": 200,
            "req_params": [
                "text": text,
                "speaker": config.speaker
            ]
        ]
        let payload = try! JSONSerialization.data(withJSONObject: body, options: [])
        let frame = makeFrame(messageType: 0b0001,
                              flags: 0b0100,
                              serialization: 0b0001,
                              compression: 0b0000,
                              eventID: 200,
                              sessionID: sessionID,
                              payload: payload)
        send(frame, label: "TaskRequest")
    }

    private func sendFinishSession() {
        let frame = makeFrame(messageType: 0b0001,
                              flags: 0b0100,
                              serialization: 0b0001,
                              compression: 0b0000,
                              eventID: 102,
                              sessionID: sessionID,
                              payload: "{}".data(using: .utf8)!)
        send(frame, label: "FinishSession")
    }

    private func sendFinishConnection() {
        let frame = makeFrame(messageType: 0b0001,
                              flags: 0b0100,
                              serialization: 0b0001,
                              compression: 0b0000,
                              eventID: 2,
                              sessionID: nil,
                              payload: "{}".data(using: .utf8)!)
        send(frame, label: "FinishConnection")
    }

    private func send(_ data: Data, label: String) {
        guard let t = task else { return }
        Log.i(Log.session, "TTS: → \(label) (\(data.count) bytes)")
        t.send(.data(data)) { err in
            if let err = err {
                Log.e(Log.session, "TTS: send '\(label)' failed: \(err.localizedDescription)")
            }
        }
    }

    // MARK: - Receiving

    private func receiveLoop() {
        guard let t = task else { return }
        t.receive { [weak self] result in
            guard let self else { return }
            // delegateQueue = workOpQueue → this callback is already on
            // workDQ. No actor hop needed; state mutation is race-free
            // because all writes are serialized through this same queue.
            assertOffMain()
            switch result {
            case .success(let msg):
                switch msg {
                case .data(let d):
                    self.handleFrame(d)
                case .string(let s):
                    Log.i(Log.session, "TTS: unexpected string frame: \(s.prefix(200))")
                @unknown default: break
                }
                if self._isSpeaking { self.receiveLoop() }
            case .failure(let err):
                if self.gracefulShutdown {
                    // Expected — server already sent us
                    // ConnectionFinished and is closing the
                    // socket. Don't tear down the player here;
                    // the case 52 handler is doing a properly
                    // delayed teardown so the buffered audio
                    // finishes playing.
                    Log.i(Log.session, "TTS: recv ended after graceful shutdown (\(err.localizedDescription))")
                } else if self._isSpeaking {
                    Log.e(Log.session, "TTS: receive error: \(err.localizedDescription)")
                    self._fail_onWorkQueue("recv: \(err.localizedDescription)")
                }
            }
        }
    }

    private func handleFrame(_ data: Data) {
        guard data.count >= 4 else { return }
        let b1 = data[1]
        let b2 = data[2]
        let messageType = (b1 >> 4) & 0x0F
        let flags = b1 & 0x0F
        let serialization = (b2 >> 4) & 0x0F
        let compression = b2 & 0x0F

        var p = 4
        // sequence
        if (flags & 0b0001) != 0 { p += 4 }
        // Error frames carry NO event id — they're [4B errorCode]
        // [4B payloadSize] [payload]. Handle them up front so we don't
        // accidentally consume the error code as an event id.
        if messageType == 0b1111 {
            guard data.count >= p + 4 else { return }
            let errCode = UInt32(bigEndianBytes: data, at: p); p += 4
            guard data.count >= p + 4 else { return }
            let psz = UInt32(bigEndianBytes: data, at: p); p += 4
            let raw = data.subdata(in: p..<min(data.count, p + Int(psz)))
            var body = raw
            if compression == 0b0001, let dec = GzipCompressor.decompress(raw) { body = dec }
            let s = String(data: body, encoding: .utf8) ?? "<binary>"
            Log.e(Log.session, "TTS: ← ERROR frame errorCode=\(errCode) payload=\(s.prefix(400))")
            _fail_onWorkQueue("server error \(errCode): \(s)")
            return
        }
        // event id
        var eventID: UInt32 = 0
        if (flags & 0b0100) != 0 {
            guard data.count >= p + 4 else { return }
            eventID = UInt32(bigEndianBytes: data, at: p); p += 4
        }
        // For server messages of Connect type (50/51/52) the payload comes
        // right after event id (no session id). For Session+ (>=150) we
        // expect session_id_size + session_id immediately following.
        if eventID >= 150 {
            guard data.count >= p + 4 else { return }
            let sidSize = UInt32(bigEndianBytes: data, at: p); p += 4
            p += Int(sidSize)
        }
        // payload size
        guard data.count >= p + 4 else { return }
        let payloadSize = UInt32(bigEndianBytes: data, at: p); p += 4
        let raw = data.subdata(in: p..<min(data.count, p + Int(payloadSize)))

        var body = raw
        if compression == 0b0001, let dec = GzipCompressor.decompress(raw) { body = dec }

        Log.i(Log.session, "TTS: ← event=\(eventID) msgType=\(messageType) payloadBytes=\(body.count)")

        // AudioOnlyServer (messageType = 0b1011) carries raw PCM bytes
        // and does NOT have an event id we route on — recognize it by
        // message type alone. The bigtts protocol uses this for every
        // audio frame.
        if messageType == 0b1011 {
            playPCM(body)
            return
        }

        switch eventID {
        case 50:
            Log.i(Log.session, "TTS: ConnectionStarted")
            sendStartSession()
        case 51:
            let s = String(data: body, encoding: .utf8) ?? ""
            _fail_onWorkQueue("ConnectionFailed: \(s)")
        case 150:
            Log.i(Log.session, "TTS: SessionStarted")
            sessionReady = true
            onMain { [weak self] in self?.onSpeakStart?() }
            // Drain anything queued before SessionStarted.
            for chunk in queuedChunks {
                sendTaskRequest(chunk)
            }
            queuedChunks.removeAll()
            if pendingFinishAfterDrain {
                pendingFinishAfterDrain = false
                sendStreamTerminator()
            }
        case 153:
            let s = String(data: body, encoding: .utf8) ?? ""
            _fail_onWorkQueue("SessionFailed: \(s)")
        case 350:
            Log.i(Log.session, "TTS: TTSSentenceStart")
        case 351:
            Log.i(Log.session, "TTS: TTSSentenceEnd")
        case 352:
            // TTSResponse — the bigtts protocol delivers audio with
            // event=352 AND messageType=0b1011 (audio-only response).
            // The msgType=0b1011 short-circuit above already handles
            // that path; if we land here on event 352 it means the
            // serialization was JSON (rare — usually a terminator
            // marker), nothing to play.
            break
        case 359:
            Log.i(Log.session, "TTS: TTSEnded")
        case 152:
            Log.i(Log.session, "TTS: SessionFinished — winding down")
            sessionReady = false
            sendFinishConnection()
        case 52:
            Log.i(Log.session, "TTS: ConnectionFinished")
            // We've finished cleanly. The recv loop will see the
            // socket close any moment now — flip a flag so it doesn't
            // cry about it and tear the player down underneath us.
            gracefulShutdown = true
            // We've scheduled some N samples of PCM into the player.
            // Wait until they've actually played out before stopping
            // the engine, otherwise we cut off the answer mid-sentence.
            //
            // Hard 0.5s drain from server's last frame is not enough —
            // we routinely buffer 5-10 seconds of audio ahead. Compute
            // the actual end-of-playback time from total samples
            // scheduled, plus a 300ms safety pad for the audio
            // hardware to finish its last buffer.
            let totalDuration = Double(totalScheduledSamples) / 24000.0
            let elapsedSinceFirstSchedule: Double = {
                // We don't track the first schedule wall time, so use
                // the last schedule time as the upper bound on "audio
                // is still being received" — anything scheduled after
                // that point we'd have caught. This is conservative.
                let now = Date()
                return min(now.timeIntervalSince(lastScheduleAt), totalDuration)
            }()
            let drainSeconds = max(0.3, totalDuration - elapsedSinceFirstSchedule + 0.3)
            Log.i(Log.session, "TTS: waiting \(String(format: "%.2f", drainSeconds))s for \(totalScheduledSamples) samples (\(String(format: "%.2f", totalDuration))s) to drain")
            // Schedule the teardown on workDQ (NOT main) — state mutation
            // must stay on the serial queue. Use asyncAfter on a queue
            // that supports it: we use main + then bounce to workDQ.
            DispatchQueue.main.asyncAfter(deadline: .now() + drainSeconds) { [weak self] in
                self?.workDQ.async {
                    guard let self else { return }
                    assertOffMain()
                    self._isSpeaking = false
                    self.player.stop()
                    self.audioEngine.stop()
                    self.task?.cancel(with: .goingAway, reason: nil)
                    self.task = nil
                    self.session?.invalidateAndCancel()
                    self.session = nil
                    self.onMain { [weak self] in self?.onSpeakEnd?() }
                    Log.i(Log.session, "TTS: teardown done")
                }
            }
        case 599:
            let s = String(data: body, encoding: .utf8) ?? ""
            _fail_onWorkQueue("ServerError: \(s)")
        default:
            // Other events — log but ignore.
            break
        }
    }

    private func playPCM(_ data: Data) {
        guard data.count >= 2 else { return }
        let frameCount = data.count / 2
        guard let buf = AVAudioPCMBuffer(pcmFormat: playbackFormat,
                                         frameCapacity: AVAudioFrameCount(frameCount)) else { return }
        buf.frameLength = AVAudioFrameCount(frameCount)
        guard let dst = buf.floatChannelData?[0] else { return }
        data.withUnsafeBytes { rawPtr in
            let intPtr = rawPtr.bindMemory(to: Int16.self)
            for i in 0..<frameCount {
                dst[i] = Float(intPtr[i]) / 32768.0
            }
        }
        // Guard against engine having stopped between speak() calls.
        if !audioEngine.isRunning {
            do {
                try audioEngine.start()
            } catch {
                Log.e(Log.session, "TTS: engine restart failed: \(error.localizedDescription)")
            }
        }
        if !player.isPlaying { player.play() }
        player.scheduleBuffer(buf, completionHandler: nil)
        totalScheduledSamples += frameCount
        lastScheduleAt = Date()
        Log.i(Log.session, "TTS: scheduled \(frameCount) frames (\(data.count) bytes PCM, total=\(totalScheduledSamples) samples)")
    }

    /// Renamed (and bg-queue-only) version of the old `fail`. Caller
    /// must already be on workDQ. Schedules `onError` on main.
    private func _fail_onWorkQueue(_ msg: String) {
        assertOffMain()
        guard _isSpeaking else { return }
        _isSpeaking = false
        Log.e(Log.session, "TTS: fail '\(msg)'")
        onMain { [weak self] in self?.onError?(msg) }
        if player.isPlaying { player.stop() }
        if audioEngine.isRunning { audioEngine.stop() }
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        session?.invalidateAndCancel()
        session = nil
    }

    // MARK: - Frame builder

    private func makeFrame(messageType: UInt8,
                           flags: UInt8,
                           serialization: UInt8,
                           compression: UInt8,
                           eventID: UInt32?,
                           sessionID: String?,
                           payload: Data) -> Data {
        var f = Data()
        f.append(0x11)
        f.append((messageType << 4) | (flags & 0x0F))
        f.append((serialization << 4) | (compression & 0x0F))
        f.append(0x00)
        if let eid = eventID, (flags & 0b0100) != 0 {
            f.append(eid.bigEndianBytes)
        }
        if let sid = sessionID, !sid.isEmpty {
            let sidData = sid.data(using: .utf8) ?? Data()
            f.append(UInt32(sidData.count).bigEndianBytes)
            f.append(sidData)
        }
        f.append(UInt32(payload.count).bigEndianBytes)
        f.append(payload)
        return f
    }
}

extension VolcTTSClient: URLSessionWebSocketDelegate {
    nonisolated func urlSession(_ session: URLSession,
                                webSocketTask: URLSessionWebSocketTask,
                                didOpenWithProtocol protocol: String?) {
        let logId = (webSocketTask.response as? HTTPURLResponse)?
            .value(forHTTPHeaderField: "X-Tt-Logid") ?? "?"
        Log.i(Log.session, "TTS: ws open, logid=\(logId)")
    }
    nonisolated func urlSession(_ session: URLSession,
                                webSocketTask: URLSessionWebSocketTask,
                                didCloseWith closeCode: URLSessionWebSocketTask.CloseCode,
                                reason: Data?) {
        let reasonStr = reason.flatMap { String(data: $0, encoding: .utf8) } ?? ""
        Log.i(Log.session, "TTS: ws close code=\(closeCode.rawValue) reason=\(reasonStr)")
    }
}
