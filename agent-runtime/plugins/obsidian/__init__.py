"""Experimental Obsidian connector plugin.

The public Developer Preview includes five local-vault Agent tools (search,
read, create, append, and backlinks) plus an event-listener path backed by the
macOS ``ObsidianEmitter`` and ``triggers.sources.obsidian``. Vault tools operate
on explicitly configured local Markdown directories.

This preview does not ship a deterministic Obsidian-to-memory ingest job.
Obsidian remains experimental and hidden from the normal beta connector UI.
``register_all`` only performs Agent-tool auto-discovery.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def register_all(registry) -> int:
    """注册全部 obsidian agent tool 到 ``ToolRegistry``.

    Called once at AIAgent build time. Idempotent (registry-side).

    Auto-discovers every non-underscore module under
    ``plugins/obsidian/tools/`` and calls its ``register(registry)``.
    Returns the count of tools registered.

    任何单个 tool 注册 crash 都被吞 + warn log; 不让一个坏 tool brick 整个
    plugin (跟 feishu auto-discovery 一致的契约).
    """
    try:
        from . import tools as _tools
        count = _tools.register_all(registry)
    except Exception as exc:  # noqa: BLE001
        logger.warning("obsidian plugin: tools/ auto-discovery failed: %s", exc)
        count = 0

    logger.info("obsidian plugin: registered %d tool(s)", count)
    return count


__all__ = ["register_all"]
