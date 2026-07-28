"""Experimental Notion connector plugin.

The public Developer Preview includes two Notion surfaces:

* ``plugins/notion/host/`` contains the listener host that polls through the
  local ``ntn`` CLI and can submit normalized events to the trigger engine.
* ``plugins/notion/tools/`` contains the two agent tools shipped here:
  ``notion_api_call`` and ``notion_query_database``.

This preview does not ship a deterministic Notion-to-memory ingest job. Notion
support remains experimental and is not presented as a default-ready
connector. ``register_all`` only performs agent-tool auto-discovery.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def register_all(registry) -> int:
    """注册全部 Notion agent tools 到 hermes ``ToolRegistry``。

    AIAgent build 时调用一次。registry 自身处理重复注册 — 这里只负责
    auto-discovery + 失败兜底。返回注册成功的 tool 数。
    """
    try:
        from . import tools as _tools
        count = _tools.register_all(registry)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notion plugin: tools/ auto-discovery failed: %s", exc)
        count = 0

    logger.info("notion plugin: registered %d tool(s)", count)
    return count


__all__ = ["register_all"]
