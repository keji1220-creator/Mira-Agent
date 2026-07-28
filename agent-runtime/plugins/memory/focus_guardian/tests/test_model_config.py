"""Tests for plugins.memory.focus_guardian.model_config.

The resolver must:
- read role-specific model from config.json::hermes.models.<role>
- fall back to legacy chat-only field config.json::hermes.model for role=chat
- fall back to deprecated env vars (with WARN log) for any role
- fall back to hardcoded default if nothing else set
- raise ValueError on unknown role
- cache by mtime so repeated reads in one process don't reparse
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict

import pytest

from plugins.memory.focus_guardian import model_config


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Each test gets a fresh tmp dir as FG_DATA_ROOT + cache reset."""
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    # Clear any leaked deprecated env vars from outer environment
    for env_name in (
        "FG_LLM_MODEL", "FG_MODEL",
        "FG_LLM_PROVIDER",
        "FG_HEARTBEAT_MODEL",
        "FG_DREAM_HOURLY_MODEL", "FG_DREAM_DAILY_MODEL",
        "FG_SCREEN_EVENT_MODEL",
    ):
        monkeypatch.delenv(env_name, raising=False)
    model_config.reset_cache()
    yield
    model_config.reset_cache()


def _write_config(tmp_path: Path, payload: Dict[str, Any]) -> None:
    (tmp_path / "config.json").write_text(json.dumps(payload), encoding="utf-8")


# ---------------------------------------------------------------------------
# Role-specific config takes precedence
# ---------------------------------------------------------------------------


def test_role_specific_config_wins(tmp_path):
    _write_config(tmp_path, {
        "hermes": {
            "models": {
                "heartbeat": "openai/gpt-4o-mini",
                "chat": "anthropic/claude-opus-4.6",
            },
        },
    })
    assert model_config.get_model("heartbeat") == "openai/gpt-4o-mini"
    assert model_config.get_model("chat") == "anthropic/claude-opus-4.6"


def test_role_specific_with_whitespace_is_stripped(tmp_path):
    _write_config(tmp_path, {
        "hermes": {"models": {"heartbeat": "  openai/gpt-4o-mini  "}},
    })
    assert model_config.get_model("heartbeat") == "openai/gpt-4o-mini"


# ---------------------------------------------------------------------------
# Legacy single-model field for chat
# ---------------------------------------------------------------------------


def test_legacy_chat_field_used_when_no_role_specific(tmp_path):
    _write_config(tmp_path, {
        "hermes": {"model": "anthropic/claude-sonnet-4.6"},
    })
    assert model_config.get_model("chat") == "anthropic/claude-sonnet-4.6"


def test_legacy_field_does_not_apply_to_other_roles(tmp_path):
    _write_config(tmp_path, {"hermes": {"model": "should-not-apply"}})
    # heartbeat shouldn't fall back to hermes.model — that's chat-only
    assert model_config.get_model("heartbeat") == "kimi-k2.7-code"


def test_role_specific_overrides_legacy_chat(tmp_path):
    _write_config(tmp_path, {
        "hermes": {
            "model": "old-legacy",
            "models": {"chat": "new-explicit"},
        },
    })
    assert model_config.get_model("chat") == "new-explicit"


# ---------------------------------------------------------------------------
# Deprecated env var fallback (with WARN log)
# ---------------------------------------------------------------------------


def test_env_var_fallback_logs_deprecation(tmp_path, monkeypatch, caplog):
    # No config.json in this tmp dir
    monkeypatch.setenv("FG_HEARTBEAT_MODEL", "env-only-model")
    model_config.reset_cache()

    with caplog.at_level(logging.WARNING, logger="plugins.memory.focus_guardian.model_config"):
        result = model_config.get_model("heartbeat")

    assert result == "env-only-model"
    log_text = " ".join(r.message for r in caplog.records)
    assert "DEPRECATED" in log_text
    assert "FG_HEARTBEAT_MODEL" in log_text
    assert "heartbeat" in log_text


def test_chat_env_var_priority(tmp_path, monkeypatch):
    # FG_LLM_MODEL has priority over FG_MODEL
    monkeypatch.setenv("FG_MODEL", "secondary")
    monkeypatch.setenv("FG_LLM_MODEL", "primary")
    model_config.reset_cache()
    assert model_config.get_model("chat") == "primary"


def test_launchd_global_model_override_wins_for_kimi_runtime(tmp_path, monkeypatch):
    _write_config(tmp_path, {
        "hermes": {
            "model": "bytedance-seed/seed-2.0-lite",
            "models": {
                "chat": "bytedance-seed/seed-2.0-lite",
                "heartbeat": "bytedance-seed/seed-2.0-lite",
            },
        },
    })
    monkeypatch.setenv("FG_LLM_PROVIDER", "kimi-coding")
    monkeypatch.setenv("FG_LLM_MODEL", "kimi-for-coding")
    model_config.reset_cache()

    assert model_config.get_model("chat") == "kimi-k2.7-code"
    assert model_config.get_model("heartbeat") == "kimi-k2.7-code"


def test_stale_kimi_26_config_normalizes_to_kimi_27(tmp_path):
    _write_config(tmp_path, {
        "hermes": {
            "models": {
                "chat": "kimi-k2.6",
                "heartbeat": " kimi-k2.6 ",
            },
        },
    })
    assert model_config.get_model("chat") == "kimi-k2.7-code"
    assert model_config.get_model("heartbeat") == "kimi-k2.7-code"


def test_screen_event_falls_back_to_heartbeat_env(tmp_path, monkeypatch):
    # Old behavior: FG_HEARTBEAT_MODEL was a fallback for screen_event
    monkeypatch.setenv("FG_HEARTBEAT_MODEL", "shared-default")
    model_config.reset_cache()
    assert model_config.get_model("screen_event") == "shared-default"


# ---------------------------------------------------------------------------
# Hardcoded defaults when nothing set
# ---------------------------------------------------------------------------


def test_default_chat(tmp_path):
    assert model_config.get_model("chat") == "kimi-k2.7-code"


def test_default_heartbeat(tmp_path):
    assert model_config.get_model("heartbeat") == "kimi-k2.7-code"


def test_default_dream_hourly(tmp_path):
    assert model_config.get_model("dream_hourly") == "kimi-k2.7-code"


def test_default_dream_daily(tmp_path):
    assert model_config.get_model("dream_daily") == "kimi-k2.7-code"


def test_default_screen_event(tmp_path):
    assert model_config.get_model("screen_event") == "kimi-k2.7-code"


# ---------------------------------------------------------------------------
# Error cases
# ---------------------------------------------------------------------------


def test_unknown_role_raises(tmp_path):
    with pytest.raises(ValueError, match="unknown FG model role"):
        model_config.get_model("nonexistent")


def test_malformed_config_returns_default(tmp_path, caplog):
    (tmp_path / "config.json").write_text("{ this is not json", encoding="utf-8")
    model_config.reset_cache()
    with caplog.at_level(logging.WARNING, logger="plugins.memory.focus_guardian.model_config"):
        result = model_config.get_model("heartbeat")
    assert result == "kimi-k2.7-code"
    log_text = " ".join(r.message for r in caplog.records)
    assert "config.json read failed" in log_text


def test_missing_config_returns_default(tmp_path):
    # No config.json at all
    assert not (tmp_path / "config.json").exists()
    assert model_config.get_model("chat") == "kimi-k2.7-code"


def test_empty_models_dict_falls_through(tmp_path):
    _write_config(tmp_path, {"hermes": {"models": {}}})
    assert model_config.get_model("heartbeat") == "kimi-k2.7-code"


# ---------------------------------------------------------------------------
# Mtime cache
# ---------------------------------------------------------------------------


def test_cache_picks_up_changes_on_mtime_change(tmp_path):
    import time
    _write_config(tmp_path, {"hermes": {"models": {"heartbeat": "v1"}}})
    assert model_config.get_model("heartbeat") == "v1"

    # Sleep > 1 s to ensure mtime ticks (HFS+/APFS sometimes have 1 s mtime granularity).
    time.sleep(1.1)
    _write_config(tmp_path, {"hermes": {"models": {"heartbeat": "v2"}}})
    assert model_config.get_model("heartbeat") == "v2"


# ---------------------------------------------------------------------------
# Resolution order: config wins over env
# ---------------------------------------------------------------------------


def test_config_overrides_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FG_HEARTBEAT_MODEL", "env-value")
    _write_config(tmp_path, {"hermes": {"models": {"heartbeat": "config-value"}}})
    model_config.reset_cache()
    assert model_config.get_model("heartbeat") == "config-value"


# ---------------------------------------------------------------------------
# Proxy config
# ---------------------------------------------------------------------------


@pytest.fixture
def _no_proxy_env(monkeypatch):
    """Clear proxy env vars so apply_proxy_config tests start clean."""
    for v in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        monkeypatch.delenv(v, raising=False)


def test_apply_proxy_config_sets_env_from_config(tmp_path, _no_proxy_env):
    _write_config(tmp_path, {
        "hermes": {
            "proxy": {
                "http": "http://127.0.0.1:7897",
                "https": "http://127.0.0.1:7897",
                "no_proxy": "localhost,.local",
            },
        },
    })
    model_config.reset_cache()
    result = model_config.apply_proxy_config()
    assert result == "http://127.0.0.1:7897"
    assert os.environ.get("HTTP_PROXY") == "http://127.0.0.1:7897"
    assert os.environ.get("HTTPS_PROXY") == "http://127.0.0.1:7897"
    assert os.environ.get("NO_PROXY") == "localhost,.local"


def test_apply_proxy_returns_none_when_no_config(tmp_path, _no_proxy_env):
    # No config.json
    assert model_config.apply_proxy_config() is None
    assert "HTTPS_PROXY" not in os.environ


def test_apply_proxy_returns_none_when_no_proxy_section(tmp_path, _no_proxy_env):
    _write_config(tmp_path, {"hermes": {"models": {"chat": "x"}}})
    model_config.reset_cache()
    assert model_config.apply_proxy_config() is None


def test_apply_proxy_does_not_override_existing_env(tmp_path, _no_proxy_env, monkeypatch):
    """Plist-level env (HTTPS_PROXY already set) takes precedence."""
    monkeypatch.setenv("HTTPS_PROXY", "http://existing:9999")
    _write_config(tmp_path, {
        "hermes": {"proxy": {"https": "http://config:7897"}},
    })
    model_config.reset_cache()
    model_config.apply_proxy_config()
    # Existing env preserved
    assert os.environ.get("HTTPS_PROXY") == "http://existing:9999"


def test_apply_proxy_sets_only_unset_vars(tmp_path, _no_proxy_env, monkeypatch):
    """If HTTPS is set but HTTP is not, only set HTTP from config."""
    monkeypatch.setenv("HTTPS_PROXY", "http://existing:9999")
    _write_config(tmp_path, {
        "hermes": {
            "proxy": {
                "http": "http://config:7897",
                "https": "http://config:7897",
            },
        },
    })
    model_config.reset_cache()
    model_config.apply_proxy_config()
    assert os.environ.get("HTTPS_PROXY") == "http://existing:9999"  # preserved
    assert os.environ.get("HTTP_PROXY") == "http://config:7897"      # set from config


def test_apply_proxy_idempotent(tmp_path, _no_proxy_env):
    _write_config(tmp_path, {"hermes": {"proxy": {"https": "http://127.0.0.1:7897"}}})
    model_config.reset_cache()
    r1 = model_config.apply_proxy_config()
    r2 = model_config.apply_proxy_config()
    assert r1 == r2 == "http://127.0.0.1:7897"
