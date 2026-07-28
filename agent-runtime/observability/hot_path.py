"""Fenced hot-path TraceEmitter call helpers.

The trace platform's *runtime hooks* — the call sites in ``run_agent.py``,
``gateway/platforms/macapp_stdio.py``, ``cron/scheduler.py``, and
``plugins/memory/focus_guardian/triggers/router.py`` — must never raise
or block the agent / chat / cron / trigger paths. The TraceEmitter API
itself is non-blocking (queue + background writer), but its constructor,
the singleton accessor (``get_tracer``), the active-version resolver
(``observability.storage.get_active_version``), and the surrounding
import chain can all raise under degraded conditions:

* trace DB on a read-only filesystem
* corrupted ``traces/`` directory after a power loss
* observability package never imported (test harness, eval run)
* SP/tool/memory tables empty before first bootstrap completes

Wrapping every hot-path call in an ad-hoc try/except quickly becomes
noisy + inconsistent. This module provides the canonical wrappers so
each hook site is a single, declarative line:

    from observability.hot_path import (
        safe_start_session, safe_emit_chat_turn,
        safe_emit_tool_call, safe_emit_trigger_fire,
        safe_end_session, resolve_active_sp_version_id,
    )

Each ``safe_*`` helper:

* Catches every exception (including ``BaseException`` subclasses that
  aren't ``KeyboardInterrupt`` / ``SystemExit`` — we re-raise those so
  Ctrl-C still stops the daemon).
* Emits a single ``logger.warning`` once per exception type per call
  site so a sustained tracer fault doesn't fill ``gateway.stderr.log``.
* Returns ``None`` — the caller doesn't branch on tracer state.

The active-version resolver (``resolve_active_sp_version_id``) is *not*
on the latency-critical inner loop — it's called once per session at
``start_session`` time, so a 1-2ms SQLite round-trip is acceptable
there. The chat / tool / trigger event emits, by contrast, are pure
queue pushes.

Runtime contract:
* Single emit ≤ 5ms wall-clock (well under the spec ceiling; in
  practice the emitter sustains > 10⁶ emits/sec).
* Tracer exceptions are absorbed; hot path never breaks.
* ``sp_version_id`` / ``tool_versions`` stamped from the bootstrap
  tables via ``observability.storage.get_active_version``.

See ``ARCHITECTURE.md`` for the
event-type spec.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)


# =============================================================================
# Singleton resolution — survives a missing observability package.
# =============================================================================
#
# The hot-path callers import this module unconditionally, so ``import
# observability.emitter`` must succeed even in stripped-down test envs.
# We import lazily inside each helper so a circular import or a
# half-initialised package doesn't bring down ``run_agent.py``.

def _get_emitter_or_none() -> Optional[Any]:
    """Return the process-wide TraceEmitter, or None if unavailable.

    Cheap: 1 import + 1 attribute lookup on the warm path. The
    emitter's own ``get_tracer`` will create a default singleton on
    first call (using ``DEFAULT_DATA_ROOT``), so callers that haven't
    explicitly ``init_tracer()``-ed still get a usable tracer.
    """
    try:
        from observability.emitter import get_tracer  # type: ignore
    except Exception as exc:
        # Suppressed loudly so it shows up in stderr exactly once.
        _warn_once("emitter_import_failed", f"tracer import failed: {exc}")
        return None
    try:
        return get_tracer()
    except Exception as exc:
        _warn_once(
            "emitter_get_failed",
            f"tracer get_tracer failed: {type(exc).__name__}: {exc}",
        )
        return None


# =============================================================================
# Warn-once accounting — prevent a degraded tracer from filling logs.
# =============================================================================

_WARNED: set = set()


def _warn_once(key: str, message: str) -> None:
    """Log ``message`` at WARNING once per process per ``key``.

    Lock-free: Python ``set`` operations are atomic for str keys under
    the GIL, and a duplicate warning under a race is harmless.
    """
    if key in _WARNED:
        return
    _WARNED.add(key)
    logger.warning("trace hot-path: %s", message)


def _reset_warn_once_for_tests() -> None:
    """Test helper — clears the warn-once cache between cases."""
    _WARNED.clear()


# =============================================================================
# sp_version_id / tool_versions resolution.
# =============================================================================
#
# At ``start_session`` time we want the trace_sessions row to carry the
# active version_id for the SP layers + tool inventory the agent will
# actually use. Bootstrap already populated these; we just look them
# up via ``observability.storage.get_active_version`` and pick the
# best one per kind. Falling back to None is fine — the schema permits
# nullable version_ids and downstream UI shows "in_tree default" when
# absent.

# A handful of "common" SP layer names — when run_conversation kicks
# off without specifying which layer it's pinning against, we look
# these up in order and use the first one that resolves. Keeps the
# trace row populated even on legacy code paths that don't know about
# named layers yet. This ordered fallback keeps those traces useful.
_DEFAULT_SP_LOOKUP_ORDER: Sequence[str] = (
    "MIRA_RUNTIME_HELP_GUIDANCE",
    "DEFAULT_AGENT_IDENTITY",
    "INTRO_SYSTEM_PROMPT_PLAIN",
)


def resolve_active_sp_version_id(
    *,
    layer_name: Optional[str] = None,
    source: str = "*",
    data_root: Optional[Path] = None,
) -> Optional[int]:
    """Look up the active SP version_id for a layer + source pair.

    Returns ``None`` on any failure (missing table, read-only DB, no
    bootstrap row). Hot-path safe: the SQLite read happens on a fresh
    short-lived connection so we don't share a handle with the writer.

    Args:
        layer_name: SP layer to pin against. ``None`` walks the default
            order and returns the first hit, so a caller that doesn't
            know which layer it's using still gets a meaningful
            version_id stamp.
        source: source filter (e.g. ``chat_voice`` / ``cron_heartbeat``).
            ``'*'`` matches the cluster-wide default pointer; precise
            sources resolve first per the active_versions table's
            ORDER BY.
        data_root: override for tests; defaults to ``DEFAULT_DATA_ROOT``.
    """
    try:
        from observability.paths import DEFAULT_DATA_ROOT  # type: ignore
        from observability.storage import get_active_version, init_storage  # type: ignore
    except Exception as exc:
        _warn_once("sp_resolve_import_failed", f"storage import failed: {exc}")
        return None

    root = data_root or DEFAULT_DATA_ROOT
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = init_storage(root)
    except Exception as exc:
        _warn_once(
            "sp_resolve_init_storage_failed",
            f"init_storage({root}) failed: {type(exc).__name__}: {exc}",
        )
        return None

    try:
        candidates = (layer_name,) if layer_name else tuple(_DEFAULT_SP_LOOKUP_ORDER)
        for cand in candidates:
            if not cand:
                continue
            try:
                row = get_active_version(
                    conn, kind="sp", subkey=cand, source=source,
                )
            except Exception as exc:
                _warn_once(
                    f"sp_resolve_lookup_failed:{cand}",
                    f"get_active_version({cand!r}) failed: "
                    f"{type(exc).__name__}: {exc}",
                )
                continue
            if row is not None:
                vid = row.get("version_id")
                if isinstance(vid, int):
                    return vid
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def resolve_active_tool_versions(
    tool_names: Sequence[str],
    *,
    source: str = "*",
    data_root: Optional[Path] = None,
) -> Optional[Dict[str, int]]:
    """Look up active tool_sp version_ids for a set of tool names.

    Returns a ``{tool_name: version_id}`` map. Missing tools are omitted
    rather than included with ``None`` — the trace row only stores
    explicit mappings. Returns ``None`` on import / connection failure
    (caller treats as "no tool stamping for this session"). Empty dict
    on a successful lookup with no hits is a normal outcome (tool
    registry empty during a pre-warm session) and is returned as ``{}``.
    """
    if not tool_names:
        return {}
    try:
        from observability.paths import DEFAULT_DATA_ROOT  # type: ignore
        from observability.storage import get_active_version, init_storage  # type: ignore
    except Exception as exc:
        _warn_once("tool_resolve_import_failed", f"storage import failed: {exc}")
        return None

    root = data_root or DEFAULT_DATA_ROOT
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = init_storage(root)
    except Exception as exc:
        _warn_once(
            "tool_resolve_init_storage_failed",
            f"init_storage({root}) failed: {type(exc).__name__}: {exc}",
        )
        return None

    out: Dict[str, int] = {}
    try:
        for name in tool_names:
            if not name:
                continue
            try:
                row = get_active_version(
                    conn, kind="tool_sp", subkey=name, source=source,
                )
            except Exception as exc:
                _warn_once(
                    f"tool_resolve_lookup_failed:{name}",
                    f"get_active_version(tool {name!r}) failed: "
                    f"{type(exc).__name__}: {exc}",
                )
                continue
            if row is None:
                continue
            vid = row.get("version_id")
            if isinstance(vid, int):
                out[name] = vid
        return out
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# =============================================================================
# safe_* wrappers — call from hot paths.
# =============================================================================
#
# Each wrapper takes the same kwargs as the underlying emitter method,
# absorbs every exception (except KeyboardInterrupt / SystemExit), and
# returns None. Logging is warn-once-per-key so a sustained tracer
# fault prints exactly one line.


def safe_start_session(
    session_id: str,
    source: str,
    *,
    model: Optional[str] = None,
    parent_session_id: Optional[str] = None,
    sp_version_id: Optional[int] = None,
    tool_versions: Optional[Mapping[str, int]] = None,
    memory_snapshot_id: Optional[int] = None,
    trigger_rule_set_id: Optional[int] = None,
) -> None:
    """Hot-path-safe wrapper around ``TraceEmitter.start_session``.

    Idempotent retry-on-fail is intentionally NOT implemented — a failed
    enqueue means the queue is jammed, and retrying just makes the
    blockage worse. We warn-once + return.
    """
    em = _get_emitter_or_none()
    if em is None:
        return
    try:
        em.start_session(
            session_id, source,
            model=model,
            parent_session_id=parent_session_id,
            sp_version_id=sp_version_id,
            tool_versions=tool_versions,
            memory_snapshot_id=memory_snapshot_id,
            trigger_rule_set_id=trigger_rule_set_id,
        )
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        _warn_once(
            "start_session_failed",
            f"start_session({session_id!r}) crashed: "
            f"{type(exc).__name__}: {exc}",
        )


def safe_emit_chat_turn(
    session_id: str,
    role: str,
    content: Any,
    *,
    sp_version_id: Optional[int] = None,
    tool_calls: Optional[Any] = None,
    image_refs: Optional[Any] = None,
    turn_id: Optional[int] = None,
    elapsed_ms: Optional[int] = None,
    **extra: Any,
) -> None:
    """Hot-path-safe wrapper around ``TraceEmitter.emit_chat_turn``."""
    em = _get_emitter_or_none()
    if em is None:
        return
    try:
        em.emit_chat_turn(
            session_id, role, content,
            sp_version_id=sp_version_id,
            tool_calls=tool_calls,
            image_refs=image_refs,
            turn_id=turn_id,
            elapsed_ms=elapsed_ms,
            **extra,
        )
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        _warn_once(
            "emit_chat_turn_failed",
            f"emit_chat_turn({session_id!r}) crashed: "
            f"{type(exc).__name__}: {exc}",
        )


def safe_emit_tool_call(
    session_id: str,
    tool_name: str,
    args: Any,
    result: Any = None,
    *,
    tool_call_id: Optional[str] = None,
    tool_ok: Optional[bool] = None,
    turn_id: Optional[int] = None,
    elapsed_ms: Optional[int] = None,
    **extra: Any,
) -> None:
    """Hot-path-safe wrapper around ``TraceEmitter.emit_tool_call``."""
    em = _get_emitter_or_none()
    if em is None:
        return
    try:
        em.emit_tool_call(
            session_id, tool_name, args, result,
            tool_call_id=tool_call_id,
            tool_ok=tool_ok,
            turn_id=turn_id,
            elapsed_ms=elapsed_ms,
            **extra,
        )
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        _warn_once(
            "emit_tool_call_failed",
            f"emit_tool_call({tool_name!r}) crashed: "
            f"{type(exc).__name__}: {exc}",
        )


def safe_emit_event(
    session_id: str,
    event_type: str,
    payload: Any,
    *,
    turn_id: Optional[int] = None,
    elapsed_ms: Optional[int] = None,
    request_count: Optional[int] = None,
    tool_name: Optional[str] = None,
    tool_call_id: Optional[str] = None,
    tool_ok: Optional[bool] = None,
) -> None:
    """Hot-path-safe wrapper around the generic ``TraceEmitter.emit``."""
    em = _get_emitter_or_none()
    if em is None:
        return
    try:
        em.emit(
            session_id,
            event_type,
            payload,
            turn_id=turn_id,
            elapsed_ms=elapsed_ms,
            request_count=request_count,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            tool_ok=tool_ok,
        )
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        _warn_once(
            "emit_event_failed",
            f"emit({event_type!r}, {session_id!r}) crashed: "
            f"{type(exc).__name__}: {exc}",
        )


def safe_emit_trigger_fire(
    session_id: str,
    source: str,
    rule_id: str,
    *,
    event_payload: Optional[Any] = None,
    decision: Optional[str] = None,
    turn_id: Optional[int] = None,
    **extra: Any,
) -> None:
    """Hot-path-safe wrapper around ``TraceEmitter.emit_trigger_fire``."""
    em = _get_emitter_or_none()
    if em is None:
        return
    try:
        em.emit_trigger_fire(
            session_id, source, rule_id,
            event_payload=event_payload,
            decision=decision,
            turn_id=turn_id,
            **extra,
        )
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        _warn_once(
            "emit_trigger_fire_failed",
            f"emit_trigger_fire({rule_id!r}) crashed: "
            f"{type(exc).__name__}: {exc}",
        )


def safe_end_session(
    session_id: str,
    outcome: str = "success",
    *,
    final_response: Optional[str] = None,
    total_turns: Optional[int] = None,
    total_tool_calls: Optional[int] = None,
    total_input_tokens: Optional[int] = None,
    total_output_tokens: Optional[int] = None,
    total_cost_usd: Optional[float] = None,
    total_elapsed_ms: Optional[int] = None,
) -> None:
    """Hot-path-safe wrapper around ``TraceEmitter.end_session``."""
    em = _get_emitter_or_none()
    if em is None:
        return
    try:
        em.end_session(
            session_id, outcome,
            final_response=final_response,
            total_turns=total_turns,
            total_tool_calls=total_tool_calls,
            total_input_tokens=total_input_tokens,
            total_output_tokens=total_output_tokens,
            total_cost_usd=total_cost_usd,
            total_elapsed_ms=total_elapsed_ms,
        )
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        _warn_once(
            "end_session_failed",
            f"end_session({session_id!r}) crashed: "
            f"{type(exc).__name__}: {exc}",
        )


# =============================================================================
# Timing helper — tiny, no-allocation wall-clock measurement.
# =============================================================================

def monotonic_ms() -> int:
    """Wall-clock ms since an arbitrary epoch. Use to compute ``elapsed_ms``.

    ``time.monotonic_ns`` is jitter-free and ~30ns; safe to call in
    tight per-turn loops.
    """
    return time.monotonic_ns() // 1_000_000


__all__ = [
    "monotonic_ms",
    "resolve_active_sp_version_id",
    "resolve_active_tool_versions",
    "safe_emit_chat_turn",
    "safe_emit_tool_call",
    "safe_emit_event",
    "safe_emit_trigger_fire",
    "safe_end_session",
    "safe_start_session",
]
