"""obsidian_read_note — 读单个 .md 全文 (含 frontmatter + body).

返回 markdown 原文 + parsed frontmatter + 提取出的 wikilinks / tags /
checkbox tasks, 让 agent 一次 call 拿到全部 useful metadata, 不用再追多次
解析 tool。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict

from .._obsidian import (
    extract_inline_tags,
    extract_tags_from_frontmatter,
    load_vaults,
    parse_checkboxes,
    parse_wikilinks,
    resolve_vault,
    safe_join_in_vault,
    split_yaml_frontmatter,
)
from ._helpers import err_result, ok_result, to_tool_response

logger = logging.getLogger(__name__)


SCHEMA: Dict[str, Any] = {
    "name": "obsidian_read_note",
    "description": (
        "Read a single Obsidian .md note, returning raw markdown + parsed "
        "YAML frontmatter + extracted wikilinks + tags + checkbox tasks. "
        "Use when the user asks 'open the note X' / 'show me note Y' / "
        "'what does my Daily 5/21 note say'.\n\n"
        "PARAMETERS:\n"
        "  - rel_path: path within the vault, e.g. 'daily/2026-05-21.md' "
        "    or 'projects/launch-plan' (.md auto-appended).\n"
        "  - vault_id: which vault (omit for single-vault).\n\n"
        "OUTPUT:\n"
        "  - {ok: true, data: {vault_id, rel_path, frontmatter, body, "
        "    wikilinks: [...], tags: [...], checkboxes: [...]}}\n"
        "  - {ok: false, error_kind, error, remediation} on failure"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "rel_path": {"type": "string", "description": "Note path relative to vault root."},
            "vault_id": {"type": "string"},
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

    vault_id = args.get("vault_id")
    if vault_id is not None and not isinstance(vault_id, str):
        return to_tool_response(err_result("PARSE_ERROR", "vault_id must be a string"))

    cfg = load_vaults()
    vault, err = resolve_vault(cfg, vault_id)
    if err is not None:
        return to_tool_response(err)
    assert vault is not None

    abs_path, err = safe_join_in_vault(vault, rel_path)
    if err is not None:
        return to_tool_response(err)
    assert abs_path is not None

    if not abs_path.exists() or not abs_path.is_file():
        return to_tool_response(err_result(
            "NOT_FOUND",
            f"Note not found at {abs_path.relative_to(vault.path)} in vault {vault.id!r}",
        ))

    try:
        content = abs_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        logger.exception("obsidian_read_note: read failed %s: %s", abs_path, exc)
        return to_tool_response(err_result("IO_ERROR", str(exc)))

    frontmatter, body = split_yaml_frontmatter(content)
    wikilinks = parse_wikilinks(body)
    inline_tags = extract_inline_tags(body)
    fm_tags = extract_tags_from_frontmatter(frontmatter)
    # 合并 frontmatter tag + inline tag, 去重保留顺序
    all_tags: list[str] = []
    seen = set()
    for t in fm_tags + inline_tags:
        if t not in seen:
            seen.add(t)
            all_tags.append(t)
    checkboxes = parse_checkboxes(body)

    payload = {
        "vault_id": vault.id,
        "vault_name": vault.name,
        "rel_path": str(abs_path.relative_to(vault.path)),
        "frontmatter": frontmatter,
        "body": body,
        "wikilinks": wikilinks,
        "tags": all_tags,
        "checkboxes": checkboxes,
        "size_bytes": len(content.encode("utf-8")),
    }
    return to_tool_response(ok_result(payload))


def register(registry: Any) -> None:
    registry.register(
        name="obsidian_read_note",
        toolset="obsidian",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📖",
    )
