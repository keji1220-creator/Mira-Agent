"""feishu_bitable_data_query — query records out of a feishu bitable.

Maps to ``lark-cli base +data-query --app-token <X> --table-id <Y>``,
optionally narrowing with a ``--dsl`` filter expression. Read-only, so
not flagged dangerous (no ``confirm`` gate).

The agent typically learns ``app_token`` + ``table_id`` from a
previous feishu interaction (a doc link, a chat snippet, etc.) or
the user supplies them directly.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_bitable_data_query"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Query records out of a feishu bitable (multi-dimensional "
        "table / 多维表格). Use when the user asks to read rows from a "
        "specific table by app_token + table_id. "
        "Read-only.\n\n"
        "PARAMETERS:\n"
        "  - app_token: bitable app token (the bascn... id of the base).\n"
        "  - table_id: target table id (the tbl... id of the table "
        "inside the base).\n"
        "  - dsl (optional): filter expression accepted by "
        "``base +data-query`` (e.g. \"status:open\", "
        "\"owner.open_id:ou_xxx\"). Omit to return every record.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {records: [{record_id, "
        "fields, ...}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "app_token": {
                "type": "string",
                "description": "Bitable app token (bascn... id).",
            },
            "table_id": {
                "type": "string",
                "description": "Target table id (tbl... id).",
            },
            "dsl": {
                "type": "string",
                "description": (
                    "Optional filter DSL expression. Omit to return "
                    "every record."
                ),
            },
        },
        "required": ["app_token", "table_id"],
    },
    "metadata": {
        "domain": "base",
        # Read-only operation — not flagged dangerous.
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    app_token = (args.get("app_token") or "").strip()
    table_id = (args.get("table_id") or "").strip()
    dsl = args.get("dsl")

    if not app_token or not table_id:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error="both `app_token` and `table_id` are required",
        ))

    # lark-cli verb verified against `lark-cli base +data-query --help`
    # flag is --base-token (NOT --app-token); --dsl
    # is a JSON DSL string and table_id MUST live INSIDE the DSL, not as a
    # separate flag. If the caller supplied a DSL, inject table_id; if not,
    # build a minimal DSL that just lists records on the table.
    import json as _json
    if isinstance(dsl, str) and dsl.strip():
        try:
            parsed = _json.loads(dsl.strip())
            if isinstance(parsed, dict):
                parsed.setdefault("table_id", table_id)
                dsl_payload = _json.dumps(parsed, ensure_ascii=False)
            else:
                dsl_payload = dsl.strip()
        except _json.JSONDecodeError:
            dsl_payload = dsl.strip()
    else:
        dsl_payload = _json.dumps({"table_id": table_id}, ensure_ascii=False)

    cli_args: List[str] = [
        "base", "+data-query",
        "--base-token", app_token,
        "--dsl", dsl_payload,
    ]

    result: LarkResult = run_lark(
        cli_args,
        fmt="json", as_identity="user", timeout_sec=30.0,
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
        emoji="📊",
    )


__all__ = ["NAME", "SCHEMA", "register"]
