"""feishu_sheets_find_cells — agent tool for finding cells in a feishu sheet.

Maps to ``lark-cli sheets +find-cells``.

Read-only — no data is modified. NOT flagged dangerous.

TODO: re-verify ``sheets +find-cells`` and its payload shape against the
current lark-cli build.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_sheets_find_cells"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Search a feishu sheet for cells whose value matches a query "
        "string. Use when the user asks to find or locate a row or cell "
        "by content.\n\n"
        "PARAMETERS:\n"
        "  - spreadsheet_token: the spreadsheet's token (shXXXXX...).\n"
        "  - sheet_id: id of the specific sheet (tab) within the workbook.\n"
        "  - query: the search string to match against cell values.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {matches: [{cell, row, "
        "column, value}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "spreadsheet_token": {
                "type": "string",
                "description": "Spreadsheet token (shXXXXX...).",
            },
            "sheet_id": {
                "type": "string",
                "description": "ID of the sheet (tab) within the workbook.",
            },
            "query": {
                "type": "string",
                "description": "The string to search for in cell values.",
            },
        },
        "required": ["spreadsheet_token", "sheet_id", "query"],
    },
    "metadata": {
        "domain": "sheets",
        # Read-only — non-dangerous.
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    spreadsheet_token = (args.get("spreadsheet_token") or "").strip()
    sheet_id = (args.get("sheet_id") or "").strip()
    query = args.get("query")
    # Allow falsy-but-meaningful queries like "0" — only reject None / empty
    # string after strip.
    query_str = "" if query is None else str(query)

    if not spreadsheet_token or not sheet_id:
        return to_tool_response(_validation_error(
            "spreadsheet_token and sheet_id are both required"
        ))
    if not query_str.strip():
        return to_tool_response(_validation_error(
            "query is required and must be non-empty"
        ))

    # lark-cli verb verified against `lark-cli sheets +find --help`
    # verb is `+find` (NOT +find-cells); uses flat
    # CLI flags --spreadsheet-token / --sheet-id / --find (search text). The
    # original "query" field maps to --find.
    result: LarkResult = run_lark(
        [
            "sheets", "+find",
            "--spreadsheet-token", spreadsheet_token,
            "--sheet-id", sheet_id,
            "--find", query_str,
        ],
        fmt="json", as_identity="user", timeout_sec=30.0,
    )
    return to_tool_response(result)


def _validation_error(msg: str) -> LarkResult:
    return LarkResult(
        ok=False, data=None, raw_stdout="", raw_stderr="",
        code=2, error_kind="GENERIC", error=f"validation: {msg}",
    )


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🔍",
    )
