import Foundation
import AVFoundation

/// Records audio from the default mic and streams it to a remote ASR for
/// transcription.
///
/// Backends:
///   - **VolcASR** (default, when `volc.asr` is configured): cloud streaming
///     ASR via Volcengine SAUC bigmodel. Produces good Chinese transcripts.
///   - SFSpeechRecognizer is no longer used — on macOS 26 with self-signed
///     bundles it returns "Siri and Dictation are disabled" / "No speech
///     detected" and never produces a transcript.
///
/// Audio format on the wire:
///   - 16kHz mono Int16 little-endian PCM, raw frames (no WAV header).
///   - We resample from the mic's native format (typically 48kHz Float32)
///     using AVAudioConverter. Each ~100ms chunk is shipped over the
///     WebSocket.
///
/// Privacy:
///   - Audio frames are streamed in-memory only — we never write them to disk.
///   - Audio leaves the device and goes to Volcengine for recognition. This
///     beta path uses the configured cloud recognizer instead of relying on
///     the less reliable on-device speech path.
final class SpeechCapturer {

    enum State: Equatable {
        case idle
        case starting
        case recording(partial: String)
        case finishing
        case error(String)
    }

    /// Delivered on the main queue.
    var onState: ((State) -> Void)?
    /// Final transcript when recording stops.
    var onFinal: ((String) -> Void)?
    /// Fired when an unrecoverable backend / mic / network error occurs.
    var onError: ((String) -> Void)?
    /// Backwards-compat hook from the old SFSpeech path. With VolcASR this
    /// never fires. Kept so PointingCoordinator's wire-up still compiles.
    var onSiriDictationDisabled: (() -> Void)?

    /// ASR backend config. Set this from AppDelegate after loading volc creds.
    /// When nil, the capturer fails fast with a clear message.
    var asrConfig: VolcASRClient.Config?

    private let engine = AVAudioEngine()
    private var asr: VolcASRClient?
    private var converter: AVAudioConverter?
    private var sourceFormat: AVAudioFormat?
    private let targetFormat: AVAudioFormat = {
        // 16kHz mono Int16 LE — what SAUC expects
        return AVAudioFormat(commonFormat: .pcmFormatInt16,
                             sampleRate: 16000,
                             channels: 1,
                             interleaved: true)!
    }()
    private var lastPartial: String = ""
    private var deliveredFinal: Bool = false

    /// Public state mirrored.
    private(set) var state: State = .idle {
        didSet {
            DispatchQueue.main.async { [weak self] in
                self?.onState?(self?.state ?? .idle)
            }
        }
    }

    /// Authorization helpers — only mic is required for VolcASR.
    /// (We keep the `speech` field to preserve callers; it's always treated
    /// as authorized since we don't use SFSpeechRecognizer anymore.)
    static func requestAuthorizations(_ completion: @escaping (Bool) -> Void) {
        Permissions.requestMicrophone { ok in
            DispatchQueue.main.async { completion(ok) }
        }
    }

    static func authorizationStatus() -> (mic: Bool, speech: Bool) {
        let mic = AVCaptureDevice.authorizationStatus(for: .audio) == .authorized
        // VolcASR doesn't need SpeechRecognition TCC; report true.
        return (mic, true)
    }

    func start() {
        Log.i(Log.session, "ASR(volc): start() called, current state=\(stateLabel(state))")
        guard case .idle = state else {
            Log.i(Log.session, "ASR(volc): start() bail — state is not idle")
            return
        }
        guard let cfg = asrConfig else {
            Log.e(Log.session, "ASR(volc): asrConfig is nil — please set volc.asr in config.json")
            state = .error("ASR 未配置：请在 config.json 中填 volc.asr")
            DispatchQueue.main.async { [weak self] in
                self?.onError?("ASR 未配置")
            }
            return
        }
        state = .starting
        lastPartial = ""
        deliveredFinal = false

        let micAuth = AVCaptureDevice.authorizationStatus(for: .audio).rawValue
        Log.i(Log.session, "ASR(volc): mic auth=\(micAuth)")
        guard micAuth == 3 else {
            Log.e(Log.session, "ASR(volc): mic permission missing")
            state = .error("mic permission missing")
            DispatchQueue.main.async { [weak self] in
                self?.onError?("麦克风权限未授予")
            }
            return
        }

        // Audio engine setup
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        Log.i(Log.session, "ASR(volc): mic sampleRate=\(format.sampleRate) ch=\(format.channelCount)")
        guard format.sampleRate > 0 else {
            Log.e(Log.session, "ASR(volc): mic not ready (sampleRate=0)")
            state = .error("audio device not ready")
            return
        }
        sourceFormat = format

        // Start ASR client first so the WS handshake races with audio engine
        // startup (a few hundred ms saved).
        let client = VolcASRClient(config: cfg)
        client.onPartial = { [weak self] text in
            guard let self else { return }
            self.lastPartial = text
            self.state = .recording(partial: text)
            Log.i(Log.session, "ASR(volc): partial='\(text)'")
        }
        client.onFinal = { [weak self] text in
            guard let self else { return }
            let final = text.isEmpty ? self.lastPartial : text
            Log.i(Log.session, "ASR(volc): onFinal='\(final)'")
            self.deliverFinal(final)
        }
        client.onError = { [weak self] msg in
            guard let self else { return }
            Log.e(Log.session, "ASR(volc): client error '\(msg)'")
            DispatchQueue.main.async {
                self.state = .error(msg)
                self.onError?(msg)
            }
            self.tearDownAudio()
        }
        self.asr = client
        client.start()

        // Mic tap streams 16kHz Int16 PCM out via the converter.
        let tapState = TapState()
        input.removeTap(onBus: 0)
        input.installTap(onBus: 0, bufferSize: 1600, format: format) { [weak self] buffer, _ in
            guard let self else { return }
            tapState.count += 1
            let myCount = tapState.count
            // Compute RMS for diagnostics
            if let ch = buffer.floatChannelData?[0] {
                let n = Int(buffer.frameLength)
                var sum: Float = 0
                for i in 0..<n { let v = ch[i]; sum += v * v }
                if n > 0 {
                    let rms = sqrtf(sum / Float(n))
                    if rms > tapState.maxRMS { tapState.maxRMS = rms }
                }
            }
            let pcmData = Self.downsampleToInt16Mono16k(
                source: buffer,
                sourceSampleRate: format.sampleRate
            )
            if let pcm = pcmData, !pcm.isEmpty {
                self.asr?.sendAudio(pcm)
                if myCount <= 5 || myCount % 10 == 0 {
                    Log.i(Log.session, "ASR(volc): tap #\(myCount) inFrames=\(buffer.frameLength) outBytes=\(pcm.count) peakRMS=\(String(format: "%.4f", tapState.maxRMS))")
                }
            } else {
                if myCount <= 3 {
                    Log.e(Log.session, "ASR(volc): tap #\(myCount) downsample produced no data, frameLength=\(buffer.frameLength)")
                }
            }
        }
        engine.prepare()
        do {
            try engine.start()
            Log.i(Log.session, "ASR(volc): audio engine started, isRunning=\(engine.isRunning) input.isVoiceProcessingEnabled=\(input.isVoiceProcessingEnabled)")
        } catch {
            Log.e(Log.session, "ASR(volc): audio engine failed — \(error.localizedDescription)")
            state = .error("audio engine: \(error.localizedDescription)")
            return
        }
        state = .recording(partial: "")
        Log.i(Log.session, "ASR(volc): recording, tapState=\(tapState)")
        // Probe engine status periodically so we can see if it stopped silently
        let probe = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] t in
            guard let self else { t.invalidate(); return }
            if !self.engine.isRunning {
                Log.e(Log.session, "ASR(volc): probe — engine stopped! tapCount=\(tapState.count)")
                t.invalidate()
                return
            }
            if tapState.count == 0 {
                Log.e(Log.session, "ASR(volc): probe — engine running but no taps yet, count=0")
            } else {
                Log.i(Log.session, "ASR(volc): probe — engine ok, taps=\(tapState.count) maxRMS=\(String(format: "%.4f", tapState.maxRMS))")
            }
            // Self-cancel after 30 probes (15s)
        }
        // Keep timer alive — store on self
        self.runningProbe = probe
    }
    private var runningProbe: Timer?

    /// Stop recording. Triggers final transcript delivery via `onFinal`.
    func stop() {
        Log.i(Log.session, "ASR(volc): stop() called, state=\(stateLabel(state)), lastPartial='\(lastPartial)'")
        guard case .recording = state else {
            Log.i(Log.session, "ASR(volc): stop() — not in recording, treating as cancel")
            tearDownAudio()
            asr?.close()
            asr = nil
            state = .idle
            return
        }
        state = .finishing
        tearDownAudio()
        // Tell the server we're done. It'll reply with the final transcript
        // on the WS, which routes to onFinal. If for any reason that doesn't
        // arrive within 1.5s, we fall back to lastPartial.
        asr?.finishAudio()
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
            guard let self else { return }
            if !self.deliveredFinal {
                Log.i(Log.session, "ASR(volc): 1.5s timeout — forcing deliverFinal('\(self.lastPartial)')")
                self.deliverFinal(self.lastPartial)
            }
        }
    }

    /// Cancel without delivering a final transcript.
    func cancel() {
        tearDownAudio()
        asr?.close()
        asr = nil
        state = .idle
    }

    private func deliverFinal(_ text: String) {
        guard !deliveredFinal else { return }
        deliveredFinal = true
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        Log.i(Log.session, "ASR(volc): deliverFinal('\(trimmed)') — onFinal=\(onFinal != nil)")
        DispatchQueue.main.async { [weak self] in
            self?.onFinal?(trimmed)
        }
        asr?.close()
        asr = nil
        state = .idle
    }

    private func tearDownAudio() {
        runningProbe?.invalidate()
        runningProbe = nil
        if engine.isRunning {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
        }
    }

    /// Reference-typed counter so the audio tap closure mutations are
    /// shared across invocations regardless of capture semantics.
    private final class TapState {
        var count: Int = 0
        var maxRMS: Float = 0
    }

    /// Downsample a Float32 mic buffer to 16kHz Int16 mono PCM bytes.
    ///
    /// Uses linear interpolation. Fast, good enough for ASR (telephone-grade
    /// resampling); avoids AVAudioConverter's stream-mode bug that yields
    /// output only on the first call.
    static func downsampleToInt16Mono16k(source: AVAudioPCMBuffer,
                                         sourceSampleRate: Double) -> Data? {
        guard let inPtr = source.floatChannelData?[0] else { return nil }
        let inFrames = Int(source.frameLength)
        guard inFrames > 0 else { return nil }
        let ratio = sourceSampleRate / 16000.0
        let outFrames = Int(Double(inFrames) / ratio)
        if outFrames <= 0 { return nil }
        var out = Data(count: outFrames * MemoryLayout<Int16>.size)
        out.withUnsafeMutableBytes { rawBuf in
            let dst = rawBuf.baseAddress!.assumingMemoryBound(to: Int16.self)
            for i in 0..<outFrames {
                let srcPos = Double(i) * ratio
                let i0 = Int(srcPos)
                let i1 = min(i0 + 1, inFrames - 1)
                let frac = Float(srcPos - Double(i0))
                let s = inPtr[i0] * (1 - frac) + inPtr[i1] * frac
                // Clamp + scale Float[-1, 1] → Int16
                let clamped = max(-1.0, min(1.0, s))
                dst[i] = Int16(clamped * 32767.0)
            }
        }
        return out
    }

    private func stateLabel(_ s: State) -> String {
        switch s {
        case .idle: return "idle"
        case .starting: return "starting"
        case .recording: return "recording"
        case .finishing: return "finishing"
        case .error(let m): return "error(\(m))"
        }
    }
}
