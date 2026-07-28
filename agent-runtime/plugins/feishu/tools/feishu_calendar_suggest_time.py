"""feishu_calendar_suggest_time — propose meeting slots when attendees are free.

Maps to ``lark-cli calendar +suggestion``.

Non-destructive; read-only — does NOT create the event. Use
``feishu_calendar_create_event`` to commit a chosen slot.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_calendar_suggest_time"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Suggest meeting time slots when all the listed attendees are "
        "free in a given window. Use BEFORE feishu_calendar_create_event "
        "when the user wants 'find a 30-min slot when A, B, and I are "
        "all free this week'.\n\n"
        "PARAMETERS:\n"
        "  - attendees: list of attendee identifiers (open_ids or "
        "  emails). Always include 'self' (or the current user's id) "
        "  unless the user explicitly excludes themselves.\n"
        "  - duration_min: requested meeting length in minutes.\n"
        "  - window_start: ISO 8601 earliest acceptable start.\n"
        "  - window_end: ISO 8601 latest acceptable start.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {suggestions: [{start, end, "
        "  conflicts: []}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "AFTER CALLING:\n"
        "  - Present the top 2-3 slots to the user; only call "
        "feishu_calendar_create_event with their chosen slot."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "attendees": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
            },
            "duration_min": {
                "type": "integer",
                "minimum": 1,
            },
            "window_start": {"type": "string"},
            "window_end": {"type": "string"},
        },
        "required": ["attendees", "duration_min", "window_start", "window_end"],
    },
    "metadata": {
        "domain": "calendar",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any]) -> str:
    if not isinstance(args, dict):
        args = {}
    attendees_raw: List[Any] = list(args.get("attendees") or [])
    attendees = [str(a).strip() for a in attendees_raw if str(a).strip()]
    duration_min_raw = args.get("duration_min")
    window_start = (args.get("window_start") or "").strip()
    window_end = (args.get("window_end") or "").strip()

    try:
        duration_min = int(duration_min_raw) if duration_min_raw is not None else 0
    except (TypeError, ValueError):
        duration_min = 0

    if not attendees or duration_min <= 0 or not window_start or not window_end:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error=(
                "validation: attendees (non-empty) + duration_min (>0) + "
                "window_start + window_end all required"
            ),
        ))

    cli_args = [
        "calendar", "+suggestion",
        "--duration-min", str(duration_min),
        "--window-start", window_start,
        "--window-end", window_end,
    ]
    for a in attendees:
        cli_args += ["--attendee", a]

    result = run_lark(
        cli_args, fmt="json", as_identity="user", timeout_sec=20.0,
    )
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="feishu",
        schema=SCHEMA,
        handler=handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="💬",
    )


__all__ = ["SCHEMA", "handler", "register", "NAME"]
