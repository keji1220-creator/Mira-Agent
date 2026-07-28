"""Policy and audit helpers for final MEMORY.md / USER.md writes.

This module does not replace Hermes MemoryStore. It only decides whether a
write to the final injected markdown files should proceed, and records enough
metadata to debug drift later.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional


ALLOWED_FINAL_WRITE_ORIGINS = {
    "chat",
    "voice",
    "daily_dream",
    "migration",
    "manual_editor",
}

INGEST_ONLY_ORIGINS = {
    "connector_ingest",
    "screen_ingest",
    "system_cron_ingest",
}

RAW_DUMP_MARKERS = (
    "data:image/",
    "data:audio/",
    "base64,",
    "BEGIN RAW CONNECTOR DUMP",
    "BEGIN OCR DUMP",
    "BEGIN AX DUMP",
    "\x00",
)

_CHAT_PLATFORMS = {"macapp", "api_server", "cli"}
_VOICE_ORIGINS = {"voice", "voice_hotkey", "macapp_voice"}
_LARGE_MULTILINE_DUMP_CHARS = 20_000
_LARGE_MULTILINE_DUMP_LINES = 100
_CONTENT_PREVIEW_CHARS = 240


@dataclass(frozen=True)
class MemoryWriteDecision:
    allowed: bool
    origin: str
    error: str = ""


def normalize_memory_write_origin(metadata: Optional[Dict[str, Any]]) -> str:
    data = metadata or {}
    explicit = str(data.get("write_origin") or data.get("origin") or "").strip().lower()
    execution_context = str(data.get("execution_context") or "").strip().lower()
    platform = str(data.get("platform") or "").strip().lower()
    session_id = str(data.get("session_id") or "").strip().lower()

    if explicit == "daily":
        return "daily_dream"
    if explicit in INGEST_ONLY_ORIGINS:
        return explicit

    if (
        _is_voice_origin(explicit)
        or "voice" in platform
        or session_id.startswith("voice_")
    ):
        return "voice"
    if explicit in ALLOWED_FINAL_WRITE_ORIGINS:
        return explicit
    if explicit in _CHAT_PLATFORMS:
        return "chat"
    if explicit == "assistant_tool":
        if execution_context == "foreground":
            return "chat"
        return explicit
    if (
        platform in _CHAT_PLATFORMS
        or session_id.startswith("chat_")
    ):
        return "chat"
    if explicit:
        return explicit
    return "unknown"


def evaluate_memory_write(
    action: str,
    target: str,
    content: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> MemoryWriteDecision:
    """Evaluate whether a final markdown write should proceed.

    ``action`` is carried through for callers and audit correlation; this
    boundary currently applies the same policy to all memory write actions.
    """
    data = metadata or {}
    has_explicit_origin = bool(
        str(data.get("write_origin") or data.get("origin") or "").strip()
    )
    origin = normalize_memory_write_origin(metadata)
    normalized_target = str(target or "").strip().lower()

    if normalized_target in {"soul", "soul.md"}:
        return MemoryWriteDecision(
            allowed=False,
            origin=origin,
            error="SOUL.md is product-owned and cannot be updated by memory writes.",
        )

    if _looks_like_raw_dump(content):
        return MemoryWriteDecision(
            allowed=False,
            origin=origin,
            error="Content appears to be a raw dump; summarize or route it to ingest storage first.",
        )

    if origin in INGEST_ONLY_ORIGINS:
        return MemoryWriteDecision(
            allowed=False,
            origin=origin,
            error=f"Origin {origin} must write L1/L2 ingest storage, not final markdown.",
        )

    if has_explicit_origin and origin not in ALLOWED_FINAL_WRITE_ORIGINS:
        return MemoryWriteDecision(
            allowed=False,
            origin=origin,
            error=f"Origin {origin} is not allowed to write final markdown.",
        )

    return MemoryWriteDecision(allowed=True, origin=origin)


def memory_audit_payload(
    action: str,
    target: str,
    content: str,
    result_success: bool,
    metadata: Optional[Dict[str, Any]] = None,
    error: str = "",
) -> Dict[str, Any]:
    data = metadata or {}
    text = _content_to_text(content)
    return {
        "ts_ms": int(time.time() * 1000),
        "origin": normalize_memory_write_origin(data),
        "action": action,
        "target": target,
        "content_preview": _content_preview(text),
        "content_length": len(text),
        "result_success": bool(result_success),
        "session_id": data.get("session_id"),
        "tool_call_id": data.get("tool_call_id"),
        "execution_context": data.get("execution_context"),
        "platform": data.get("platform"),
        "error": error,
    }


def append_memory_write_audit(memory_dir: Path, payload: Dict[str, Any]) -> None:
    memory_dir.mkdir(parents=True, exist_ok=True)
    audit_path = memory_dir / ".memory_write_audit.jsonl"
    with audit_path.open("a", encoding="utf-8") as audit_file:
        audit_file.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def _looks_like_raw_dump(content: str) -> bool:
    text = _content_to_text(content)
    lowered = text.lower()
    for marker in RAW_DUMP_MARKERS:
        if marker == "\x00":
            if marker in text:
                return True
            continue
        if marker.lower() in lowered:
            return True
    return (
        len(text) > _LARGE_MULTILINE_DUMP_CHARS
        and text.count("\n") > _LARGE_MULTILINE_DUMP_LINES
    )


def _content_preview(content: str) -> str:
    if len(content) <= _CONTENT_PREVIEW_CHARS:
        return content
    return content[: _CONTENT_PREVIEW_CHARS - 1] + "..."


def _content_to_text(content: str) -> str:
    if content is None:
        return ""
    return str(content)


def _is_voice_origin(origin: str) -> bool:
    return origin in _VOICE_ORIGINS or origin.startswith("voice_")
