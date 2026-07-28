"""Read-only Developer Preview stub for completing an Apple Reminder.

The handler always returns ``READ_ONLY_MODE``; no Reminders write is attempted.
"""
from __future__ import annotations

from typing import Any, Dict

from .._macos_pim import read_only_write_blocked_result, to_tool_response


NAME = "macos_pim_reminders_complete"

SCHEMA = {
    "name": NAME,
    "description": (
        "Completing an Apple Reminder is unavailable in this Developer "
        "Preview. This compatibility handler always returns READ_ONLY_MODE "
        "and does not change anything. Ask the user to mark the item complete "
        "in Apple Reminders, then let Mira read/sync the updated state.\n\n"
        "PARAMETERS:\n"
        "  - id (required): EKReminder.calendarItemIdentifier.\n\n"
        "OUTPUT:\n"
        "  {ok: false, error_kind: READ_ONLY_MODE, ...}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "id": {
                "type": "string",
                "description": "EKReminder.calendarItemIdentifier (from macos_pim_reminders_list).",
            },
        },
        "required": ["id"],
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
        emoji="✔️",
    )
