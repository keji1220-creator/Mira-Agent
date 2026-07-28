"""feishu_send_message — agent tool for sending a feishu IM.

Maps to ``lark-cli im +messages-send``.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import run_lark, to_tool_response


SCHEMA = {
    "name": "feishu_send_message",
    "description": (
        "Send a feishu (Lark) IM message. Use when the user asks to "
        "message a person or chat by feishu.\n\n"
        "PARAMETERS:\n"
        "  - target_kind: 'chat' | 'user' — whether to send to a group "
        "chat (use chat_id) or a P2P user (use user_id).\n"
        "  - target_id: chat_id (oc_...) or open_id (ou_...) of the "
        "recipient.\n"
        "  - text: message body (plain text). Use \\n for line breaks.\n"
        "  - reply_to (optional): message_id (om_...) to reply to.\n\n"
        "BEFORE CALLING:\n"
        "  - If you don't have target_id, use feishu_search_chats or "
        "  feishu memory people files (~/.focusguardian/memory/feishu/people/) "
        "  to resolve.\n"
        "  - For sensitive sends, confirm with the user first.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {message_id, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "target_kind": {
                "type": "string",
                "enum": ["chat", "user"],
                "description": "Send to a group chat ('chat') or P2P user ('user').",
            },
            "target_id": {
                "type": "string",
                "description": "chat_id (oc_...) or open_id (ou_...).",
            },
            "text": {
                "type": "string",
                "description": "Message body. Plain text. Use \\n for line breaks.",
            },
            "reply_to": {
                "type": "string",
                "description": "Optional message_id to reply to.",
            },
        },
        "required": ["target_kind", "target_id", "text"],
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    target_kind = args.get("target_kind")
    target_id = args.get("target_id") or ""
    text = args.get("text") or ""
    reply_to = args.get("reply_to")

    if target_kind not in ("chat", "user") or not target_id or not text:
        return to_tool_response(_make_validation_error(
            "target_kind ∈ {chat,user}, target_id non-empty, text non-empty"
        ))

    body: Dict[str, Any] = {
        "msg_type": "text",
        "content": {"text": text},
        "receive_id_type": "chat_id" if target_kind == "chat" else "open_id",
    }
    if reply_to:
        body["root_id"] = reply_to

    params = {"receive_id": target_id}

    result = run_lark(
        ["im", "+messages-send"],
        params=params,
        data=body,
    )
    return to_tool_response(result)


def _make_validation_error(msg: str):
    from .._lark import LarkResult
    return LarkResult(
        ok=False, data=None, raw_stdout="", raw_stderr="",
        code=2, error_kind="GENERIC", error=f"validation: {msg}",
    )


def register(registry: Any) -> None:
    registry.register(
        name="feishu_send_message",
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="💬",
    )
