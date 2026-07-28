"""feishu_send_mail — agent tool for composing and sending a new feishu mail.

Maps to ``lark-cli mail +send``.

TODO: re-verify ``mail +send`` against the current lark-cli build. If the
actual verb is ``mail send`` (no plus) or
``mail +compose-and-send``, adjust the argv in ``_handler``.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_send_mail"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Compose and send a new feishu mail (email). Use when the user asks "
        "to draft + send mail. Not a reply — for replies use "
        "feishu_reply_mail.\n\n"
        "PARAMETERS:\n"
        "  - to: list of recipient email addresses.\n"
        "  - subject: mail subject.\n"
        "  - body: mail body (plain text or HTML allowed by feishu).\n"
        "  - cc (optional): list of CC email addresses.\n"
        "  - bcc (optional): list of BCC email addresses.\n\n"
        "BEFORE CALLING:\n"
        "  - Confirm the recipient + subject with the user when the ask is "
        "ambiguous; sending is not idempotent.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {message_id, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "to": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Recipient email addresses.",
            },
            "subject": {
                "type": "string",
                "description": "Mail subject line.",
            },
            "body": {
                "type": "string",
                "description": "Mail body. Plain text or HTML.",
            },
            "cc": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional CC list.",
            },
            "bcc": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional BCC list.",
            },
        },
        "required": ["to", "subject", "body"],
    },
    "metadata": {
        "domain": "mail",
        # Sending mail is reversible-ish via feishu Recall; treat as
        # non-dangerous so the model doesn't need explicit confirm — the
        # description tells it to confirm with the user when ambiguous.
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    to_list = _coerce_list(args.get("to"))
    subject = (args.get("subject") or "").strip()
    body = args.get("body") or ""
    cc_list = _coerce_list(args.get("cc"))
    bcc_list = _coerce_list(args.get("bcc"))

    if not to_list or not subject or not body:
        return to_tool_response(_validation_error(
            "to (non-empty list), subject, body all required"
        ))

    data: Dict[str, Any] = {
        "to": to_list,
        "subject": subject,
        "body": body,
    }
    if cc_list:
        data["cc"] = cc_list
    if bcc_list:
        data["bcc"] = bcc_list

    result: LarkResult = run_lark(
        ["mail", "+send"],
        data=data,
        fmt="json", as_identity="user", timeout_sec=30.0,
    )
    return to_tool_response(result)


def _coerce_list(val: Any) -> List[str]:
    if val is None:
        return []
    if isinstance(val, str):
        v = val.strip()
        return [v] if v else []
    if isinstance(val, (list, tuple)):
        return [str(x) for x in val if str(x).strip()]
    return []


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
            emoji="📧",
        )
    except TypeError:
        # Fallback for the simpler positional-only registry shape used
        # in tests (``register(schema, handler)``).
        registry.register(SCHEMA, _handler)


__all__ = ["NAME", "SCHEMA", "_handler", "register"]
