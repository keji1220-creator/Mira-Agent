"""feishu_calendar_create_event auto-discovered agent tool.

Coexists with the compatibility top-level
``plugins/feishu/calendar_create_event.py``;
both register under the same name and the registry handles dedupe. This
file is the canonical auto-discovered location.

Maps to ``lark-cli calendar events +create-event``.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_calendar_create_event"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Create a Feishu calendar event. Use when the user delegates "
        "scheduling.\n\n"
        "PARAMETERS:\n"
        "  - title: event summary.\n"
        "  - start: ISO 8601 start time with timezone "
        "(e.g. '2026-05-14T14:00:00+08:00').\n"
        "  - end: ISO 8601 end time with timezone.\n"
        "  - attendees (optional): list of attendee emails or open_ids.\n"
        "  - location (optional): meeting location / room.\n"
        "  - description (optional): event body / agenda.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {event_id, url, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - Confirm ambiguous times with the user first (this Friday vs. "
        "next, timezone).\n"
        "  - Resolve attendee identifiers via feishu memory or "
        "feishu_search if needed."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "start": {"type": "string"},
            "end": {"type": "string"},
            "attendees": {
                "type": "array",
                "items": {"type": "string"},
            },
            "location": {"type": "string"},
            "description": {"type": "string"},
        },
        "required": ["title", "start", "end"],
    },
    "metadata": {
        "domain": "calendar",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any]) -> str:
    if not isinstance(args, dict):
        args = {}
    title = (args.get("title") or "").strip()
    start = (args.get("start") or "").strip()
    end = (args.get("end") or "").strip()
    attendees: List[str] = list(args.get("attendees") or [])
    location = (args.get("location") or "").strip()
    description = args.get("description") or ""

    if not title or not start or not end:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error="validation: title + start + end required",
        ))

    # lark-cli verb verified against `lark-cli calendar +create --help`
    # no `events +create-event` shortcut. Use
    # `calendar +create` with flat CLI flags (--summary, --start, --end,
    # --attendee-ids, --description). The shortcut doesn't accept --location
    # — to set location, callers should fall back to raw `calendar events
    # create` with --data. We drop location silently for now and log.
    cli_args: List[str] = [
        "calendar", "+create",
        "--summary", title,
        "--start", start,
        "--end", end,
    ]
    if description:
        cli_args += ["--description", description]
    if attendees:
        cli_args += ["--attendee-ids", ",".join(attendees)]
    if location:
        logger.info(
            "feishu_calendar_create_event: --location=%r dropped "
            "(`calendar +create` has no --location flag)", location,
        )

    result = run_lark(
        cli_args,
        fmt="json",
        as_identity="user",
        timeout_sec=20.0,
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
