"""obsidian_create_note — 创建一个新 .md 文件 (refuse-on-exists).

destructive=False (因为只 create, 不覆盖 — 已存在直接报错 + 让 user 用
``obsidian_append_to_note`` 显式追加).
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._obsidian import load_vaults, resolve_vault, safe_join_in_vault
from ._helpers import err_result, ok_result, to_tool_response

logger = logging.getLogger(__name__)


SCHEMA: Dict[str, Any] = {
    "name": "obsidian_create_note",
    "description": (
        "Create a new Obsidian .md note. Refuses if the file already exists "
        "(use obsidian_append_to_note to add to an existing note). "
        "Optionally takes a YAML frontmatter dict + initial body markdown. "
        "Use when the user says '帮我建一个 obsidian 笔记 X' / 'create a "
        "note about Y in obsidian'.\n\n"
        "PARAMETERS:\n"
        "  - rel_path: path relative to vault root (.md auto-appended).\n"
        "  - body: initial markdown body (optional, default empty).\n"
        "  - frontmatter: optional dict of YAML frontmatter fields, e.g. "
        "    {tags: ['project'], status: 'open'}.\n"
        "  - vault_id: which vault (omit for single-vault).\n\n"
        "OUTPUT:\n"
        "  - {ok: true, data: {vault_id, rel_path, size_bytes}}\n"
        "  - {ok: false, error_kind: 'ALREADY_EXISTS' | ...} on failure"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "rel_path": {"type": "string"},
            "body": {"type": "string", "default": ""},
            "frontmatter": {"type": "object"},
            "vault_id": {"type": "string"},
        },
        "required": ["rel_path"],
    },
    "metadata": {"domain": "obsidian", "dangerous": False},
}


def _format_frontmatter(fm: Dict[str, Any]) -> str:
    """把 dict 序列化成 YAML frontmatter block. 不依赖 PyYAML — connector
    skill 在 minimal venv 可能没装. 仅支持 plain str / list[str] / int / bool /
    None — 嵌套 dict 直接 str() (跟 ``split_yaml_frontmatter`` 解析能力对齐)。
    """
    if not fm:
        return ""
    lines = ["---"]
    for k, v in fm.items():
        if v is None:
            lines.append(f"{k}:")
        elif isinstance(v, list):
            # 用 inline list 风格: ``key: [a, b, c]``
            inner = ", ".join(str(x) for x in v)
            lines.append(f"{k}: [{inner}]")
        elif isinstance(v, bool):
            lines.append(f"{k}: {'true' if v else 'false'}")
        elif isinstance(v, (int, float)):
            lines.append(f"{k}: {v}")
        else:
            sval = str(v).replace("\n", " ")
            # 若包含特殊字符 (冒号 / 中文标点), quote 起来更安全
            if ":" in sval or sval.startswith(("-", "*", "?", "&", "!", "#")):
                sval = f'"{sval}"'
            lines.append(f"{k}: {sval}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}

    rel_path = (args.get("rel_path") or "").strip()
    if not rel_path:
        return to_tool_response(err_result("PARSE_ERROR", "rel_path is required"))

    body = args.get("body") or ""
    if not isinstance(body, str):
        return to_tool_response(err_result("PARSE_ERROR", "body must be a string"))

    frontmatter = args.get("frontmatter")
    if frontmatter is not None and not isinstance(frontmatter, dict):
        return to_tool_response(err_result("PARSE_ERROR", "frontmatter must be a dict"))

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

    if abs_path.exists():
        return to_tool_response(err_result(
            "ALREADY_EXISTS",
            f"Note already exists at {abs_path.relative_to(vault.path)}; use obsidian_append_to_note instead.",
        ))

    # 组装最终内容
    fm_block = _format_frontmatter(frontmatter or {})
    final_content = fm_block + body
    # 末尾保证一个 \n (跟人手写 markdown convention 一致)
    if not final_content.endswith("\n"):
        final_content += "\n"

    try:
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_text(final_content, encoding="utf-8")
    except Exception as exc:
        logger.exception("obsidian_create_note: write failed %s: %s", abs_path, exc)
        return to_tool_response(err_result("IO_ERROR", str(exc)))

    payload = {
        "vault_id": vault.id,
        "rel_path": str(abs_path.relative_to(vault.path)),
        "size_bytes": len(final_content.encode("utf-8")),
    }
    return to_tool_response(ok_result(payload))


def register(registry: Any) -> None:
    registry.register(
        name="obsidian_create_note",
        toolset="obsidian",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📝",
    )
