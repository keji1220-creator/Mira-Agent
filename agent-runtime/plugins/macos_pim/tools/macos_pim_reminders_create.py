"""Read-only Developer Preview stub for Apple Reminder creation.

The handler always returns ``READ_ONLY_MODE``; no Reminders write is attempted.
"""
from __future__ import annotations

from typing import Any, Dict

from .._macos_pim import read_only_write_blocked_result, to_tool_response


NAME = "macos_pim_reminders_create"

SCHEMA = {
    "name": NAME,
    "description": (
        "Apple Reminder creation is unavailable in this Developer Preview. "
        "This compatibility handler always returns READ_ONLY_MODE and does "
        "not write anything. Ask the user to add the item in Apple Reminders, "
        "then let Mira read/sync the updated state.\n\n"
        "PARAMETERS:\n"
        "  - title (required): the reminder title (≤ 200 char recommended).\n"
        "  - due_at (optional): ISO8601 / RFC3339 截止时间 (e.g. 2026-05-25T18:00:00+08:00).\n"
        "  - list_id (optional): target reminder-list identifier.\n"
        "  - notes (optional): notes 字段, 写多行说明 / 链接.\n\n"
        "OUTPUT:\n"
        "  {ok: false, error_kind: READ_ONLY_MODE, ...}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Reminder title.",
            },
            "due_at": {
                "type": "string",
                "description": "ISO8601 due date-time. Optional.",
            },
            "list_id": {
                "type": "string",
                "description": "Target list id (EKCalendar.calendarIdentifier). Optional.",
            },
            "notes": {
                "type": "string",
                "description": "Optional notes body.",
            },
        },
        "required": ["title"],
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
        emoji="✅",
    )
