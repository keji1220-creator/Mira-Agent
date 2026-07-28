"""Secret-free credential resolution for Mira external tool providers."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


@dataclass(frozen=True)
class ProviderSecretResolution:
    provider: str
    secret: str
    selected_source: str | None
    key_sources: list[str]
    missing: list[str]

    @property
    def key_present(self) -> bool:
        return bool(self.secret)


_PROVIDER_SPECS: dict[str, dict[str, Any]] = {
    "volc_search": {
        "keychain": ("MiraVolcSearchAPIKey",),
        "config_paths": (
            "external_tools.volc_search.api_key",
            "web.volc_search.api_key",
            "web.volc_search_api_key",
            "volc_search_api_key",
        ),
        "env": (
            "VOLC_SEARCH_API_KEY",
            "VOLCENGINE_WEB_SEARCH_API_KEY",
            "MIRA_VOLC_SEARCH_API_KEY",
        ),
    },
    "fiecrawl": {
        "keychain": ("MiraFiecrawlAPIKey",),
        "config_paths": (
            "external_tools.fiecrawl.api_key",
            "web.fiecrawl.api_key",
            "web.fiecrawl_api_key",
            "web.firecrawl.api_key",
            "firecrawl_api_key",
            "fiecrawl_api_key",
        ),
        "env": (
            "FIECRAWL_API_KEY",
            "FIRECRAWL_API_KEY",
        ),
    },
    "seedream": {
        "keychain": ("MiraSeedreamAPIKey",),
        "config_paths": (
            "external_tools.seedream.api_key",
            "image_gen.seedream.api_key",
            "image_gen.volcano.api_key",
            "image_gen.volc_seedream.api_key",
            "seedream_api_key",
            "ark_api_key",
        ),
        "env": (
            "SEEDREAM_API_KEY",
            "VOLC_ARK_API_KEY",
            "ARK_API_KEY",
            "MIRA_SEEDREAM_API_KEY",
        ),
    },
}


def resolve_external_provider_secret(
    provider: str,
    *,
    environ: Mapping[str, str] | None = None,
    data_root: Path | str | None = None,
) -> ProviderSecretResolution:
    """Resolve a provider API key without ever returning it in health payloads.

    Priority is intentionally product-owned:
    Keychain first, FocusGuardian config second, env fallback last.
    """
    provider_id = str(provider or "").strip()
    spec = _PROVIDER_SPECS.get(provider_id)
    if spec is None:
        raise ValueError(f"Unknown external provider: {provider_id}")

    env = dict(os.environ if environ is None else environ)
    root = _resolve_data_root(data_root=data_root, environ=env)
    config = _read_json_mapping(root / "config.json") or {}

    candidates: list[tuple[str, str]] = []

    for service in spec["keychain"]:
        value = _read_macos_keychain_password(service)
        if value:
            candidates.append((f"keychain:{service}", value))

    for path in spec["config_paths"]:
        value = _config_path_value(config, path)
        if value:
            candidates.append((f"config:{path}", value))

    for name in spec["env"]:
        value = str(env.get(name) or "").strip()
        if value:
            candidates.append((f"env:{name}", value))

    selected = candidates[0] if candidates else (None, "")
    key_sources = [source for source, _value in candidates]
    return ProviderSecretResolution(
        provider=provider_id,
        secret=selected[1],
        selected_source=selected[0],
        key_sources=key_sources,
        missing=[] if candidates else ["key"],
    )


def _resolve_data_root(
    *,
    data_root: Path | str | None,
    environ: Mapping[str, str],
) -> Path:
    return Path(
        data_root
        or environ.get("FG_DATA_ROOT")
        or Path.home() / ".focusguardian"
    ).expanduser()


def _read_json_mapping(path: Path) -> Mapping[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, Mapping) else None


def _config_path_value(config: Mapping[str, Any], dotted_path: str) -> str:
    current: Any = config
    for part in dotted_path.split("."):
        if not isinstance(current, Mapping):
            return ""
        current = current.get(part)
    return str(current or "").strip()


def _read_macos_keychain_password(service: str) -> str:
    try:
        from hermes_cli.auth import _read_macos_keychain_password as _read
    except Exception:
        return ""
    try:
        return str(_read(service) or "").strip()
    except Exception:
        return ""
