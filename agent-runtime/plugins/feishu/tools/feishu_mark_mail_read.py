"""feishu_mark_mail_read — agent tool for marking a feishu mail as read.

Maps to ``lark-cli mail +mark-read``.

TODO: re-verify ``mail +mark-read`` against the current lark-cli build.
If the actual verb is e.g. ``mail +read`` or ``mail +mark --read``,
adjust the argv in ``_handler``.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_mark_mail_read"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Mark a feishu mail as read. Use when the agent decides a mail "
        "is no longer worth surfacing (e.g. auto-newsletter filed by a "
        "memory_only rule) or when the user explicitly asks 'mark that "
        "as read'.\n\n"
        "PARAMETERS:\n"
        "  - message_id: id of the mail to mark.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {message_id, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "message_id": {
                "type": "string",
                "description": "ID of the mail to mark as read.",
            },
        },
        "required": ["message_id"],
    },
    "metadata": {
        "domain": "mail",
        # Mark-read is reversible via mark-unread; not dangerous.
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    message_id = (args.get("message_id") or "").strip()

    if not message_id:
        return to_tool_response(_validation_error("message_id required"))

    # lark-cli verb verified against `lark-cli mail user_mailbox.messages modify --help`
    # no `mail +mark-read` shortcut. Use raw
    # `mail user_mailbox.messages modify` with --params for message_id and
    # --data to remove the UNREAD label. UNREAD is the canonical Lark label-id
    # for unread state (mirroring Gmail conventions).
    result: LarkResult = run_lark(
        ["mail", "user_mailbox.messages", "modify"],
        params={"message_id": message_id, "user_mailbox_id": "me"},
        data={"remove_label_ids": ["UNREAD"]},
        fmt="json", as_identity="user", timeout_sec=15.0,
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
            emoji="✅",
        )
    except TypeError:
        registry.register(SCHEMA, _handler)


__all__ = ["NAME", "SCHEMA", "_handler", "register"]
