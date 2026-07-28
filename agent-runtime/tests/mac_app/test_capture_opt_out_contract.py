from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
APP_DELEGATE = REPO_ROOT / "mac-app" / "Sources" / "FocusGuardian" / "AppDelegate.swift"


def _source() -> str:
    return APP_DELEGATE.read_text(encoding="utf-8")


def test_capture_opt_out_helpers_are_fail_closed() -> None:
    source = _source()
    assert 'environmentFlagEnabled("FG_PASSIVE_CAPTURE_DISABLED"' in source
    assert 'environmentFlagEnabled("FG_CAPTURE_RING_DISABLED"' in source
    assert "static func shouldStartPassiveCapture" in source
    assert "static func shouldStartCaptureRing" in source


def test_permission_refresh_respects_both_capture_opt_outs() -> None:
    source = _source()
    start = source.index("private func refreshScreenCapturePipelines")
    end = source.index("private func startCaptureSensors", start)
    body = source[start:end]

    assert "Self.shouldStartPassiveCapture()" in body
    assert "self.stream?.stop()" in body
    assert "Self.shouldStartCaptureRing()" in body
    assert "CaptureRingBuffer.shared.stop()" in body
