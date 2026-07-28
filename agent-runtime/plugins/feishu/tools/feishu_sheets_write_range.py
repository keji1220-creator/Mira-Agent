"""feishu_sheets_write_range — agent tool for overwriting a range of cells.

Maps to ``lark-cli sheets +write-range``.

DANGEROUS: this verb OVERWRITES existing cell values without producing a
diff and without confirming with the user — there is no native undo
beyond the user manually editing the sheet back. Per ARCHITECTURE.md
§1.2 exception #1, all destructive tools must:

  1. Set ``SCHEMA["metadata"]["dangerous"] = True``
  2. Refuse with ``error_kind=CONFIRMATION_REQUIRED`` when ``args.get(
     "confirm")`` is not truthy.

The model is instructed (system prompt) to only set ``confirm=true``
after the user has explicitly OK'd the overwrite.

TODO: re-verify ``sheets +write-range`` and its payload shape against the
current lark-cli build.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_sheets_write_range"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Overwrite a rectangular range of cells in a feishu sheet "
        "(DESTRUCTIVE — existing cell values in the range are replaced). "
        "Use when the user explicitly asks to write / update / fill cells "
        "in a specific range. For appending a new row (additive, "
        "non-destructive), use feishu_sheets_append_row instead.\n\n"
        "PARAMETERS:\n"
        "  - spreadsheet_token: the spreadsheet's token (shXXXXX...).\n"
        "  - sheet_id: id of the specific sheet (tab) within the workbook.\n"
        "  - range: A1-notation range, e.g. \"A1:D10\". Must match the "
        "shape of values.\n"
        "  - values: 2D array of cell values matching the range shape "
        "(rows × cols).\n"
        "  - confirm: MUST be true. Caller must obtain explicit user OK "
        "first because this OVERWRITES existing data with no native undo.\n\n"
        "BEFORE CALLING:\n"
        "  - ALWAYS confirm with the user the exact range and the "
        "new values, especially when the range is large or contains "
        "live data. Set confirm=true only after the user explicitly "
        "approves.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {updated_range, ...}}\n"
        "  - When confirm is missing/false: {ok: false, "
        "error_kind: 'CONFIRMATION_REQUIRED', ...}\n"
        "  - On other failure: {ok: false, error_kind, error, remediation}"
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
                "description": (
                    "A1-notation range, e.g. \"A1:D10\". Must match the "
                    "shape of values."
                ),
            },
            "values": {
                "type": "array",
                "items": {"type": "array", "items": {}},
                "description": (
                    "2D array of cell values matching the range shape "
                    "(rows × cols)."
                ),
            },
            "confirm": {
                "type": "boolean",
                "description": (
                    "Must be true. Caller must obtain explicit user OK "
                    "first because this OVERWRITES existing data."
                ),
            },
        },
        "required": ["spreadsheet_token", "sheet_id", "range", "values"],
    },
    "metadata": {
        "domain": "sheets",
        # Overwrites existing cells without a diff — gated on confirm.
        "dangerous": True,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}

    # Dangerous-gate FIRST so validation noise doesn't mask a missing confirm.
    if not args.get("confirm"):
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="CONFIRMATION_REQUIRED",
            error=(
                "This tool overwrites existing sheet cells with no "
                "native undo. Re-call with confirm=true after the user "
                "explicitly OKs the overwrite."
            ),
        ))

    spreadsheet_token = (args.get("spreadsheet_token") or "").strip()
    sheet_id = (args.get("sheet_id") or "").strip()
    range_ = (args.get("range") or "").strip()
    values = args.get("values")

    if not spreadsheet_token or not sheet_id or not range_:
        return to_tool_response(_validation_error(
            "spreadsheet_token, sheet_id and range all required"
        ))
    if not isinstance(values, list) or not values:
        return to_tool_response(_validation_error(
            "values must be a non-empty 2D array"
        ))

    # lark-cli verb verified against `lark-cli sheets +write --help`
    # verb is `+write` (NOT +write-range); uses flat
    # CLI flags --spreadsheet-token / --sheet-id / --range / --values (JSON).
    import json as _json
    result: LarkResult = run_lark(
        [
            "sheets", "+write",
            "--spreadsheet-token", spreadsheet_token,
            "--sheet-id", sheet_id,
            "--range", range_,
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
        emoji="✏️",
    )
