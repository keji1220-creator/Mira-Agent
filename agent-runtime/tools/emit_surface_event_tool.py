"""Agent-facing surface event emitter.

This tool is the structured outlet for proactive/user-automation runs to say
"this deserves the user's attention". It writes a small event record that UI
surfaces like Today can read. It is deliberately not a TODO database and it
does not mutate memory markdown files.
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

from plugins.memory.focus_guardian.memory import (
    MemoryStore,
    SurfaceEvent,
    new_surface_event_id,
)
from tools.registry import registry


ALLOWED_SOURCE_KINDS = {
    "heartbeat",
    "user_cron",
}
ALLOWED_SURFACE_KINDS = {"today"}
ALLOWED_STATUS = {"active", "hidden", "dismissed", "resolved"}
ALLOWED_PRIORITIES = {"urgent", "high", "medium", "low"}
DEBUG_META_KEYS = (
    "session_kind",
    "storage_ref",
    "job_id",
    "run_id",
    "trace_id",
    "source_session_id",
)


def emit_surface_event_handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    try:
        event, error = _build_event(args or {})
        if error:
            return json.dumps(error, ensure_ascii=False)
        assert event is not None
        store = MemoryStore()
        try:
            store.upsert_surface_event(event)
            out = event.to_dict()
        finally:
            store.close()
        return json.dumps({"ok": True, "event": out}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({
            "ok": False,
            "error_kind": "internal_error",
            "error": str(exc),
        }, ensure_ascii=False)


def _build_event(args: Dict[str, Any]) -> tuple[Optional[SurfaceEvent], Optional[dict]]:
    surface_kind = _clean(args.get("surface_kind")) or "today"
    if surface_kind not in ALLOWED_SURFACE_KINDS:
        return None, _error("invalid_surface_kind", "surface_kind must be today")

    source_kind = _clean(args.get("source_kind"))
    if source_kind not in ALLOWED_SOURCE_KINDS:
        return None, _error(
            "invalid_source_kind",
            f"source_kind must be one of {sorted(ALLOWED_SOURCE_KINDS)}",
        )
    runtime_session_kind = _runtime_session_kind()
    if not runtime_session_kind:
        return None, _error(
            "runtime_session_kind_required",
            "emit_surface_event requires trusted runtime session_kind context",
        )
    if runtime_session_kind != source_kind:
        return None, _error(
            "unauthorized_source_kind",
            f"runtime session_kind {runtime_session_kind!r} cannot emit {source_kind!r}",
        )

    title = _clean(args.get("title"))
    if not title:
        return None, _error("title_required", "title is required")

    session_id = _clean(args.get("session_id"))
    if not session_id:
        return None, _error(
            "session_id_required",
            "session_id is required so the surface event links back to evidence",
        )
    evidence = _list_of_dicts(args.get("evidence"))
    if not _has_evidence_link(evidence):
        return None, _error(
            "evidence_required",
            "evidence must include at least one linked item",
        )

    now_ms = _optional_int(args.get("now_ms")) or int(time.time() * 1000)
    created_at = _normalize_epoch_ms(args.get("created_at"), default=now_ms)
    updated_at = _normalize_epoch_ms(args.get("updated_at"), default=created_at)
    due_at = _normalize_epoch_ms(args.get("due_at"), default=None)
    expires_at = _normalize_epoch_ms(args.get("expires_at"), default=None)

    status = _clean(args.get("status")) or "active"
    if status not in ALLOWED_STATUS:
        return None, _error("invalid_status", f"status must be one of {sorted(ALLOWED_STATUS)}")
    priority = _clean(args.get("priority"))
    if priority and priority not in ALLOWED_PRIORITIES:
        return None, _error(
            "invalid_priority",
            f"priority must be one of {sorted(ALLOWED_PRIORITIES)}",
        )
    confidence = _float(args.get("confidence"), default=0.0)
    if confidence < 0 or confidence > 1:
        return None, _error("invalid_confidence", "confidence must be between 0 and 1")

    event = SurfaceEvent(
        id=_clean(args.get("id")) or new_surface_event_id(),
        surface_kind=surface_kind,
        title=title,
        body=_clean(args.get("body")),
        source=_clean(args.get("source")) or source_kind,
        source_kind=source_kind,
        source_ref=_clean(args.get("source_ref")),
        event_type=_clean(args.get("event_type")) or "attention",
        session_id=session_id,
        status=status,
        priority=priority,
        due_at=due_at,
        confidence=confidence,
        evidence=evidence,
        agent_can_do=_list_of_dicts(args.get("agent_can_do")),
        created_at=created_at or now_ms,
        updated_at=updated_at or now_ms,
        expires_at=expires_at,
        debug_meta=_debug_meta(args),
    )
    return event, None


def _debug_meta(args: Dict[str, Any]) -> Dict[str, Any]:
    raw = args.get("debug_meta")
    meta: Dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    for key in DEBUG_META_KEYS:
        value = _clean(args.get(key))
        if value:
            meta[key] = value
    runtime_session_kind = _runtime_session_kind()
    if runtime_session_kind:
        meta["runtime_session_kind"] = runtime_session_kind
    return meta


def _runtime_session_kind() -> Optional[str]:
    try:
        from gateway.session_context import get_session_env

        return _clean(get_session_env("HERMES_SESSION_KIND", ""))
    except Exception:
        return None


def _list_of_dicts(value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in value:
        if isinstance(item, dict):
            out.append({str(k): v for k, v in item.items()})
    return out


def _has_evidence_link(items: List[Dict[str, Any]]) -> bool:
    link_keys = {"ref", "url", "source_ref", "raw_path", "path"}
    for item in items:
        for key in link_keys:
            if _clean(item.get(key)):
                return True
    return False


def _normalize_epoch_ms(value: Any, *, default: Optional[int]) -> Optional[int]:
    if value is None or value == "":
        return default
    parsed = _optional_int(value)
    if parsed is None:
        return default
    if parsed < 10_000_000_000:
        return parsed * 1000
    return parsed


def _optional_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value: Any, *, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _clean(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _error(kind: str, message: str) -> dict:
    return {"ok": False, "error_kind": kind, "error": message}


SCHEMA = {
    "name": "emit_surface_event",
    "description": (
        "Emit one extra structured user-attention index entry for Today/Home. "
        "Use only when a visible heartbeat or user-requested cron run found "
        "something the user should see. This does not replace the agent's final answer. "
        "Do not use for raw memory ingestion or normal chat."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "surface_kind": {"type": "string", "enum": sorted(ALLOWED_SURFACE_KINDS)},
            "title": {"type": "string"},
            "body": {"type": "string"},
            "source": {"type": "string"},
            "source_kind": {"type": "string", "enum": sorted(ALLOWED_SOURCE_KINDS)},
            "source_ref": {"type": "string"},
            "event_type": {"type": "string"},
            "session_id": {"type": "string"},
            "session_kind": {"type": "string"},
            "storage_ref": {"type": "string"},
            "job_id": {"type": "string"},
            "run_id": {"type": "string"},
            "trace_id": {"type": "string"},
            "source_session_id": {"type": "string"},
            "priority": {"type": "string", "enum": sorted(ALLOWED_PRIORITIES)},
            "due_at": {"type": "integer"},
            "confidence": {"type": "number"},
            "evidence": {"type": "array", "items": {"type": "object"}},
            "agent_can_do": {"type": "array", "items": {"type": "object"}},
            "expires_at": {"type": "integer"},
            "debug_meta": {"type": "object"},
        },
        "required": ["title", "source_kind", "session_id", "evidence"],
    },
}


def check_emit_surface_event_requirements() -> bool:
    return True


registry.register(
    name="emit_surface_event",
    toolset="surface",
    schema=SCHEMA,
    handler=emit_surface_event_handler,
    check_fn=check_emit_surface_event_requirements,
    emoji="📌",
    max_result_size_chars=8_000,
)
