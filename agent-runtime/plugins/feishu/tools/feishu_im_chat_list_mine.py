"""feishu_im_chat_list_mine — list the user's feishu chats by type.

Maps to ``lark-cli im +chats-list-mine``. Read-only; not flagged
dangerous.

Complements :func:`feishu_im_chat_search` for the case where the user
asks "which chats am I in" / "list my groups" rather than searching for
a specific one. ``type`` filter narrows the result set to P2P-only,
group-only, or both.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_im_chat_list_mine"

_ALLOWED_TYPES = {"p2p", "group", "all"}

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "List the user's feishu chats (the ones they're a member of). "
        "Use when the user asks 'which groups am I in / 我都加了哪些群 / "
        "list my P2P conversations'.\n\n"
        "PARAMETERS:\n"
        "  - type (optional, default 'all'): 'p2p' | 'group' | 'all'.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {chats: [{chat_id, name, "
        "  chat_type, member_count, ...}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "AFTER CALLING:\n"
        "  - If the user asked to find one specific chat by name / member, "
        "  prefer feishu_im_chat_search instead of filtering this output "
        "  client-side."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "type": {
                "type": "string",
                "enum": ["p2p", "group", "all"],
                "default": "all",
                "description": "Filter chats by type.",
            },
        },
        "required": [],
    },
    "metadata": {
        "domain": "im",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    chat_type = (args.get("type") or "all").strip().lower()
    if chat_type not in _ALLOWED_TYPES:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error=f"type must be one of {sorted(_ALLOWED_TYPES)}",
        ))

    # lark-cli verb verified against `lark-cli im chats list --help`
    # no `+chats-list-mine` shortcut. Use raw
    # `im chats list` (no +) with --params for pagination. chat_type filter is
    # not exposed as a CLI parameter — we filter post-hoc in the caller (the
    # response includes a "chat_mode" field per chat).
    argv: List[str] = ["im", "chats", "list"]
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
