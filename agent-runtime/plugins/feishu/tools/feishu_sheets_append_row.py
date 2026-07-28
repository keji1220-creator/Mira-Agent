"""feishu_sheets_append_row — agent tool for appending a row to a feishu sheet.

Maps to ``lark-cli sheets +append-row``.

Appending is purely additive — it does NOT overwrite existing cells — so
this tool is NOT flagged dangerous. The user can always delete the row
manually if it's wrong, and there's no silent data destruction risk
(contrast with feishu_sheets_write_range, which does overwrite).

TODO: re-verify ``sheets +append-row`` and its payload shape against the
current lark-cli build.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_sheets_append_row"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Append a single row to a feishu sheet (additive — does not "
        "overwrite). Use when the user asks to log / record / add a "
        "row to a sheet (e.g. 在那张登记表里加一行 / 'append a row to "
        "the leads sheet with name=Alice, amount=100').\n\n"
        "PARAMETERS:\n"
        "  - spreadsheet_token: the spreadsheet's token (shXXXXX...).\n"
        "  - sheet_id: id of the specific sheet (tab) within the workbook.\n"
        "  - values: array of cell values, left-to-right, for the new row. "
        "Each item is a string / number / boolean. Empty cells use "
        "null or empty string.\n\n"
        "BEFORE CALLING:\n"
        "  - Confirm spreadsheet_token + sheet_id with the user when "
        "the ask is ambiguous. Re-running appends another row (not "
        "idempotent).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {updated_range, ...}}\n"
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
            "values": {
                "type": "array",
                "items": {},
                "description": (
                    "Row values, left-to-right. Each item is a string / "
                    "number / boolean."
                ),
            },
        },
        "required": ["spreadsheet_token", "sheet_id", "values"],
    },
    "metadata": {
        "domain": "sheets",
        # Appending is purely additive (does not overwrite existing cells).
        # The user can delete the row manually if wrong; treat as
        # non-dangerous.
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    spreadsheet_token = (args.get("spreadsheet_token") or "").strip()
    sheet_id = (args.get("sheet_id") or "").strip()
    values = args.get("values")

    if not spreadsheet_token or not sheet_id:
        return to_tool_response(_validation_error(
            "spreadsheet_token and sheet_id are both required"
        ))
    if not isinstance(values, list) or not values:
        return to_tool_response(_validation_error(
            "values must be a non-empty array"
        ))

    # lark-cli verb verified against `lark-cli sheets +append --help`
    # verb is `+append` (NOT +append-row); uses flat
    # CLI flags --spreadsheet-token / --sheet-id / --values (JSON string), not
    # --data body.
    import json as _json
    result: LarkResult = run_lark(
        [
            "sheets", "+append",
            "--spreadsheet-token", spreadsheet_token,
            "--sheet-id", sheet_id,
            "--values", _json.dumps(values, ensure_ascii=False),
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
        emoji="📊",
    )
