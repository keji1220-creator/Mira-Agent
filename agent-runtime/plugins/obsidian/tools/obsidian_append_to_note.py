"""obsidian_append_to_note — 把 markdown 追加到现有 note 末尾.

destructive=True, 但因为是 "append" 而非 "overwrite", 风险较低; 仍然要求
``confirm`` 显式 OK 才能跑 (跟 feishu destructive tool convention 一致).
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._obsidian import load_vaults, resolve_vault, safe_join_in_vault
from ._helpers import err_result, ok_result, to_tool_response

logger = logging.getLogger(__name__)


SCHEMA: Dict[str, Any] = {
    "name": "obsidian_append_to_note",
    "description": (
        "Append markdown content to the end of an existing Obsidian .md "
        "note. Refuses if the note doesn't exist (use obsidian_create_note "
        "first). Optionally prepends a separator (e.g. timestamped heading) "
        "before the new content. Use when the user says '加到 X 笔记最后' / "
        "'append this to my Y note'.\n\n"
        "PARAMETERS:\n"
        "  - rel_path: existing note path.\n"
        "  - content: markdown to append.\n"
        "  - prefix: optional separator/heading prepended to content "
        "    (e.g. '\\n## 2026-05-21 thoughts\\n').\n"
        "  - confirm: must be true (this tool modifies user data).\n"
        "  - vault_id: which vault.\n\n"
        "OUTPUT:\n"
        "  - {ok: true, data: {vault_id, rel_path, appended_bytes, "
        "    total_bytes}}\n"
        "  - {ok: false, error_kind: 'CONFIRMATION_REQUIRED' | "
        "    'NOT_FOUND' | ...}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "rel_path": {"type": "string"},
            "content": {"type": "string"},
            "prefix": {"type": "string", "default": ""},
            "confirm": {"type": "boolean", "default": False},
            "vault_id": {"type": "string"},
        },
        "required": ["rel_path", "content"],
    },
    "metadata": {"domain": "obsidian", "dangerous": True},
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}

    if not args.get("confirm"):
        return to_tool_response(err_result(
            "CONFIRMATION_REQUIRED",
            "This tool modifies user data. Re-call with confirm=true after user OK.",
        ))

    rel_path = (args.get("rel_path") or "").strip()
    if not rel_path:
        return to_tool_response(err_result("PARSE_ERROR", "rel_path is required"))

    content = args.get("content")
    if not isinstance(content, str) or not content:
        return to_tool_response(err_result("PARSE_ERROR", "content must be a non-empty string"))

    prefix = args.get("prefix") or ""
    if not isinstance(prefix, str):
        return to_tool_response(err_result("PARSE_ERROR", "prefix must be a string"))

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
            f"Note not found at {abs_path.relative_to(vault.path)}; use obsidian_create_note first.",
        ))

    try:
        existing = abs_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        logger.exception("obsidian_append_to_note: read existing %s failed: %s", abs_path, exc)
        return to_tool_response(err_result("IO_ERROR", str(exc)))

    # 拼接: existing + (开头加 \n 如果原文不以 \n 结尾) + prefix + content
    appended_block = prefix + content
    if not appended_block.endswith("\n"):
        appended_block += "\n"
    if existing and not existing.endswith("\n"):
        existing = existing + "\n"
    new_content = existing + appended_block

    try:
        # 原子写: 写 .tmp + rename, 防 partial write
        tmp = abs_path.with_suffix(abs_path.suffix + ".tmp")
        tmp.write_text(new_content, encoding="utf-8")
        tmp.replace(abs_path)
    except Exception as exc:
        logger.exception("obsidian_append_to_note: write %s failed: %s", abs_path, exc)
        return to_tool_response(err_result("IO_ERROR", str(exc)))

    payload = {
        "vault_id": vault.id,
        "rel_path": str(abs_path.relative_to(vault.path)),
        "appended_bytes": len(appended_block.encode("utf-8")),
        "total_bytes": len(new_content.encode("utf-8")),
    }
    return to_tool_response(ok_result(payload))


def register(registry: Any) -> None:
    registry.register(
        name="obsidian_append_to_note",
        toolset="obsidian",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="➕",
    )
