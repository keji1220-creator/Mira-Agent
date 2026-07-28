"""Read-only Developer Preview stub for Apple Calendar event creation.

The handler always returns ``READ_ONLY_MODE``; no Calendar write is attempted.
"""
from __future__ import annotations

from typing import Any, Dict

from .._macos_pim import read_only_write_blocked_result, to_tool_response


NAME = "macos_pim_calendar_event_create"

SCHEMA = {
    "name": NAME,
    "description": (
        "Apple Calendar event creation is unavailable in this Developer "
        "Preview. This compatibility handler always returns READ_ONLY_MODE "
        "and does not write anything. Ask the user to make the change in "
        "Apple Calendar, then let Mira read/sync the updated state.\n\n"
        "PARAMETERS:\n"
        "  - title (required): event title.\n"
        "  - start (required): ISO8601 start time (e.g. 2026-05-25T14:00:00+08:00).\n"
        "  - end (required): ISO8601 end time. 必须晚于 start.\n"
        "  - location (optional): 会议地点 / 会议链接.\n"
        "  - calendar_id (optional): target calendar identifier.\n\n"
        "OUTPUT:\n"
        "  {ok: false, error_kind: READ_ONLY_MODE, ...}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "start": {
                "type": "string",
                "description": "ISO8601 start date-time.",
            },
            "end": {
                "type": "string",
                "description": "ISO8601 end date-time (after start).",
            },
            "location": {"type": "string"},
            "calendar_id": {
                "type": "string",
                "description": "Target calendar id (EKCalendar.calendarIdentifier).",
            },
        },
        "required": ["title", "start", "end"],
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    return to_tool_response(read_only_write_blocked_result())


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="macos_pim",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📌",
    )
