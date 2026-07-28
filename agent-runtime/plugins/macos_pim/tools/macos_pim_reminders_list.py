"""macos_pim_reminders_list — 列出 Apple Reminders.

Maps to mac-app ``MacosPimToolDispatcher.macos_pim_reminders_list``。
"""
from __future__ import annotations

from typing import Any, Dict

from .._macos_pim import call_macos_pim, to_tool_response


NAME = "macos_pim_reminders_list"

SCHEMA = {
    "name": NAME,
    "description": (
        "List the user's Apple Reminders (incomplete by default, optionally "
        "completed). Use when the user asks 看看今天的提醒事项 / list my "
        "todos / 我还有哪些没做的事.\n\n"
        "PARAMETERS:\n"
        "  - list_id (optional): filter to one reminder list (calendarIdentifier).\n"
        "    若不传 → 全部 list 合并。先调 macos_pim_lists_summary 拿 id。\n"
        "  - completed (optional, bool): true=只看已完成, false=只看未完成,\n"
        "    不传 / null=全部。默认 None (全部)。\n"
        "  - limit (optional, int): 默认 100, 上限 500。按 due 时间排序 (近的在前)。\n\n"
        "OUTPUT:\n"
        "  Success: {ok: true, data: {items: [...], count, total_unfiltered}}\n"
        "  items 每条: {id, title, completed, due_at?, priority, list_name?, list_id?, has_notes, notes_length?}\n"
        "  Permission denied: {ok: false, error_kind: PERMISSION_DENIED, remediation: ...}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "list_id": {
                "type": "string",
                "description": "Optional reminder list id (EKCalendar.calendarIdentifier).",
            },
            "completed": {
                "type": ["boolean", "null"],
                "description": "true=completed only, false=open only, null/omit=all.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 500,
                "description": "Max items to return (default 100).",
            },
        },
        "required": [],
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    payload: Dict[str, Any] = {}
    if "list_id" in args and args["list_id"]:
        payload["list_id"] = args["list_id"]
    if "completed" in args and args["completed"] is not None:
        payload["completed"] = bool(args["completed"])
    if "limit" in args and args["limit"]:
        payload["limit"] = args["limit"]
    result = call_macos_pim(NAME, payload)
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
        emoji="📋",
    )
