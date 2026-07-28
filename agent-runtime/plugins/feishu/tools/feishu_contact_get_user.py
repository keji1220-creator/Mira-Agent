"""feishu_contact_get_user — agent tool for fetching one feishu user record.

Maps to ``lark-cli contact +user-info --user-id <id|self>``. Resolves a
single feishu user_id (or the literal ``self`` for the signed-in user)
into a full profile record (name, email, department, manager, etc.) —
the level of detail the agent needs to know who someone is before
referencing them or to look up the current user.

Read-only — does NOT modify any contact data. NOT flagged dangerous.

TODO: re-verify ``contact +user-info`` accepts ``--user-id`` and the
``self`` sentinel against the current lark-cli build.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_contact_get_user"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Fetch a feishu user's profile by id. Use when the agent has a "
        "user_id / open_id and needs the full record (name, email, "
        "department, manager) — e.g. after a feishu_contact_search_user "
        "match, or to look up the signed-in user (pass user_id='self'). "
        "Examples: '我是谁' / 'who is ou_abc123 in our org'.\n\n"
        "PARAMETERS:\n"
        "  - user_id: feishu user_id or open_id (ou_...). Pass the literal "
        "  string 'self' to fetch the currently authenticated user.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {user: {open_id, user_id, name, "
        "  email, department?, manager?, avatar_url?, ...}}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - If you only know a person by name, call feishu_contact_search_user "
        "  first to resolve their user_id."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "user_id": {
                "type": "string",
                "description": (
                    "Feishu user_id / open_id (ou_...), or the literal "
                    "'self' to fetch the signed-in user's record."
                ),
            },
        },
        "required": ["user_id"],
    },
    "metadata": {
        "domain": "contact",
        # Read-only directory lookup — non-dangerous.
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    user_id = (args.get("user_id") or "").strip()

    if not user_id:
        return to_tool_response(LarkResult(
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            code=2,
            error_kind="GENERIC",
            error="validation: user_id non-empty (use 'self' for the current user)",
        ))

    # lark-cli verb verified against `lark-cli contact +get-user --help`
    # verb is `+get-user` (NOT +user-info). Omit
    # --user-id for self; pass it otherwise.
    cli_args = ["contact", "+get-user"]
    if user_id and user_id.lower() != "self":
        cli_args += ["--user-id", user_id]
    result: LarkResult = run_lark(
        cli_args,
        fmt="json",
        as_identity="user",
        timeout_sec=20.0,
    )
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🪪",
    )


__all__ = ["NAME", "SCHEMA", "register"]
