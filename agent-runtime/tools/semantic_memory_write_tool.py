"""Agent-facing L2 semantic memory write tool.

This tool is intentionally narrower than ``memory``:

* writes only ``memory.sqlite`` ``semantic_records``;
* requires explicit provenance and confidence;
* never mutates ``MEMORY.md``, ``USER.md`` or ``SOUL.md``.

It gives Dream workers and future bounded Agent runs a clean L2 write path
without reintroducing Focus Guardian wrapper tools.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Dict, Optional

from plugins.memory.focus_guardian.memory import MemoryStore, SemanticRecord
from plugins.memory.focus_guardian.session_promotion import ALLOWED_RECORD_TYPES
from tools.registry import registry


MAX_BODY_CHARS = 4_000
MIN_CONFIDENCE = 0.01
PROVENANCE_FIELDS = (
    "source_ref_id",
    "source_session_id",
    "source_message_id",
    "raw_path",
    "frame_ref",
    "screen_frame_id",
)
ALLOWED_SOURCES = {
    "session",
    "dream",
    "feishu",
    "calendar",
    "reminders",
    "screen",
    "macos_pim",
}
_SPEAKER_LINE_RE = re.compile(r"(?im)^\s*(user|assistant|system|tool)\s*:")
MIN_EPOCH_SECONDS = 946684800  # 2000-01-01T00:00:00Z
MAX_EPOCH_SECONDS = 4102444800  # 2100-01-01T00:00:00Z
MIN_EPOCH_MS = MIN_EPOCH_SECONDS * 1000
MAX_EPOCH_MS = MAX_EPOCH_SECONDS * 1000


def semantic_memory_write_handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    """Validate and write one L2 semantic record."""
    try:
        record, error = _build_record(args or {})
        if error:
            return json.dumps(error, ensure_ascii=False)
        assert record is not None
        store = MemoryStore()
        try:
            store.upsert_semantic_record(record)
            out = record.to_dict()
        finally:
            store.close()
        return json.dumps({"ok": True, "record": out}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({
            "ok": False,
            "error_kind": "internal_error",
            "error": str(exc),
        }, ensure_ascii=False)


def _build_record(args: Dict[str, Any]) -> tuple[Optional[SemanticRecord], Optional[dict]]:
    record_type = _clean(args.get("record_type"))
    if record_type not in ALLOWED_RECORD_TYPES:
        return None, _error(
            "invalid_record_type",
            f"record_type must be one of {sorted(ALLOWED_RECORD_TYPES)}",
        )

    body = _clean(args.get("body"))
    if not body:
        return None, _error("body_required", "body is required")
    if _looks_like_raw_dump(body):
        return None, _error(
            "raw_dump_rejected",
            "Write distilled semantic memory, not raw transcripts or screenshots.",
        )

    source = _clean(args.get("source"))
    if source not in ALLOWED_SOURCES:
        return None, _error(
            "source_required",
            f"source must be one of {sorted(ALLOWED_SOURCES)}",
        )

    confidence, confidence_error = _parse_confidence(args.get("confidence"))
    if confidence_error:
        return None, confidence_error

    if not _has_provenance(args):
        return None, _error(
            "provenance_required",
            "At least one provenance field is required.",
        )

    if _clean(args.get("target")) or _clean(args.get("memory_target")):
        return None, _error(
            "l3_not_supported",
            "semantic_memory_write writes L2 only; use memory_tool for L3.",
        )

    now_ms, now_error = _normalize_epoch_ms(
        args.get("now_ms"),
        default=int(time.time() * 1000),
        field="now_ms",
    )
    if now_error:
        return None, now_error
    observed_at, observed_error = _normalize_epoch_ms(
        args.get("observed_at"),
        default=now_ms,
        field="observed_at",
    )
    if observed_error:
        return None, observed_error

    record = SemanticRecord(
        id=_record_id(args, record_type=record_type, body=body, source=source),
        record_type=record_type,
        title=_clean(args.get("title")),
        body=body,
        source=source,
        writer_type="agent",
        confidence=confidence,
        status=_clean(args.get("status")) or "active",
        subject_type=_clean(args.get("subject_type")),
        subject_id=_clean(args.get("subject_id")),
        source_ref_id=_clean(args.get("source_ref_id")),
        source_session_id=_clean(args.get("source_session_id")),
        source_message_id=_clean(args.get("source_message_id")),
        raw_path=_clean(args.get("raw_path")),
        observed_at=observed_at,
        created_at=now_ms,
        updated_at=now_ms,
        meta=_meta(args),
    )
    return record, None


def _record_id(args: Dict[str, Any], *, record_type: str, body: str, source: str) -> str:
    seed = "\n".join([
        source,
        record_type,
        body.strip(),
        _clean(args.get("source_ref_id")) or "",
        _clean(args.get("source_session_id")) or "",
        _clean(args.get("source_message_id")) or "",
        _clean(args.get("raw_path")) or "",
        _clean(args.get("frame_ref")) or "",
        _clean(args.get("screen_frame_id")) or "",
    ])
    return "sem_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _parse_confidence(value: Any) -> tuple[float, Optional[dict]]:
    if value is None:
        return 0.0, _error("confidence_required", "confidence is required")
    try:
        confidence = float(value)
    except (TypeError, ValueError):
        return 0.0, _error("invalid_confidence", "confidence must be a number")
    if confidence < MIN_CONFIDENCE or confidence > 1.0:
        return 0.0, _error("invalid_confidence", "confidence must be in (0, 1]")
    return confidence, None


def _has_provenance(args: Dict[str, Any]) -> bool:
    return any(_clean(args.get(field)) for field in PROVENANCE_FIELDS)


def _looks_like_raw_dump(body: str) -> bool:
    if "data:image/" in body or "<image" in body.lower():
        return True
    if len(body) > MAX_BODY_CHARS:
        return True
    return len(_SPEAKER_LINE_RE.findall(body)) >= 12


def _meta(args: Dict[str, Any]) -> dict:
    raw = args.get("meta")
    meta = dict(raw) if isinstance(raw, dict) else {}
    for key in ("frame_ref", "screen_frame_id"):
        value = _clean(args.get(key))
        if value:
            meta[key] = value
    return meta


def _clean(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_epoch_ms(
    value: Any,
    *,
    default: int,
    field: str,
) -> tuple[int, Optional[dict]]:
    """Normalize a user-supplied epoch to milliseconds.

    Agent/tool callers sometimes pass seconds while the memory DB indexes
    milliseconds. Accept seconds or milliseconds in a sane modern range and
    reject tiny/absurd values so bad rows cannot sort as 1970.
    """
    if value is None:
        return default, None
    parsed = _optional_int(value)
    if parsed is None:
        return 0, _error(f"invalid_{field}", f"{field} must be an epoch timestamp")
    if MIN_EPOCH_SECONDS <= parsed <= MAX_EPOCH_SECONDS:
        return parsed * 1000, None
    if MIN_EPOCH_MS <= parsed <= MAX_EPOCH_MS:
        return parsed, None
    return 0, _error(
        f"invalid_{field}",
        f"{field} must be epoch seconds or milliseconds between 2000 and 2100",
    )


def _error(kind: str, message: str) -> dict:
    return {"ok": False, "error_kind": kind, "error": message}


SCHEMA = {
    "name": "semantic_memory_write",
    "description": (
        "Write one distilled L2 semantic memory record with provenance. "
        "Use this for Dream/Agent semantic memory writes. Do not use it for "
        "raw transcripts, raw screenshots, or MEMORY.md/USER.md/SOUL.md."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "record_type": {
                "type": "string",
                "enum": sorted(ALLOWED_RECORD_TYPES),
                "description": "Semantic record type, e.g. project_state or user_preference.",
            },
            "title": {"type": "string", "description": "Short optional title."},
            "body": {
                "type": "string",
                "description": "Distilled semantic content, not raw evidence.",
            },
            "source": {
                "type": "string",
                "enum": sorted(ALLOWED_SOURCES),
                "description": "Origin category for provenance.",
            },
            "confidence": {
                "type": "number",
                "description": "Confidence score in (0, 1].",
            },
            "subject_type": {"type": "string"},
            "subject_id": {"type": "string"},
            "source_ref_id": {"type": "string"},
            "source_session_id": {"type": "string"},
            "source_message_id": {"type": "string"},
            "raw_path": {"type": "string"},
            "frame_ref": {"type": "string"},
            "screen_frame_id": {"type": "string"},
            "observed_at": {"type": "integer"},
            "meta": {"type": "object"},
        },
        "required": ["record_type", "body", "source", "confidence"],
    },
}


def check_semantic_memory_write_requirements() -> bool:
    return True


registry.register(
    name="semantic_memory_write",
    toolset="memory",
    schema=SCHEMA,
    handler=semantic_memory_write_handler,
    check_fn=check_semantic_memory_write_requirements,
    emoji="🧠",
    max_result_size_chars=12_000,
)
