"""Unit tests for the feishu wiki agent tools.

Covers (no real lark-cli):
  - schema/name/registration sanity
  - argv composition for the success path
  - validation errors return structured ``ok: false`` payloads
  - error classification (auth / scope / network) is passed through
    to_tool_response by the shared ``_lark`` helper

These tests run in <1s and don't need lark-cli installed or feishu
OAuth completed. They lock in the shared tool contract: SCHEMA, handler
shape, and register(registry).
"""
from __future__ import annotations

import json
from typing import Any, Dict, List
from unittest import mock

import pytest

from plugins.feishu._lark import LarkResult
from plugins.feishu.tools import (
    feishu_wiki_create_node as wiki_create_node,
    feishu_wiki_read_node as wiki_read_node,
    feishu_wiki_search as wiki_search,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class _FakeRegistry:
    """Records every register call so tests can assert the wiring."""

    def __init__(self) -> None:
        self.registered: List[Dict[str, Any]] = []

    def register(self, **kwargs: Any) -> None:
        self.registered.append(kwargs)


def _ok_result(data: Any) -> LarkResult:
    return LarkResult(
        ok=True, data=data, raw_stdout=json.dumps(data),
        raw_stderr="", code=0,
    )


def _err_result(kind: str, msg: str = "boom") -> LarkResult:
    return LarkResult(
        ok=False, data=None, raw_stdout="", raw_stderr=msg,
        code=1, error_kind=kind, error=msg,
    )


# ===========================================================================
# feishu_wiki_search
# ===========================================================================

def test_wiki_search_schema_and_register():
    reg = _FakeRegistry()
    wiki_search.register(reg)
    assert len(reg.registered) == 1
    entry = reg.registered[0]
    assert entry["name"] == "feishu_wiki_search"
    assert entry["toolset"] == "feishu"
    assert entry["schema"]["name"] == "feishu_wiki_search"
    assert entry["schema"]["metadata"]["domain"] == "wiki"
    assert entry["schema"]["metadata"]["dangerous"] is False
    assert "query" in entry["schema"]["parameters"]["required"]


def test_wiki_search_success_passes_argv_and_params():
    captured: Dict[str, Any] = {}

    def fake_run(args, **kwargs):
        captured["args"] = list(args)
        captured["kwargs"] = kwargs
        return _ok_result({"results": [{"title": "Architecture", "node_token": "wikxyz"}]})

    with mock.patch.object(wiki_search, "run_lark", side_effect=fake_run):
        out = wiki_search._handler({"query": "架构", "space_id": "space_123", "max_results": 5})

    # wiki search → `drive +search --doc-types wiki --space-ids`.
    args = captured["args"]
    assert args[:2] == ["drive", "+search"]
    assert "--query" in args and args[args.index("--query") + 1] == "架构"
    assert "--doc-types" in args
    assert args[args.index("--doc-types") + 1] == "wiki"
    assert "--space-ids" in args
    assert args[args.index("--space-ids") + 1] == "space_123"
    assert "--page-size" in args
    assert args[args.index("--page-size") + 1] == "5"
    body = json.loads(out)
    assert body["ok"] is True
    assert body["data"]["results"][0]["node_token"] == "wikxyz"


def test_wiki_search_omits_space_id_when_missing():
    captured: Dict[str, Any] = {}

    def fake_run(args, **kwargs):
        captured["args"] = list(args)
        return _ok_result({"results": []})

    with mock.patch.object(wiki_search, "run_lark", side_effect=fake_run):
        wiki_search._handler({"query": "hello"})

    # --space-ids omitted when space_id is absent.
    assert "--space-ids" not in captured["args"]
    # Default max_results = 10 → --page-size 10
    assert captured["args"][captured["args"].index("--page-size") + 1] == "10"


def test_wiki_search_clamps_max_results():
    captured: Dict[str, Any] = {}

    def fake_run(args, **kwargs):
        captured["args"] = list(args)
        return _ok_result({"results": []})

    with mock.patch.object(wiki_search, "run_lark", side_effect=fake_run):
        wiki_search._handler({"query": "q", "max_results": 9999})
    args = captured["args"]
    assert args[args.index("--page-size") + 1] == "50"

    with mock.patch.object(wiki_search, "run_lark", side_effect=fake_run):
        wiki_search._handler({"query": "q", "max_results": -1})
    args = captured["args"]
    assert args[args.index("--page-size") + 1] == "1"


def test_wiki_search_validation_empty_query():
    out = wiki_search._handler({"query": "   "})
    body = json.loads(out)
    assert body["ok"] is False
    assert body["error_kind"] == "GENERIC"
    assert "query" in body["error"]


def test_wiki_search_non_dict_args_treated_as_empty():
    # Handler must never raise; bad input → validation error response.
    out = wiki_search._handler("not a dict")  # type: ignore[arg-type]
    body = json.loads(out)
    assert body["ok"] is False


def test_wiki_search_lark_error_passes_through():
    with mock.patch.object(
        wiki_search, "run_lark", return_value=_err_result("AUTH_EXPIRED"),
    ):
        out = wiki_search._handler({"query": "q"})
    body = json.loads(out)
    assert body["ok"] is False
    assert body["error_kind"] == "AUTH_EXPIRED"
    assert "auth login" in body["remediation"]


# ===========================================================================
# feishu_wiki_read_node
# ===========================================================================

def test_wiki_read_node_schema_and_register():
    reg = _FakeRegistry()
    wiki_read_node.register(reg)
    assert len(reg.registered) == 1
    entry = reg.registered[0]
    assert entry["name"] == "feishu_wiki_read_node"
    assert entry["schema"]["name"] == "feishu_wiki_read_node"
    assert entry["schema"]["metadata"]["domain"] == "wiki"
    assert entry["schema"]["metadata"]["dangerous"] is False
    assert entry["schema"]["parameters"]["required"] == ["node_token"]


def test_wiki_read_node_success_returns_markdown():
    captured: Dict[str, Any] = {}

    def fake_run(args, **kwargs):
        captured["args"] = list(args)
        captured["params"] = kwargs.get("params") or {}
        return _ok_result({
            "title": "Architecture",
            "content_markdown": "# Architecture\n\nstuff",
            "obj_type": "docx",
            "obj_token": "doxabc",
        })

    with mock.patch.object(wiki_read_node, "run_lark", side_effect=fake_run):
        out = wiki_read_node._handler({"node_token": "wikxyz"})

    # raw `wiki spaces get_node` with --params (param: "token").
    assert captured["args"] == ["wiki", "spaces", "get_node"]
    assert captured["params"]["token"] == "wikxyz"
    body = json.loads(out)
    assert body["ok"] is True
    assert body["data"]["content_markdown"].startswith("# Architecture")


def test_wiki_read_node_validation_empty_token():
    out = wiki_read_node._handler({"node_token": "   "})
    body = json.loads(out)
    assert body["ok"] is False
    assert body["error_kind"] == "GENERIC"
    assert "node_token" in body["error"]


def test_wiki_read_node_non_dict_args_safe():
    out = wiki_read_node._handler(None)  # type: ignore[arg-type]
    body = json.loads(out)
    assert body["ok"] is False


def test_wiki_read_node_scope_missing_classified():
    with mock.patch.object(
        wiki_read_node, "run_lark",
        return_value=_err_result("SCOPE_MISSING", "scope required: wiki:wiki.readonly"),
    ):
        out = wiki_read_node._handler({"node_token": "wikxyz"})
    body = json.loads(out)
    assert body["ok"] is False
    assert body["error_kind"] == "SCOPE_MISSING"
    assert "scope" in body["remediation"].lower()


# ===========================================================================
# feishu_wiki_create_node
# ===========================================================================

def test_wiki_create_node_schema_and_register():
    reg = _FakeRegistry()
    wiki_create_node.register(reg)
    assert len(reg.registered) == 1
    entry = reg.registered[0]
    assert entry["name"] == "feishu_wiki_create_node"
    assert entry["schema"]["name"] == "feishu_wiki_create_node"
    assert entry["schema"]["metadata"]["domain"] == "wiki"
    # Per spec, none of the 3 wiki tools are flagged dangerous.
    assert entry["schema"]["metadata"]["dangerous"] is False
    assert sorted(entry["schema"]["parameters"]["required"]) == sorted(
        ["space_id", "parent_token", "title", "content"]
    )


def test_wiki_create_node_success_sends_body():
    captured: Dict[str, Any] = {}

    def fake_run(args, **kwargs):
        captured["args"] = list(args)
        return _ok_result({
            "node_token": "wiknew",
            "obj_token": "doxnew",
            "obj_type": "docx",
            "url": "https://example.feishu.cn/wiki/wiknew",
        })

    with mock.patch.object(wiki_create_node, "run_lark", side_effect=fake_run):
        out = wiki_create_node._handler({
            "space_id": "space_1",
            "parent_token": "wikparent",
            "title": "新页面",
            "content": "# 标题\n\n正文",
        })

    # `wiki +node-create` (NOT +create-node) with flat flags.
    # Content is NOT accepted by the verb; caller must chain `docs +update`.
    assert captured["args"] == [
        "wiki", "+node-create",
        "--title", "新页面",
        "--space-id", "space_1",
        "--parent-node-token", "wikparent",
    ]

    resp = json.loads(out)
    assert resp["ok"] is True
    assert resp["data"]["node_token"] == "wiknew"


@pytest.mark.parametrize(
    "args,missing",
    [
        ({"parent_token": "p", "title": "t", "content": "c"}, "space_id"),
        ({"space_id": "s", "title": "t", "content": "c"}, "parent_token"),
        ({"space_id": "s", "parent_token": "p", "content": "c"}, "title"),
        ({"space_id": "s", "parent_token": "p", "title": "t"}, "content"),
        # Whitespace-only is treated as missing
        ({"space_id": "  ", "parent_token": "p", "title": "t", "content": "c"}, "space_id"),
    ],
)
def test_wiki_create_node_validation(args, missing):
    out = wiki_create_node._handler(args)
    body = json.loads(out)
    assert body["ok"] is False, f"expected ok=False when {missing} missing"
    assert body["error_kind"] == "GENERIC"


def test_wiki_create_node_does_not_raise_on_bad_args():
    out = wiki_create_node._handler({})
    body = json.loads(out)
    assert body["ok"] is False
    # Validates the contract that handlers MUST NOT raise (template note).


def test_wiki_create_node_network_error_passes_through():
    with mock.patch.object(
        wiki_create_node, "run_lark",
        return_value=_err_result("NETWORK", "etimedout"),
    ):
        out = wiki_create_node._handler({
            "space_id": "s", "parent_token": "p",
            "title": "t", "content": "c",
        })
    body = json.loads(out)
    assert body["ok"] is False
    assert body["error_kind"] == "NETWORK"


# ===========================================================================
# Module-level imports — sanity that each tool module exposes the trio.
# ===========================================================================

def test_each_wiki_tool_exports_schema_handler_register():
    """Every per-tool module exposes ``SCHEMA`` (or compatible alias),
    ``_handler`` (or ``handler``), and ``register``. Locks the contract
    sibling sub-agents extend."""
    for mod in (wiki_search, wiki_read_node, wiki_create_node):
        assert getattr(mod, "SCHEMA", None) is not None
        # Handler is conventionally named ``_handler`` in this codebase
        # (private to the module, exercised via the registry callback).
        assert callable(getattr(mod, "_handler", None))
        assert callable(getattr(mod, "register", None))
