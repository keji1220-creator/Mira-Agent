"""Notion tool SCHEMA 形状校验。

Lock down 关键 invariant — schema 里的 description / parameters / metadata
都齐全, 防止 hand-edit 时漏 field。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest


# ============================================================
# Schema introspection 测试
# ============================================================


def _load_all_schemas() -> List[Dict[str, Any]]:
    """每个 tool 模块 export 的 SCHEMA dict。"""
    from plugins.notion.tools import (
        notion_api_call,
        notion_query_database,
    )
    return [
        notion_api_call.SCHEMA,
        notion_query_database.SCHEMA,
    ]


def test_every_schema_has_required_top_level_keys() -> None:
    for s in _load_all_schemas():
        for k in ("name", "description", "parameters", "metadata"):
            assert k in s, f"SCHEMA for {s.get('name', '?')} missing top-level key {k!r}"


def test_every_schema_has_notion_prefixed_name() -> None:
    for s in _load_all_schemas():
        assert s["name"].startswith("notion_"), (
            f"name {s['name']!r} doesn't start with notion_ prefix"
        )


def test_descriptions_are_non_trivial() -> None:
    """每个 description 至少 80 字符 (cliché 一句话不够告诉 model 何时该 invoke)。"""
    for s in _load_all_schemas():
        desc = s["description"]
        assert isinstance(desc, str) and len(desc) >= 80, (
            f"{s['name']} description too short ({len(desc)} chars)"
        )


def test_parameters_are_json_schema_object() -> None:
    for s in _load_all_schemas():
        params = s["parameters"]
        assert isinstance(params, dict)
        assert params.get("type") == "object", (
            f"{s['name']}: parameters.type must be 'object'"
        )
        assert "properties" in params, f"{s['name']}: parameters.properties missing"


def test_notion_api_call_supports_all_http_methods() -> None:
    """generic tool 必须 enum 5 个 method (GET/POST/PATCH/PUT/DELETE) — Notion
    API 全部 endpoint coverage 的前提。"""
    from plugins.notion.tools import notion_api_call
    method_def = notion_api_call.SCHEMA["parameters"]["properties"]["method"]
    assert "enum" in method_def
    enum_vals = set(method_def["enum"])
    assert {"GET", "POST", "PATCH", "PUT", "DELETE"}.issubset(enum_vals), (
        f"notion_api_call.method.enum should cover all HTTP verbs; got {enum_vals}"
    )


def test_notion_api_call_marks_dangerous_and_requires_confirm() -> None:
    """写场景 (POST/PATCH/DELETE) 走同一个 tool → dangerous=True; handler
    在 method ∈ {POST/PATCH/PUT/DELETE} 时 enforce confirm=true。"""
    from plugins.notion.tools import notion_api_call
    assert notion_api_call.SCHEMA["metadata"].get("dangerous") is True

    # handler 在缺 confirm 的写场景 refuse
    h = notion_api_call._handler
    out = h({"method": "POST", "path": "v1/pages", "body": {}})
    parsed = json.loads(out)
    assert parsed["ok"] is False
    # 应该是 GENERIC + error 文案明示 confirm
    assert "confirm" in (parsed.get("error") or "").lower()


def test_notion_api_call_get_no_confirm_needed() -> None:
    """GET 不需要 confirm — handler 不应该因 missing confirm 而 refuse。

    我们传一个合法的 GET, monkey-patch run_ntn 直接返 ok=True, 验证 handler
    没在 confirm 校验那一步 reject。"""
    from plugins.notion.tools import notion_api_call
    from plugins.notion._ntn import NtnResult

    captured = {}
    original = notion_api_call.run_ntn

    def _fake(*a, **kw):
        captured["called"] = True
        return NtnResult(ok=True, data={"results": []})
    notion_api_call.run_ntn = _fake  # type: ignore[attr-defined]
    try:
        out = notion_api_call._handler({"method": "GET", "path": "v1/users/me"})
        parsed = json.loads(out)
        assert parsed["ok"] is True
        assert captured.get("called") is True
    finally:
        notion_api_call.run_ntn = original  # type: ignore[attr-defined]


def test_notion_api_call_rejects_invalid_path() -> None:
    """path 必须 v1/ 开头 — 不允许传 full URL 或 / 前缀。"""
    from plugins.notion.tools import notion_api_call
    out = notion_api_call._handler({"method": "GET", "path": "https://api.notion.com/v1/users/me"})
    parsed = json.loads(out)
    assert parsed["ok"] is False
    assert "v1/" in (parsed.get("error") or "")


def test_notion_api_call_accepts_leading_slash() -> None:
    """``/v1/users/me`` 也接受 (handler 自己 strip 前置 /)。
    """
    from plugins.notion.tools import notion_api_call
    from plugins.notion._ntn import NtnResult

    original = notion_api_call.run_ntn
    captured: dict = {}

    def _fake(*a, **kw):
        captured["args"] = a
        return NtnResult(ok=True, data={})
    notion_api_call.run_ntn = _fake  # type: ignore[attr-defined]
    try:
        out = notion_api_call._handler({"method": "GET", "path": "/v1/users/me"})
        parsed = json.loads(out)
        assert parsed["ok"] is True
        # path 进 run_ntn 时应该已经 strip 前置 "/"
        # cmd = ["api", "v1/users/me"]
        assert captured["args"] == ("api", "v1/users/me")
    finally:
        notion_api_call.run_ntn = original  # type: ignore[attr-defined]


def test_notion_query_database_is_not_dangerous() -> None:
    """database query 是只读 (POST 但语义是 read) — dangerous=False, 不需要 confirm。"""
    from plugins.notion.tools import notion_query_database
    assert notion_query_database.SCHEMA["metadata"].get("dangerous") is False


def test_notion_query_database_validates_database_id() -> None:
    from plugins.notion.tools import notion_query_database
    out = notion_query_database._handler({})
    parsed = json.loads(out)
    assert parsed["ok"] is False
    assert "database_id" in (parsed.get("error") or "")


def test_metadata_has_domain_field() -> None:
    expected_domains = {"api", "database"}
    for s in _load_all_schemas():
        domain = s["metadata"].get("domain")
        assert domain in expected_domains, (
            f"{s['name']}: domain={domain!r} not in {expected_domains}"
        )
