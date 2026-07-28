"""feishu_forward_mail — agent tool for forwarding a feishu mail.

Maps to ``lark-cli mail +forward``.

TODO: re-verify ``mail +forward`` against the current lark-cli build.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_forward_mail"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Forward a feishu mail to new recipients.\n\n"
        "PARAMETERS:\n"
        "  - message_id: id of the mail being forwarded.\n"
        "  - to: list of recipient email addresses.\n"
        "  - body (optional): additional comment prepended to the "
        "forwarded body.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {message_id, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "message_id": {
                "type": "string",
                "description": "ID of the mail being forwarded.",
            },
            "to": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Recipient email addresses.",
            },
            "body": {
                "type": "string",
                "description": "Optional comment to prepend.",
            },
        },
        "required": ["message_id", "to"],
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
    to_list = _coerce_list(args.get("to"))
    body = args.get("body") or ""

    if not message_id or not to_list:
        return to_tool_response(_validation_error(
            "message_id and to (non-empty list) required"
        ))

    data: Dict[str, Any] = {
        "message_id": message_id,
        "to": to_list,
    }
    if body:
        data["body"] = body

    result: LarkResult = run_lark(
        ["mail", "+forward"],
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
            emoji="📨",
        )
    except TypeError:
        registry.register(SCHEMA, _handler)


__all__ = ["NAME", "SCHEMA", "_handler", "register"]
