"""Tests for the feishu sheets tools.

Covers ``feishu_sheets_append_row`` / ``feishu_sheets_find_cells`` /
``feishu_sheets_read_range`` / ``feishu_sheets_write_range``. The last is
flagged dangerous=True and must refuse without ``confirm=true``.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List
from unittest import mock

from plugins.feishu._lark import LarkResult
from plugins.feishu.tools import (
    feishu_sheets_append_row,
    feishu_sheets_find_cells,
    feishu_sheets_read_range,
    feishu_sheets_write_range,
)


def _ok_result(data: Dict[str, Any]) -> LarkResult:
    return LarkResult(
        ok=True, data=data, raw_stdout=json.dumps(data),
        raw_stderr="", code=0,
    )


# ---------------------------------------------------------------------------
# feishu_sheets_append_row
# ---------------------------------------------------------------------------

def test_feishu_sheets_append_row_happy_path():
    """Handler builds the correct argv + data, returns parsed result."""
    captured: Dict[str, Any] = {}

    def fake_run_lark(args: List[str], **kwargs: Any) -> LarkResult:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _ok_result({"updated_range": "Sheet1!A5:C5"})

    with mock.patch.object(feishu_sheets_append_row, "run_lark", side_effect=fake_run_lark):
        raw = feishu_sheets_append_row._handler({
            "spreadsheet_token": "shABC123",
            "sheet_id": "0",
            "values": ["Alice", 100, True],
        })

    # `sheets +append` with flat CLI flags.
    assert captured["args"] == [
        "sheets", "+append",
        "--spreadsheet-token", "shABC123",
        "--sheet-id", "0",
        "--values", json.dumps(["Alice", 100, True]),
    ]
    assert captured["kwargs"]["fmt"] == "json"
    assert captured["kwargs"]["as_identity"] == "user"

    parsed = json.loads(raw)
    assert parsed["ok"] is True
    assert parsed["data"]["updated_range"] == "Sheet1!A5:C5"


def test_feishu_sheets_append_row_rejects_empty_values():
    called = {"hit": False}

    def fake_run_lark(*_a: Any, **_kw: Any) -> LarkResult:
        called["hit"] = True
        return _ok_result({})

    with mock.patch.object(feishu_sheets_append_row, "run_lark", side_effect=fake_run_lark):
        raw = feishu_sheets_append_row._handler({
            "spreadsheet_token": "shABC123",
            "sheet_id": "0",
            "values": [],
        })

    assert called["hit"] is False
    parsed = json.loads(raw)
    assert parsed["ok"] is False
    assert "values" in parsed["error"].lower()


def test_feishu_sheets_append_row_schema_metadata():
    """Append is additive — non-dangerous, no confirm required."""
    s = feishu_sheets_append_row.SCHEMA
    assert s["name"] == "feishu_sheets_append_row"
    assert s["metadata"]["domain"] == "sheets"
    assert s["metadata"]["dangerous"] is False
    assert set(s["parameters"]["required"]) == {
        "spreadsheet_token", "sheet_id", "values",
    }


# ---------------------------------------------------------------------------
# feishu_sheets_find_cells
# ---------------------------------------------------------------------------

def test_feishu_sheets_find_cells_happy_path():
    captured: Dict[str, Any] = {}

    def fake_run_lark(args: List[str], **kwargs: Any) -> LarkResult:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _ok_result({"matches": [{"cell": "A5", "row": 5, "column": 1, "value": "Alice"}]})

    with mock.patch.object(feishu_sheets_find_cells, "run_lark", side_effect=fake_run_lark):
        raw = feishu_sheets_find_cells._handler({
            "spreadsheet_token": "shXYZ",
            "sheet_id": "0",
            "query": "Alice",
        })

    # `sheets +find` with flat flags (--find, not --query).
    assert captured["args"] == [
        "sheets", "+find",
        "--spreadsheet-token", "shXYZ",
        "--sheet-id", "0",
        "--find", "Alice",
    ]

    parsed = json.loads(raw)
    assert parsed["ok"] is True
    assert parsed["data"]["matches"][0]["value"] == "Alice"


def test_feishu_sheets_find_cells_rejects_empty_query():
    called = {"hit": False}

    def fake_run_lark(*_a: Any, **_kw: Any) -> LarkResult:
        called["hit"] = True
        return _ok_result({})

    with mock.patch.object(feishu_sheets_find_cells, "run_lark", side_effect=fake_run_lark):
        raw = feishu_sheets_find_cells._handler({
            "spreadsheet_token": "shXYZ",
            "sheet_id": "0",
            "query": "   ",
        })

    assert called["hit"] is False
    parsed = json.loads(raw)
    assert parsed["ok"] is False
    assert "query" in parsed["error"].lower()


def test_feishu_sheets_find_cells_schema_metadata():
    """find-cells is read-only — non-dangerous."""
    s = feishu_sheets_find_cells.SCHEMA
    assert s["name"] == "feishu_sheets_find_cells"
    assert s["metadata"]["domain"] == "sheets"
    assert s["metadata"]["dangerous"] is False


# ---------------------------------------------------------------------------
# feishu_sheets_read_range
# ---------------------------------------------------------------------------

def test_feishu_sheets_read_range_happy_path():
    captured: Dict[str, Any] = {}

    def fake_run_lark(args: List[str], **kwargs: Any) -> LarkResult:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _ok_result({
            "range": "A1:B2",
            "values": [["a", "b"], ["c", "d"]],
        })

    with mock.patch.object(feishu_sheets_read_range, "run_lark", side_effect=fake_run_lark):
        raw = feishu_sheets_read_range._handler({
            "spreadsheet_token": "shREAD",
            "sheet_id": "0",
            "range": "A1:B2",
        })

    # `sheets +read` with flat flags.
    assert captured["args"] == [
        "sheets", "+read",
        "--spreadsheet-token", "shREAD",
        "--sheet-id", "0",
        "--range", "A1:B2",
    ]

    parsed = json.loads(raw)
    assert parsed["ok"] is True
    assert parsed["data"]["values"] == [["a", "b"], ["c", "d"]]


def test_feishu_sheets_read_range_rejects_empty_range():
    called = {"hit": False}

    def fake_run_lark(*_a: Any, **_kw: Any) -> LarkResult:
        called["hit"] = True
        return _ok_result({})

    with mock.patch.object(feishu_sheets_read_range, "run_lark", side_effect=fake_run_lark):
        raw = feishu_sheets_read_range._handler({
            "spreadsheet_token": "shREAD",
            "sheet_id": "0",
            "range": "",
        })

    assert called["hit"] is False
    parsed = json.loads(raw)
    assert parsed["ok"] is False
    assert "range" in parsed["error"].lower()


def test_feishu_sheets_read_range_schema_metadata():
    """read-range is read-only — non-dangerous."""
    s = feishu_sheets_read_range.SCHEMA
    assert s["name"] == "feishu_sheets_read_range"
    assert s["metadata"]["domain"] == "sheets"
    assert s["metadata"]["dangerous"] is False


# ---------------------------------------------------------------------------
# feishu_sheets_write_range — DANGEROUS, confirm-gated
# ---------------------------------------------------------------------------

def test_feishu_sheets_write_range_refuses_without_confirm():
    """Missing confirm → CONFIRMATION_REQUIRED, lark-cli is NOT invoked."""
    called = {"hit": False}

    def fake_run_lark(*_a: Any, **_kw: Any) -> LarkResult:
        called["hit"] = True
        return _ok_result({})

    with mock.patch.object(feishu_sheets_write_range, "run_lark", side_effect=fake_run_lark):
        raw = feishu_sheets_write_range._handler({
            "spreadsheet_token": "shW",
            "sheet_id": "0",
            "range": "A1:B2",
            "values": [["x", "y"], ["z", "w"]],
            # confirm intentionally omitted
        })

    assert called["hit"] is False
    parsed = json.loads(raw)
    assert parsed["ok"] is False
    assert parsed["error_kind"] == "CONFIRMATION_REQUIRED"


def test_feishu_sheets_write_range_refuses_when_confirm_is_false():
    """confirm=False is also treated as 'no consent' — refuse."""
    called = {"hit": False}

    def fake_run_lark(*_a: Any, **_kw: Any) -> LarkResult:
        called["hit"] = True
        return _ok_result({})

    with mock.patch.object(feishu_sheets_write_range, "run_lark", side_effect=fake_run_lark):
        raw = feishu_sheets_write_range._handler({
            "spreadsheet_token": "shW",
            "sheet_id": "0",
            "range": "A1:B2",
            "values": [["x", "y"]],
            "confirm": False,
        })

    assert called["hit"] is False
    parsed = json.loads(raw)
    assert parsed["ok"] is False
    assert parsed["error_kind"] == "CONFIRMATION_REQUIRED"


def test_feishu_sheets_write_range_proceeds_with_confirm():
    """confirm=True → handler invokes lark-cli with the right argv + data."""
    captured: Dict[str, Any] = {}

    def fake_run_lark(args: List[str], **kwargs: Any) -> LarkResult:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _ok_result({"updated_range": "Sheet1!A1:B2"})

    with mock.patch.object(feishu_sheets_write_range, "run_lark", side_effect=fake_run_lark):
        raw = feishu_sheets_write_range._handler({
            "spreadsheet_token": "shW",
            "sheet_id": "0",
            "range": "A1:B2",
            "values": [["x", "y"], ["z", "w"]],
            "confirm": True,
        })

    # `sheets +write` with flat flags.
    assert captured["args"] == [
        "sheets", "+write",
        "--spreadsheet-token", "shW",
        "--sheet-id", "0",
        "--range", "A1:B2",
        "--values", json.dumps([["x", "y"], ["z", "w"]]),
    ]
    parsed = json.loads(raw)
    assert parsed["ok"] is True
    assert parsed["data"]["updated_range"] == "Sheet1!A1:B2"


def test_feishu_sheets_write_range_schema_metadata():
    """write-range MUST be flagged dangerous=True for the framework gate."""
    s = feishu_sheets_write_range.SCHEMA
    assert s["name"] == "feishu_sheets_write_range"
    assert s["metadata"]["domain"] == "sheets"
    assert s["metadata"]["dangerous"] is True
    # confirm appears in properties (so the model can see it) even though
    # it's not in `required` (gating happens in the handler, not via JSON
    # Schema validation, since the model can drop required fields).
    assert "confirm" in s["parameters"]["properties"]
