"""Obsidian agent tool 注册 + schema + 入参校验测试.

不打实际文件 (除了 tmp_path), 不调 LLM. 重点是确认:
  1. 5 个 tool 都能 import + register 到 fake registry
  2. 每个 tool 的 schema 都合法 (含 name / description / parameters)
  3. handler 在 missing/无效 args 时 graceful return error (不 raise)
  4. 关键 happy path 走通 (含跟 fake config + tmp_path vault)
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

from plugins.obsidian import register_all
from plugins.obsidian.tools import (
    obsidian_append_to_note,
    obsidian_create_note,
    obsidian_get_backlinks,
    obsidian_read_note,
    obsidian_search,
)


# ===========================================================================
# Fake registry
# ===========================================================================


class _FakeRegistry:
    """收集所有 register(...) 调用以便 introspect."""

    def __init__(self) -> None:
        self.records: List[Dict[str, Any]] = []

    def register(self, **kwargs: Any) -> None:
        self.records.append(dict(kwargs))


# ===========================================================================
# Registration
# ===========================================================================


def test_register_all_registers_five_tools() -> None:
    reg = _FakeRegistry()
    n = register_all(reg)
    assert n == 5
    names = {r["name"] for r in reg.records}
    assert names == {
        "obsidian_search",
        "obsidian_read_note",
        "obsidian_create_note",
        "obsidian_append_to_note",
        "obsidian_get_backlinks",
    }


def test_each_tool_has_obsidian_toolset() -> None:
    reg = _FakeRegistry()
    register_all(reg)
    for rec in reg.records:
        assert rec["toolset"] == "obsidian"
        assert isinstance(rec["schema"], dict)
        assert "name" in rec["schema"]
        assert "description" in rec["schema"]
        assert "parameters" in rec["schema"]


def test_schemas_have_required_params_block() -> None:
    """每个 schema['parameters'] 必须是合法 JSON Schema obj 形状."""
    reg = _FakeRegistry()
    register_all(reg)
    for rec in reg.records:
        params = rec["schema"]["parameters"]
        assert params.get("type") == "object"
        assert "properties" in params
        assert isinstance(params["properties"], dict)


def test_destructive_tool_marked_dangerous() -> None:
    """obsidian_append_to_note 是唯一改 user 数据的 tool, dangerous=True."""
    reg = _FakeRegistry()
    register_all(reg)
    by_name = {r["name"]: r for r in reg.records}
    assert by_name["obsidian_append_to_note"]["schema"]["metadata"]["dangerous"] is True
    # 其他 4 个 dangerous=False
    for name in ("obsidian_search", "obsidian_read_note", "obsidian_create_note", "obsidian_get_backlinks"):
        assert by_name[name]["schema"]["metadata"]["dangerous"] is False


# ===========================================================================
# Handler-level: arg validation
# ===========================================================================


def test_search_missing_query_returns_parse_error() -> None:
    raw = obsidian_search._handler({})
    doc = json.loads(raw)
    assert doc["ok"] is False
    assert doc["error_kind"] == "PARSE_ERROR"


def test_read_missing_rel_path_returns_parse_error() -> None:
    raw = obsidian_read_note._handler({})
    doc = json.loads(raw)
    assert doc["ok"] is False
    assert doc["error_kind"] == "PARSE_ERROR"


def test_create_missing_rel_path_returns_parse_error() -> None:
    raw = obsidian_create_note._handler({})
    doc = json.loads(raw)
    assert doc["ok"] is False
    assert doc["error_kind"] == "PARSE_ERROR"


def test_append_without_confirm_returns_confirmation_required() -> None:
    raw = obsidian_append_to_note._handler({
        "rel_path": "x.md", "content": "y",
    })
    doc = json.loads(raw)
    assert doc["ok"] is False
    assert doc["error_kind"] == "CONFIRMATION_REQUIRED"


def test_backlinks_missing_rel_path_returns_parse_error() -> None:
    raw = obsidian_get_backlinks._handler({})
    doc = json.loads(raw)
    assert doc["ok"] is False
    assert doc["error_kind"] == "PARSE_ERROR"


# ===========================================================================
# Happy path with fake config + tmp_path vault
# ===========================================================================


@pytest.fixture
def _tmp_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """造一个 fake config + 单 vault, monkeypatch load_vaults 走它."""
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()

    # monkeypatch load_vaults 所有 module 引用
    from plugins.obsidian._obsidian import Vault, VaultConfig

    def fake_load_vaults(*_args, **_kwargs):
        return VaultConfig(vaults=[Vault(id="t", path=vault_dir, name="Test")])

    for mod in (obsidian_search, obsidian_read_note, obsidian_create_note,
                obsidian_append_to_note, obsidian_get_backlinks):
        monkeypatch.setattr(mod, "load_vaults", fake_load_vaults)

    return vault_dir


def test_create_then_read_roundtrip(_tmp_vault: Path) -> None:
    """create_note 写文件 → read_note 拿回原 content + parsed metadata."""
    # 1. create
    raw = obsidian_create_note._handler({
        "rel_path": "test-note.md",
        "body": "Hello\n\n- [ ] task1\n",
        "frontmatter": {"tags": ["proj"], "status": "open"},
    })
    doc = json.loads(raw)
    assert doc["ok"] is True
    assert doc["data"]["rel_path"] == "test-note.md"
    # 文件 should exist
    assert (_tmp_vault / "test-note.md").exists()

    # 2. read
    raw = obsidian_read_note._handler({"rel_path": "test-note.md"})
    doc = json.loads(raw)
    assert doc["ok"] is True
    data = doc["data"]
    assert data["rel_path"] == "test-note.md"
    assert "Hello" in data["body"]
    assert data["frontmatter"]["status"] == "open"
    assert "#proj" in data["tags"]
    assert len(data["checkboxes"]) == 1
    assert data["checkboxes"][0]["state"] == "open"
    assert data["checkboxes"][0]["text"] == "task1"


def test_create_refuses_existing(_tmp_vault: Path) -> None:
    (_tmp_vault / "exists.md").write_text("hi\n")
    raw = obsidian_create_note._handler({"rel_path": "exists.md", "body": "x"})
    doc = json.loads(raw)
    assert doc["ok"] is False
    assert doc["error_kind"] == "ALREADY_EXISTS"


def test_append_to_existing(_tmp_vault: Path) -> None:
    (_tmp_vault / "log.md").write_text("entry1\n")
    raw = obsidian_append_to_note._handler({
        "rel_path": "log.md",
        "content": "entry2\n",
        "confirm": True,
    })
    doc = json.loads(raw)
    assert doc["ok"] is True
    content = (_tmp_vault / "log.md").read_text()
    assert "entry1" in content
    assert "entry2" in content


def test_append_missing_file(_tmp_vault: Path) -> None:
    raw = obsidian_append_to_note._handler({
        "rel_path": "nope.md", "content": "x", "confirm": True,
    })
    doc = json.loads(raw)
    assert doc["ok"] is False
    assert doc["error_kind"] == "NOT_FOUND"


def test_search_finds_substring(_tmp_vault: Path) -> None:
    (_tmp_vault / "a.md").write_text("project alpha launch")
    (_tmp_vault / "b.md").write_text("project beta archived")
    raw = obsidian_search._handler({"query": "alpha"})
    doc = json.loads(raw)
    assert doc["ok"] is True
    assert doc["data"]["total"] == 1
    assert doc["data"]["hits"][0]["rel_path"] == "a.md"


def test_search_with_tag_filter(_tmp_vault: Path) -> None:
    (_tmp_vault / "a.md").write_text("---\ntags: [keep]\n---\ntarget here\n")
    (_tmp_vault / "b.md").write_text("---\ntags: [other]\n---\ntarget here\n")
    raw = obsidian_search._handler({"query": "target", "tag_filter": ["keep"]})
    doc = json.loads(raw)
    assert doc["ok"] is True
    assert doc["data"]["total"] == 1
    assert doc["data"]["hits"][0]["rel_path"] == "a.md"


def test_backlinks_basic(_tmp_vault: Path) -> None:
    """note B 链到 A, get_backlinks('A') 应该返回 B."""
    (_tmp_vault / "A.md").write_text("standalone\n")
    (_tmp_vault / "B.md").write_text("hello [[A]] world\n")
    raw = obsidian_get_backlinks._handler({"rel_path": "A.md"})
    doc = json.loads(raw)
    assert doc["ok"] is True
    assert doc["data"]["total"] == 1
    assert doc["data"]["backlinks"][0]["from_rel_path"] == "B.md"


def test_backlinks_does_not_self_link(_tmp_vault: Path) -> None:
    """A 自己提了 [[A]] 不该返回自己."""
    (_tmp_vault / "A.md").write_text("see [[A]]\n")
    raw = obsidian_get_backlinks._handler({"rel_path": "A.md"})
    doc = json.loads(raw)
    assert doc["ok"] is True
    assert doc["data"]["total"] == 0


def test_path_traversal_rejected(_tmp_vault: Path) -> None:
    raw = obsidian_read_note._handler({"rel_path": "../../etc/passwd"})
    doc = json.loads(raw)
    assert doc["ok"] is False
    assert doc["error_kind"] == "PATH_TRAVERSAL"
