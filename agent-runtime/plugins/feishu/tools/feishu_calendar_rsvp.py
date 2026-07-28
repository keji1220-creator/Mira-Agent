"""feishu_calendar_rsvp — accept / decline / tentative an event.

Maps to ``lark-cli calendar events +rsvp``.

Non-destructive (the user can change their RSVP at will), so no
confirm gate is required.

NOTE: re-verify the exact lark-cli verb for RSVP changes. If the live verb
differs (e.g. ``+respond`` or ``+rsvp-event``), update the argv. The handler
keeps the verb isolated to one line.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_calendar_rsvp"

VALID_RESPONSES = {"accept", "decline", "tentative"}


SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Respond to a Feishu calendar invitation (accept / decline / "
        "tentative). Use when the user says 'accept that 3pm meeting' / "
        "'decline the design review' / 'mark me as tentative for...'.\n\n"
        "PARAMETERS:\n"
        "  - event_id: the calendar event id (returned by "
        "feishu_calendar_search).\n"
        "  - response: 'accept' | 'decline' | 'tentative'.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - The user must have referenced a specific event; do NOT guess "
        "across multiple matching events — search first and confirm."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "event_id": {"type": "string"},
            "response": {
                "type": "string",
                "enum": sorted(VALID_RESPONSES),
            },
        },
        "required": ["event_id", "response"],
    },
    "metadata": {
        "domain": "calendar",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any]) -> str:
    if not isinstance(args, dict):
        args = {}
    event_id = (args.get("event_id") or "").strip()
    response = (args.get("response") or "").strip().lower()

    if not event_id:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error="validation: event_id is required",
        ))
    if response not in VALID_RESPONSES:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error=(
                f"validation: response must be one of "
                f"{sorted(VALID_RESPONSES)} (got {response!r})"
            ),
        ))

    # lark-cli verb verified against `lark-cli calendar +rsvp --help`
    # verb lives at the top level (`calendar +rsvp`,
    # not `events +rsvp`); flag is --rsvp-status (not --response).
    result = run_lark(
        [
            "calendar", "+rsvp",
            "--event-id", event_id,
            "--rsvp-status", response,
        ],
        fmt="json",
        as_identity="user",
        timeout_sec=15.0,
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
