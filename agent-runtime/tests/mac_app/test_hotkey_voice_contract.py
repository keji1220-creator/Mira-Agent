from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
POINTING_COORDINATOR = REPO_ROOT / "mac-app/Sources/FocusGuardian/PointingCoordinator.swift"


def _source() -> str:
    return POINTING_COORDINATOR.read_text()


def test_hotkey_voice_captures_single_submit_time_screenshot_for_hermes():
    source = _source()

    assert "includeAX: false" in source
    assert "includeCursorCrop: false" in source
    assert "includeFullScreenThumb: true" in source
    assert "includeOCR: false" in source
    assert "hotkey_screen_screenshot" in source
    assert 'label: "full_screen_thumbnail' not in source
    assert 'label: "cursor_crop' not in source


def test_hotkey_voice_does_not_persist_anchor_images_or_ax_preview():
    source = _source()

    assert '.appendingPathComponent("memory")\n                    .appendingPathComponent("anchors")' not in source
    assert "preview: String(anchor.textDescription().prefix(240))" not in source
    assert "POINT: ax[" not in source
    assert "POINT: ocr_neighborhood" not in source


def test_hotkey_voice_log_names_do_not_claim_claude_path():
    source = _source()

    assert "POINT: Hermes turn done" in source
    assert "POINT: Claude turn done" not in source
