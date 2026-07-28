"""Obsidian tool 共享 helper.

跟 ``plugins/feishu/_lark.py`` 的 ``to_tool_response`` 同思路 —— 把
:class:`ObsidianResult` 序列化成 JSON 字符串返回给 model. 错误带 remediation
suggestion 让 LLM 能给用户清晰指引.

为什么不 reuse feishu helpers: feishu helpers 是 ``LarkResult`` 强耦合,
schema 略不一样。这里独立, 跟 ARCHITECTURE.md "不要 cross-connector import"
原则一致。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from .._obsidian import ObsidianResult

logger = logging.getLogger(__name__)


__all__ = ["to_tool_response", "ok_result", "err_result", "remediation_for"]


def to_tool_response(result: ObsidianResult) -> str:
    """ObsidianResult → JSON string returned to the model."""
    if result.ok:
        return json.dumps({"ok": True, "data": result.data}, ensure_ascii=False)
    return json.dumps(
        {
            "ok": False,
            "error_kind": result.error_kind,
            "error": result.error,
            "remediation": remediation_for(result.error_kind),
        },
        ensure_ascii=False,
    )


def ok_result(data: Any = None) -> ObsidianResult:
    return ObsidianResult(ok=True, data=data)


def err_result(kind: str, msg: str) -> ObsidianResult:
    return ObsidianResult(ok=False, error_kind=kind, error=msg)


def remediation_for(kind: Optional[str]) -> str:
    """Return a user-facing one-line remediation suggestion."""
    if kind == "VAULT_NOT_CONFIGURED":
        return (
            "Open Focus Guardian → Settings → Connectors → Obsidian, "
            "then click 'Add Vault' to point at your vault folder."
        )
    if kind == "VAULT_NOT_FOUND":
        return "Verify vault_id matches a configured vault. List with obsidian_search (vault_id omitted, single-vault setup)."
    if kind == "VAULT_DIR_MISSING":
        return "The vault path on disk doesn't exist. Re-pick the folder in Settings → Connectors → Obsidian."
    if kind == "PATH_TRAVERSAL":
        return "Use a path relative to the vault root (no leading slash, no '..')."
    if kind == "NOT_FOUND":
        return "Confirm the note path. Use obsidian_search to find candidates."
    if kind == "PARSE_ERROR":
        return "Re-call with correctly-shaped arguments per the tool schema."
    if kind == "IO_ERROR":
        return "Check filesystem permissions on the vault folder. Retry."
    return "Inspect the error message; if persistent, file a bug."
