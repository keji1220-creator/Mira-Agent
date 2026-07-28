"""feishu_sheets_read_range — agent tool for reading a range of cells.

Maps to ``lark-cli sheets +read-range``.

Read-only — no data is modified. NOT flagged dangerous.

TODO: re-verify ``sheets +read-range`` and its payload shape against the
current lark-cli build.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_sheets_read_range"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Read a rectangular range of cells from a feishu sheet. Use when "
        "the user asks for the contents of a sheet area (e.g. 把那张表 "
        "A1:D10 给我看一下 / 'read the first 5 rows of the leads sheet').\n\n"
        "PARAMETERS:\n"
        "  - spreadsheet_token: the spreadsheet's token (shXXXXX...).\n"
        "  - sheet_id: id of the specific sheet (tab) within the workbook.\n"
        "  - range: A1-notation range, e.g. \"A1:D10\".\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {range, values: [[...], ...]}}\n"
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
            "range": {
                "type": "string",
                "description": "A1-notation range, e.g. \"A1:D10\".",
            },
        },
        "required": ["spreadsheet_token", "sheet_id", "range"],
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
    range_ = (args.get("range") or "").strip()

    if not spreadsheet_token or not sheet_id or not range_:
        return to_tool_response(_validation_error(
            "spreadsheet_token, sheet_id and range all required"
        ))

    # lark-cli verb verified against `lark-cli sheets +read --help`
    # verb is `+read` (NOT +read-range); uses flat
    # CLI flags --spreadsheet-token / --sheet-id / --range.
    result: LarkResult = run_lark(
        [
            "sheets", "+read",
            "--spreadsheet-token", spreadsheet_token,
            "--sheet-id", sheet_id,
            "--range", range_,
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
        emoji="📖",
    )
