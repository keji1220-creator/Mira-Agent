"""Focus Guardian mac-app platform adapter.

Replaces the legacy ``hermes_cli/serve_stdio.py`` orphan-daemon pattern
(daemon as mac-app's child process, communicating over stdin/stdout) with a
proper hermes ``BasePlatformAdapter`` that listens on a Unix domain socket.

Architecture:

    launchd  →  python -m gateway.run
                ↓
                GatewayRunner
                ├── cron ticker (heartbeat / dream)
                ├── session expiry watcher
                └── adapters[Platform.MACAPP_STDIO] = THIS
                            ↓
                            asyncio.start_unix_server
                            ~/.focusguardian/runtime/macapp.sock
                            ↓
                            mac-app DaemonClient (Swift)

Wire protocol (line-delimited JSON, identical envelope to legacy serve_stdio
so mac-app's request/response/event handling survives the transport swap):

    mac → us:    {"id", "direction":"request", "from":"mac", "method", "params"}
    us → mac:    {"id", "direction":"response", "from":"us", "result"|"error"}
                 {"id":null, "direction":"event", "from":"us", "type", ...}
                 {"id", "direction":"request", "from":"us", "method":"fg_tool", "params"}
    mac → us:    {"id", "direction":"response", "from":"mac", "result"|"error"}

Methods accepted on the inbound side (matches legacy serve_stdio):
  - ``chat``: streaming AIAgent run; emits text_delta / tool_call_* / done
    events as it goes
  - ``trigger``: source-agnostic proactive event ingest (screen / feishu /
    notion / ...); dispatched to ``triggers.engine.handle_event``
  - ``reset``: clear messages stack for a session_id
  - ``ping``: liveness probe
  - ``shutdown``: ask the gateway runner to exit cleanly

Lifecycle decoupling — the value of this rewrite:
  - daemon dies → launchd respawns; mac-app reconnects on next AX event /
    chat tick
  - mac-app dies → daemon stays up; cron + heartbeat keep firing; mac-app
    reconnects on relaunch and picks up live transcript via the existing
    sessions/<id>.json files
  - additional clients can use sibling adapters without changing this
    adapter or the daemon main loop
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import threading
import time
import traceback
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    SendResult,
)
from agent.prompt_builder import MIRA_DEFAULT_SOUL_MD
from agent.run_profiles import resolve_run_profile, resolve_run_profile_inventory
from connectors.runtime_gate import connector_agent_readiness, macos_pim_domain_enabled

logger = logging.getLogger(__name__)

_CONNECTOR_REGISTRARS = (
    ("feishu", "plugins.feishu", "register_all"),
    ("obsidian", "plugins.obsidian", "register_all"),
    ("macos_pim", "plugins.macos_pim", "register_all"),
    ("notion", "plugins.notion", "register_all"),
)
_MACOS_PIM_CALENDAR_TOOLS = frozenset({
    "macos_pim_calendar_event_cancel",
    "macos_pim_calendar_event_create",
    "macos_pim_calendar_events_today",
    "macos_pim_calendar_events_upcoming",
})
_MACOS_PIM_REMINDER_TOOLS = frozenset({
    "macos_pim_reminders_complete",
    "macos_pim_reminders_create",
    "macos_pim_reminders_list",
})
_MACOS_PIM_MIXED_DOMAIN_TOOLS = frozenset({
    "macos_pim_lists_summary",
})


# =============================================================================
# Module-level helpers
# =============================================================================

def _is_macapp_client_session_id(value: str) -> bool:
    """Return true for durable UUID session IDs created by the mac app.

    Older gateway code treated mac-app ``session_id`` as a chat namespace and
    minted a second timestamp session id in SessionStore. The app still wrote
    its local JSONL under the UUID, so the same conversation split into two
    sidebar rows. Preserve UUIDs as the canonical SessionStore id.
    """
    v = (value or "").strip()
    if not v or v == "default":
        return False
    try:
        uuid.UUID(v)
    except (AttributeError, ValueError):
        return False
    return True


def check_macapp_stdio_requirements() -> bool:
    """Adapter has no third-party deps — Unix socket is stdlib asyncio."""
    return True


def _safe_trace_event(
    session_id: str,
    event_type: str,
    payload: Dict[str, Any],
    *,
    elapsed_ms: Optional[int] = None,
    request_count: Optional[int] = None,
) -> None:
    """Best-effort JSONL trace emission for gateway-side chat spans."""
    if not session_id:
        return
    try:
        from observability.hot_path import safe_emit_event

        safe_emit_event(
            session_id,
            event_type,
            payload,
            elapsed_ms=elapsed_ms,
            request_count=request_count,
        )
    except Exception as exc:
        logger.debug("macapp_stdio trace %s skipped: %s", event_type, exc)


def _ensure_session_db_row_for_entry(
    session_store: Any,
    entry: Any,
    *,
    session_kind: str = "chat",
) -> None:
    """Ensure a SessionStore entry also exists as a SQLite session row."""
    if session_store is None or entry is None:
        return
    db = getattr(session_store, "_db", None)
    if db is None:
        return
    try:
        if db.get_session(entry.session_id) is not None:
            return
        platform = getattr(entry, "platform", None)
        source = getattr(platform, "value", None) or str(platform or "macapp_stdio")
        origin = getattr(entry, "origin", None)
        db.create_session(
            session_id=entry.session_id,
            source=source,
            user_id=getattr(origin, "user_id", None),
            visibility=getattr(entry, "visibility", "normal") or "normal",
            session_kind=session_kind,
        )
    except Exception as exc:
        logger.debug(
            "macapp_stdio: ensure SessionDB row failed for %s: %s",
            getattr(entry, "session_id", None),
            exc,
        )


def _agent_tool_names(agent: Any) -> List[str]:
    """Return the actual tool names currently loaded on the live AIAgent."""
    candidates = getattr(agent, "valid_tool_names", None)
    if isinstance(candidates, (set, tuple, list)):
        return sorted(str(name) for name in candidates if name)
    tools = getattr(agent, "tools", None)
    names: List[str] = []
    if isinstance(tools, list):
        for tool in tools:
            name = None
            if isinstance(tool, dict):
                name = (
                    tool.get("name")
                    or (tool.get("function") or {}).get("name")
                )
            else:
                name = getattr(tool, "name", None)
            if name:
                names.append(str(name))
    return sorted(set(names))


def _resolve_socket_path(config: Optional[PlatformConfig]) -> Path:
    """Pick the Unix socket path. Priority:
      1. PlatformConfig.extra["socket_path"]
      2. ``FG_MACAPP_STDIO_SOCKET`` env
      3. ``$FG_DATA_ROOT/runtime/macapp.sock`` (or ``~/.focusguardian/...``)
    """
    extra = (config.extra if config else {}) or {}
    explicit = extra.get("socket_path")
    if explicit:
        return Path(str(explicit)).expanduser()
    env_sock = os.getenv("FG_MACAPP_STDIO_SOCKET")
    if env_sock:
        return Path(env_sock).expanduser()
    root = os.getenv("FG_DATA_ROOT")
    base = Path(root).expanduser() if root else Path.home() / ".focusguardian"
    return base / "runtime" / "macapp.sock"


_FG_SOUL_DEFAULT = MIRA_DEFAULT_SOUL_MD


def _env_enabled(name: str, *, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _trigger_engine_enabled() -> bool:
    return _env_enabled("MIRA_TRIGGER_ENGINE_ENABLED", default=False)


def _hotkey_voice_enabled() -> bool:
    return _env_enabled("MIRA_HOTKEY_VOICE_ENABLED", default=False)


def _load_runtime_config() -> Dict[str, Any]:
    root = os.getenv("FG_DATA_ROOT")
    base = Path(root).expanduser() if root else Path.home() / ".focusguardian"
    path = base / "config.json"
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning("macapp_stdio: config read failed at %s: %s", path, exc)
        return {}


def _connector_readiness_signature(config: Dict[str, Any]) -> tuple[tuple[str, bool, bool, bool, str], ...]:
    snapshot: list[tuple[str, bool, bool, bool, str]] = []
    for connector_id, _module_name, _attr in _CONNECTOR_REGISTRARS:
        readiness = connector_agent_readiness(connector_id, config=config)
        snapshot.append((
            connector_id,
            readiness.enabled,
            readiness.authorized,
            readiness.ready,
            readiness.reason,
        ))
        if connector_id == "macos_pim":
            for domain in ("calendar", "reminders"):
                domain_enabled = macos_pim_domain_enabled(domain, config=config)
                snapshot.append((
                    f"macos_pim.{domain}",
                    domain_enabled,
                    True,
                    domain_enabled,
                    "ready" if domain_enabled else "disabled",
                ))
    return tuple(snapshot)


def _deregister_toolset_if_present(registry: Any, toolset: str) -> None:
    try:
        entries = list(getattr(registry, "_tools", {}).values())
    except Exception:
        return
    for entry in entries:
        if getattr(entry, "toolset", None) == toolset:
            try:
                registry.deregister(entry.name)
            except Exception:
                logger.debug("macapp_stdio: failed to deregister tool %s", entry.name)


def _deregister_tools_by_name(registry: Any, tool_names: set[str] | frozenset[str]) -> None:
    for name in tool_names:
        try:
            registry.deregister(name)
        except Exception:
            logger.debug("macapp_stdio: failed to deregister tool %s", name)


def _filter_macos_pim_tools_for_enabled_domains(
    registry: Any,
    config: Dict[str, Any],
) -> None:
    calendar_enabled = macos_pim_domain_enabled("calendar", config=config)
    reminders_enabled = macos_pim_domain_enabled("reminders", config=config)
    if not calendar_enabled:
        _deregister_tools_by_name(registry, _MACOS_PIM_CALENDAR_TOOLS)
    if not reminders_enabled:
        _deregister_tools_by_name(registry, _MACOS_PIM_REMINDER_TOOLS)
    if not (calendar_enabled and reminders_enabled):
        _deregister_tools_by_name(registry, _MACOS_PIM_MIXED_DOMAIN_TOOLS)


def _load_soul() -> str:
    explicit = os.environ.get("FG_SOUL_PATH")
    if explicit:
        path = Path(explicit).expanduser()
    else:
        data_root = os.environ.get("FG_DATA_ROOT")
        path = (
            Path(data_root).expanduser() / "SOUL.md"
            if data_root
            else Path("~/.focusguardian/SOUL.md").expanduser()
        )
    try:
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            logger.info("Loaded SOUL.md from %s (%d chars)", path, len(text))
            return text
    except Exception as exc:
        logger.warning("Could not read %s: %s — using default placeholder", path, exc)
    return _FG_SOUL_DEFAULT


def _message_has_image_blocks(message: Any) -> bool:
    if not isinstance(message, list):
        return False
    for block in message:
        if isinstance(block, dict) and block.get("type") in {"image_path", "image_url"}:
            return True
    return False


def _normalize_macapp_session_kind(raw: Any, message: Any) -> str:
    value = str(raw or "").strip().lower()
    if value:
        return value
    # Back-compat for older mac-app builds: image blocks reached this endpoint
    # only from the global pointing voice flow. New builds pass session_kind.
    if _message_has_image_blocks(message):
        return "hotkey_voice"
    return "chat"


def _normalize_macapp_input_modality(raw: Any, message: Any) -> str:
    value = str(raw or "").strip().lower()
    if value:
        return value
    if _message_has_image_blocks(message):
        return "voice"
    return "text"


def _trace_source_for_macapp_run(session_kind: str, input_modality: str) -> str:
    kind = str(session_kind or "chat").strip().lower()
    modality = str(input_modality or "text").strip().lower()
    if kind in {"hotkey_voice", "global_voice_wake"}:
        return "hotkey_voice"
    if kind == "chat" and modality == "voice":
        return "chat_voice"
    return "chat_text"


def _safe_int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            return 0
    return 0


def _safe_float(value: Any) -> float:
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return 0.0
    return 0.0


def _agent_usage_snapshot(agent: Any) -> Dict[str, Any]:
    return {
        "input_tokens": _safe_int(getattr(agent, "session_input_tokens", 0)),
        "output_tokens": _safe_int(getattr(agent, "session_output_tokens", 0)),
        "cache_read_tokens": _safe_int(getattr(agent, "session_cache_read_tokens", 0)),
        "cache_write_tokens": _safe_int(getattr(agent, "session_cache_write_tokens", 0)),
        "estimated_cost_usd": _safe_float(getattr(agent, "session_estimated_cost_usd", 0.0)),
    }


def _usage_delta_from_result(result: Any, before: Dict[str, Any], agent: Any) -> Dict[str, Any]:
    if not isinstance(result, dict):
        result = {}
    after = _agent_usage_snapshot(agent)

    out: Dict[str, Any] = {}
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
        raw_total = result.get(key)
        total = _safe_int(raw_total) if raw_total is not None else after[key]
        base = _safe_int(before.get(key))
        out[key] = max(0, total - base) if total >= base else max(0, total)

    raw_cost = result.get("estimated_cost_usd")
    cost_total = _safe_float(raw_cost) if raw_cost is not None else after["estimated_cost_usd"]
    cost_base = _safe_float(before.get("estimated_cost_usd"))
    out["estimated_cost_usd"] = max(0.0, cost_total - cost_base) if cost_total >= cost_base else max(0.0, cost_total)
    out["last_prompt_tokens"] = (
        _safe_int(result.get("last_prompt_tokens"))
        if "last_prompt_tokens" in result else None
    )
    out["cost_status"] = str(result.get("cost_status") or getattr(agent, "session_cost_status", "") or "unknown")
    out["total_tokens"] = (
        out["input_tokens"]
        + out["output_tokens"]
        + out["cache_read_tokens"]
        + out["cache_write_tokens"]
    )
    return out


_AUTH_HEADER_RE = re.compile(
    r"(?i)authorization\s*:\s*bearer\s+[A-Za-z0-9._~+/=-]+"
)
_SECRET_TOKEN_RE = re.compile(r"\b(?:sk|ak|org)-[A-Za-z0-9_-]+\b")
_LONG_ID_RE = re.compile(r"\b(?:account|key|key_id|organization)\s+([A-Za-z0-9_-]{12,})\b", re.I)


def _redact_provider_error(raw: Any) -> str:
    text = str(raw or "unknown error")
    text = _AUTH_HEADER_RE.sub("Authorization: [redacted]", text)
    text = _SECRET_TOKEN_RE.sub("[redacted]", text)
    text = _LONG_ID_RE.sub(lambda m: f"{m.group(0).split()[0]} [redacted]", text)
    return text


def _visible_provider_error_text(raw: Any) -> str:
    """Return a safe, provider-neutral chat error string."""
    redacted = _redact_provider_error(raw)
    lower = redacted.lower()
    if (
        "429" in lower
        or "quota" in lower
        or "rate limit" in lower
        or "insufficient" in lower
        or "suspended" in lower
        or "exhausted" in lower
        or "余额" in lower
        or "额度" in lower
        or "频控" in lower
    ):
        return (
            "模型调用失败：模型服务返回 429 / 额度或频控异常，"
            "请检查当前 provider 的余额、额度或频率限制。"
        )
    if "401" in lower or "unauthorized" in lower or "invalid api key" in lower:
        return "模型调用失败：模型服务返回 401 / 认证失败，请检查当前 provider 的 API key 配置。"
    if (
        "no api key" in lower
        or "api key was found" in lower
        or "api key missing" in lower
        or "missing api key" in lower
    ):
        return (
            "模型调用失败：当前 provider 缺少 API key，请在 Keychain "
            "或对应 provider 的环境变量中配置后重试。"
        )
    if "403" in lower or "forbidden" in lower or "permission" in lower or "denied" in lower:
        return "模型调用失败：模型服务返回 403 / 拒绝访问，请检查当前 provider 的权限、模型或账号状态。"
    if "timeout" in lower or "timed out" in lower:
        return "模型调用失败：模型服务请求超时，请稍后重试或检查网络连接。"
    if "Kimi For Coding is currently only available for Coding Agents" in redacted:
        return (
            "模型调用失败：当前 provider 端点拒绝了该客户端调用，"
            "请检查产品运行配置是否指向可用于集成的模型服务。"
        )
    if len(redacted) > 600:
        redacted = redacted[:600].rstrip() + "..."
    return f"模型调用失败：{redacted}"


def _final_text_from_agent_result(result: Any) -> str:
    """Return user-visible text for a mac-app chat response.

    AIAgent returns ``failed=True``/``completed=False`` for provider errors.
    The mac app only renders ``final_response``; if that is ``None`` the UI
    looks like it is waiting forever. Convert failures into a concise visible
    diagnostic instead of emitting an apparently successful empty turn.
    """
    if not isinstance(result, dict):
        return str(result or "")

    final_response = result.get("final_response")
    failed = result.get("failed") is True or result.get("completed") is False
    if not failed:
        return str(final_response or "")

    raw_error = result.get("error") or final_response or "unknown error"
    return _visible_provider_error_text(raw_error)


def _visible_chat_exception_text(exc: BaseException) -> str:
    """Convert gateway/LLM exceptions into text the mac app can render."""
    raw = f"{type(exc).__name__}: {exc}"
    return _visible_provider_error_text(raw)


# Imported lazily so a fresh import of this module — e.g. from a test that
# only wants ``_resolve_socket_path`` — doesn't pull the observability tree
# (which depends on sqlite3 + the schema bundle). The actual function is
# rebound at module level for monkeypatch convenience in tests.
try:
    from observability import (  # type: ignore
        DEFAULT_DATA_ROOT as _OBS_DEFAULT_DATA_ROOT,
        bootstrap_in_tree_versions,
        init_storage as _obs_init_storage,
    )
except Exception as _exc:  # pragma: no cover — observability is in-tree, but guard anyway
    logger.warning("observability import failed (bootstrap disabled): %s", _exc)
    _OBS_DEFAULT_DATA_ROOT = None  # type: ignore[assignment]
    bootstrap_in_tree_versions = None  # type: ignore[assignment]
    _obs_init_storage = None  # type: ignore[assignment]


def _resolve_data_root() -> Path:
    """Pick the FG data root. Mirrors ``_resolve_socket_path``'s precedence:
    ``$FG_DATA_ROOT`` overrides; otherwise ``~/.focusguardian``."""
    env_root = os.getenv("FG_DATA_ROOT")
    if env_root:
        return Path(env_root).expanduser()
    return Path.home() / ".focusguardian"


def _bootstrap_observability(data_root: Optional[Path] = None) -> Dict[str, int]:
    """Initialize the trace platform DB and import in-tree assets.

    Called once from ``MacappStdioAdapter.connect()`` after the socket is
    bound. Idempotent: every per-kind insert is sha-keyed so re-running on
    daemon restart is a no-op for unchanged constants.

    Non-fatal: any exception is logged and an empty counts dict returned.
    The daemon can run without the trace platform (everything still falls
    back to in-tree constants for live execution), so a failure here
    shouldn't take down the gateway.

    Module-level so tests can call it directly without spinning up the
    full Unix-socket server.
    """
    if bootstrap_in_tree_versions is None or _obs_init_storage is None:
        logger.debug(
            "macapp_stdio: observability module unavailable — skipping bootstrap",
        )
        return {}
    root = data_root if data_root is not None else _resolve_data_root()
    try:
        conn = _obs_init_storage(root)
    except Exception as exc:
        logger.warning(
            "macapp_stdio: observability init_storage failed (non-fatal): %s", exc,
        )
        return {}
    try:
        counts = bootstrap_in_tree_versions(conn)
        logger.info(
            "macapp_stdio: observability bootstrap counts=%s (data_root=%s)",
            counts, root,
        )
        return counts
    except Exception as exc:
        logger.warning(
            "macapp_stdio: observability bootstrap crashed (non-fatal): %s", exc,
        )
        return {}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_legacy_chat_files_to_session_store(session_store: Any) -> None:
    """One-time migration: chat_<sid>.json → SessionStore + SessionDB.

    The legacy ``_ChatSession._persist_session`` path wrote each turn's
    ``agent.messages`` list to ``~/.focusguardian/sessions/chat_<sid>.json``
    keyed by the mac-app-supplied ``session_id`` (almost always
    ``"default"``). The current path uses Hermes's ``SessionStore`` so cron,
    trigger and chat share a single session
    registry, enabling ``switch_session`` for the "user continues
    cron-spawned session" flow.

    This migration walks every ``chat_*.json`` file, registers each as a
    fresh ``SessionEntry`` under ``Platform.MACAPP_STDIO`` (chat_id =
    legacy session_id, almost always "default"), appends its historical
    messages into SessionDB under the entry's new session_id, then
    renames the file to ``.json.migrated`` so subsequent boots skip it.

    Idempotent: rename is the success marker; if any step fails the file
    is left in place and the migration retries on next boot.
    Non-fatal: migration failures log a warning and continue.
    """
    if session_store is None or getattr(session_store, "_db", None) is None:
        return
    legacy_dir = Path.home() / ".focusguardian" / "sessions"
    if not legacy_dir.is_dir():
        return

    legacy_files = sorted(legacy_dir.glob("chat_*.json"))
    if not legacy_files:
        return

    # Lazy imports to avoid cycles + keep import cost off the hot boot path
    # when no migration is needed.
    from gateway.session import SessionSource
    from gateway.config import Platform

    migrated = 0
    failed = 0
    for legacy_file in legacy_files:
        try:
            data = json.loads(legacy_file.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning(
                "legacy chat migration: %s read failed: %s", legacy_file, exc,
            )
            failed += 1
            continue
        if not isinstance(data, dict):
            continue
        legacy_sid = (data.get("session_id") or "").strip()
        if not legacy_sid:
            # Recover the legacy session_id from the filename
            # (chat_<sid>.json → <sid>) so even a malformed payload still
            # maps to a sensible chat_id namespace.
            legacy_sid = legacy_file.stem[len("chat_"):] or "default"
        msgs = data.get("messages_history") or data.get("messages") or []
        if not isinstance(msgs, list):
            continue

        src = SessionSource(
            platform=Platform.MACAPP_STDIO,
            chat_id=legacy_sid,
            user_id="user",
            chat_name="FG mac-app chat (migrated)",
            chat_type="dm",
        )
        try:
            entry = session_store.get_or_create_session(src)
        except Exception as exc:
            logger.warning(
                "legacy chat migration: SessionStore allocate for %s failed: %s",
                legacy_file.name, exc,
            )
            failed += 1
            continue

        try:
            appended = 0
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                role = m.get("role")
                if not role:
                    continue
                session_store._db.append_message(
                    session_id=entry.session_id,
                    role=role,
                    content=m.get("content"),
                    tool_call_id=m.get("tool_call_id"),
                    tool_calls=m.get("tool_calls"),
                    tool_name=m.get("tool_name"),
                    finish_reason=m.get("finish_reason"),
                    reasoning=m.get("reasoning"),
                    reasoning_content=m.get("reasoning_content"),
                    reasoning_details=m.get("reasoning_details"),
                )
                appended += 1
        except Exception as exc:
            logger.warning(
                "legacy chat migration: append messages for %s failed: %s",
                legacy_file.name, exc,
            )
            failed += 1
            continue

        try:
            legacy_file.rename(legacy_file.with_suffix(".json.migrated"))
            migrated += 1
            logger.info(
                "legacy chat migration: %s → session_id=%s (%d msgs appended)",
                legacy_file.name, entry.session_id, appended,
            )
        except OSError as exc:
            # File appended successfully but rename failed; log and move on.
            # Next boot will see the file again, the migration will re-run
            # for it, and the messages will be appended twice. Acceptable
            # but flag loudly so the user can manually fix.
            logger.warning(
                "legacy chat migration: rename %s failed (msgs DOUBLE-APPENDED "
                "on next boot if not manually moved): %s",
                legacy_file, exc,
            )

    if migrated or failed:
        logger.info(
            "legacy chat migration complete: %d migrated, %d failed",
            migrated, failed,
        )


def _migrate_legacy_chat_sessions_dir() -> None:
    """One-time migration: ``~/.focusguardian/chat_sessions/<sid>.json``
    → ``~/.focusguardian/sessions/chat_<sid>.json``.

    Idempotent — no-op when the legacy directory doesn't exist or is empty.
    Removes the legacy directory after successful relocation. Failures
    don't crash adapter init (logged as warning).
    """
    home = Path.home() / ".focusguardian"
    legacy_dir = home / "chat_sessions"
    new_dir = home / "sessions"
    if not legacy_dir.exists() or not legacy_dir.is_dir():
        return
    new_dir.mkdir(parents=True, exist_ok=True)
    moved = 0
    skipped = 0
    for old_file in sorted(legacy_dir.glob("*.json")):
        new_file = new_dir / f"chat_{old_file.name}"
        if new_file.exists():
            # Already migrated by an earlier daemon — leave both alone for
            # the user to inspect; migration log will surface the conflict.
            skipped += 1
            continue
        try:
            old_file.rename(new_file)
            moved += 1
        except OSError as exc:
            logger.warning(
                "chat_sessions migration: rename %s -> %s failed: %s",
                old_file, new_file, exc,
            )
    # Remove the legacy directory if it's now empty.
    try:
        if not any(legacy_dir.iterdir()):
            legacy_dir.rmdir()
    except OSError as exc:
        logger.debug(
            "chat_sessions: legacy dir rmdir skipped (%s)", exc,
        )
    if moved or skipped:
        logger.info(
            "chat_sessions migration: moved=%d skipped=%d (legacy dir %s)",
            moved, skipped,
            "removed" if not legacy_dir.exists() else "kept",
        )


# =============================================================================
# Reverse-RPC primitives (fg_tool: daemon → mac-app callback)
# =============================================================================

@dataclass
class _PendingFgTool:
    """One slot in the dispatcher's pending table — set when the response arrives."""
    event: threading.Event
    result: Any = None
    error: Optional[str] = None


class _SocketMacDispatcher:
    """Bridges sync tool-handler threads (which call mac-app fg_* APIs) to the
    asyncio socket. Wired through the per-connection writer of ``_ChatSession``.

    Worker thread → ``call_mac_sync`` → emits a ``us → mac`` request frame on
    the socket → blocks on ``threading.Event`` until the async stdin reader
    delivers the matching response.
    """

    def __init__(self, session: "_ChatSession") -> None:
        self._session = session
        self._lock = threading.Lock()
        self._pending: Dict[int, _PendingFgTool] = {}
        # Use a high counter to stay clear of mac→us request ids (which
        # mac-app starts from 1).
        self._next_id = 1_000_000

    def call_mac_sync(self, method: str, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            slot = _PendingFgTool(event=threading.Event())
            self._pending[req_id] = slot
        self._session.emit_us_request(req_id, "fg_tool", {"name": method, "args": params})
        if not slot.event.wait(timeout):
            with self._lock:
                self._pending.pop(req_id, None)
            return {"ok": False, "error": f"fg_tool timeout after {timeout:.1f}s ({method})"}
        with self._lock:
            self._pending.pop(req_id, None)
        if slot.error is not None:
            return {"ok": False, "error": slot.error}
        if isinstance(slot.result, dict):
            return slot.result
        return {"ok": True, "result": slot.result}

    def deliver_response(self, req_id: int, result: Any, error: Optional[str] = None) -> None:
        with self._lock:
            slot = self._pending.get(req_id)
        if slot is None:
            logger.warning("Received fg_tool response for unknown id=%s", req_id)
            return
        slot.result = result
        slot.error = error
        slot.event.set()

    def cancel_all(self, reason: str = "shutdown") -> None:
        with self._lock:
            slots = list(self._pending.values())
            self._pending.clear()
        for slot in slots:
            slot.error = f"cancelled: {reason}"
            slot.event.set()


# =============================================================================
# Per-connection chat session — owns the I/O + dispatch + AIAgent execution
# =============================================================================

class _ChatSession:
    """Wraps one Unix-socket client connection.

    Responsibilities:
      - Read line-delimited JSON requests from ``reader``.
      - Dispatch to per-method handlers (chat / trigger / ping / reset /
        shutdown).
      - For chat: stream AIAgent output back as ``text_delta`` /
        ``tool_call_*`` / ``done`` events through ``writer``.
      - Reverse-RPC: when AIAgent's tool calls invoke fg_* (delegating to
        mac-app), the dispatcher writes a ``us → mac`` request and blocks
        the calling worker thread until the mac response arrives.
      - Per-request foreground chat isolation: each chat request gets its own
        AIAgent while SessionStore supplies the durable per-session history.
    """

    def __init__(
        self,
        adapter: "MacappStdioAdapter",
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.adapter = adapter
        self._reader = reader
        self._writer = writer
        self._loop = loop
        # Outbound write path: a single async drain task pulls from this queue;
        # all senders (LLM streaming callbacks from worker threads, response
        # emitters from coroutines) push here. Decouples I/O latency from
        # producer threads.
        self._outbound: asyncio.Queue[Optional[Dict[str, Any]]] = asyncio.Queue()
        self._drain_task: Optional[asyncio.Task] = None
        self._dispatcher = _SocketMacDispatcher(self)
        self._tasks: set = set()
        # SessionStore replaces the per-connection _session_messages
        # cache + chat_<sid>.json files. Sessions are now SQLite-backed via
        # gateway.SessionStore (shared with cron + trigger), so:
        #   - turn N+1 hydrates from session_db.get_messages_as_conversation
        #   - AIAgent's own _flush_messages_to_session_db persists each turn
        #   - resume_session_id (new param) lets mac-app continue a cron/
        #     trigger-spawned session via SessionStore.switch_session
        # See ARCHITECTURE.md.
        self._closed = False
        self._streamed_text_request_ids: set[Any] = set()
        self._cancelled_request_ids: set[str] = set()
        self._active_chat_agents: Dict[str, Any] = {}

    # --- writer path ---------------------------------------------------------

    def write_line(self, obj: Dict[str, Any]) -> None:
        """Thread-safe enqueue. Called from any thread (LLM worker / coroutine).
        The drain task picks up + writes to socket."""
        if self._closed:
            return
        try:
            self._loop.call_soon_threadsafe(self._outbound.put_nowait, obj)
        except RuntimeError:
            # Loop is closed. Drop silently — adapter is shutting down.
            pass

    def emit_event(self, kind: str, **fields: Any) -> None:
        # Param is `kind`, not `event_type`, so callers can pass a payload
        # field literally named `event_type` (e.g. trigger_result carrying
        # rule.event_type) without colliding with the first positional arg.
        # Wire field stays `type` — that's the envelope-type the mac-app
        # JSON dispatcher matches on.
        request_id = fields.get("request_id")
        if request_id is not None and self._is_request_cancelled(request_id):
            return
        msg: Dict[str, Any] = {
            "id": None, "direction": "event", "from": "us", "type": kind,
        }
        msg.update(fields)
        self.write_line(msg)

    def emit_response(self, request_id: Any, result: Any = None,
                      error: Optional[Dict[str, Any]] = None) -> None:
        msg: Dict[str, Any] = {
            "id": request_id, "direction": "response", "from": "us",
        }
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        self.write_line(msg)

    def emit_us_request(self, request_id: int, method: str, params: Dict[str, Any]) -> None:
        self.write_line({
            "id": request_id, "direction": "request", "from": "us",
            "method": method, "params": params,
        })

    async def _drain_outbound(self) -> None:
        try:
            while True:
                obj = await self._outbound.get()
                if obj is None:
                    break
                try:
                    line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
                    self._writer.write(line)
                    await self._writer.drain()
                except (ConnectionError, BrokenPipeError, asyncio.CancelledError):
                    break
                except Exception:
                    logger.exception("macapp_stdio: outbound write failed")
                    break
        finally:
            self._closed = True

    # --- dispatch ------------------------------------------------------------

    async def serve(self) -> None:
        """Accept-loop entry. Reads + dispatches until client disconnects."""
        self._drain_task = self._loop.create_task(self._drain_outbound())
        # Tell mac-app the daemon is ready. Echo the resolved runtime model,
        # not just config.json, so launchd env migrations away from stale
        # OpenRouter/Seed config show the model the next chat turn will use.
        ready_model = self.adapter._resolve_ready_model()
        self.emit_event("ready", protocol_version=1, model=ready_model)
        try:
            while True:
                try:
                    line = await self._reader.readline()
                except (ConnectionError, asyncio.IncompleteReadError):
                    break
                except (asyncio.LimitOverrunError, ValueError) as exc:
                    # readline() throws ValueError (wrapping LimitOverrunError)
                    # when a single inbound line exceeds the StreamReader limit.
                    # The 16MB limit set in start_unix_server should already
                    # cover the largest reasonable embedded screenshot payload.
                    # Reaching this branch means something went very wrong —
                    # log and break cleanly so the client reconnects with a
                    # fresh stream rather than getting stuck on a poisoned
                    # buffer (the prior bug was that the unhandled exception
                    # killed the whole _on_client_connect coroutine, dropping
                    # the socket without any explanation; we now log + break
                    # explicitly).
                    logger.error(
                        "macapp_stdio: oversized inbound line — "
                        "breaking serve loop: %s", exc,
                    )
                    break
                if not line:
                    break
                try:
                    obj = json.loads(line.decode("utf-8"))
                except Exception as exc:
                    self.emit_event(
                        "error", error=f"bad_json: {exc}",
                        line_preview=line[:200].decode("utf-8", "replace"),
                    )
                    continue
                try:
                    await self.handle_message(obj)
                except Exception as exc:
                    logger.exception("macapp_stdio: dispatch crash on msg=%r", obj)
                    self.emit_event("error", error=f"dispatch crash: {type(exc).__name__}: {exc}")
        finally:
            await self._teardown()

    async def _teardown(self) -> None:
        # Cancel pending fg_tool waiters (mac-app gone).
        self._dispatcher.cancel_all(reason="client disconnected")
        # Cancel inflight chat tasks.
        for t in list(self._tasks):
            t.cancel()
        # Tell drainer to exit.
        try:
            self._loop.call_soon_threadsafe(self._outbound.put_nowait, None)
        except RuntimeError:
            pass
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except Exception:
            pass
        if self._drain_task is not None:
            try:
                await asyncio.wait_for(self._drain_task, timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass

    async def handle_message(self, msg: Dict[str, Any]) -> None:
        direction = msg.get("direction")
        # Inbound response (mac → us, e.g. fg_tool reply)
        if direction == "response" and msg.get("from") == "mac":
            req_id = msg.get("id")
            try:
                rid = int(req_id) if req_id is not None else None
            except (TypeError, ValueError):
                rid = None
            if rid is None:
                logger.warning("Mac response with bad id: %r", req_id)
                return
            err = msg.get("error")
            if isinstance(err, dict):
                err_msg = err.get("message") or json.dumps(err, ensure_ascii=False)
            elif isinstance(err, str):
                err_msg = err
            else:
                err_msg = None
            self._dispatcher.deliver_response(rid, msg.get("result"), err_msg)
            return

        if direction != "request":
            logger.warning("Ignoring message with direction=%r", direction)
            return

        method = msg.get("method")
        params = msg.get("params") or {}
        req_id = msg.get("id")

        if method == "chat":
            t = self._loop.create_task(self._handle_chat(req_id, params))
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)
            return

        if method == "cancel":
            await self._handle_cancel(req_id, params)
            return

        # Source-agnostic trigger entry. Mac-app emits ``trigger``
        # envelopes with an explicit ``source`` field (screen / feishu /
        # notion / ...). The legacy
        # ``screen_event`` method alias that auto-injected ``source: screen``.
        if method == "trigger":
            t = self._loop.create_task(self._handle_trigger(req_id, params))
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)
            return

        if method == "ping":
            self.emit_response(req_id, {"ok": True, "pong": True})
            return

        if method == "reset":
            # Reset goes through SessionStore.reset_session so the
            # mac-app's session_key gets a fresh session_id (old transcript
            # is preserved in SessionDB but no longer accessible via that
            # session_key — same UX as Hermes's other adapters).
            chat_id_param = (
                (params.get("chat_id") or params.get("session_id") or "").strip()
                or "default"
            )
            new_session_id = chat_id_param  # fallback when no SessionStore
            session_store = getattr(self.adapter, "_session_store", None)
            if session_store is not None:
                from gateway.session import SessionSource
                from gateway.config import Platform

                src = SessionSource(
                    platform=Platform.MACAPP_STDIO,
                    chat_id=chat_id_param,
                    user_id="user",
                    chat_name="FG mac-app chat",
                    chat_type="dm",
                )
                session_key = session_store._generate_session_key(src)
                new_entry = session_store.reset_session(session_key)
                if new_entry is not None:
                    new_session_id = new_entry.session_id
            self.emit_response(req_id, {"ok": True, "session_id": new_session_id})
            return

        if method == "shutdown":
            self.emit_response(req_id, {"ok": True})
            self.adapter._request_shutdown()
            return

        self.emit_response(req_id, error={"code": -32601, "message": f"unknown method: {method}"})

    # --- session management (SessionStore-backed) ---------------------------

    @staticmethod
    def _request_key(request_id: Any) -> str:
        return "" if request_id is None else str(request_id)

    def _mark_request_cancelled(self, request_id: Any) -> None:
        key = self._request_key(request_id)
        if key:
            self._cancelled_requests().add(key)

    def _clear_request_cancelled(self, request_id: Any) -> None:
        self._cancelled_requests().discard(self._request_key(request_id))

    def _is_request_cancelled(self, request_id: Any) -> bool:
        return self._request_key(request_id) in self._cancelled_requests()

    def _cancelled_requests(self) -> set[str]:
        cancelled = getattr(self, "_cancelled_request_ids", None)
        if cancelled is None:
            cancelled = set()
            self._cancelled_request_ids = cancelled
        return cancelled

    async def _handle_cancel(self, req_id: Any, params: Dict[str, Any]) -> None:
        target_id = (
            params.get("request_id")
            if isinstance(params, dict)
            else None
        )
        if target_id is None and isinstance(params, dict):
            target_id = params.get("chat_id") or params.get("id")
        if target_id is None:
            self.emit_response(req_id, error={
                "code": -32602,
                "message": "cancel requires params.request_id",
            })
            return

        self._mark_request_cancelled(target_id)
        agent = self._active_chat_agents.get(self._request_key(target_id))
        interrupt = getattr(agent, "interrupt", None)
        if callable(interrupt):
            try:
                interrupt("User cancelled this desktop chat run.")
            except Exception as exc:
                logger.debug("macapp_stdio: agent interrupt failed for %s: %s", target_id, exc)
        self.emit_response(req_id, {
            "ok": True,
            "cancelled": True,
            "request_id": target_id,
        })

    def _resolve_session(
        self, chat_id_param: str, resume_session_id: str,
    ) -> "tuple[Any, str]":
        """Resolve the chat turn to a SessionStore (entry, session_id) pair.

        Args:
            chat_id_param: Mac-app's durable local chat id (mac-app sends
                this as ``params.session_id`` or ``params.chat_id``). Modern
                app builds use a UUID here; preserve it as the canonical
                SessionStore id so JSON and JSONL storage do not split.
                Default ``"default"`` for degraded legacy callers.
            resume_session_id: Explicit SessionStore session_id to switch to
                (mac-app sets this when user taps a notification
                spawned by cron / trigger to continue THAT conversation).
                Empty string = no switch (use the chat_id's own session).

        Returns:
            ``(entry, resolved_session_id)``. ``entry`` is the
            ``SessionEntry`` from SessionStore (or ``None`` if the adapter
            has no SessionStore wired — should never happen in production,
            only in test harness pre-boot). ``resolved_session_id`` is the
            session_id mac-app should treat as the durable handle for this
            chat (and pass back next turn as ``resume_session_id`` to
            continue).
        """
        session_store = getattr(self.adapter, "_session_store", None)
        if session_store is None:
            # No SessionStore wired — degraded mode. Return a stable handle
            # so the rest of the chat path works (history will be empty).
            return None, (chat_id_param or "default")

        from gateway.session import SessionSource
        from gateway.config import Platform

        src = SessionSource(
            platform=Platform.MACAPP_STDIO,
            chat_id=chat_id_param or "default",
            user_id="user",
            chat_name="FG mac-app chat",
            chat_type="dm",
        )
        entry = session_store.get_or_create_session(src)
        if resume_session_id and resume_session_id != entry.session_id:
            switched = session_store.switch_session(
                entry.session_key, resume_session_id,
            )
            if switched is not None:
                entry = switched
            else:
                logger.warning(
                    "macapp_stdio: switch_session failed for key=%s target=%s — staying on existing",
                    entry.session_key, resume_session_id,
                )
        elif _is_macapp_client_session_id(chat_id_param) and chat_id_param != entry.session_id:
            switched = session_store.switch_session(entry.session_key, chat_id_param)
            if switched is not None:
                entry = switched
                _ensure_session_db_row_for_entry(
                    session_store,
                    entry,
                    session_kind="chat",
                )
            else:
                logger.warning(
                    "macapp_stdio: preserving mac-app session id failed for key=%s target=%s — staying on existing",
                    entry.session_key, chat_id_param,
                )
        return entry, entry.session_id

    # --- chat path -----------------------------------------------------------

    async def _handle_chat(self, req_id: Any, params: Dict[str, Any]) -> None:
        message = params.get("message")
        prompt = params.get("system_prompt") or params.get("system_prompt_extra") or ""
        trace_image_refs: List[Dict[str, Any]] = []
        # Validate message payload — accept legacy string + multimodal block list.
        if isinstance(message, str):
            if not message.strip():
                self.emit_response(req_id, error={
                    "code": -32602, "message": "params.message string must be non-empty",
                })
                return
        elif isinstance(message, list):
            if not message:
                self.emit_response(req_id, error={
                    "code": -32602, "message": "params.message list must be non-empty",
                })
                return
            for blk in message:
                if not isinstance(blk, dict) or blk.get("type") not in {"text", "image_url", "image_path", "input_image"}:
                    self.emit_response(req_id, error={
                        "code": -32602,
                        "message": f"params.message block invalid: {blk!r}",
                    })
                    return
            # Translate {type:"image_path", path:"/..."} blocks into
            # OpenAI-compatible {type:"image_url", image_url:{url:"data:..."}}
            # ONCE here, just before the message hits AIAgent → LLM client.
            # mac-app sends paths over the Unix socket (cheap, no base64);
            # we read + encode here so the model gets the only encoding
            # form OpenAI-compat APIs accept for local files. See
            # HermesBackend.swift for the design rationale.
            translated_blocks = []
            for blk in message:
                if blk.get("type") == "image_path":
                    path_str = blk.get("path") or ""
                    if not path_str:
                        self.emit_response(req_id, error={
                            "code": -32602,
                            "message": "image_path block missing 'path'",
                        })
                        return
                    try:
                        with open(path_str, "rb") as f:
                            raw = f.read()
                    except OSError as exc:
                        self.emit_response(req_id, error={
                            "code": -32603,
                            "message": f"image_path read failed: {path_str}: {exc}",
                        })
                        return
                    ext = path_str.rsplit(".", 1)[-1].lower() if "." in path_str else "png"
                    mime = "image/jpeg" if ext in ("jpg", "jpeg") else "image/png"
                    trace_image_refs.append({
                        "path": path_str,
                        "media_type": mime,
                        "bytes": len(raw),
                        "sha256": hashlib.sha256(raw).hexdigest(),
                    })
                    b64 = base64.b64encode(raw).decode("ascii")
                    translated_blocks.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    })
                else:
                    translated_blocks.append(blk)
            message = translated_blocks
        else:
            self.emit_response(req_id, error={
                "code": -32602,
                "message": "params.message must be a string or list of content blocks",
            })
            return

        # Protocol parameter semantics
        #   - ``chat_id`` (preferred) / ``session_id`` (BC for older mac-app
        #     builds): logical chat namespace (default = "default" for the
        #     single-tab UX). Becomes ``SessionSource.chat_id``.
        #   - ``resume_session_id`` (new): explicit SessionStore session_id
        #     to switch to. Mac-app sets this when the user taps a
        #     notification spawned by a cron / trigger session so the
        #     follow-up chat continues THAT conversation. Empty/missing =
        #     no switch.
        chat_id_param = (
            (params.get("chat_id") or params.get("session_id") or "").strip()
            or "default"
        )
        resume_session_id = (params.get("resume_session_id") or "").strip()
        session_kind = _normalize_macapp_session_kind(
            params.get("session_kind"), message,
        )
        input_modality = _normalize_macapp_input_modality(
            params.get("input_modality"), message,
        )
        if session_kind == "hotkey_voice" and not _hotkey_voice_enabled():
            self.emit_event(
                "done",
                request_id=req_id,
                ok=False,
                error="feature-disabled: hotkey_voice",
            )
            self.emit_response(req_id, {
                "ok": False,
                "disabled": True,
                "feature": "hotkey_voice",
            })
            return

        try:
            self._reset_streamed_text_marker(req_id)
            if self._is_request_cancelled(req_id):
                self.emit_response(req_id, {"ok": False, "cancelled": True})
                return
            profile = resolve_run_profile(session_kind, entrypoint="chat")
            chat_agent = await self.adapter._build_chat_agent(run_profile=profile)
            self._active_chat_agents[self._request_key(req_id)] = chat_agent
            if self._is_request_cancelled(req_id):
                self.emit_response(req_id, {"ok": False, "cancelled": True})
                return
            final_text, resolved_session_id = await asyncio.to_thread(
                self._run_chat_blocking,
                chat_agent,
                prompt,
                message,
                req_id,
                chat_id_param,
                resume_session_id,
                session_kind,
                input_modality,
                trace_image_refs,
                profile,
            )
            if self._is_request_cancelled(req_id):
                self.emit_response(req_id, {"ok": False, "cancelled": True})
                return
            if final_text and not self._did_stream_text(req_id):
                # Swift HermesBackend renders streaming events, not the
                # JSON-RPC response body. Provider failures can return a
                # visible final_response without any streamed token; emit
                # one text_delta so the chat never looks blank.
                self.emit_event(
                    "text_delta", request_id=req_id, text=final_text,
                )
            self.emit_event(
                "done", request_id=req_id, ok=True,
                session_id=resolved_session_id,
            )
            self.emit_response(req_id, {
                "ok": True, "final_response": final_text,
                "session_id": resolved_session_id,
            })
        except Exception as exc:
            if self._is_request_cancelled(req_id):
                self.emit_response(req_id, {"ok": False, "cancelled": True})
                return
            logger.exception("macapp_stdio chat handler crashed: %s", exc)
            visible_error = _visible_chat_exception_text(exc)
            self.emit_event(
                "text_delta", request_id=req_id, text=visible_error,
            )
            self.emit_event(
                "done", request_id=req_id, ok=False,
                error=f"{type(exc).__name__}: {exc}",
            )
            self.emit_response(req_id, error={
                "code": -32000,
                "message": f"chat failed: {type(exc).__name__}: {exc}",
                "data": traceback.format_exc(limit=10),
            })
        finally:
            self._active_chat_agents.pop(self._request_key(req_id), None)
            self._clear_request_cancelled(req_id)
            self._clear_streamed_text_marker(req_id)

    def _run_chat_blocking(
        self, agent: Any = None, system_prompt: str = "", message: Any = None,
        req_id: Any = None, chat_id_param: str = "", resume_session_id: str = "",
        session_kind: str = "", input_modality: str = "",
        trace_image_refs: Optional[List[Dict[str, Any]]] = None,
        profile: Any = None,
    ) -> "tuple[str, str]":
        """Synchronous AIAgent run; runs in a worker thread (asyncio.to_thread).

        Flow:
          1. Resolve SessionStore entry (incl. switch_session if mac-app
             passed ``resume_session_id`` — e.g. to continue a cron-spawned
             session).
          2. Hydrate ``agent.messages`` from SessionDB
             (``get_messages_as_conversation``) so the model sees prior
             turns even if the AIAgent is a fresh long-lived instance
             that previously ran a different session_id.
          3. Bind ``agent.session_id`` + ``agent._session_db`` so AIAgent's
             internal ``_flush_messages_to_session_db`` writes new
             messages back to the right session_id. Reset
             ``_session_db_created`` because the SessionStore row is the
             one that exists (idempotent INSERT OR IGNORE).
          4. Run the agent; the streaming callbacks emit per-turn events.
          5. Emit ``session_updated`` so mac-app can sync any UI counters.

        Returns:
            ``(final_response_text, resolved_session_id)``. Mac-app uses
            the resolved id as ``resume_session_id`` on the next turn so
            this conversation continues even if the user switches tabs.
        """
        if agent is not None and not hasattr(agent, "run_conversation"):
            legacy_resume_session_id = resume_session_id or chat_id_param
            agent, system_prompt, message, req_id, chat_id_param, resume_session_id = (
                None,
                str(agent or ""),
                system_prompt,
                message,
                req_id,
                legacy_resume_session_id,
            )
        if agent is None:
            agent = getattr(self.adapter, "agent", None)
        if agent is None:
            raise RuntimeError("macapp_stdio chat agent is not available")
        if profile is None:
            profile = resolve_run_profile(session_kind, entrypoint="chat")
        input_modality = _normalize_macapp_input_modality(
            input_modality, message,
        )
        # Bind streaming callbacks to this turn's request_id.
        agent.stream_delta_callback = self._make_stream_delta_cb(req_id)
        agent.tool_start_callback = self._make_tool_start_cb(req_id)
        agent.tool_complete_callback = self._make_tool_complete_cb(req_id)
        agent.thinking_callback = self._make_thinking_cb(req_id)

        # 1. Resolve session via SessionStore.
        entry, resolved_session_id = self._resolve_session(
            chat_id_param, resume_session_id,
        )
        turn_started_ms = int(time.monotonic() * 1000)
        trace_images = list(trace_image_refs or [])
        self._request_trace_contexts()[req_id] = {
            "session_id": resolved_session_id,
            "started_ms": turn_started_ms,
            "first_delta_emitted": False,
        }
        _safe_trace_event(
            resolved_session_id,
            "gateway_session_resolved",
            {
                "request_id": req_id,
                "chat_id_param": chat_id_param,
                "resume_session_id": resume_session_id or None,
                "resolved_session_id": resolved_session_id,
                "session_kind": profile.session_kind,
                "visibility": profile.visibility,
                "input_modality": input_modality,
                "attachment_count": len(trace_images),
                "image_attachment_count": len(trace_images),
                "image_bytes_total": sum(
                    int(ref.get("bytes") or 0)
                    for ref in trace_images
                    if isinstance(ref, dict)
                ),
            },
        )

        # 2. Hydrate history from SessionDB so the model sees prior turns.
        history: List[Any] = []
        session_store = getattr(self.adapter, "_session_store", None)
        if session_store is not None and getattr(session_store, "_db", None) is not None:
            try:
                history = list(
                    session_store._db.get_messages_as_conversation(
                        resolved_session_id,
                    )
                )
                if history:
                    logger.info(
                        "macapp_stdio: hydrated session %s (%d turns) from SessionDB",
                        resolved_session_id, len(history),
                    )
            except Exception as exc:
                logger.warning(
                    "macapp_stdio: history load for %s failed: %s",
                    resolved_session_id, exc,
                )

        # 3. Bind agent → SessionStore-managed identity for this turn.
        #    NB: ``agent.messages`` is informational only — AIAgent.run_conversation
        #    builds its working ``messages`` list from the ``conversation_history``
        #    kwarg (run_agent.py:10712), NOT from ``self.messages``. We must pass
        #    history through the kwarg so the model actually sees prior turns.
        agent.messages = history
        agent.session_id = resolved_session_id
        cached_prompt_session_id = getattr(
            agent,
            "_cached_system_prompt_session_id",
            None,
        )
        if cached_prompt_session_id != resolved_session_id:
            agent._cached_system_prompt = None
            agent._cached_system_prompt_session_id = resolved_session_id
        # Stamp trace source through the explicit RunProfile boundary.
        # ``chat_voice`` remains an input modality inside ``chat``; global
        # right-command voice wake is ``hotkey_voice`` and carries the
        # screenshot-only context contract.
        try:
            agent._run_profile_session_kind = profile.session_kind
            agent._run_profile_visibility = profile.visibility
            agent._run_profile_input_modality = input_modality
            agent._trace_source_override = _trace_source_for_macapp_run(
                profile.session_kind, input_modality,
            )
            agent._trace_image_refs = list(trace_image_refs or [])
        except Exception:
            pass
        try:
            profile_inventory = resolve_run_profile_inventory(
                profile.session_kind,
                entrypoint="chat",
            )
            profile_tool_names = list(profile_inventory.tool_names)
        except Exception:
            profile_tool_names = []
        actual_tool_names = _agent_tool_names(agent)
        _safe_trace_event(
            resolved_session_id,
            "run_profile_resolved",
            {
                "request_id": req_id,
                "session_kind": profile.session_kind,
                "visibility": profile.visibility,
                "enabled_toolsets": profile.enabled_toolsets,
                "disabled_toolsets": profile.disabled_toolsets,
                "profile_tool_count": len(profile_tool_names),
                "profile_tool_names": profile_tool_names,
                "actual_agent_tool_count": len(actual_tool_names),
                "actual_agent_tool_names": actual_tool_names,
                "run_profile_applied_to_existing_agent": True,
                "note": (
                    "desktop chat uses a request-scoped AIAgent so concurrent "
                    "sessions do not share mutable callbacks or session state"
                ),
            },
        )
        if session_store is not None:
            agent._session_db = session_store._db
            # SessionStore already created the row; tell AIAgent not to
            # double-create. INSERT OR IGNORE makes this idempotent, but
            # skipping avoids a no-op write.
            agent._session_db_created = True
            # Start flushes exactly after the hydrated prefix so the current
            # turn writes only its new user/assistant messages into SessionDB.
            agent._last_flushed_db_idx = len(history)

        # 4. Run the agent. AIAgent's _flush_messages_to_session_db handles
        #    per-turn persistence via SessionDB.append_message.
        #
        #    ``skip_review=True`` intentionally suppresses the per-turn
        #    optional per-turn self-review for desktop chat.
        usage_before = _agent_usage_snapshot(agent)
        from gateway.session_context import clear_session_vars, set_session_vars

        _session_context_tokens = set_session_vars(
            platform="macapp_stdio",
            chat_id=resolved_session_id,
            chat_name="FG mac-app chat",
            user_id="user",
            session_key=(entry.session_key if entry is not None else ""),
            session_kind=profile.session_kind,
        )
        turn_system_prompt = ""
        previous_ephemeral_prompt = None
        try:
            _safe_trace_event(
                resolved_session_id,
                "agent_run_start",
                {
                    "request_id": req_id,
                    "session_kind": profile.session_kind,
                    "history_turns": len(history),
                    "actual_agent_tool_count": len(actual_tool_names),
                    "message_kind": "multimodal" if isinstance(message, list) else "text",
                },
            )
            turn_system_prompt = (system_prompt or "").strip()
            previous_ephemeral_prompt = getattr(
                agent,
                "ephemeral_system_prompt",
                None,
            )
            if not isinstance(previous_ephemeral_prompt, str):
                previous_ephemeral_prompt = None
            if turn_system_prompt:
                agent.ephemeral_system_prompt = (
                    f"{previous_ephemeral_prompt}\n\n{turn_system_prompt}"
                    if previous_ephemeral_prompt
                    else turn_system_prompt
                )
            result = agent.run_conversation(
                message,
                conversation_history=history,
                skip_review=True,
            )
        except Exception as exc:
            self._persist_failed_chat_turn(
                session_store=session_store,
                entry=entry,
                resolved_session_id=resolved_session_id,
                history_len=len(history),
                message=message,
                visible_error=_visible_chat_exception_text(exc),
                session_kind=profile.session_kind,
                agent=agent,
            )
            self.emit_event(
                "session_updated",
                session_id=resolved_session_id,
                session_type="user_dialog",
                session_kind=profile.session_kind,
                input_modality=input_modality,
                turn_count=len(getattr(agent, "messages", []) or []),
            )
            raise
        finally:
            if turn_system_prompt:
                agent.ephemeral_system_prompt = previous_ephemeral_prompt
            clear_session_vars(_session_context_tokens)
        _safe_trace_event(
            resolved_session_id,
            "agent_run_end",
            {
                "request_id": req_id,
                "session_kind": profile.session_kind,
                "completed": True,
            },
            elapsed_ms=max(0, int(time.monotonic() * 1000) - turn_started_ms),
        )
        usage_delta = _usage_delta_from_result(result, usage_before, agent)
        if session_store is not None:
            try:
                session_store.update_session(
                    entry.session_key if entry is not None else "",
                    last_prompt_tokens=usage_delta["last_prompt_tokens"],
                    input_tokens=usage_delta["input_tokens"],
                    output_tokens=usage_delta["output_tokens"],
                    cache_read_tokens=usage_delta["cache_read_tokens"],
                    cache_write_tokens=usage_delta["cache_write_tokens"],
                    estimated_cost_usd=usage_delta["estimated_cost_usd"],
                    cost_status=usage_delta["cost_status"],
                )
            except Exception as exc:
                logger.debug("macapp_stdio: usage SessionStore update failed: %s", exc)
        if usage_delta["total_tokens"] > 0:
            self.emit_event(
                "usage",
                request_id=req_id,
                session_id=resolved_session_id,
                input_tokens=usage_delta["input_tokens"],
                output_tokens=usage_delta["output_tokens"],
                cache_read_tokens=usage_delta["cache_read_tokens"],
                cache_write_tokens=usage_delta["cache_write_tokens"],
                total_tokens=usage_delta["total_tokens"],
            )
        final_text = _final_text_from_agent_result(result)
        result_failed = (
            isinstance(result, dict)
            and (result.get("failed") is True or result.get("completed") is False)
        )
        self._persist_successful_chat_turn_if_missing(
            session_store=session_store,
            entry=entry,
            resolved_session_id=resolved_session_id,
            history_len=len(history),
            message=message,
            final_text=final_text,
            finish_reason="error" if result_failed else "stop",
        )
        self._materialize_chat_session_json(
            session_store=session_store,
            entry=entry,
            resolved_session_id=resolved_session_id,
            session_kind=profile.session_kind,
            agent=agent,
        )

        # 5. Tell mac-app the session was updated so any pinned UI counters
        #    (turn count, last-active timestamp) refresh.
        self.emit_event(
            "session_updated",
            session_id=resolved_session_id,
            session_type="user_dialog",
            session_kind=profile.session_kind,
            input_modality=input_modality,
            turn_count=len(getattr(agent, "messages", []) or []),
        )

        return final_text, resolved_session_id

    def _persist_successful_chat_turn_if_missing(
        self,
        *,
        session_store: Any,
        entry: Any,
        resolved_session_id: str,
        history_len: int,
        message: Any,
        final_text: str,
        finish_reason: str = "stop",
    ) -> None:
        """Backfill a visible successful chat turn if AIAgent did not flush it.

        Desktop chat sends only the latest user turn to the daemon.  The next
        turn's context comes from SessionDB replay, so a visible response that
        never lands in SQLite makes follow-ups look like fresh sessions.  Keep
        this as a narrow safety net: if AIAgent already wrote any user/assistant
        messages after the hydrated prefix, leave them alone.
        """
        if session_store is None or getattr(session_store, "_db", None) is None:
            return
        db = session_store._db
        try:
            current = list(db.get_messages_as_conversation(resolved_session_id))
            new_tail = current[history_len:] if len(current) >= history_len else current
            has_user = any(m.get("role") == "user" for m in new_tail)
            has_assistant = any(m.get("role") == "assistant" for m in new_tail)
            if has_user and has_assistant:
                return
            if not has_user:
                db.append_message(
                    session_id=resolved_session_id,
                    role="user",
                    content=message,
                )
            if not has_assistant:
                db.append_message(
                    session_id=resolved_session_id,
                    role="assistant",
                    content=final_text,
                    finish_reason=finish_reason,
                )
            if entry is not None:
                try:
                    session_store.update_session(entry.session_key)
                except Exception:
                    pass
        except Exception as persist_exc:
            logger.debug(
                "macapp_stdio: successful-turn backfill skipped for %s: %s",
                resolved_session_id,
                persist_exc,
            )

    def _persist_failed_chat_turn(
        self,
        *,
        session_store: Any,
        entry: Any,
        resolved_session_id: str,
        history_len: int,
        message: Any,
        visible_error: str,
        session_kind: str = "chat",
        agent: Any = None,
    ) -> None:
        """Best-effort persistence for provider/auth/quota failures.

        AIAgent normally flushes the user and assistant turns into SessionDB.
        If the provider throws before that flush, the open chat can show a live
        error while the sidebar has no durable session to refresh from. Keep the
        transcript visible by appending the missing user turn and a sanitized
        assistant error.
        """
        if session_store is None or getattr(session_store, "_db", None) is None:
            return
        db = session_store._db
        try:
            current = list(db.get_messages_as_conversation(resolved_session_id))
            new_tail = current[history_len:] if len(current) >= history_len else current
            has_user = any(m.get("role") == "user" for m in new_tail)
            has_assistant = any(m.get("role") == "assistant" for m in new_tail)
            if not has_user:
                db.append_message(
                    session_id=resolved_session_id,
                    role="user",
                    content=message,
                )
            if not has_assistant:
                db.append_message(
                    session_id=resolved_session_id,
                    role="assistant",
                    content=visible_error,
                    finish_reason="error",
                )
            if entry is not None:
                try:
                    session_store.update_session(entry.session_key)
                except Exception:
                    pass
            self._materialize_chat_session_json(
                session_store=session_store,
                entry=entry,
                resolved_session_id=resolved_session_id,
                session_kind=session_kind,
                agent=agent,
            )
        except Exception as persist_exc:
            logger.debug(
                "macapp_stdio: failed-turn persistence skipped for %s: %s",
                resolved_session_id,
                persist_exc,
            )

    def _materialize_chat_session_json(
        self,
        *,
        session_store: Any,
        entry: Any,
        resolved_session_id: str,
        session_kind: str,
        agent: Any,
    ) -> None:
        """Write the product-facing ``session_<id>.json`` for mac-app chats.

        The mac sidebar scans these JSON files rather than SQLite directly.
        Gateway-served mac-app chats must therefore materialize this JSON after
        both successful and failed turns, otherwise the open transcript can be
        visible while the recent-conversation list cannot discover it.
        """
        db = getattr(session_store, "_db", None)
        sessions_dir = getattr(session_store, "sessions_dir", None)
        if db is None or sessions_dir is None:
            return
        try:
            messages = list(db.get_messages_as_conversation(resolved_session_id))
        except Exception:
            messages = []
        if not messages:
            return

        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        started = now
        created_at = getattr(entry, "created_at", None)
        if created_at is not None:
            try:
                started = created_at.isoformat()
            except Exception:
                started = now

        def string_attr(name: str) -> Optional[str]:
            value = getattr(agent, name, None) if agent is not None else None
            return value if isinstance(value, str) else None

        payload = {
            "session_id": resolved_session_id,
            "model": string_attr("model"),
            "base_url": string_attr("base_url"),
            "platform": "macapp_stdio",
            "visibility": "normal",
            "session_kind": session_kind or "chat",
            "session_start": started,
            "last_updated": now,
            "system_prompt": "",
            "tools": [],
            "message_count": len(messages),
            "messages": messages,
        }

        try:
            path = Path(sessions_dir) / f"session_{resolved_session_id}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(path)
        except Exception as exc:
            logger.debug(
                "macapp_stdio: session json materialization skipped for %s: %s",
                resolved_session_id,
                exc,
            )

    def _materialize_failed_chat_session_json(
        self,
        *,
        session_store: Any,
        entry: Any,
        resolved_session_id: str,
        session_kind: str,
        agent: Any,
    ) -> None:
        """Backward-compatible wrapper for older tests/callers."""
        self._materialize_chat_session_json(
            session_store=session_store,
            entry=entry,
            resolved_session_id=resolved_session_id,
            session_kind=session_kind,
            agent=agent,
        )

    # --- streaming callbacks ------------------------------------------------

    def _make_stream_delta_cb(self, request_id: Any) -> Callable[[Optional[str]], None]:
        def cb(delta: Optional[str]) -> None:
            if self._is_request_cancelled(request_id):
                return
            if delta is None:
                return
            if delta:
                ctx = self._request_trace_contexts().get(request_id)
                if ctx and not ctx.get("first_delta_emitted"):
                    ctx["first_delta_emitted"] = True
                    started_ms = int(ctx.get("started_ms") or 0)
                    elapsed_ms = None
                    if started_ms > 0:
                        elapsed_ms = max(0, int(time.monotonic() * 1000) - started_ms)
                    _safe_trace_event(
                        str(ctx.get("session_id") or ""),
                        "agent_first_delta",
                        {"request_id": request_id},
                        elapsed_ms=elapsed_ms,
                    )
                self._mark_streamed_text(request_id)
            self.emit_event("text_delta", request_id=request_id, text=delta)
        return cb

    def _request_trace_contexts(self) -> Dict[Any, Dict[str, Any]]:
        contexts = getattr(self, "_request_trace_context", None)
        if contexts is None:
            contexts = {}
            self._request_trace_context = contexts
        return contexts

    def _streamed_text_markers(self) -> set[Any]:
        markers = getattr(self, "_streamed_text_request_ids", None)
        if markers is None:
            markers = set()
            self._streamed_text_request_ids = markers
        return markers

    def _reset_streamed_text_marker(self, request_id: Any) -> None:
        self._streamed_text_markers().discard(request_id)

    def _mark_streamed_text(self, request_id: Any) -> None:
        self._streamed_text_markers().add(request_id)

    def _did_stream_text(self, request_id: Any) -> bool:
        return request_id in self._streamed_text_markers()

    def _clear_streamed_text_marker(self, request_id: Any) -> None:
        self._streamed_text_markers().discard(request_id)
        self._request_trace_contexts().pop(request_id, None)

    def _make_tool_start_cb(self, request_id: Any) -> Callable[..., None]:
        def cb(tool_call_id: str, tool_name: str, tool_args: Dict[str, Any]) -> None:
            if self._is_request_cancelled(request_id):
                return
            self.emit_event(
                "tool_call_start",
                request_id=request_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                tool_args=tool_args,
            )
        return cb

    def _make_tool_complete_cb(self, request_id: Any) -> Callable[..., None]:
        def cb(tool_call_id: str, tool_name: str, tool_args: Dict[str, Any], tool_result: str) -> None:
            if self._is_request_cancelled(request_id):
                return
            self.emit_event(
                "tool_call_end",
                request_id=request_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                tool_result=tool_result,
            )
        return cb

    def _make_thinking_cb(self, request_id: Any) -> Callable[[str], None]:
        def cb(text: str) -> None:
            # Reasoning is normally suppressed; if a user re-enabled it, we
            # silently swallow here so the visible chat stays clean.
            return
        return cb

    # --- trigger path (unified engine) --------------------------------------

    async def _handle_trigger(self, req_id: Any, params: Dict[str, Any]) -> None:
        """Dispatch a trigger envelope to the unified engine.

        ``triggers.engine.handle_event`` is source-agnostic,
        matches the envelope against the loaded rule set itself, gates by
        cooldown, builds the prompt, and dispatches to the rule's backend
        (``our_agent`` or ``claude_code``) — all in one call.

        Current Developer Preview semantics:
          - ``handle_event`` returns each completed run result. This adapter
            then emits visible output (or a visible failure diagnostic) as a
            ``trigger_result`` event for the mac-app proactive layer. Empty
            output and the explicit ``[SILENT]`` sentinel are not surfaced.
            Trace storage remains best-effort and independent of UI delivery.
          - The response carries a ``fired`` list with one entry per rule
            that actually ran (matched + cooldown + executed). Empty list
            = nothing matched OR everything was cooled down.

        Args:
            req_id: JSON-RPC request id (used in response envelope).
            params: trigger envelope. Requires a ``source`` field
                (screen / feishu / notion / ...) — set by the producer.
                ``type`` (event type) is the second required field; the
                matcher checks ``rule.when.event == event["type"]``.
        """
        if not _trigger_engine_enabled():
            self.emit_response(req_id, {
                "ok": True,
                "disabled": True,
                "feature": "trigger_engine",
                "fired": [],
            })
            return

        try:
            from triggers.engine import handle_event
        except Exception as exc:
            logger.warning("trigger engine import failed: %s", exc)
            self.emit_response(req_id, error={
                "code": -32603,
                "message": f"trigger engine import failed: {exc}",
            })
            return

        try:
            results = await handle_event(
                params,
                agent_factory=lambda run_profile=None: self.adapter._build_agent(
                    run_profile=run_profile,
                ),
                trace_writer=self.adapter._trigger_trace_writer(),
            )
            self._emit_trigger_results(params, results)
            self.emit_response(req_id, {
                "ok": True,
                "fired": [
                    {
                        "rule_id": r.rule_id,
                        "session_id": r.session_id,
                        "ok": r.ok,
                        "backend": r.backend,
                    }
                    for r in results
                ],
            })
        except Exception as exc:
            logger.exception("macapp_stdio: trigger handler crashed: %s", exc)
            self.emit_response(req_id, error={
                "code": -32000,
                "message": f"trigger failed: {type(exc).__name__}: {exc}",
            })

    def _emit_trigger_results(self, params: Dict[str, Any], results: list[Any]) -> None:
        """Surface visible trigger outputs to the mac-app proactive layer."""
        source = str(params.get("source") or "")
        event_type = str(params.get("type") or "")
        for result in results or []:
            final_response = str(getattr(result, "final_response", "") or "")
            if not getattr(result, "ok", False):
                visible_error = (
                    final_response.strip()
                    or _visible_provider_error_text(getattr(result, "error", "") or "trigger failed")
                )
                try:
                    self.emit_event(
                        "trigger_result",
                        source=source,
                        rule_id=getattr(result, "rule_id", ""),
                        decision="failed",
                        surface_type="diagnostic",
                        session_id=getattr(result, "session_id", ""),
                        final_response=visible_error,
                        error=visible_error,
                        event_type=event_type,
                    )
                except Exception as exc:
                    logger.warning("macapp_stdio trigger_result failure emit failed: %s", exc)
                continue
            if not final_response.strip():
                continue
            if final_response.strip() == "[SILENT]":
                continue
            surface_type = str(
                getattr(result, "surface_type", None) or "user_notify"
            )
            try:
                self.emit_event(
                    "trigger_result",
                    source=source,
                    rule_id=getattr(result, "rule_id", ""),
                    decision="fired",
                    surface_type=surface_type,
                    session_id=getattr(result, "session_id", ""),
                    final_response=final_response,
                    event_type=event_type,
                )
            except Exception as exc:
                logger.warning("macapp_stdio trigger_result emit failed: %s", exc)


# =============================================================================
# Adapter
# =============================================================================

class MacappStdioAdapter(BasePlatformAdapter):
    """Unix-socket fronting for the FG mac-app.

    See module docstring for full architecture. This class:
      - implements the BasePlatformAdapter abstract methods (connect /
        disconnect / send) so GatewayRunner can manage its lifecycle
      - holds a warm-up AIAgent for readiness/tool diagnostics and builds
        request-scoped AIAgents for foreground chat
      - accepts one client connection at a time on the Unix socket; each
        connection gets a fresh ``_ChatSession`` whose session-messages cache
        and fg_tool dispatcher are isolated to that connection lifetime
    """

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform.MACAPP_STDIO)
        self._socket_path = _resolve_socket_path(config)
        self._server: Optional[asyncio.Server] = None
        self._current_session: Optional[_ChatSession] = None
        # AIAgent + bridge wiring set up lazily on first connect (mirrors
        # legacy serve_stdio's setup() — keeps boot fast when the daemon is
        # launched but mac-app never connects, e.g. headless test harness).
        self._agent: Any = None
        self._system_prompt: str = ""
        self._registry: Any = None
        self._dispatcher_glue_set = False
        self._agent_lock = asyncio.Lock()
        self._agent_connector_readiness_signature: tuple[
            tuple[str, bool, bool, bool, str],
            ...,
        ] | None = None
        self._shutdown_requested = asyncio.Event()
        # Feishu listener host — multi-driver supervisor spawned in connect().
        # the IM polling logic now lives in the ``im.poll`` PollDriver
        # under ``plugins/feishu/host/drivers/im_poll.py`` and is registered
        # alongside every other domain driver (mail / calendar / task / ...)
        # via the auto-discovery in ``plugins.feishu.host.drivers.register_all``.
        self._feishu_host: Any = None
        # Obsidian listener stub — 只跑启动期 sanity check, 没 background
        # task. mac-app 端 ObsidianEmitter (FSEvents) 是 envelope producer.
        self._obsidian_listener: Any = None
        # Notion daemon-side polling listener (no mac-app push channel —
        # Notion 必须 daemon poll ntn CLI 拉 mention / page change events).
        # 跟 feishu listener 同模式: 启动失败 = log warning + 继续, 不阻塞
        # daemon.
        self._notion_listener: Any = None
        # One-time migration of legacy chat_sessions/ → sessions/chat_*.
        # Idempotent (no-op if directory already gone).
        _migrate_legacy_chat_sessions_dir()

    # --- BasePlatformAdapter contract ---------------------------------------

    @property
    def name(self) -> str:
        return "FG mac-app (Unix socket)"

    @property
    def agent(self) -> Any:
        return self._agent

    @property
    def system_prompt(self) -> str:
        return self._system_prompt

    async def connect(self) -> bool:
        """Bind the Unix socket FIRST, then warm up the AIAgent in the
        background. This ordering matters because Python imports + AIAgent
        construction take ~6–10s on a cold launchd bootstrap, and mac-app's
        DaemonSocketClient has a finite backoff window for its eager-warmUp
        connect attempt. Binding the socket within ~1s of process start lets
        the mac-app connect promptly; chat is then gated on `_ensure_agent()`
        inside the handler (which awaits the in-flight build).
        """
        # 1. Open Unix socket. Stale socket files (from prior daemon ungraceful
        #    exit) can't bind; unlink first.
        path = self._socket_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            logger.exception("macapp_stdio: mkdir parent failed: %s", exc)
            self._set_fatal_error("mkdir_failed", str(exc), retryable=False)
            return False
        if path.exists():
            try:
                path.unlink()
            except OSError as exc:
                logger.warning("macapp_stdio: unlink stale socket %s failed: %s", path, exc)

        try:
            # StreamReader buffer = 1MB. The mac-app does not ship
            # inline base64 (images go via {type:"image_path", path:"..."}
            # blocks; daemon reads + base64s at the LLM API boundary), so a
            # typical voice chat envelope is < 4KB. The 1MB ceiling is
            # belt-and-suspenders for unanticipated text bloat (long pasted
            # content, large tool result echoes, etc.) — comfortably above
            # any normal protocol message but well below the prior 16MB
            # band-aid that was hiding the real wire-protocol design issue.
            # The serve() loop also catches LimitOverrunError below.
            self._server = await asyncio.start_unix_server(
                self._on_client_connect, path=str(path),
                limit=1024 * 1024,  # 1MB per line
            )
        except Exception as exc:
            logger.exception("macapp_stdio: bind failed: %s", exc)
            self._set_fatal_error("bind_failed", str(exc), retryable=False)
            return False

        try:
            os.chmod(path, 0o600)  # owner-only — the mac-app is the sole client
        except OSError as exc:
            logger.debug("macapp_stdio: chmod 0600 on %s failed: %s", path, exc)

        self._mark_connected()
        logger.info("macapp_stdio listening on %s", path)

        # Keep reproducible diagnostics bounded and repair known low-risk
        # timestamp drift before user-facing memory searches run. This is
        # advisory only; gateway startup must not depend on cleanup success.
        try:
            from gateway.runtime_maintenance import run_startup_maintenance
            maintenance = run_startup_maintenance(data_root=_resolve_data_root())
            if maintenance.get("errors"):
                logger.warning("macapp_stdio: runtime maintenance partial failure: %s", maintenance)
            else:
                logger.info("macapp_stdio: runtime maintenance complete: %s", maintenance)
        except Exception as exc:
            logger.warning("macapp_stdio: runtime maintenance crashed (non-fatal): %s", exc)

        # Bootstrap the trace platform's version tables with the in-tree
        # default SP / tool SP / memory / triggers. Runs before
        # warm-up + chat handlers so the first turn already has a default
        # active version to pin against. Idempotent (sha-keyed inserts);
        # non-fatal on failure (observability is advisory, not load-bearing).
        try:
            _bootstrap_observability()
        except Exception as exc:
            logger.warning(
                "macapp_stdio: observability bootstrap crashed (non-fatal): %s",
                exc,
            )

        # Initialise the TraceEmitter singleton (background
        # writer thread + JSONL/SQLite double-write). Lazy: if the
        # observability tree failed to import we just skip — hot-path
        # helpers tolerate a missing tracer.
        try:
            from observability.emitter import init_tracer as _init_tracer  # type: ignore
            _init_tracer(_resolve_data_root())
            logger.info("macapp_stdio: TraceEmitter initialised")
        except Exception as exc:
            logger.warning(
                "macapp_stdio: TraceEmitter init failed (non-fatal): %s", exc,
            )

        # Start the combined trace viewer + query API on
        # 127.0.0.1:9711 as a background daemon thread. Inline mode —
        # viewer_server dispatches /api/* to observability.api.dispatch
        # in-process, no second port, no HTTP hop. Bare 127.0.0.1:9711/
        # serves viewer.html; /api/* and /health hit the same handlers
        # exposes. Opt-out via FG_TRACE_API_DISABLED=1; port override
        # via FG_TRACE_API_PORT. Non-fatal: a port collision or import
        # failure logs a warning and the daemon continues — the chat /
        # cron / trigger paths don't depend on this server.
        #
        # The combined server exposes both the viewer and JSON API at one
        # local address.
        if os.environ.get("FG_TRACE_API_DISABLED") == "1":
            logger.info("macapp_stdio: trace HTTP server disabled via env")
        else:
            try:
                from observability.viewer_server import start_viewer_server as _start_trace_server  # type: ignore
                port_str = os.environ.get("FG_TRACE_API_PORT", "9711")
                try:
                    port = int(port_str)
                except ValueError:
                    logger.warning(
                        "macapp_stdio: FG_TRACE_API_PORT=%r not int — using 9711",
                        port_str,
                    )
                    port = 9711
                trace_server, trace_thread = _start_trace_server(
                    host="127.0.0.1",
                    port=port,
                    data_root=_resolve_data_root(),
                    background=True,
                )
                # Stash on the adapter so a future shutdown path can stop
                # the server cleanly (daemon_threads=True means we don't
                # strictly need to, but stash anyway for hygiene + tests).
                self._trace_api_server = trace_server
                self._trace_api_thread = trace_thread
                logger.info(
                    "macapp_stdio: trace viewer+API listening on 127.0.0.1:%d (inline)", port,
                )
            except OSError as exc:
                # Most likely "address already in use" — another daemon
                # instance is up. Log and continue.
                logger.warning(
                    "macapp_stdio: trace server bind failed (non-fatal): %s", exc,
                )
            except Exception as exc:
                logger.warning(
                    "macapp_stdio: trace server start failed (non-fatal): %s", exc,
                )

        # One-time migration of legacy chat_<sid>.json files into the
        # shared SessionStore. Runs before warm-up + chat handlers so that
        # the first inbound chat already sees the migrated history. Safe
        # to run repeatedly (idempotent on .migrated rename). Non-fatal:
        # any failure is logged; legacy files stay in place for retry.
        try:
            _migrate_legacy_chat_files_to_session_store(
                getattr(self, "_session_store", None),
            )
        except Exception as exc:
            logger.warning(
                "macapp_stdio: legacy chat-file migration crashed (non-fatal): %s",
                exc,
            )

        # 2. Warm up the AIAgent in the background so the first chat doesn't
        #    pay the full ~6–10s cold-start cost. Failures here are non-fatal
        #    (logged); chat handler will retry _ensure_agent() inline.
        asyncio.create_task(self._warmup_agent_background())

        # Natural-language triggers/listeners stay off unless
        # explicitly enabled. Deterministic connector ingest can still run via
        # cron; listener envelopes should not wake an agent during beta.
        if _trigger_engine_enabled():
            asyncio.create_task(self._start_feishu_host_background())
            asyncio.create_task(self._start_obsidian_listener_background())
            asyncio.create_task(self._start_notion_listener_background())
        else:
            logger.info(
                "macapp_stdio: trigger/listener startup disabled "
                "(set MIRA_TRIGGER_ENGINE_ENABLED=1 to enable)"
            )
        return True

    async def _warmup_agent_background(self) -> None:
        try:
            await self._ensure_agent()
            logger.info("macapp_stdio: AIAgent warm-up complete")
        except Exception as exc:
            logger.warning(
                "macapp_stdio: AIAgent warm-up failed (will retry on first chat): %s",
                exc,
            )

    async def _start_feishu_host_background(self) -> None:
        """Spawn the Feishu listener host and auto-discovered drivers.

        Idempotent + non-fatal on failure. Opt-out:
        ``FG_FEISHU_LISTENER_DISABLED=1`` to skip the entire host (every
        driver disabled). Per-driver opt-outs are handled inside each
        driver module (env-gated where applicable).

        Routed through :class:`triggers.sources.feishu.FeishuListener`, which
        composes ``FeishuListenerHost`` + a dispatcher that fans
        each observed event into :func:`triggers.engine.handle_event`.
        The host + drivers themselves are unchanged.
        """
        if os.environ.get("FG_FEISHU_LISTENER_DISABLED") == "1":
            logger.info("macapp_stdio: feishu listener disabled via env")
            return
        try:
            from triggers.sources.feishu import FeishuListener  # type: ignore
        except Exception as exc:
            logger.warning(
                "macapp_stdio: feishu listener import failed (skip): %s", exc,
            )
            return
        try:
            self._feishu_host = FeishuListener(
                agent_factory=lambda run_profile=None: self._build_agent(
                    run_profile=run_profile,
                ),
                trace_writer=self._trigger_trace_writer(),
                service_notice_cb=self._feishu_host_service_notice,
                notify_cb=self._feishu_host_notify,
            )
            await self._feishu_host.start()
            logger.info("macapp_stdio: feishu listener started")
        except Exception as exc:
            logger.warning(
                "macapp_stdio: feishu listener start failed (skip): %s", exc,
            )
            self._feishu_host = None

    async def _start_obsidian_listener_background(self) -> None:
        """Bootstrap the obsidian source's daemon-side listener.

        启动期读 ``~/.focusguardian/config.json::
        connectors.obsidian`` 检查 vault 配置. 没 vault → log + done.
        有 vault 但目录不存在 → 发 service_notice 提醒用户. 没 background
        task — mac-app 端 ``ObsidianEmitter`` 是 envelope producer (用 FSEvents
        监听 vault), daemon 这边只是被动接收。

        Opt-out: ``FG_OBSIDIAN_LISTENER_DISABLED=1``.
        """
        if os.environ.get("FG_OBSIDIAN_LISTENER_DISABLED") == "1":
            logger.info("macapp_stdio: obsidian listener disabled via env")
            return
        try:
            from triggers.sources.obsidian import ObsidianListener  # type: ignore
        except Exception as exc:
            logger.warning(
                "macapp_stdio: obsidian listener import failed (skip): %s", exc,
            )
            return
        try:
            self._obsidian_listener = ObsidianListener(
                service_notice_cb=self._feishu_host_service_notice,
            )
            await self._obsidian_listener.start()
            logger.info("macapp_stdio: obsidian listener started (sanity check only)")
        except Exception as exc:
            logger.warning(
                "macapp_stdio: obsidian listener start failed (skip): %s", exc,
            )
            self._obsidian_listener = None

    async def _start_notion_listener_background(self) -> None:
        """Spawn the Notion daemon-side polling listener.

        Notion (unlike obsidian / macos_pim) has no mac-app push channel —
        daemon must actively poll ntn CLI (`ntn search` / `ntn pages`) to
        observe mention + page change events. The listener wraps
        :class:`plugins.notion.host.NotionListenerHost` + 2 PollDrivers
        (mention_poll, page_change_poll) and bridges into the unified
        trigger engine via ``triggers.engine.handle_event``.

        Same lifecycle / opt-out pattern as feishu listener:
          - Idempotent + non-fatal on failure (logger.warning + skip)
          - Env opt-out: ``FG_NOTION_LISTENER_DISABLED=1``
          - Trace + agent_factory + notify_cb wired the same way

        The bootstrap explicitly starts the listener so a configured Notion
        source cannot remain silently inactive.
        """
        if os.environ.get("FG_NOTION_LISTENER_DISABLED") == "1":
            logger.info("macapp_stdio: notion listener disabled via env")
            return
        try:
            from triggers.sources.notion import NotionListener  # type: ignore
        except Exception as exc:
            logger.warning(
                "macapp_stdio: notion listener import failed (skip): %s", exc,
            )
            return
        try:
            self._notion_listener = NotionListener(
                agent_factory=lambda run_profile=None: self._build_agent(
                    run_profile=run_profile,
                ),
                trace_writer=self._trigger_trace_writer(),
                service_notice_cb=self._feishu_host_service_notice,
                notify_cb=self._feishu_host_notify,
            )
            await self._notion_listener.start()
            logger.info("macapp_stdio: notion listener started")
        except Exception as exc:
            logger.warning(
                "macapp_stdio: notion listener start failed (skip): %s", exc,
            )
            self._notion_listener = None

    def _feishu_host_notify(self, result: Any) -> None:
        """Forward driver-produced TriggerResult to the current mac-app
        session. Mirrors ``_ChatSession._handle_trigger`` notify pattern.
        The screen-only ``screen_event_result`` alias is not emitted; Feishu
        rules use source=feishu and the screen path now uses the same
        unified envelope, so no legacy alias is emitted here."""
        sess = self._current_session
        if sess is None:
            logger.info(
                "feishu host: trigger result %s/%s — no mac-app session, "
                "surfacing dropped (final_response=%r)",
                getattr(result, "source", "?"),
                getattr(result, "rule_id", "?"),
                (getattr(result, "final_response", "") or "")[:80],
            )
            return
        try:
            sess.emit_event(
                "trigger_result",
                source=getattr(result, "source", "feishu"),
                rule_id=getattr(result, "rule_id", ""),
                decision=getattr(result, "decision", ""),
                surface_type=getattr(result, "surface_type", ""),
                session_id=getattr(result, "session_id", ""),
                final_response=getattr(result, "final_response", ""),
                # Pass event_type through (im_mention / im_p2p_received
                # for feishu listener); mac-app surface layer reads it.
                event_type=getattr(result, "event_type", ""),
            )
        except Exception as exc:
            logger.warning("feishu host notify-emit failed: %s", exc)

    def _feishu_host_service_notice(self, severity: str, message: str) -> None:
        """Forward driver-produced auth/scope notices to mac-app as
        ``service_notice`` events (mac-app shows a UN banner)."""
        sess = self._current_session
        if sess is None:
            logger.warning(
                "feishu host: service_notice (no mac-app): %s: %s",
                severity, message,
            )
            return
        try:
            sess.emit_event(
                "service_notice",
                chat_id="feishu_listener",
                text=message,
                metadata={"severity": severity, "source": "feishu_listener"},
            )
        except Exception as exc:
            logger.warning("feishu host service_notice emit failed: %s", exc)

    async def disconnect(self) -> None:
        # Stop feishu host first (drains all in-flight driver
        # polls + subprocess EventPushers cleanly).
        if self._feishu_host is not None:
            try:
                await self._feishu_host.stop()
            except Exception as exc:
                logger.warning("feishu host: stop crashed: %s", exc)
            self._feishu_host = None

        # Stop the Obsidian listener (no-op task-wise).
        if self._obsidian_listener is not None:
            try:
                await self._obsidian_listener.stop()
            except Exception as exc:
                logger.warning("obsidian listener: stop crashed: %s", exc)
            self._obsidian_listener = None

        # Stop the Notion polling listener (cancels driver tasks).
        if self._notion_listener is not None:
            try:
                await self._notion_listener.stop()
            except Exception as exc:
                logger.warning("notion listener: stop crashed: %s", exc)
            self._notion_listener = None

        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None
        if self._current_session is not None:
            self._current_session._dispatcher.cancel_all(reason="adapter shutdown")
        try:
            if self._socket_path.exists():
                self._socket_path.unlink()
        except OSError:
            pass
        self._mark_disconnected()
        logger.info("macapp_stdio disconnected, socket cleaned up")

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Outbound from gateway → mac-app as a ``service_notice`` event.

        Mac-app surfaces this as a UN notification (delegated to DriftNotifier).
        Used for cron-spawned non-chat agent results (e.g. heartbeat output)
        and any future gateway delivery routed back to the mac-app channel.
        """
        sess = self._current_session
        if sess is None:
            return SendResult(success=False, error="mac-app not connected")
        try:
            sess.emit_event(
                "service_notice",
                chat_id=chat_id,
                text=content,
                reply_to=reply_to,
                metadata=metadata or {},
            )
            return SendResult(success=True, message_id=f"notice_{int(time.time()*1000)}")
        except Exception as exc:
            return SendResult(success=False, error=f"{type(exc).__name__}: {exc}")

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": "Focus Guardian", "type": "dm", "chat_id": chat_id}

    async def send_typing(self, chat_id: str, metadata: Any = None) -> None:
        # mac-app shows its own progress UI from text_delta + tool_call_*; no-op.
        return

    # --- internals -----------------------------------------------------------

    async def _ensure_agent(self) -> Any:
        async with self._agent_lock:
            runtime_config = _load_runtime_config()
            connector_signature = _connector_readiness_signature(runtime_config)
            if (
                self._agent is None
                or self._agent_connector_readiness_signature != connector_signature
            ):
                previous_signature = self._agent_connector_readiness_signature
                self._agent = await asyncio.to_thread(
                    self._build_agent,
                    runtime_config=runtime_config,
                )
                self._agent_connector_readiness_signature = connector_signature
                if previous_signature is not None:
                    logger.info(
                        "macapp_stdio: rebuilt AIAgent after connector readiness changed",
                    )
            return self._agent

    async def _build_chat_agent(self, run_profile: Any = None) -> Any:
        """Build a request-scoped AIAgent for foreground desktop chat.

        AIAgent carries mutable turn/session state and callbacks, so sharing
        one long-lived instance across concurrent desktop sessions corrupts
        stream routing and forces a global chat lock. Keep construction behind
        the existing build lock because plugin registration touches the global
        tool registry; release the lock before run_conversation executes.
        """
        async with self._agent_lock:
            runtime_config = _load_runtime_config()
            return await asyncio.to_thread(
                self._build_agent,
                run_profile=run_profile,
                runtime_config=runtime_config,
            )

    def _build_agent(
        self,
        run_profile: Any = None,
        *,
        runtime_config: Dict[str, Any] | None = None,
    ) -> Any:
        """Mirror legacy serve_stdio.build_agent_once. AIAgent + FG plugin reg."""
        from run_agent import AIAgent  # type: ignore
        from tools.registry import registry  # type: ignore
        from plugins.focus_guardian import register_all  # type: ignore

        register_all(registry)
        if runtime_config is None:
            runtime_config = _load_runtime_config()
        for connector_id, module_name, attr in _CONNECTOR_REGISTRARS:
            readiness = connector_agent_readiness(connector_id, config=runtime_config)
            if not readiness.ready:
                _deregister_toolset_if_present(registry, connector_id)
                logger.info(
                    "macapp_stdio: connector %s tools not registered (%s)",
                    connector_id,
                    readiness.reason,
                )
                continue
            try:
                module = __import__(module_name, fromlist=[attr])
                getattr(module, attr)(registry)
                if connector_id == "macos_pim":
                    _filter_macos_pim_tools_for_enabled_domains(
                        registry,
                        runtime_config,
                    )
                logger.info("macapp_stdio: connector %s tools registered", connector_id)
            except Exception as exc:
                logger.warning(
                    "macapp_stdio: %s plugin registration failed (skip): %s",
                    connector_id,
                    exc,
                )
        self._registry = registry
        self._system_prompt = _load_soul()

        # Wire stdio_bridge to our per-connection dispatcher. Every fg_tool
        # call routes through the active _ChatSession's _SocketMacDispatcher;
        # if no session is active (e.g. cron firing while mac-app is offline),
        # the dispatcher returns an error result so the LLM can fall back.
        try:
            from plugins.focus_guardian import stdio_bridge as fg_stdio_bridge
            fg_stdio_bridge.set_dispatcher(_AdapterDispatcherProxy(self))
            self._dispatcher_glue_set = True
        except Exception as exc:
            logger.warning("macapp_stdio: stdio_bridge wiring failed: %s — fg tools may degrade", exc)

        kwargs = self._resolve_runtime_kwargs()
        t0 = time.time()
        # Don't pass ephemeral_system_prompt: Hermes reads SOUL.md natively
        # from HERMES_HOME / FG_DATA_ROOT, so passing it here would duplicate
        # the content.
        agent_kwargs: Dict[str, Any] = {
            "ephemeral_system_prompt": None,
            "quiet_mode": True,
            "save_trajectories": False,
            "skip_context_files": True,
            "load_soul_identity": True,
            # default: all available (focus_guardian + hermes built-ins)
            "enabled_toolsets": None,
            **kwargs,
        }
        if run_profile is not None:
            if getattr(run_profile, "enabled_toolsets", None) is not None:
                agent_kwargs["enabled_toolsets"] = run_profile.enabled_toolsets
            if getattr(run_profile, "disabled_toolsets", None) is not None:
                agent_kwargs["disabled_toolsets"] = run_profile.disabled_toolsets
            if getattr(run_profile, "max_iterations", None) is not None:
                agent_kwargs["max_iterations"] = run_profile.max_iterations
            if getattr(run_profile, "skip_memory", None) is not None:
                agent_kwargs["skip_memory"] = run_profile.skip_memory
            if getattr(run_profile, "ephemeral_system_prompt", None) is not None:
                agent_kwargs["ephemeral_system_prompt"] = run_profile.ephemeral_system_prompt
        previous_gateway_session = os.environ.get("HERMES_GATEWAY_SESSION")
        os.environ["HERMES_GATEWAY_SESSION"] = previous_gateway_session or "1"
        try:
            agent = AIAgent(**agent_kwargs)
        finally:
            if previous_gateway_session is None:
                os.environ.pop("HERMES_GATEWAY_SESSION", None)
            else:
                os.environ["HERMES_GATEWAY_SESSION"] = previous_gateway_session
        logger.info("macapp_stdio: AIAgent built in %.2fs (model=%s)",
                    time.time() - t0, kwargs.get("model"))
        return agent

    def _trigger_trace_writer(self) -> Any:
        """Build a duck-typed trace_writer for the trigger engine.

        ``triggers.engine.agent_runner`` writes one ``trace_sessions`` row
        per rule fire (record_trace_session at start, update_trace_session_end
        on end). It accepts any object with those two methods. We wrap the
        ``observability.storage`` module-level helpers around a short-lived
        sqlite connection — open in each call, close on exit — so the
        writer never holds a long-lived handle on the trigger hot path.

        Non-fatal: if ``observability`` failed to import at module load
        (``_obs_init_storage is None``) we return ``None`` and the engine's
        ``_safe_record_trace_*`` helpers no-op gracefully.
        """
        if _obs_init_storage is None:
            return None
        data_root = _resolve_data_root()
        return _TriggerTraceWriter(data_root)

    def _resolve_runtime_kwargs(self) -> Dict[str, Any]:
        """Pick model from the shared FG model configuration.
        Provider/model/base URL come from non-sensitive runtime config/env;
        API keys are resolved from provider env vars or Keychain at daemon
        runtime, never persisted into the LaunchAgent plist."""
        from plugins.memory.focus_guardian.model_config import get_model
        # The mac app is the launch authority for the daemon process. Honor
        # FG_LLM_MODEL first so a regenerated launchd plist can migrate away
        # from stale config.json::hermes.models.chat values without requiring
        # an immediate config-file rewrite.
        model = (
            os.environ.get("FG_LLM_MODEL")
            or os.environ.get("FG_MODEL")
            or get_model("chat")
        )
        provider = (
            os.environ.get("FG_LLM_PROVIDER")
            or os.environ.get("HERMES_INFERENCE_PROVIDER")
            or "kimi-coding-cn"
        ).strip() or None
        # mac-app sets FG_LLM_BASE_URL; CLI/legacy uses FG_BASE_URL. The
        # current beta default is Kimi Open Platform, while explicit runtime
        # config can still point at another provider.
        base_url = (
            os.environ.get("FG_LLM_BASE_URL")
            or os.environ.get("FG_BASE_URL")
            or "https://api.moonshot.cn/v1"
        )
        api_mode = os.environ.get("FG_LLM_API_MODE")
        model_l = str(model or "").strip().lower()
        if provider == "kimi-coding" or model_l in {"kimi-for-coding", "kimi-k2.6"} or "api.kimi.com/coding" in base_url.rstrip("/").lower():
            provider = "kimi-coding-cn"
            model = "kimi-k2.7-code"
            base_url = "https://api.moonshot.cn/v1"
        base_lower = base_url.rstrip("/").lower()
        if provider == "kimi-coding-cn" or "api.moonshot.cn" in base_lower:
            provider = "kimi-coding-cn"
            keychain_key = _read_mira_kimi_keychain()
            api_key = (
                os.environ.get("MOONSHOT_API_KEY")
                or os.environ.get("KIMI_CN_API_KEY")
                or os.environ.get("FG_API_KEY")
                or (keychain_key if _is_kimi_open_platform_key(keychain_key) else None)
            )
        elif provider == "kimi-coding" or (
            "api.kimi.com" in base_lower and base_lower.endswith("/coding")
        ):
            provider = "kimi-coding"
            keychain_key = _read_mira_kimi_keychain()
            api_key = (
                os.environ.get("KIMI_API_KEY")
                or os.environ.get("KIMI_CODING_API_KEY")
                or os.environ.get("FG_API_KEY")
                or (keychain_key if _is_kimi_coding_plan_key(keychain_key) else None)
            )
        elif provider == "openrouter" or "openrouter.ai" in base_lower:
            provider = provider or "openrouter"
            api_key = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("FG_API_KEY")
        else:
            api_key = os.environ.get("FG_API_KEY") or os.environ.get("OPENROUTER_API_KEY")

        if not api_mode:
            try:
                from hermes_cli.providers import determine_api_mode
                api_mode = determine_api_mode(provider or "", base_url)
            except Exception:
                api_mode = (
                    "anthropic_messages"
                    if "api.kimi.com" in base_lower and base_lower.endswith("/coding")
                    else None
                )
        kwargs: Dict[str, Any] = {
            "model": model,
            "base_url": base_url,
        }
        if provider:
            kwargs["provider"] = provider
        if api_mode:
            kwargs["api_mode"] = api_mode
        if api_key:
            kwargs["api_key"] = api_key
        return kwargs

    def _resolve_ready_model(self) -> str:
        try:
            model = self._resolve_runtime_kwargs().get("model")
            return str(model or "")
        except Exception:
            logger.exception("macapp_stdio: failed to resolve ready model")
            return ""

    async def _on_client_connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername") or writer.get_extra_info("socket")
        logger.info("macapp_stdio: client connected (%s)", peer)
        loop = asyncio.get_running_loop()
        # Don't wait for agent build before accepting — non-chat methods
        # (ping, trigger, reset, shutdown) work without it; chat
        # awaits ``_ensure_agent`` inline so it sees a built agent.
        sess = _ChatSession(self, reader, writer, loop)

        if self._current_session is not None:
            # mac-app reconnected before we noticed prior disconnect (race).
            # Drain old session.
            self._current_session._dispatcher.cancel_all(reason="superseded by reconnect")

        self._current_session = sess
        try:
            await sess.serve()
        finally:
            if self._current_session is sess:
                self._current_session = None
            logger.info("macapp_stdio: client disconnected")

    def _request_shutdown(self) -> None:
        """Called when mac-app sends a ``shutdown`` request. Sets flag so
        gateway's main loop knows to exit (its run loop polls
        ``adapter.has_fatal_error`` + signal handlers; we expose this
        intent via the gateway runner if available)."""
        self._shutdown_requested.set()
        # Best-effort: if gateway runner is reachable, ask it to stop.
        runner = getattr(self, "gateway_runner", None)
        if runner is not None:
            try:
                stop = getattr(runner, "request_stop", None)
                if callable(stop):
                    stop()
            except Exception:
                pass


class _AdapterDispatcherProxy:
    """Proxy that ``plugins.focus_guardian.stdio_bridge`` calls into.

    Forwards each fg_tool sync call to the *currently connected* session's
    dispatcher. When no client is connected, returns a structured error so
    the LLM tool handler can decide how to degrade (most fg_tool calls are
    best-effort context lookups; failing them is preferable to blocking).
    """

    def __init__(self, adapter: MacappStdioAdapter) -> None:
        self._adapter = adapter

    def call_mac_sync(self, method: str, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        sess = self._adapter._current_session
        if sess is None:
            return {
                "ok": False,
                "error": "fg_tool unavailable — mac-app not currently connected",
            }
        return sess._dispatcher.call_mac_sync(method, params, timeout)


def _read_mira_kimi_keychain() -> Optional[str]:
    try:
        from hermes_cli.auth import _read_macos_keychain_password
    except Exception:
        return None
    return _read_macos_keychain_password("MiraKimiAPIKey")


def _is_kimi_open_platform_key(key: Optional[str]) -> bool:
    value = str(key or "").strip()
    return value.startswith("sk-") and not value.startswith("sk-kimi-")


def _is_kimi_coding_plan_key(key: Optional[str]) -> bool:
    return str(key or "").strip().startswith("sk-kimi-")


# =============================================================================
# Trace writer adapter — wraps observability.storage for triggers.engine
# =============================================================================

class _TriggerTraceWriter:
    """Duck-typed trace_writer for ``triggers.engine.agent_runner``.

    Each call opens a fresh sqlite connection via
    ``observability.init_storage`` and closes it after the write. Connections
    are cheap (sqlite3 in WAL mode) and short-lived holds avoid pinning
    locks across the trigger's async wait_for / to_thread boundaries.

    Exposes exactly the two methods the engine looks up:
      - ``record_trace_session(**kwargs)``: insert row at start
      - ``update_trace_session_end(**kwargs)``: fill in end-of-run fields

    Both are best-effort: any storage error is logged and swallowed.
    The engine's ``_safe_record_trace_*`` helpers also catch — this layer
    just keeps the surface small and the connection lifecycle obvious.
    """

    def __init__(self, data_root: Path) -> None:
        self._data_root = data_root

    def _open(self) -> Any:
        # init_storage is a module-level rebound in this file for monkeypatch
        # convenience in tests; we use it through the module-level import so
        # patches stick.
        if _obs_init_storage is None:  # pragma: no cover — import-failure path
            return None
        return _obs_init_storage(self._data_root)

    def record_trace_session(self, **kwargs: Any) -> None:
        try:
            from observability.storage import record_trace_session as _rec  # type: ignore
        except Exception as exc:  # pragma: no cover
            logger.warning("trigger trace_writer: import failed: %s", exc)
            return
        conn = None
        try:
            conn = self._open()
            if conn is None:
                return
            _rec(conn, **kwargs)
            conn.commit()
        except Exception as exc:
            logger.warning(
                "trigger trace_writer.record_trace_session failed: %s", exc,
            )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def update_trace_session_end(self, **kwargs: Any) -> None:
        try:
            from observability.storage import update_trace_session_end as _upd  # type: ignore
        except Exception as exc:  # pragma: no cover
            logger.warning("trigger trace_writer: import failed: %s", exc)
            return
        conn = None
        try:
            conn = self._open()
            if conn is None:
                return
            _upd(conn, **kwargs)
            conn.commit()
        except Exception as exc:
            logger.warning(
                "trigger trace_writer.update_trace_session_end failed: %s", exc,
            )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
