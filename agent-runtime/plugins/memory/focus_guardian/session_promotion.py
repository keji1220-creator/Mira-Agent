"""Promote Hermes session evidence into L2 semantic memory records.

SessionDB remains the raw evidence source. This module writes only distilled
``semantic_records`` into ``memory.sqlite`` and keeps provenance back to the
session/message rows.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional

from .memory import MemoryStore, SemanticRecord


Extractor = Callable[[List[Dict[str, Any]]], Iterable[Dict[str, Any]]]

ALLOWED_RECORD_TYPES = {
    "claim",
    "user_preference",
    "project_state",
    "relationship_note",
    "candidate_commitment",
    "native_task",
    "calendar_event",
    "hourly_digest",
    "daily_summary",
    "screen_summary",
}


@dataclass
class SessionPromotionResult:
    session_id: str
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    record_ids: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


def promote_session_to_l2(
    *,
    session_db: Any,
    memory_store: MemoryStore,
    session_id: str,
    extractor: Optional[Extractor] = None,
    min_confidence: float = 0.75,
    now_ms: Optional[int] = None,
) -> SessionPromotionResult:
    """Promote one Hermes session into L2 semantic records.

    ``extractor`` is injected so tests and deterministic callers can avoid a
    live LLM. The default extractor is deliberately conservative and returns
    no records; production wiring can provide a helper-agent extractor without
    changing this persistence boundary.
    """
    result = SessionPromotionResult(session_id=session_id)
    messages = _load_messages(session_db, session_id)
    extracted = list((extractor or _empty_extractor)(messages))
    ts = now_ms if now_ms is not None else int(time.time() * 1000)

    for raw in extracted:
        record = _build_record(
            raw,
            session_id=session_id,
            now_ms=ts,
            min_confidence=min_confidence,
        )
        if record is None:
            result.skipped += 1
            continue

        existed = memory_store.get_semantic_record(record.id) is not None
        memory_store.upsert_semantic_record(record)
        if existed:
            result.updated += 1
        else:
            result.inserted += 1
        result.record_ids.append(record.id)

    return result


def _load_messages(session_db: Any, session_id: str) -> List[Dict[str, Any]]:
    messages = session_db.get_messages(session_id)
    out: List[Dict[str, Any]] = []
    for msg in messages:
        item = dict(msg)
        item["content"] = _normalize_content(item.get("content"))
        if item.get("id") is not None:
            item["id"] = str(item["id"])
        out.append(item)
    return out


def _normalize_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(p for p in parts if p)
    try:
        return json.dumps(content, ensure_ascii=False)
    except TypeError:
        return str(content)


def _empty_extractor(_messages: List[Dict[str, Any]]) -> Iterable[Dict[str, Any]]:
    return []


def _build_record(
    raw: Dict[str, Any],
    *,
    session_id: str,
    now_ms: int,
    min_confidence: float,
) -> Optional[SemanticRecord]:
    if not isinstance(raw, dict):
        return None
    record_type = str(raw.get("record_type") or "").strip()
    if record_type not in ALLOWED_RECORD_TYPES:
        return None
    body = str(raw.get("body") or "").strip()
    if not body:
        return None
    try:
        confidence = float(raw.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < min_confidence:
        return None

    source_message_id = _optional_str(raw.get("source_message_id"))
    record_id = _semantic_record_id(
        session_id=session_id,
        record_type=record_type,
        body=body,
        source_message_id=source_message_id,
    )
    return SemanticRecord(
        id=record_id,
        record_type=record_type,
        title=_optional_str(raw.get("title")),
        body=body,
        source="session",
        writer_type="agent",
        confidence=confidence,
        status=str(raw.get("status") or "active"),
        subject_type=_optional_str(raw.get("subject_type")),
        subject_id=_optional_str(raw.get("subject_id")),
        source_ref_id=_optional_str(raw.get("source_ref_id")),
        source_session_id=session_id,
        source_message_id=source_message_id,
        raw_path=_optional_str(raw.get("raw_path")),
        observed_at=_optional_int(raw.get("observed_at")) or now_ms,
        created_at=_optional_int(raw.get("created_at")) or now_ms,
        updated_at=now_ms,
        meta=dict(raw.get("meta") or {}),
    )


def _semantic_record_id(
    *,
    session_id: str,
    record_type: str,
    body: str,
    source_message_id: Optional[str],
) -> str:
    stable = "\n".join([
        session_id,
        source_message_id or "",
        record_type,
        body.strip(),
    ])
    digest = hashlib.sha256(stable.encode("utf-8")).hexdigest()[:16]
    return f"sem_{digest}"


def _optional_str(value: Any) -> Optional[str]:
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

