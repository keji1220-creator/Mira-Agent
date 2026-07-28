"""Apple Calendar and Reminders Agent-tool plugin.

The Developer Preview registers eight schemas. Four read/sync tools use the
macOS app's EventKit bridge because the Python daemon does not own the required
TCC permissions. The four write-shaped compatibility tools are read-only
stubs: their handlers return ``READ_ONLY_MODE`` and do not modify Calendar or
Reminders.

``register_all`` is the public auto-discovery entry point for modules under
``plugins/macos_pim/tools/``.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def register_all(registry) -> int:
    """注册 macos_pim 的所有 agent tool 到 hermes ``ToolRegistry``。

    在 AIAgent build 时调用一次, idempotent (registry 自身处理 dup)。
    Auto-discovery 走 ``plugins/macos_pim/tools/__init__.py::register_all``;
    丢一个 non-underscore 模块进去就等于加一个 tool, 不需要改本文件。
    """
    try:
        from . import tools as _tools
        count = _tools.register_all(registry)
    except Exception as exc:  # noqa: BLE001
        logger.warning("macos_pim plugin: tools/ auto-discovery failed: %s", exc)
        count = 0

    logger.info("macos_pim plugin: registered %d tool(s)", count)
    return count
