"""Tests for the feishu bitable tool.

Covers ``feishu_bitable_data_query`` only — bitable is intentionally
narrow per ARCHITECTURE.md (data read-only tool +
one opt-in trigger; no mutation tools).
"""
from __future__ import annotations

import json
from typing import Any, Dict, List
from unittest import mock

from plugins.feishu._lark import LarkResult
from plugins.feishu.tools import feishu_bitable_data_query


def _ok_result(data: Dict[str, Any]) -> LarkResult:
    return LarkResult(
        ok=True, data=data, raw_stdout=json.dumps(data),
        raw_stderr="", code=0,
    )


def test_feishu_bitable_data_query_invokes_base_data_query():
    """Happy path: handler builds correct argv (app-token + table-id
    flags) and returns the parsed records on success."""
    captured: Dict[str, Any] = {}

    def fake_run_lark(args: List[str], **kwargs: Any) -> LarkResult:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _ok_result({
            "records": [
                {"record_id": "rec_a", "fields": {"name": "alice"}},
            ],
        })

    with mock.patch.object(
        feishu_bitable_data_query, "run_lark", side_effect=fake_run_lark,
    ):
        raw = feishu_bitable_data_query._handler({
            "app_token": "bascn_xyz",
            "table_id": "tbl_abc",
        })

    # --base-token (NOT --app-token); table_id INSIDE --dsl JSON.
    assert captured["args"][:4] == [
        "base", "+data-query",
        "--base-token", "bascn_xyz",
    ]
    assert "--dsl" in captured["args"]
    dsl_idx = captured["args"].index("--dsl")
    parsed_dsl = json.loads(captured["args"][dsl_idx + 1])
    assert parsed_dsl["table_id"] == "tbl_abc"
    assert captured["kwargs"]["fmt"] == "json"
    assert captured["kwargs"]["as_identity"] == "user"

    parsed = json.loads(raw)
    assert parsed["ok"] is True
    assert parsed["data"]["records"][0]["record_id"] == "rec_a"


def test_feishu_bitable_data_query_appends_dsl_when_supplied():
    """When dsl is supplied, the handler must add ``--dsl <expr>``."""
    captured: Dict[str, Any] = {}

    def fake_run_lark(args: List[str], **kwargs: Any) -> LarkResult:
        captured["args"] = args
        return _ok_result({"records": []})

    with mock.patch.object(
        feishu_bitable_data_query, "run_lark", side_effect=fake_run_lark,
    ):
        feishu_bitable_data_query._handler({
            "app_token": "bascn_xyz",
            "table_id": "tbl_abc",
            "dsl": "status:open",
        })

    assert "--dsl" in captured["args"]
    dsl_idx = captured["args"].index("--dsl")
    assert captured["args"][dsl_idx + 1] == "status:open"


def test_feishu_bitable_data_query_missing_required_fields():
    """Missing app_token or table_id short-circuits before lark-cli runs."""
    called = {"hit": False}

    def fake_run_lark(*_a: Any, **_kw: Any) -> LarkResult:
        called["hit"] = True
        return _ok_result({})

    with mock.patch.object(
        feishu_bitable_data_query, "run_lark", side_effect=fake_run_lark,
    ):
        raw_missing_app = feishu_bitable_data_query._handler(
            {"table_id": "tbl_abc"},
        )
        raw_missing_table = feishu_bitable_data_query._handler(
            {"app_token": "bascn_xyz"},
        )
        raw_both_empty = feishu_bitable_data_query._handler(
            {"app_token": "   ", "table_id": ""},
        )

    assert called["hit"] is False
    for raw in (raw_missing_app, raw_missing_table, raw_both_empty):
        parsed = json.loads(raw)
        assert parsed["ok"] is False
        assert parsed["error_kind"] == "PARSE_ERROR"
        assert (
            "app_token" in parsed["error"] or "table_id" in parsed["error"]
        )


def test_feishu_bitable_data_query_schema_metadata():
    """Schema must declare domain=base + dangerous=False + the two
    required params."""
    assert feishu_bitable_data_query.SCHEMA["name"] == "feishu_bitable_data_query"
    assert feishu_bitable_data_query.SCHEMA["metadata"]["domain"] == "base"
    # Read-only tool — not flagged dangerous.
    assert feishu_bitable_data_query.SCHEMA["metadata"]["dangerous"] is False
    required = feishu_bitable_data_query.SCHEMA["parameters"]["required"]
    assert sorted(required) == ["app_token", "table_id"]
