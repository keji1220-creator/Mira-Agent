"""``plugins.obsidian._obsidian`` helper 单元测试.

覆盖:
  - load_vaults — config 缺失 / 损坏 / 正常
  - resolve_vault — 单 / 多 vault / 路径不存在
  - safe_join_in_vault — 路径越狱拒绝 + .md 自动补
  - list_md_files — skip .obsidian / .trash, max_files cap
  - split_yaml_frontmatter — 各种 shape
  - parse_wikilinks — alias / heading / combo
  - parse_checkboxes — open / done / 行号
  - extract_inline_tags / extract_tags_from_frontmatter — list 和 str shape
  - grep_markdown_files — substring + tag filter + 文件 cap
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from plugins.obsidian._obsidian import (
    Vault,
    VaultConfig,
    extract_inline_tags,
    extract_tags_from_frontmatter,
    grep_markdown_files,
    list_md_files,
    load_vaults,
    parse_checkboxes,
    parse_wikilinks,
    resolve_vault,
    safe_join_in_vault,
    split_yaml_frontmatter,
)


# ===========================================================================
# Fixtures
# ===========================================================================


def _write_config(tmp: Path, payload: dict) -> Path:
    p = tmp / "config.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def _make_vault(tmp: Path, vid: str = "work", name: str = "工作笔记") -> Vault:
    vp = tmp / f"vault-{vid}"
    vp.mkdir()
    return Vault(id=vid, path=vp.resolve(), name=name)


# ===========================================================================
# load_vaults
# ===========================================================================


def test_load_vaults_missing_config_returns_empty(tmp_path: Path) -> None:
    cfg = load_vaults(tmp_path / "nope.json")
    assert cfg.vaults == []


def test_load_vaults_malformed_json_returns_empty(tmp_path: Path) -> None:
    p = tmp_path / "config.json"
    p.write_text("not-json{{{", encoding="utf-8")
    cfg = load_vaults(p)
    assert cfg.vaults == []


def test_load_vaults_well_formed_parses(tmp_path: Path) -> None:
    cfg_path = _write_config(tmp_path, {
        "connectors": {
            "obsidian": {
                "vaults": [
                    {"id": "work", "name": "Work", "path": str(tmp_path / "w")},
                    {"id": "personal", "name": "Me", "path": str(tmp_path / "p")},
                ]
            }
        }
    })
    cfg = load_vaults(cfg_path)
    assert len(cfg.vaults) == 2
    assert cfg.by_id("work") is not None
    assert cfg.by_id("personal") is not None
    assert cfg.by_id("missing") is None


def test_load_vaults_skips_invalid_entries(tmp_path: Path) -> None:
    cfg_path = _write_config(tmp_path, {
        "connectors": {
            "obsidian": {
                "vaults": [
                    {"id": "ok", "path": str(tmp_path / "ok")},
                    {"id": ""},  # 缺 path
                    "not a dict",
                    {"path": str(tmp_path / "x")},  # 缺 id
                ]
            }
        }
    })
    cfg = load_vaults(cfg_path)
    assert len(cfg.vaults) == 1
    assert cfg.vaults[0].id == "ok"


# ===========================================================================
# resolve_vault
# ===========================================================================


def test_resolve_vault_no_vaults_configured(tmp_path: Path) -> None:
    cfg = VaultConfig(vaults=[])
    vault, err = resolve_vault(cfg)
    assert vault is None
    assert err is not None
    assert err.error_kind == "VAULT_NOT_CONFIGURED"


def test_resolve_vault_single_vault_no_id(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    cfg = VaultConfig(vaults=[v])
    vault, err = resolve_vault(cfg)
    assert err is None
    assert vault == v


def test_resolve_vault_multi_vault_requires_id(tmp_path: Path) -> None:
    v1 = _make_vault(tmp_path, "a", "A")
    v2 = _make_vault(tmp_path, "b", "B")
    cfg = VaultConfig(vaults=[v1, v2])
    vault, err = resolve_vault(cfg)
    assert vault is None
    assert err is not None
    assert err.error_kind == "PARSE_ERROR"


def test_resolve_vault_by_id(tmp_path: Path) -> None:
    v1 = _make_vault(tmp_path, "a")
    v2 = _make_vault(tmp_path, "b")
    cfg = VaultConfig(vaults=[v1, v2])
    vault, err = resolve_vault(cfg, "b")
    assert err is None
    assert vault is not None
    assert vault.id == "b"


def test_resolve_vault_id_not_found(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    cfg = VaultConfig(vaults=[v])
    vault, err = resolve_vault(cfg, "nope")
    assert vault is None
    assert err is not None
    assert err.error_kind == "VAULT_NOT_FOUND"


def test_resolve_vault_dir_missing(tmp_path: Path) -> None:
    v = Vault(id="ghost", path=tmp_path / "does-not-exist", name="x")
    cfg = VaultConfig(vaults=[v])
    vault, err = resolve_vault(cfg, "ghost")
    assert vault is None
    assert err is not None
    assert err.error_kind == "VAULT_DIR_MISSING"


# ===========================================================================
# safe_join_in_vault
# ===========================================================================


def test_safe_join_basic(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    p, err = safe_join_in_vault(v, "daily/2026-05-21.md")
    assert err is None
    assert p is not None
    assert str(p).endswith("daily/2026-05-21.md")
    assert p.is_relative_to(v.path)


def test_safe_join_auto_appends_md(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    p, _err = safe_join_in_vault(v, "daily/2026-05-21")
    assert p is not None
    assert str(p).endswith(".md")


def test_safe_join_rejects_absolute(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    p, err = safe_join_in_vault(v, "/etc/passwd")
    assert p is None
    assert err is not None
    assert err.error_kind == "PATH_TRAVERSAL"


def test_safe_join_rejects_traversal(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    p, err = safe_join_in_vault(v, "../outside.md")
    assert p is None
    assert err is not None
    assert err.error_kind == "PATH_TRAVERSAL"


def test_safe_join_rejects_empty(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    p, err = safe_join_in_vault(v, "")
    assert p is None
    assert err is not None
    assert err.error_kind == "PARSE_ERROR"


# ===========================================================================
# list_md_files
# ===========================================================================


def test_list_md_files_skips_hidden(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    (v.path / "good.md").write_text("hi")
    (v.path / "ignore.txt").write_text("hi")
    obs_dir = v.path / ".obsidian"
    obs_dir.mkdir()
    (obs_dir / "config.md").write_text("hi")
    files = list_md_files(v)
    rels = {f.name for f in files}
    assert "good.md" in rels
    assert "config.md" not in rels  # in .obsidian, should skip


def test_list_md_files_recurses(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    sub = v.path / "daily"
    sub.mkdir()
    (sub / "2026-05-21.md").write_text("hi")
    files = list_md_files(v)
    names = {f.name for f in files}
    assert "2026-05-21.md" in names


def test_list_md_files_respects_max_cap(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    for i in range(10):
        (v.path / f"n{i}.md").write_text("x")
    files = list_md_files(v, max_files=3)
    assert len(files) == 3


# ===========================================================================
# split_yaml_frontmatter
# ===========================================================================


def test_split_frontmatter_no_frontmatter() -> None:
    fm, body = split_yaml_frontmatter("# hello\nworld\n")
    assert fm == {}
    assert body == "# hello\nworld\n"


def test_split_frontmatter_basic() -> None:
    text = "---\ntitle: foo\nstatus: open\n---\nbody text\n"
    fm, body = split_yaml_frontmatter(text)
    assert fm == {"title": "foo", "status": "open"}
    assert body == "body text\n"


def test_split_frontmatter_with_list() -> None:
    text = "---\ntags: [a, b, c]\n---\nbody\n"
    fm, body = split_yaml_frontmatter(text)
    assert fm["tags"] == ["a", "b", "c"]


def test_split_frontmatter_tags_comma() -> None:
    text = "---\ntags: foo, bar\n---\nbody\n"
    fm, _body = split_yaml_frontmatter(text)
    assert fm["tags"] == ["foo", "bar"]


# ===========================================================================
# parse_wikilinks
# ===========================================================================


def test_parse_wikilinks_basic() -> None:
    body = "see [[Foo]] and also [[Bar|alias]] and [[Baz#H1]] and [[Qux#H2|nick]]"
    wls = parse_wikilinks(body)
    assert len(wls) == 4
    assert wls[0] == {"target": "Foo", "alias": "", "heading": ""}
    assert wls[1] == {"target": "Bar", "alias": "alias", "heading": ""}
    assert wls[2] == {"target": "Baz", "alias": "", "heading": "H1"}
    assert wls[3] == {"target": "Qux", "alias": "nick", "heading": "H2"}


def test_parse_wikilinks_empty_skipped() -> None:
    body = "[[]] [[  ]] [[real]]"
    wls = parse_wikilinks(body)
    assert len(wls) == 1
    assert wls[0]["target"] == "real"


# ===========================================================================
# parse_checkboxes — commitments path
# ===========================================================================


def test_parse_checkboxes_open_done_other() -> None:
    body = "- [ ] foo\n- [x] bar\n- [-] cancelled\n- [/] in progress"
    cbs = parse_checkboxes(body)
    assert len(cbs) == 4
    states = [c["state"] for c in cbs]
    assert states == ["open", "done", "other", "other"]


def test_parse_checkboxes_line_numbers() -> None:
    body = "intro\n\n- [ ] task1\nmiddle\n- [x] task2\n"
    cbs = parse_checkboxes(body)
    assert cbs[0]["text"] == "task1"
    assert cbs[0]["line_number"] == 2  # 0-based: line 2
    assert cbs[1]["text"] == "task2"
    assert cbs[1]["line_number"] == 4


def test_parse_checkboxes_indent_preserved() -> None:
    body = "  - [ ] nested\n* [ ] star bullet\n"
    cbs = parse_checkboxes(body)
    assert cbs[0]["indent"] == "  "
    assert cbs[1]["indent"] == ""


# ===========================================================================
# Tags
# ===========================================================================


def test_extract_inline_tags() -> None:
    body = "this has #foo and #bar/baz tags but not https://x#anchor"
    tags = extract_inline_tags(body)
    assert "#foo" in tags
    assert "#bar/baz" in tags
    assert "#anchor" not in tags


def test_extract_tags_from_frontmatter_string() -> None:
    fm = {"tags": "foo, bar"}
    assert set(extract_tags_from_frontmatter(fm)) == {"#foo", "#bar"}


def test_extract_tags_from_frontmatter_list() -> None:
    fm = {"tags": ["proj", "todo"]}
    assert set(extract_tags_from_frontmatter(fm)) == {"#proj", "#todo"}


def test_extract_tags_handles_missing() -> None:
    assert extract_tags_from_frontmatter({}) == []


# ===========================================================================
# grep_markdown_files
# ===========================================================================


def test_grep_basic_substring(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    (v.path / "a.md").write_text("apple banana cherry\n")
    (v.path / "b.md").write_text("date elderberry\n")
    hits = grep_markdown_files(v, "banana")
    assert len(hits) == 1
    assert hits[0].rel_path == "a.md"


def test_grep_case_insensitive_default(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    (v.path / "a.md").write_text("APPLE\n")
    hits = grep_markdown_files(v, "apple")
    assert len(hits) == 1


def test_grep_with_tag_filter(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    (v.path / "x.md").write_text("---\ntags: [project]\n---\nfound it\n")
    (v.path / "y.md").write_text("---\ntags: [other]\n---\nfound it\n")
    hits = grep_markdown_files(v, "found", tag_filter=["project"])
    assert len(hits) == 1
    assert hits[0].rel_path == "x.md"


def test_grep_respects_max_hits(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    (v.path / "a.md").write_text("hit\nhit\nhit\nhit\nhit\n")
    hits = grep_markdown_files(v, "hit", max_hits=3)
    assert len(hits) == 3


def test_grep_empty_query_returns_empty(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    (v.path / "a.md").write_text("hello")
    assert grep_markdown_files(v, "") == []
