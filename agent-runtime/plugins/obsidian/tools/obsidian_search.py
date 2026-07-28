"""obsidian_search — 全 vault grep + 可选 tag filter.

跟 obsidian 内置 "Search" 命令行为类似 (但走 daemon, 不需要 obsidian 打开).
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List

from .._obsidian import (
    GrepHit,
    grep_markdown_files,
    load_vaults,
    resolve_vault,
)
from ._helpers import err_result, ok_result, to_tool_response

logger = logging.getLogger(__name__)


SCHEMA: Dict[str, Any] = {
    "name": "obsidian_search",
    "description": (
        "Full-text search across the user's Obsidian vault(s). Substring "
        "matching (case-insensitive by default), with optional frontmatter "
        "tag filter. Use when the user asks 'find my note about X' / "
        "'search obsidian for X' / '找一下笔记里写过的 Y'.\n\n"
        "PARAMETERS:\n"
        "  - query: search keyword (string). Required.\n"
        "  - vault_id: which vault to search (omit if only one vault "
        "    configured). Use first if user has only one.\n"
        "  - tag_filter: optional list of tags to limit search (e.g. "
        "    ['project', 'todo']). Both '#tag' and 'tag' accepted.\n"
        "  - case_sensitive: default false.\n"
        "  - max_hits: default 50, cap 200.\n\n"
        "OUTPUT:\n"
        "  - {ok: true, data: {vault_id, query, total, hits: [{rel_path, "
        "    line_number, line_text, matched}]}}\n"
        "  - {ok: false, error_kind, error, remediation} on failure"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search keyword."},
            "vault_id": {
                "type": "string",
                "description": "Vault id from settings; omit for single-vault setup.",
            },
            "tag_filter": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional tag list filter (frontmatter or inline #tag).",
            },
            "case_sensitive": {"type": "boolean", "default": False},
            "max_hits": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
        },
        "required": ["query"],
    },
    "metadata": {"domain": "obsidian", "dangerous": False},
}


def _hit_to_dict(hit: GrepHit) -> Dict[str, Any]:
    return {
        "rel_path": hit.rel_path,
        "line_number": hit.line_number,
        "line_text": hit.line_text,
        "matched": hit.matched,
    }


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}

    query = (args.get("query") or "").strip()
    if not query:
        return to_tool_response(err_result("PARSE_ERROR", "query is required"))

    vault_id = args.get("vault_id")
    if vault_id is not None and not isinstance(vault_id, str):
        return to_tool_response(err_result("PARSE_ERROR", "vault_id must be a string"))

    tag_filter = args.get("tag_filter")
    if tag_filter is not None and not isinstance(tag_filter, list):
        return to_tool_response(err_result("PARSE_ERROR", "tag_filter must be a list"))

    case_sensitive = bool(args.get("case_sensitive", False))
    max_hits = int(args.get("max_hits") or 50)
    max_hits = max(1, min(200, max_hits))

    cfg = load_vaults()
    vault, err = resolve_vault(cfg, vault_id)
    if err is not None:
        return to_tool_response(err)
    assert vault is not None

    try:
        hits = grep_markdown_files(
            vault,
            query,
            case_sensitive=case_sensitive,
            tag_filter=[str(t) for t in (tag_filter or [])] or None,
            max_hits=max_hits,
        )
    except Exception as exc:
        logger.exception("obsidian_search: grep failed in vault=%s: %s", vault.id, exc)
        return to_tool_response(err_result("IO_ERROR", str(exc)))

    payload = {
        "vault_id": vault.id,
        "vault_name": vault.name,
        "query": query,
        "total": len(hits),
        "hits": [_hit_to_dict(h) for h in hits],
    }
    return to_tool_response(ok_result(payload))


def register(registry: Any) -> None:
    registry.register(
        name="obsidian_search",
        toolset="obsidian",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🔎",
    )
