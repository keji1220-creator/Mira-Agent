"""feishu_im_chat_search — agent tool for searching feishu chats by keyword.

Maps to ``lark-cli im +chat-search``. Read-only; not flagged dangerous.

The model needs a way to resolve a fuzzy chat reference to a concrete
``chat_id`` BEFORE it can send a message
(:func:`feishu_send_message`) or list a thread
(:func:`feishu_im_threads_list`). It can optionally filter by a member's
open_id to disambiguate.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_im_chat_search"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Search the user's feishu chats (P2P + group) by keyword. Use to "
        "resolve a fuzzy chat reference into a concrete chat_id before "
        "sending a message or pulling thread history.\n\n"
        "PARAMETERS:\n"
        "  - query: keyword to match against chat name / member names.\n"
        "  - member_open_id (optional): filter to chats that include this "
        "  member's open_id (ou_...).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {chats: [{chat_id, name, "
        "  chat_type, member_count, ...}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "AFTER CALLING:\n"
        "  - Pass the resolved chat_id to feishu_send_message "
        "  (target_kind='chat') or feishu_im_threads_list."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Keyword to match against chat / member names.",
            },
            "member_open_id": {
                "type": "string",
                "description": (
                    "Optional open_id (ou_...) — filter to chats that "
                    "include this member."
                ),
            },
        },
        "required": ["query"],
    },
    "metadata": {
        "domain": "im",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    query = (args.get("query") or "").strip()
    member_open_id = (args.get("member_open_id") or "").strip()

    if not query:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR", error="query is required",
        ))

    argv: List[str] = ["im", "+chat-search", "--query", query]
    if member_open_id:
        argv += ["--member-open-id", member_open_id]

    result = run_lark(argv, fmt="json", as_identity="user", timeout_sec=20.0)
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
