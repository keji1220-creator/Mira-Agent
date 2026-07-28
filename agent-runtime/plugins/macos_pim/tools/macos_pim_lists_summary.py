"""macos_pim_lists_summary — 列出用户所有 reminder list 和 calendar.

Maps to mac-app ``MacosPimToolDispatcher.macos_pim_lists_summary``.
"""
from __future__ import annotations

from typing import Any, Dict

from .._macos_pim import call_macos_pim, to_tool_response


NAME = "macos_pim_lists_summary"

SCHEMA = {
    "name": NAME,
    "description": (
        "Get a summary of all the user's reminder lists + calendars. Use "
        "BEFORE calling macos_pim_reminders_create / reminders_list / "
        "calendar_event_create when you need to pick a specific list_id or "
        "calendar_id rather than the default.\n\n"
        "Also a good 'preflight' to detect if the user has empty reminder "
        "lists (NO_LIST error from create — surface 提示让用户去 Reminders.app "
        "新建 list).\n\n"
        "PARAMETERS: none.\n\n"
        "OUTPUT:\n"
        "  {ok: true, data: {reminder_lists: [...], calendar_lists: [...]}}\n"
        "  reminder_lists 每条: {id, title, total, open, is_default}\n"
        "  calendar_lists 每条: {id, title, is_default, allows_modify}"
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
        emoji="📚",
    )
