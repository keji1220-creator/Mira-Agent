"""macos_pim_calendar_events_upcoming — 未来 N 小时 calendar events.

Maps to mac-app ``MacosPimToolDispatcher.macos_pim_calendar_events_upcoming``.
"""
from __future__ import annotations

from typing import Any, Dict

from .._macos_pim import call_macos_pim, to_tool_response


NAME = "macos_pim_calendar_events_upcoming"

SCHEMA = {
    "name": NAME,
    "description": (
        "List Apple Calendar events starting within the next N hours. Use "
        "when the user asks 接下来 4 小时有啥安排 / what's coming up tonight / "
        "需要看看下午 / 这周末的会.\n\n"
        "区别于 macos_pim_calendar_events_today:\n"
        "  - events_today = 今天 00:00 ~ 23:59 (含过去时间的早会)\n"
        "  - events_upcoming = 当前时刻 ~ 当前 + N 小时 (跨日, 但不含过去)\n\n"
        "PARAMETERS:\n"
        "  - hours (optional): 默认 4. 上限 168 (7 天). 上下界外被 clamp.\n\n"
        "OUTPUT:\n"
        "  Success: {ok: true, data: {items: [...], count}}, 按 start 升序."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "hours": {
                "type": "integer",
                "minimum": 1,
                "maximum": 168,
                "description": "Lookahead window in hours (default 4).",
            },
        },
        "required": [],
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    payload: Dict[str, Any] = {}
    if args.get("hours"):
        payload["hours"] = args["hours"]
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
        emoji="⏰",
    )
