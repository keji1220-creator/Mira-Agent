from __future__ import annotations

import json
from pathlib import Path

from connectors.runtime_gate import (
    connector_agent_readiness,
    connector_runtime_enabled,
    macos_pim_domain_enabled,
)


def _write_config(root: Path, connectors: dict) -> None:
    (root / "config.json").write_text(
        json.dumps({"connectors": connectors}, ensure_ascii=False),
        encoding="utf-8",
    )


def _write_lark_auth(home: Path) -> None:
    config_dir = home / ".lark-cli"
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(
        json.dumps({
            "apps": [{
                "appId": "cli_test",
                "users": [{"userOpenId": "ou_abc", "userName": "TestUser"}],
            }],
        }),
        encoding="utf-8",
    )


def _write_notion_auth(home: Path) -> None:
    auth_dir = home / ".config" / "ntn"
    auth_dir.mkdir(parents=True)
    (auth_dir / "auth.json").write_text(
        json.dumps({"workspace": "Mira"}),
        encoding="utf-8",
    )


def test_feishu_agent_readiness_defaults_enabled_but_requires_lark_auth(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    home = tmp_path / "home"
    data_root.mkdir()
    home.mkdir()

    missing_auth = connector_agent_readiness(
        "feishu",
        data_root=data_root,
        home=home,
    )
    assert missing_auth.ready is False
    assert missing_auth.enabled is True
    assert missing_auth.authorized is False
    assert missing_auth.reason == "auth_required"

    _write_lark_auth(home)
    ready = connector_agent_readiness("feishu", data_root=data_root, home=home)
    assert ready.ready is True
    assert ready.enabled is True
    assert ready.authorized is True
    assert ready.reason == "ready"

    _write_config(data_root, {"feishu": {"enabled": False}})
    disabled = connector_agent_readiness("feishu", data_root=data_root, home=home)
    assert disabled.ready is False
    assert disabled.reason == "disabled"


def test_macos_pim_agent_readiness_uses_business_toggle_without_tcc_probe(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    home = tmp_path / "home"
    data_root.mkdir()
    home.mkdir()

    assert connector_agent_readiness(
        "macos_pim",
        data_root=data_root,
        home=home,
    ).ready is True

    _write_config(data_root, {"calendar": {"enabled": True}})
    calendar_ready = connector_agent_readiness(
        "macos_pim",
        data_root=data_root,
        home=home,
    )
    assert calendar_ready.ready is True
    assert calendar_ready.authorized is True

    _write_config(data_root, {"calendar": {"enabled": False}})
    partly_disabled = connector_agent_readiness(
        "macos_pim",
        data_root=data_root,
        home=home,
    )
    assert partly_disabled.ready is True
    assert macos_pim_domain_enabled("calendar", data_root=data_root) is False
    assert macos_pim_domain_enabled("reminders", data_root=data_root) is True

    _write_config(
        data_root,
        {
            "macos_pim": {"enabled": False},
            "calendar": {"enabled": False},
            "reminders": {"enabled": False},
        },
    )
    disabled = connector_agent_readiness("macos_pim", data_root=data_root, home=home)
    assert disabled.ready is False
    assert disabled.reason == "disabled"


def test_screen_runtime_enabled_defaults_on_until_explicitly_disabled(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    data_root.mkdir()

    assert connector_runtime_enabled("screen", data_root=data_root) is True

    _write_config(data_root, {"screen": {"enabled": False}})
    assert connector_runtime_enabled("screen", data_root=data_root) is False


def test_notion_and_obsidian_require_explicit_local_configuration(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    home = tmp_path / "home"
    data_root.mkdir()
    home.mkdir()
    _write_config(
        data_root,
        {
            "feishu": {"enabled": True},
        },
    )

    assert connector_agent_readiness(
        "notion",
        data_root=data_root,
        home=home,
    ).reason == "disabled"
    assert connector_agent_readiness(
        "obsidian",
        data_root=data_root,
        home=home,
    ).reason == "disabled"

    _write_config(
        data_root,
        {
            "notion": {"enabled": True},
            "obsidian": {"enabled": True},
        },
    )

    assert connector_agent_readiness(
        "notion",
        data_root=data_root,
        home=home,
    ).reason == "auth_required"
    assert connector_agent_readiness(
        "obsidian",
        data_root=data_root,
        home=home,
    ).reason == "configuration_required"

    _write_notion_auth(home)
    _write_config(
        data_root,
        {
            "notion": {"enabled": True},
            "obsidian": {
                "enabled": True,
                "vaults": [{"id": "main", "path": str(tmp_path / "vault")}],
            },
        },
    )

    assert connector_agent_readiness("notion", data_root=data_root, home=home).ready
    assert connector_agent_readiness("obsidian", data_root=data_root, home=home).ready
