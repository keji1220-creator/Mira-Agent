"""Single source of truth for FG model selection.

Reads ``~/.focusguardian/config.json::hermes.models.<role>`` and exposes
``get_model(role)`` for callers in cron / heartbeat / dream / chat /
screen-event paths.

Legacy model settings may still exist across environment variables
(``FG_LLM_MODEL`` / ``FG_HEARTBEAT_MODEL`` / ``FG_DREAM_HOURLY_MODEL`` /
``FG_DREAM_DAILY_MODEL`` / ``FG_SCREEN_EVENT_MODEL``) plus hardcoded
and a single chat-only config field. The role-based config below centralizes
resolution while retaining compatibility with those settings.

Roles:
- "chat"          — mac-app interactive chat (macapp_stdio adapter)
- "heartbeat"     — fg.heartbeat cron job
- "dream_hourly"  — fg.dream_hourly cron job
- "dream_daily"   — fg.dream_daily cron job
- "screen_event"  — screen-event isolated session

Resolution order:
    0. launchd/mac-app runtime override (FG_LLM_PROVIDER + FG_LLM_MODEL)
    1. config.json::hermes.models.<role>           — preferred
    2. config.json::hermes.model (legacy chat-only) — for role="chat" only
    3. env var (deprecated; logs warning each call)
    4. _DEFAULTS[role] (hardcoded fallback)

Each deprecated env-var read logs a warning.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

PRODUCT_KIMI_MODEL = "kimi-k2.7-code"
PRODUCT_KIMI_PROVIDERS = {
    "kimi",
    "kimi-coding",
    "kimi-coding-cn",
    "kimi-cn",
    "moonshot",
    "moonshot-cn",
    "kimi-open-platform",
    "kimi-platform",
}
STALE_KIMI_PRODUCT_MODELS = {"kimi-for-coding", "kimi-k2.6"}

# Defaults — role → model id. Last-resort fallback when neither config.json
# nor env vars provide a value. Mira runtime uses Kimi Open
# Platform, not Kimi Coding Plan.
_DEFAULTS: Dict[str, str] = {
    "chat":         PRODUCT_KIMI_MODEL,
    "heartbeat":    PRODUCT_KIMI_MODEL,
    "dream_hourly": PRODUCT_KIMI_MODEL,
    "dream_daily":  PRODUCT_KIMI_MODEL,
    "screen_event": PRODUCT_KIMI_MODEL,
}


# Deprecated env var names per role. Order matters (first match wins).
_DEPRECATED_ENV_VARS: Dict[str, List[str]] = {
    "chat":         ["FG_LLM_MODEL", "FG_MODEL"],
    "heartbeat":    ["FG_HEARTBEAT_MODEL"],
    "dream_hourly": ["FG_DREAM_HOURLY_MODEL"],
    "dream_daily":  ["FG_DREAM_DAILY_MODEL"],
    "screen_event": ["FG_SCREEN_EVENT_MODEL", "FG_HEARTBEAT_MODEL"],
}


def _config_path() -> Path:
    """``<FG_DATA_ROOT>/config.json``, defaults to ``~/.focusguardian/config.json``."""
    root = os.environ.get("FG_DATA_ROOT") or os.path.expanduser("~/.focusguardian")
    return Path(root) / "config.json"


_cached_config: Optional[Dict] = None
_cached_config_mtime: float = 0.0


def _load_config() -> Dict:
    """Load config.json with mtime cache.

    Repeated reads in one daemon process don't re-parse on every cron
    tick. Returns ``{}`` on read errors (config not yet created /
    malformed JSON). The mtime cache invalidates automatically when the
    file is overwritten by mac-app's Settings UI.
    """
    global _cached_config, _cached_config_mtime
    path = _config_path()
    try:
        st = path.stat()
        if _cached_config is not None and st.st_mtime == _cached_config_mtime:
            return _cached_config
        with path.open("r", encoding="utf-8") as f:
            _cached_config = json.load(f)
            _cached_config_mtime = st.st_mtime
            return _cached_config
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(
            "FG config.json read failed (%s) — using defaults", e,
        )
        return {}


def get_model(role: str) -> str:
    """Resolve LLM model id for a proactive role.

    Args:
        role: one of ``chat`` / ``heartbeat`` / ``dream_hourly`` /
              ``dream_daily`` / ``screen_event``.

    Returns:
        Model id string (e.g. ``"anthropic/claude-haiku-4-5"``).

    Raises:
        ValueError: if ``role`` is not a known role.
    """
    if role not in _DEFAULTS:
        raise ValueError(
            f"unknown FG model role: {role!r}. "
            f"Known roles: {sorted(_DEFAULTS.keys())}"
        )

    # The mac app owns the launchd daemon environment. When it writes both a
    # provider and a model into that environment, those runtime fields are the
    # freshest source of truth and must beat a stale config.json left over from
    # an older provider. This is deliberately separate from the old per-role
    # env fallback below, which remains deprecated.
    runtime_provider = (os.environ.get("FG_LLM_PROVIDER") or "").strip()
    runtime_model = (os.environ.get("FG_LLM_MODEL") or "").strip()
    if runtime_provider and runtime_model:
        return _normalize_product_model(runtime_provider, runtime_model, role)

    cfg = _load_config()
    hermes = cfg.get("hermes") or {}
    models = hermes.get("models") or {}

    # 1. role-specific config — preferred
    val = models.get(role)
    if isinstance(val, str) and val.strip():
        return _normalize_product_model(hermes.get("provider"), val, role)

    # 2. legacy single-model field (chat only)
    if role == "chat":
        legacy = hermes.get("model")
        if isinstance(legacy, str) and legacy.strip():
            return _normalize_product_model(hermes.get("provider"), legacy, role)

    # 3. deprecated env vars
    for env_name in _DEPRECATED_ENV_VARS.get(role, []):
        env_val = os.environ.get(env_name)
        if env_val and env_val.strip():
            logger.warning(
                "FG model resolution: role=%r read from env %s — "
                "DEPRECATED, set config.json::hermes.models.%s instead",
                role, env_name, role,
            )
            return _normalize_product_model(None, env_val, role)

    # 4. fallback default
    return _DEFAULTS[role]


def _normalize_product_model(provider: object, model: object, role: str) -> str:
    """Collapse stale Kimi Coding model metadata into beta product default."""
    provider_l = str(provider or "").strip().lower()
    model_s = str(model or "").strip()
    if provider_l in PRODUCT_KIMI_PROVIDERS or model_s.lower() in STALE_KIMI_PRODUCT_MODELS:
        return _DEFAULTS[role]
    return model_s


def reset_cache() -> None:
    """Test helper — drop cached config so changes to config.json on disk
    take effect immediately within the same Python process."""
    global _cached_config, _cached_config_mtime
    _cached_config = None
    _cached_config_mtime = 0.0


def apply_proxy_config() -> Optional[str]:
    """Apply proxy settings from ``config.json::hermes.proxy`` to os.environ.

    Why this exists:
        Users in regions where Cloudflare/OpenRouter geo-routing causes
        upstream LLM provider failures may need to route LLM traffic through
        a VPN or proxy. A daemon process spawned by launchd
        does NOT inherit user shell env — so even if the user has
        HTTPS_PROXY set in their ~/.zshrc, the daemon won't see it.

    This function reads config.json::hermes.proxy and sets the corresponding
    process env vars. Plist-level env (HTTPS_PROXY in
    ~/Library/LaunchAgents/...gateway.plist) takes precedence — we only set
    vars that aren't already set, so config.json doesn't override an
    intentionally configured plist.

    config.json schema:
        "hermes": {
            "proxy": {
                "http":     "http://127.0.0.1:7897",
                "https":    "http://127.0.0.1:7897",
                "no_proxy": "localhost,127.0.0.1,::1,.local"
            }
        }

    Returns the HTTPS proxy URL applied, or None if no proxy configured.
    Idempotent — safe to call multiple times.
    """
    cfg = _load_config()
    proxy = (cfg.get("hermes") or {}).get("proxy")
    if not isinstance(proxy, dict):
        return None

    https_url = proxy.get("https") or proxy.get("http")
    http_url = proxy.get("http") or proxy.get("https")
    if not https_url and not http_url:
        return None

    applied: List[str] = []
    if http_url and "HTTP_PROXY" not in os.environ:
        os.environ["HTTP_PROXY"] = http_url
        applied.append("HTTP_PROXY")
    if https_url and "HTTPS_PROXY" not in os.environ:
        os.environ["HTTPS_PROXY"] = https_url
        applied.append("HTTPS_PROXY")
    no_proxy = proxy.get("no_proxy") or "localhost,127.0.0.1,::1,.local"
    if no_proxy and "NO_PROXY" not in os.environ:
        os.environ["NO_PROXY"] = no_proxy
        applied.append("NO_PROXY")

    if applied:
        logger.info(
            "FG: applied proxy from config.json (set %s; effective HTTPS_PROXY=%s)",
            ",".join(applied), os.environ.get("HTTPS_PROXY"),
        )
    else:
        logger.debug(
            "FG: config.json has hermes.proxy but env already set — skipping",
        )
    return os.environ.get("HTTPS_PROXY")


__all__ = ["get_model", "reset_cache", "apply_proxy_config"]
