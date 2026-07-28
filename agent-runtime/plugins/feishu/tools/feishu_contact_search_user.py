"""feishu_contact_search_user — agent tool for searching feishu contacts.

Maps to ``lark-cli contact +search-user``. Used to resolve a person's
display name or fragment into their open_id / user_id before another
tool (e.g. ``feishu_send_message`` or ``feishu_calendar_create_event``)
needs an identifier to address them.

Read-only — does NOT modify any contact data. NOT flagged dangerous.

TODO: re-verify ``contact +search-user`` accepts ``--query`` against the
current lark-cli build.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_contact_search_user"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Search the user's feishu contacts (directory) by display name "
        "fragment or keyword and return matching users with their "
        "identifiers. Use when the user mentions a person by name and "
        "another tool needs an open_id / user_id to address them.\n\n"
        "PARAMETERS:\n"
        "  - query: search string (name fragment, email prefix, or "
        "  keyword). Matches against the user directory.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {users: [{open_id, user_id, "
        "  name, email?, department?, avatar_url?, ...}]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "AFTER CALLING:\n"
        "  - Pick the match the user most likely means (exact name first; "
        "  confirm with the user if multiple plausible matches).\n"
        "  - Pass the chosen open_id / user_id to the next tool "
        "  (feishu_send_message, feishu_calendar_create_event, etc.)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "Name fragment, email prefix, or keyword to search "
                    "against the feishu contact directory."
                ),
            },
        },
        "required": ["query"],
    },
    "metadata": {
        "domain": "contact",
        # Read-only directory lookup — non-dangerous.
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    query = (args.get("query") or "").strip()

    if not query:
        return to_tool_response(LarkResult(
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            code=2,
            error_kind="GENERIC",
            error="validation: query non-empty",
        ))

    result: LarkResult = run_lark(
        ["contact", "+search-user", "--query", query],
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
        emoji="👤",
    )


__all__ = ["NAME", "SCHEMA", "register"]
