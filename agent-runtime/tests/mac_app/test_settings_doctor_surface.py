from __future__ import annotations

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
SETTINGS_PANE = REPO_ROOT / "mac-app/Sources/FocusGuardian/SettingsPaneView.swift"


def test_settings_pane_has_minimal_beta_doctor_section() -> None:
    source = SETTINGS_PANE.read_text(encoding="utf-8")

    assert "BetaDoctorSection" in source
    assert 'appendingPathComponent("api/beta/doctor")' in source
    assert "BetaDoctorReport" in source
    assert "BetaDoctorCheck" in source
