"""feishu_reply_mail — agent tool for replying to a feishu mail.

Maps to ``lark-cli mail +reply``.

TODO: re-verify ``mail +reply`` and ``--reply-all`` against the current
lark-cli build.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_reply_mail"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Reply to a feishu mail thread. Use when the user asks to reply to "
        "a specific mail. For a "
        "brand new mail (no thread), use feishu_send_mail.\n\n"
        "PARAMETERS:\n"
        "  - message_id: the mail message_id you're replying to (from a "
        "mail.new trigger or feishu_search_mail result).\n"
        "  - body: reply body text.\n"
        "  - reply_all (optional, default false): include CCs from the "
        "original thread.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {message_id, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "message_id": {
                "type": "string",
                "description": "ID of the mail being replied to.",
            },
            "body": {
                "type": "string",
                "description": "Reply body text.",
            },
            "reply_all": {
                "type": "boolean",
                "default": False,
                "description": "Reply-all (include CCs from original thread).",
            },
        },
        "required": ["message_id", "body"],
    },
    "metadata": {
        "domain": "mail",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    message_id = (args.get("message_id") or "").strip()
    body = args.get("body") or ""
    reply_all = bool(args.get("reply_all") or False)

    if not message_id or not body:
        return to_tool_response(_validation_error(
            "message_id and body both required"
        ))

    cli_args = ["mail", "+reply"]
    data: Dict[str, Any] = {
        "message_id": message_id,
        "body": body,
    }
    if reply_all:
        cli_args.append("--reply-all")
        data["reply_all"] = True

    result: LarkResult = run_lark(
        cli_args, data=data, fmt="json", as_identity="user", timeout_sec=30.0,
    )
    return to_tool_response(result)


def _validation_error(msg: str) -> LarkResult:
    return LarkResult(
        ok=False, data=None, raw_stdout="", raw_stderr="",
        code=2, error_kind="GENERIC", error=f"validation: {msg}",
    )


def register(registry: Any) -> None:
    try:
        registry.register(
            name=NAME,
            toolset="feishu",
            schema=SCHEMA,
            handler=_handler,
            check_fn=lambda: True,
            is_async=False,
            description=SCHEMA["description"],
            emoji="↩️",
        )
    except TypeError:
        registry.register(SCHEMA, _handler)


__all__ = ["NAME", "SCHEMA", "_handler", "register"]
