"""Auto-discovery of macos_pim agent tools.

Mirror ``plugins/feishu/tools/__init__.py`` exactly — drop a
``<tool_name>.py`` (non-underscore prefix) under this directory with a
``register(registry)`` function and it gets picked up automatically.

Currently exposes all macOS PIM tool modules once the connector is explicitly
enabled by config. Authorization controls whether the connector enters the
tool surface.

每个 tool 文件结构:
  - SCHEMA dict (model 看的描述 + JSON Schema)
  - handler 函数 — 接 args dict, 调 mac-app reverse-RPC, 返 JSON string
  - register(registry) — registry 注册入口

See ``plugins/feishu/tools/feishu_send_message.py`` 是 reference 实现。
"""
from __future__ import annotations

import importlib
import logging
import pkgutil
from typing import Any

logger = logging.getLogger("macos_pim.tools")

def register_all(registry: Any) -> int:
    """Import every non-underscore module under this package and call its
    ``register(registry)``. Returns the count of tools registered.

    Modules that fail to import or whose ``register`` raises are logged +
    skipped (one bad tool doesn't block the rest).
    """
    registered = 0
    for finder, modname, ispkg in pkgutil.iter_modules(__path__):
        if modname.startswith("_"):
            continue
        full = f"{__name__}.{modname}"
        try:
            module = importlib.import_module(full)
        except Exception as exc:  # noqa: BLE001
            logger.warning("macos_pim tools: import %s failed: %s", full, exc)
            continue
        register_fn = getattr(module, "register", None)
        if register_fn is None:
            logger.debug(
                "macos_pim tools: %s has no register() — skipping", full,
            )
            continue
        try:
            register_fn(registry)
            registered += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "macos_pim tools: register(%s) crashed: %s", full, exc,
            )
    if registered:
        logger.info("macos_pim tools: auto-discovered %d tool module(s)", registered)
    return registered


__all__ = ["register_all"]
