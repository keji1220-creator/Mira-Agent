"""Read-only Developer Preview stub for Apple Calendar event cancellation.

The handler always returns ``READ_ONLY_MODE``; no Calendar write is attempted.
"""
from __future__ import annotations

from typing import Any, Dict

from .._macos_pim import read_only_write_blocked_result, to_tool_response


NAME = "macos_pim_calendar_event_cancel"

SCHEMA = {
    "name": NAME,
    "description": (
        "Apple Calendar event cancellation is unavailable in this Developer "
        "Preview. This compatibility handler always returns READ_ONLY_MODE "
        "and does not remove anything. Ask the user to cancel the event in "
        "Apple Calendar, then let Mira read/sync the updated state.\n\n"
        "PARAMETERS:\n"
        "  - id (required): EKEvent.eventIdentifier.\n"
        "  - confirm (required): compatibility confirmation flag.\n\n"
        "OUTPUT:\n"
        "  {ok: false, error_kind: READ_ONLY_MODE, ...}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "id": {
                "type": "string",
                "description": "EKEvent.eventIdentifier.",
            },
            "confirm": {
                "type": "boolean",
                "description": "Must be true. Required for destructive operations.",
            },
        },
        "required": ["id", "confirm"],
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
        emoji="🗑️",
    )
