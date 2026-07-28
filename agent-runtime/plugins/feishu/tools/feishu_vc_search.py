"""feishu_vc_search — agent tool for searching feishu video-conference meetings.

Maps to ``lark-cli vc +search``. Used when the user asks about past or
upcoming meetings (with or without recordings) by topic / timeframe.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_vc_search"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Search the user's feishu video-conference meetings by keyword "
        "and/or time window. Use when the user asks about past meetings "
        "or when a follow-up needs the meeting's recording / participants.\n\n"
        "PARAMETERS:\n"
        "  - query (optional): keyword that matches meeting title / topic.\n"
        "  - since (optional): ISO 8601 lower bound (e.g. "
        "'2026-05-01T00:00:00+08:00'). Defaults to 7 days ago.\n"
        "  - until (optional): ISO 8601 upper bound. Defaults to now.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {meetings: [{meeting_id, title, "
        "start, end, participants, recording_url?, ...}]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "AFTER CALLING:\n"
        "  - To inspect a specific meeting (recording URL, transcript "
        "pointer, full participants), chain to feishu_vc_get_meeting "
        "with meeting_id."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Keyword to match against meeting title / topic.",
            },
            "since": {
                "type": "string",
                "description": "ISO 8601 lower bound (default: 7 days ago).",
            },
            "until": {
                "type": "string",
                "description": "ISO 8601 upper bound (default: now).",
            },
        },
        "required": [],
    },
    "metadata": {
        "domain": "vc",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    query = (args.get("query") or "").strip()
    since = (args.get("since") or "").strip()
    until = (args.get("until") or "").strip()

    cli_args = ["vc", "+search"]
    if query:
        cli_args += ["--query", query]
    if since:
        cli_args += ["--since", since]
    if until:
        cli_args += ["--until", until]

    result: LarkResult = run_lark(
        cli_args,
        fmt="json",
        as_identity="user",
        timeout_sec=20.0,
    )
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🎥",
    )


__all__ = ["NAME", "SCHEMA", "register"]
