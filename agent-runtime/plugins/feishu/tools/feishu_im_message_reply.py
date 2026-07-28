"""feishu_im_message_reply — reply to a specific feishu IM message.

Maps to ``lark-cli im +reply-message --message-id <id>``. Complementary
to :func:`feishu_send_message`:

  - ``feishu_send_message`` initiates a new message (or replies via the
    optional ``reply_to`` field — used in 'root reply' mode).
  - ``feishu_im_message_reply`` is the dedicated reply path; it
    preserves the threaded context and is the right verb when the
    user explicitly says '回复' or 'reply to that message'. Setting
    ``in_thread=True`` makes it a threaded reply (creates / appends to
    a thread on the parent message).

Not flagged dangerous: a reply is reversible-ish (feishu Recall) and
the model is expected to confirm wording with the user when ambiguous.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_im_message_reply"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Reply to a specific feishu IM message by message_id. Use when "
        "the user explicitly asks to reply to a known message. "
        "For a brand-new send, use feishu_send_message instead.\n\n"
        "PARAMETERS:\n"
        "  - message_id: the parent message_id (om_...) being replied to.\n"
        "  - text: reply body text. Plain text; use \\n for line breaks.\n"
        "  - in_thread (optional, default false): if true, post as a "
        "  threaded reply (creates / appends to the message's thread) "
        "  rather than a top-level reply in the same chat.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {message_id, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "message_id": {
                "type": "string",
                "description": "ID of the parent message being replied to (om_...).",
            },
            "text": {
                "type": "string",
                "description": "Reply body. Plain text. Use \\n for line breaks.",
            },
            "in_thread": {
                "type": "boolean",
                "default": False,
                "description": (
                    "If true, reply within the message's thread (creates "
                    "or appends to a thread); otherwise top-level reply."
                ),
            },
        },
        "required": ["message_id", "text"],
    },
    "metadata": {
        "domain": "im",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    message_id = (args.get("message_id") or "").strip()
    text = args.get("text") or ""
    if isinstance(text, str):
        text = text.strip()
    in_thread = bool(args.get("in_thread") or False)

    if not message_id:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR", error="message_id is required",
        ))
    if not text:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR", error="text is required",
        ))

    # lark-cli verb verified against `lark-cli im +messages-reply --help`
    # verb is `+messages-reply` (NOT +reply-message).
    # Flat flags: --message-id, --text, --reply-in-thread; no --data body needed
    # when using the convenience --text flag.
    argv: List[str] = [
        "im", "+messages-reply",
        "--message-id", message_id,
        "--text", text,
    ]
    if in_thread:
        argv.append("--reply-in-thread")

    result = run_lark(
        argv, fmt="json", as_identity="user", timeout_sec=20.0,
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
