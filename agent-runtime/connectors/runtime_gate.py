"""Connector readiness gates for Agent runtime paths.

This module is intentionally separate from ``connectors.control_plane``:
control-plane rows are product/UI view state, while this module answers the
runtime question "may the Agent expose or run this connector now?".
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

_DEFAULT_ENABLED_CONNECTORS = frozenset({
    # Match the user-visible beta connector control plane default: visible
    # connectors are desired-on until the business layer writes enabled=false.
    "feishu",
    "screen",
    "macos_pim",
    "calendar",
    "reminders",
})


@dataclass(frozen=True)
class ConnectorReadiness:
    connector_id: str
    enabled: bool
    authorized: bool
    ready: bool
    reason: str


def connector_data_root() -> Path:
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        return Path(explicit).expanduser()
    try:
        from hermes_cli.config import get_hermes_home

        hermes_home = get_hermes_home()
        default_hermes_home = Path.home() / ".hermes"
        if (
            hermes_home != default_hermes_home
            or (hermes_home / "config.json").exists()
            or hermes_home.name == ".focusguardian"
        ):
            return hermes_home
    except Exception:
        pass
    return Path.home() / ".focusguardian"


def _config_json(data_root: Path | str | None = None) -> dict[str, Any]:
    root = Path(data_root).expanduser() if data_root is not None else connector_data_root()
    try:
        data = json.loads((root / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _explicit_enabled_value(
    connector_id: str,
    *,
    config: Mapping[str, Any] | None = None,
    data_root: Path | str | None = None,
) -> bool | None:
    entry = _connector_entry(connector_id, config=config, data_root=data_root)
    if entry is None or "enabled" not in entry:
        return None
    return _truthy(entry.get("enabled"))


def _connector_entry(
    connector_id: str,
    *,
    config: Mapping[str, Any] | None = None,
    data_root: Path | str | None = None,
) -> Mapping[str, Any] | None:
    cfg = dict(config) if isinstance(config, Mapping) else _config_json(data_root)
    connectors = cfg.get("connectors")
    if not isinstance(connectors, Mapping):
        return None
    value = connectors.get(connector_id)
    return value if isinstance(value, Mapping) else None


def connector_runtime_enabled(
    connector_id: str,
    *,
    config: Mapping[str, Any] | None = None,
    data_root: Path | str | None = None,
) -> bool:
    """Return true only when business state explicitly enables a connector."""
    normalized = str(connector_id or "").strip().lower()
    if normalized == "macos_pim":
        global_value = _explicit_enabled_value("macos_pim", config=config, data_root=data_root)
        if global_value is not None:
            return global_value
        return any(
            macos_pim_domain_enabled(name, config=config, data_root=data_root)
            for name in ("calendar", "reminders")
        )
    explicit = _explicit_enabled_value(normalized, config=config, data_root=data_root)
    if explicit is None:
        return normalized in _DEFAULT_ENABLED_CONNECTORS
    return explicit


def macos_pim_domain_enabled(
    domain: str,
    *,
    config: Mapping[str, Any] | None = None,
    data_root: Path | str | None = None,
) -> bool:
    """Domain toggle inherits from ``macos_pim`` unless explicitly set."""
    normalized = str(domain or "").strip().lower()
    if normalized not in {"calendar", "reminders"}:
        return False
    explicit = _explicit_enabled_value(normalized, config=config, data_root=data_root)
    if explicit is not None:
        return explicit
    global_value = _explicit_enabled_value("macos_pim", config=config, data_root=data_root)
    if global_value is not None:
        return global_value
    return normalized in _DEFAULT_ENABLED_CONNECTORS


def feishu_auth_configured(*, home: Path | str | None = None) -> bool:
    root = Path(home).expanduser() if home is not None else Path.home()
    path = root / ".lark-cli" / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    apps = data.get("apps") if isinstance(data, dict) else None
    if not isinstance(apps, list):
        return False
    for app in apps:
        if not isinstance(app, Mapping):
            continue
        users = app.get("users")
        if not isinstance(users, list):
            continue
        for user in users:
            if not isinstance(user, Mapping):
                continue
            if str(user.get("userOpenId") or user.get("userName") or "").strip():
                return True
    return False


def notion_auth_configured(*, home: Path | str | None = None) -> bool:
    root = Path(home).expanduser() if home is not None else Path.home()
    return (root / ".config" / "ntn" / "auth.json").is_file()


def obsidian_vault_configured(
    *,
    config: Mapping[str, Any] | None = None,
    data_root: Path | str | None = None,
) -> bool:
    entry = _connector_entry("obsidian", config=config, data_root=data_root)
    if entry is None:
        return False
    vaults = entry.get("vaults")
    return isinstance(vaults, list) and bool(vaults)


def connector_agent_readiness(
    connector_id: str,
    *,
    config: Mapping[str, Any] | None = None,
    data_root: Path | str | None = None,
    home: Path | str | None = None,
) -> ConnectorReadiness:
    normalized = str(connector_id or "").strip().lower()
    enabled = connector_runtime_enabled(
        normalized,
        config=config,
        data_root=data_root,
    )
    if not enabled:
        return ConnectorReadiness(normalized, False, False, False, "disabled")

    if normalized == "feishu":
        authorized = feishu_auth_configured(home=home)
        return ConnectorReadiness(
            normalized,
            True,
            authorized,
            authorized,
            "ready" if authorized else "auth_required",
        )

    if normalized == "notion":
        authorized = notion_auth_configured(home=home)
        return ConnectorReadiness(
            normalized,
            True,
            authorized,
            authorized,
            "ready" if authorized else "auth_required",
        )

    if normalized == "obsidian":
        configured = obsidian_vault_configured(config=config, data_root=data_root)
        return ConnectorReadiness(
            normalized,
            True,
            configured,
            configured,
            "ready" if configured else "configuration_required",
        )

    if normalized == "macos_pim":
        return ConnectorReadiness(normalized, True, True, True, "ready")

    return ConnectorReadiness(normalized, enabled, True, enabled, "ready")
