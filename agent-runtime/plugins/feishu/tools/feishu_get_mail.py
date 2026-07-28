"""feishu_get_mail — agent tool for fetching one feishu mail by id.

Maps to ``lark-cli mail +message``.

TODO: re-verify ``mail +message`` and ``--format full|metadata`` against
the current lark-cli build.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_get_mail"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Fetch one feishu mail by its message_id. Use after a "
        "feishu_search_mail result or mail.new trigger when the user "
        "asks to read the body.\n\n"
        "PARAMETERS:\n"
        "  - message_id: id of the mail to fetch.\n"
        "  - format (default 'full'): 'full' for body + headers + all "
        "metadata; 'metadata' for headers + snippet only (faster, no "
        "body bytes). Use 'metadata' when you only need to decide what "
        "to do; switch to 'full' to read or summarize the body.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {message_id, subject, from, "
        "body, headers, labels, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "message_id": {
                "type": "string",
                "description": "ID of the mail to fetch.",
            },
            "format": {
                "type": "string",
                "enum": ["full", "metadata"],
                "default": "full",
                "description": "Detail level (default 'full').",
            },
        },
        "required": ["message_id"],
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
    fmt = (args.get("format") or "full").strip().lower()
    if fmt not in ("full", "metadata"):
        fmt = "full"

    if not message_id:
        return to_tool_response(_validation_error("message_id required"))

    cli_args = ["mail", "+message", "--msg-format", fmt]
    params = {"message_id": message_id}

    result: LarkResult = run_lark(
        cli_args,
        params=params,
        fmt="json", as_identity="user", timeout_sec=30.0,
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
            emoji="📬",
        )
    except TypeError:
        registry.register(SCHEMA, _handler)


__all__ = ["NAME", "SCHEMA", "_handler", "register"]
