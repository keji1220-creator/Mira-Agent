"""macos_pim_calendar_events_today — 今日所有 calendar event.

Maps to mac-app ``MacosPimToolDispatcher.macos_pim_calendar_events_today``.
"""
from __future__ import annotations

from typing import Any, Dict

from .._macos_pim import call_macos_pim, to_tool_response


NAME = "macos_pim_calendar_events_today"

SCHEMA = {
    "name": NAME,
    "description": (
        "List all Apple Calendar events that fall within today (wall-clock "
        "local day, start of day → end of day). Covers all calendar sources "
        "the user has linked via macOS Internet Accounts (iCloud + Google + "
        "Exchange).\n\n"
        "Use when the user asks 今天有什么会 / what's on my calendar today / "
        "在准备 daily standup 前查 schedule.\n\n"
        "PARAMETERS: none.\n\n"
        "OUTPUT:\n"
        "  Success: {ok: true, data: {items: [...], count}}\n"
        "  items 每条: {id, title, start, end, location?, calendar_title?, attendee_count, all_day}\n"
        "  按 start 升序排列。"
    ),
    "parameters": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    result = call_macos_pim(NAME, {})
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="macos_pim",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📅",
    )
