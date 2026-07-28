from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
BUILD_SCRIPT = REPO_ROOT / "mac-app" / "scripts" / "build_local_app.sh"


def test_public_local_build_never_installs_or_registers_the_app():
    script = BUILD_SCRIPT.read_text(encoding="utf-8")

    assert "LaunchServices.framework" not in script
    assert "lsregister" not in script
    assert "/Applications/" not in script
    assert '"${HOME}' not in script
    assert "MIRA_BUILD_OUT" in script


def test_public_local_build_is_explicitly_ad_hoc_and_verifies_after_signing():
    script = BUILD_SCRIPT.read_text(encoding="utf-8")

    sign_pos = script.index("codesign --force --deep --sign -")
    payload_gate_pos = script.index('"${script_dir}/verify_app_payload.sh"')
    signature_gate_pos = script.index("codesign --verify --deep --strict")

    assert sign_pos < payload_gate_pos < signature_gate_pos
    assert "Developer ID Application:" not in script
    assert "not a notarized distribution" in script
