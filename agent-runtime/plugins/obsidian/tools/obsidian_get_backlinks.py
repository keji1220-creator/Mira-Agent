"""obsidian_get_backlinks — 解析整 vault, 找谁链接了某个 note.

实现方式: 扫全部 .md 文件, 对每个文件 parse_wikilinks, 收集 target 等于
目标 note (按 basename 或 rel_path 匹配) 的所有 source.

⚠ 性能注意: O(n) 扫整个 vault；大型 vault 的运行时间会随 note 数量增长。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List

from .._obsidian import (
    list_md_files,
    load_vaults,
    parse_wikilinks,
    resolve_vault,
    safe_join_in_vault,
    split_yaml_frontmatter,
)
from ._helpers import err_result, ok_result, to_tool_response

logger = logging.getLogger(__name__)


SCHEMA: Dict[str, Any] = {
    "name": "obsidian_get_backlinks",
    "description": (
        "Find all notes that link to a given Obsidian note via [[wikilink]] "
        "syntax. Returns each backlinking note's rel_path + the line where "
        "the link appears. Use when the user asks 'which notes link to X' / "
        "'find references to X' / '看看哪些笔记引用了这个'.\n\n"
        "PARAMETERS:\n"
        "  - rel_path: target note (the one being linked TO).\n"
        "  - vault_id: which vault.\n"
        "  - match_mode: 'basename' (default — matches [[X]] where X equals "
        "    note's filename without .md) or 'full_path' (matches the full "
        "    relative path).\n\n"
        "OUTPUT:\n"
        "  - {ok: true, data: {vault_id, target_rel_path, total, "
        "    backlinks: [{from_rel_path, line_number, link_text, alias, "
        "    heading}]}}\n"
        "  - {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "rel_path": {"type": "string"},
            "vault_id": {"type": "string"},
            "match_mode": {
                "type": "string",
                "enum": ["basename", "full_path"],
                "default": "basename",
            },
        },
        "required": ["rel_path"],
    },
    "metadata": {"domain": "obsidian", "dangerous": False},
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}

    rel_path = (args.get("rel_path") or "").strip()
    if not rel_path:
        return to_tool_response(err_result("PARSE_ERROR", "rel_path is required"))

    match_mode = (args.get("match_mode") or "basename").lower()
    if match_mode not in ("basename", "full_path"):
        return to_tool_response(err_result("PARSE_ERROR", "match_mode must be basename or full_path"))

    vault_id = args.get("vault_id")
    if vault_id is not None and not isinstance(vault_id, str):
        return to_tool_response(err_result("PARSE_ERROR", "vault_id must be a string"))

    cfg = load_vaults()
    vault, err = resolve_vault(cfg, vault_id)
    if err is not None:
        return to_tool_response(err)
    assert vault is not None

    target_abs, err = safe_join_in_vault(vault, rel_path)
    if err is not None:
        return to_tool_response(err)
    assert target_abs is not None
    target_rel = str(target_abs.relative_to(vault.path))
    target_basename = target_abs.stem  # filename 不带 .md

    # Note: 我们 *不* 要求 target note 存在 —— obsidian 允许指向尚未创建的
    # note 的链接 ("unresolved link"); 用户问 "谁会链接到我计划要创建的
    # 笔记" 是合理 use case. 所以这里不检查 target_abs.exists().

    backlinks: List[Dict[str, Any]] = []
    for fpath in list_md_files(vault, max_files=5000):
        if fpath == target_abs:
            continue  # 跳过 self-link
        try:
            content = fpath.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            logger.debug("obsidian_get_backlinks: skip unreadable %s: %s", fpath, exc)
            continue
        _fm, body = split_yaml_frontmatter(content)
        wls = parse_wikilinks(body)
        if not wls:
            continue
        from_rel = str(fpath.relative_to(vault.path))
        # 逐 link 匹配; 命中时算出 line_number (这层需要一次扫一遍 body)
        for wl in wls:
            target = wl["target"]
            if match_mode == "basename":
                if target != target_basename:
                    continue
            else:  # full_path
                # 允许带或不带 .md
                normalized = target if target.endswith(".md") else target + ".md"
                if normalized != target_rel:
                    continue
            # find line: 简单 find ``[[<target>`` —— 不是 100% precise (注释
            # 里也算), 但对 backlink list 来说够用
            needle = f"[[{target}"
            line_no = _line_number_of_substring(body, needle)
            backlinks.append({
                "from_rel_path": from_rel,
                "line_number": line_no,
                "link_text": target,
                "alias": wl.get("alias", ""),
                "heading": wl.get("heading", ""),
            })

    payload = {
        "vault_id": vault.id,
        "target_rel_path": target_rel,
        "match_mode": match_mode,
        "total": len(backlinks),
        "backlinks": backlinks,
    }
    return to_tool_response(ok_result(payload))


def _line_number_of_substring(body: str, needle: str) -> int:
    idx = body.find(needle)
    if idx < 0:
        return -1
    return body[:idx].count("\n")


def register(registry: Any) -> None:
    registry.register(
        name="obsidian_get_backlinks",
        toolset="obsidian",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🔗",
    )
