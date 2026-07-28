"""feishu_calendar_search auto-discovered agent tool.

Coexists with the compatibility top-level
``plugins/feishu/calendar_search.py``;
both register under the same name and the registry handles dedupe.

Maps to ``lark-cli calendar events +search-event``.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_calendar_search"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Search the user's Feishu calendar events. Use when the user asks "
        "'what's on my calendar' / 今天有什么会 / 'find the design review'.\n\n"
        "PARAMETERS:\n"
        "  - query: free-form text to search event titles / descriptions / "
        "attendee names. Use '' for an unfiltered listing in [start, end].\n"
        "  - start (optional): ISO 8601 lower-bound for event start_time. "
        "Defaults to lark-cli's own default (today).\n"
        "  - end (optional): ISO 8601 upper-bound. Defaults to +30d.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {events: [{event_id, title, "
        "start_time, end_time, attendees, ...}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "start": {"type": "string"},
            "end": {"type": "string"},
        },
        "required": ["query"],
    },
    "metadata": {
        "domain": "calendar",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    query = args.get("query")
    if query is None:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error="validation: query is required (use empty string for unfiltered)",
        ))

    # lark-cli verb verified against `lark-cli calendar events search_event --help`.
    # calendar_id is a path param; query/time_range belong in the request body.
    params: Dict[str, Any] = {"calendar_id": "primary"}
    data: Dict[str, Any] = {"query": str(query)}
    start = (args.get("start") or "").strip()
    end = (args.get("end") or "").strip()
    time_range: Dict[str, Any] = {}
    if start:
        time_range["start_time"] = start
    if end:
        time_range["end_time"] = end
    if time_range:
        data["filter"] = {"time_range": time_range}

    result = run_lark(
        ["calendar", "events", "search_event"],
        params=params,
        data=data,
        fmt="json", as_identity="user", timeout_sec=20.0,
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
