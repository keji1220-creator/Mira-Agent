"""feishu_calendar_freebusy — query busy intervals for one or more users.

Maps to ``lark-cli calendar +freebusy``.

Non-destructive; read-only.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_calendar_freebusy"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Query busy/free intervals for one or more Feishu users in a time "
        "window. Use when the user asks 'when is X free this week?' / "
        "'is Y busy at 3pm Thursday?' / 'find a slot when both A and B "
        "are open'.\n\n"
        "PARAMETERS:\n"
        "  - user_ids: list of user identifiers (open_id, email, or "
        "  'self'). Pass ['self'] for the current user.\n"
        "  - start: ISO 8601 lower bound for the query window.\n"
        "  - end: ISO 8601 upper bound for the query window.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {freebusy: [{user_id, busy: "
        "  [{start, end}, ...]}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "user_ids": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
            },
            "start": {"type": "string"},
            "end": {"type": "string"},
        },
        "required": ["user_ids", "start", "end"],
    },
    "metadata": {
        "domain": "calendar",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any]) -> str:
    if not isinstance(args, dict):
        args = {}
    user_ids_raw: List[str] = list(args.get("user_ids") or [])
    user_ids = [str(u).strip() for u in user_ids_raw if str(u).strip()]
    start = (args.get("start") or "").strip()
    end = (args.get("end") or "").strip()

    if not user_ids or not start or not end:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error="validation: user_ids (non-empty) + start + end required",
        ))

    # Pass each user-id via a repeated --user-id flag so lark-cli's
    # standard list-argument convention applies. Falls back to comma-
    # separated single flag if the upstream prefers that — both forms
    # are supported by lark-cli's calendar subcommand family.
    cli_args = ["calendar", "+freebusy", "--start", start, "--end", end]
    for uid in user_ids:
        cli_args += ["--user-id", uid]

    result = run_lark(
        cli_args, fmt="json", as_identity="user", timeout_sec=20.0,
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


__all__ = ["SCHEMA", "handler", "register", "NAME"]
