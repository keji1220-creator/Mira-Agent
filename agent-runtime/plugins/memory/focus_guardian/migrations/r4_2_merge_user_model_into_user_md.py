"""Compatibility migration: user_model.md → USER.md merge.

Older installations may have user profile data in two sources:
  - ~/.hermes/memories/USER.md (MemoryStore 通道 1)
  - ~/.focusguardian/memory/core/user_model.md (FG provider 通道 2)

Silent drift 风险:两边可能描述同一个用户但各自演化。本 migration 合并到
USER.md (唯一权威 source)。本 migration 把已有 user_model.md 内容 append
到 USER.md 末尾,标注合并源头。

设计选择:
- **保留 user_model.md 文件不删** ── 兼容旧的 dream pipeline。
- **idempotent** ── 用兼容 sentinel marker 标记已合并，二次运行直接 skip。
- **不写空内容** ── user_model.md 若只是 default seed (DEFAULTS 中的占位),
  跳过 merge,避免在 USER.md 中塞无用的"(初始为空)"提示。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Compatibility sentinel: existing installations may already contain this
# exact marker, so its value must remain stable.
_MERGE_MARKER = "<!-- r4.2-merged: user_model.md -->"

# user_model.md 的 default seed (来自 CoreStore.DEFAULTS["user_model.md"])
# 检测到这种纯占位内容时不 merge ── 避免 USER.md 被注入无意义的提示。
_DEFAULT_SEED_FRAGMENTS = (
    "（初始为空",  # 中文左括号 + 占位
    "(初始为空",
    "由 dialog memory + daily dream 逐步填充",
)


def _looks_like_default_seed(content: str) -> bool:
    """判断 user_model.md 是不是只有 DEFAULTS 中的占位内容。"""
    if not content.strip():
        return True
    return any(fragment in content for fragment in _DEFAULT_SEED_FRAGMENTS)


def run_migration(
    fg_core_dir: Path,
    hermes_memories_dir: Path,
) -> Optional[Path]:
    """跑一次 user_model→USER 兼容性合并。

    :param fg_core_dir: ~/.focusguardian/memory/core/
    :param hermes_memories_dir: ~/.hermes/memories/
    :return: 合并后的 USER.md path (若发生了 merge),None 若 skip。

    idempotent:
      - USER.md 已含 ``_MERGE_MARKER`` → no-op
      - user_model.md 内容看着是 default seed → no-op
      - user_model.md 文件不存在 → no-op

    保留 user_model.md 文件本身不删。
    """
    fg_core_dir = Path(fg_core_dir)
    hermes_memories_dir = Path(hermes_memories_dir)

    user_model_path = fg_core_dir / "user_model.md"
    user_md_path = hermes_memories_dir / "USER.md"

    # 1. user_model.md 不存在 → 无内容可 merge
    if not user_model_path.exists():
        logger.debug("user-model migration: user_model.md missing at %s — skip",
                     user_model_path)
        return None

    try:
        um_content = user_model_path.read_text(encoding="utf-8").strip()
    except OSError as e:
        logger.warning("user-model migration: read user_model.md failed: %s — skip", e)
        return None

    # 2. 内容是 default seed → 不污染 USER.md
    if _looks_like_default_seed(um_content):
        logger.debug("user-model migration: user_model.md looks like default seed — skip")
        return None

    # 3. USER.md 已 merge 过 → idempotent skip
    existing = ""
    if user_md_path.exists():
        try:
            existing = user_md_path.read_text(encoding="utf-8")
        except OSError as e:
            logger.warning("user-model migration: read USER.md failed: %s — skip", e)
            return None
    if _MERGE_MARKER in existing:
        logger.debug("user-model migration: USER.md already merged — skip")
        return None

    # 4. 真 merge:append user_model.md 内容到 USER.md 末尾。
    # MemoryStore 的 entry delimiter 是 "\n§\n",所以我们也用这种分隔
    # ── 确保 MemoryStore.load_from_disk 把 user_model 内容当成单独 entry,
    # 而不是污染最后一条原有 entry。
    sep = "\n§\n" if existing.strip() else ""
    new_content_parts = [existing.rstrip()] if existing.strip() else []
    merged_entry = (
        f"{_MERGE_MARKER}\n"
        f"# 用户画像（来源:user_model.md 兼容性合并）\n\n"
        f"{um_content}"
    )
    new_content_parts.append(merged_entry)
    new_content = sep.join(new_content_parts) if existing.strip() else merged_entry

    # 原子写
    hermes_memories_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = user_md_path.with_suffix(".md.tmp.r4_2")
    try:
        tmp_path.write_text(new_content, encoding="utf-8")
        tmp_path.replace(user_md_path)
    except OSError as e:
        logger.warning("user-model migration: write USER.md failed: %s", e)
        try:
            tmp_path.unlink()
        except OSError:
            pass
        return None

    logger.info(
        "user-model migration: merged user_model.md (%d chars) → USER.md (%s)",
        len(um_content), user_md_path,
    )
    return user_md_path
