"""Feishu lark-cli error classification tests."""
from __future__ import annotations

import json

from plugins.feishu import _lark

from plugins.feishu._lark import _classify, _remediation, run_lark


def test_classifies_missing_feishu_mailbox_as_resource_unavailable() -> None:
    assert _classify("API error: [1230002] user does not have email", 1) == (
        "RESOURCE_UNAVAILABLE"
    )
    assert _classify("API call failed: [4013] [15180001] user not found", 1) == (
        "RESOURCE_UNAVAILABLE"
    )
    assert _remediation("RESOURCE_UNAVAILABLE") == (
        "This Feishu resource is unavailable for the current user. "
        "Check the account, tenant, or product enablement."
    )


def test_run_lark_refuses_when_feishu_connector_is_disabled(
    tmp_path,
    monkeypatch,
) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"connectors": {"feishu": {"enabled": False}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr("plugins.feishu._lark.shutil.which", lambda _name: "/bin/lark-cli")

    def fail_subprocess(*_args, **_kwargs):
        raise AssertionError("disabled Feishu connector must not invoke lark-cli")

    monkeypatch.setattr("plugins.feishu._lark.subprocess.run", fail_subprocess)

    result = run_lark(["docs", "+search"], fmt="json")

    assert result.ok is False
    assert result.error_kind == "CONNECTOR_DISABLED"
    assert result.error == "Feishu connector is disabled"
    assert _remediation(result.error_kind) == (
        "Enable the Feishu connector in Mira Connectors before using Feishu tools."
    )


def test_run_lark_blocks_when_feishu_connector_disabled(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    (tmp_path / "config.json").write_text(
        json.dumps({"connectors": {"feishu": {"enabled": False}}}),
        encoding="utf-8",
    )

    def fail_which(_name: str) -> str:
        raise AssertionError("disabled connector must not probe lark-cli")

    monkeypatch.setattr(_lark.shutil, "which", fail_which)

    result = _lark.run_lark(["im", "+messages-send"])

    assert result.ok is False
    assert result.error_kind == "CONNECTOR_DISABLED"
    assert result.code == 0
    assert "disabled" in (result.error or "").lower()
    assert _remediation("CONNECTOR_DISABLED") == (
        "Enable the Feishu connector in Mira Connectors before using Feishu tools."
    )
