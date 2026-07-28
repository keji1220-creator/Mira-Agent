"""Auto-discovery of Obsidian agent tools.

跟 ``plugins/feishu/tools/__init__.py`` 同一个 pattern: 每个 non-underscore
module 是一个 agent tool, 必须 export ``register(registry)`` 函数。

跟 feishu 的差别:

  - feishu tool 都 wrap ``lark-cli`` subprocess; obsidian tool 直接读写
    .md 文件 (本机数据, 不走网络 / 不走 subprocess)。
  - obsidian tool error_kind 走 ``plugins.obsidian._obsidian.ObsidianResult``
    (没有 ``LarkResult`` 那些 CLI-specific fields)。
"""
from __future__ import annotations

import importlib
import logging
import pkgutil
from typing import Any

logger = logging.getLogger("obsidian.tools")


def register_all(registry: Any) -> int:
    """Import every non-underscore module under this package and call
    its ``register(registry)``. Returns the count of tools registered.

    Modules that fail to import or whose ``register`` raises are
    logged + skipped (one bad tool doesn't block the rest).
    """
    registered = 0
    for finder, modname, ispkg in pkgutil.iter_modules(__path__):
        if modname.startswith("_"):
            continue
        full = f"{__name__}.{modname}"
        try:
            module = importlib.import_module(full)
        except Exception as exc:  # noqa: BLE001
            logger.warning("obsidian tools: import %s failed: %s", full, exc)
            continue
        register_fn = getattr(module, "register", None)
        if register_fn is None:
            logger.debug(
                "obsidian tools: %s has no register() — skipping", full,
            )
            continue
        try:
            register_fn(registry)
            registered += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "obsidian tools: register(%s) crashed: %s", full, exc,
            )
    if registered:
        logger.info("obsidian tools: auto-discovered %d tool module(s)", registered)
    return registered


__all__ = ["register_all"]
