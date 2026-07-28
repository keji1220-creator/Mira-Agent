import AVFoundation
import Vision
import CoreImage
import AppKit

/// Periodic-snapshot camera sensor. Grabs a single frame from the default
/// camera every N seconds, runs on-device Vision face detection, and exposes
/// a tiny rolling state:
///
///   - `peopleInFrame: Int` — how many faces detected on the most recent frame
///   - `userPresent: Bool` — at least one face roughly centered (≈ user is at desk)
///   - `lastSampleAt: Date`
///
/// The raw frames are NEVER written to disk and NEVER sent over the network.
/// Vision processes a CVPixelBuffer in memory, we keep only the integer
/// counts. This is consistent with our "low-friction observation" promise.
final class CameraSensor: NSObject {

    static let shared = CameraSensor()

    // Public, read-only.
    private(set) var peopleInFrame: Int = 0
    private(set) var userPresent: Bool = false
    private(set) var lastSampleAt: Date = .distantPast
    private(set) var attached: Bool = false

    /// Sample interval in seconds.
    var intervalSec: TimeInterval = 30

    private let session = AVCaptureSession()
    private var videoOutput: AVCaptureVideoDataOutput?
    private let sessionQueue = DispatchQueue(label: "fg.camera.session", qos: .utility)
    private let outputQueue = DispatchQueue(label: "fg.camera.output", qos: .utility)

    /// Used to throttle: we keep the AVCaptureSession running but only
    /// process one frame every `intervalSec`.
    private var lastProcessedAt: Date = .distantPast

    /// One-shot start. Idempotent. If camera permission isn't granted, this
    /// is a no-op (the user hasn't opted in yet).
    func start() {
        guard !attached else { return }
        guard Permissions.cameraGranted() else {
            Log.i(Log.capture, "CameraSensor: not started, camera permission not granted")
            return
        }
        sessionQueue.async { [weak self] in
            self?.configureAndStart()
        }
    }

    func stop() {
        sessionQueue.async { [weak self] in
            guard let self else { return }
            self.session.stopRunning()
            for input in self.session.inputs { self.session.removeInput(input) }
            for output in self.session.outputs { self.session.removeOutput(output) }
            self.attached = false
        }
    }

    private func configureAndStart() {
        session.beginConfiguration()
        session.sessionPreset = .vga640x480   // we only need a low-res snapshot

        // Find a built-in front camera (FaceTime HD is the standard one).
        guard let device = AVCaptureDevice.default(for: .video) else {
            Log.e(Log.capture, "CameraSensor: no camera device found")
            session.commitConfiguration()
            return
        }
        do {
            let input = try AVCaptureDeviceInput(device: device)
            if session.canAddInput(input) { session.addInput(input) }
        } catch {
            Log.e(Log.capture, "CameraSensor: input error: \(error)")
            session.commitConfiguration()
            return
        }

        let output = AVCaptureVideoDataOutput()
        output.alwaysDiscardsLateVideoFrames = true
        output.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
        output.setSampleBufferDelegate(self, queue: outputQueue)
        if session.canAddOutput(output) { session.addOutput(output) }
        videoOutput = output

        session.commitConfiguration()
        session.startRunning()
        attached = true
        Log.i(Log.capture, "CameraSensor: started (\(Int(intervalSec))s/sample)")
    }

    // MARK: - Frame processing

    /// Called for every captured frame on outputQueue. We throttle here.
    fileprivate func process(pixelBuffer: CVPixelBuffer) {
        let now = Date()
        guard now.timeIntervalSince(lastProcessedAt) >= intervalSec else { return }
        lastProcessedAt = now

        let request = VNDetectFaceRectanglesRequest()
        let handler = VNImageRequestHandler(cvPixelBuffer: pixelBuffer, orientation: .up, options: [:])
        do {
            try handler.perform([request])
        } catch {
            Log.e(Log.capture, "CameraSensor: vision perform failed: \(error)")
            return
        }
        let faces = (request.results as? [VNFaceObservation]) ?? []
        let count = faces.count

        // Heuristic: user is present if at least one face is roughly centered
        // and large enough (>= 8% of the frame width).
        let present: Bool = faces.contains { f in
            let cx = f.boundingBox.midX
            let w = f.boundingBox.width
            return abs(cx - 0.5) < 0.30 && w > 0.08
        }

        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.peopleInFrame = count
            self.userPresent = present
            self.lastSampleAt = now
        }
    }

    /// One-line summary suitable for prompt injection.
    func promptSummary() -> String {
        guard attached, lastSampleAt > .distantPast else { return "" }
        let age = Int(Date().timeIntervalSince(lastSampleAt))
        if age > 5 * 60 { return "" }   // stale
        if peopleInFrame == 0 {
            return "[摄像头] \(age)s 前：镜头里没有人"
        }
        if peopleInFrame == 1 {
            return userPresent ? "[摄像头] \(age)s 前：你在工位前" : "[摄像头] \(age)s 前：镜头边缘有 1 人"
        }
        return "[摄像头] \(age)s 前：镜头里有 \(peopleInFrame) 人"
    }
}

extension CameraSensor: AVCaptureVideoDataOutputSampleBufferDelegate {
    func captureOutput(_ output: AVCaptureOutput,
                       didOutput sampleBuffer: CMSampleBuffer,
                       from connection: AVCaptureConnection) {
        guard let pb = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        process(pixelBuffer: pb)
    }
}
