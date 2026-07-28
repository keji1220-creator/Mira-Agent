"""feishu_im_threads_list — list replies in a feishu IM thread.

Maps to ``lark-cli im +threads-list``. Read-only; not flagged
dangerous.

Two ways the user references a thread:

  - by ``thread_id`` (the canonical thread identifier surfaced in
    earlier listener events or in a previous tool call's response), or
  - by the parent ``message_id`` (the root message that spawned the
    thread).

The single ``thread_id_or_message_id`` parameter accepts either —
lark-cli treats both as resolvable handles. Use this when the user
asks 'what did people reply / 这条消息下面都怎么回复的'.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_im_threads_list"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "List the replies in a feishu IM thread. Use when the user asks "
        "about thread context (e.g. 这条消息下面都怎么回复的 / 'show me "
        "the thread replies to that message'). Accepts either a "
        "thread_id or the parent message_id.\n\n"
        "PARAMETERS:\n"
        "  - thread_id_or_message_id: the thread_id (omt_... / "
        "  ot_thread_...) OR the parent message_id (om_...) whose thread "
        "  you want to enumerate.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {messages: [{message_id, "
        "  sender, content, create_time, ...}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "AFTER CALLING:\n"
        "  - To fetch additional context for any specific message in the "
        "  thread, chain to feishu_im_messages_mget."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "thread_id_or_message_id": {
                "type": "string",
                "description": (
                    "thread_id (omt_... / ot_thread_...) or parent "
                    "message_id (om_...) of the thread to list."
                ),
            },
        },
        "required": ["thread_id_or_message_id"],
    },
    "metadata": {
        "domain": "im",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    handle = (args.get("thread_id_or_message_id") or "").strip()

    if not handle:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error="thread_id_or_message_id is required",
        ))

    # lark-cli verb verified against `lark-cli im +threads-messages-list --help`
    # verb is `+threads-messages-list` (NOT
    # +threads-list); flag is --thread (accepts om_/omt_ identifiers, not --id).
    argv: List[str] = [
        "im", "+threads-messages-list",
        "--thread", handle,
    ]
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
