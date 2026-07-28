"""Notion agent tools auto-discovery (mirror feishu)。

Drop a file named ``notion_<verb>.py`` 里有 ``register(registry)`` 函数,
``register_all`` 会自动 import + 调用。新工具不需要改任何注册表。

The public surface uses two tools: generic ``notion_api_call`` and the
high-frequency ``notion_query_database`` wrapper. Both call Notion through
the ``run_ntn`` subprocess wrapper.

Per-tool 模板:

    NAME = "notion_<verb>"

    SCHEMA = {
        "name": NAME,
        "description": "...",
        "parameters": {...},
        "metadata": {"domain": "api"|"database", "dangerous": True|False},
    }

    def _handler(args, **kw) -> str:
        result = run_ntn("api", path, ..., body=...)
        return to_tool_response(result)

    def register(registry):
        registry.register(
            name=NAME, toolset="notion",
            schema=SCHEMA, handler=_handler,
            check_fn=lambda: True, is_async=False,
            description=SCHEMA["description"], emoji="📓",
        )
"""
from __future__ import annotations

import importlib
import logging
import pkgutil
from typing import Any

logger = logging.getLogger("notion.tools")


def register_all(registry: Any) -> int:
    """Import 每个非 underscore 模块并调它的 ``register(registry)``。

    bad tool 单独 catch — 一个工具坏不阻塞别的。返回注册成功的 tool 数。
    """
    registered = 0
    for finder, modname, ispkg in pkgutil.iter_modules(__path__):
        if modname.startswith("_"):
            continue
        full = f"{__name__}.{modname}"
        try:
            module = importlib.import_module(full)
        except Exception as exc:  # noqa: BLE001
            logger.warning("notion tools: import %s failed: %s", full, exc)
            continue
        register_fn = getattr(module, "register", None)
        if register_fn is None:
            logger.debug("notion tools: %s has no register() — skipping", full)
            continue
        try:
            register_fn(registry)
            registered += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("notion tools: register(%s) crashed: %s", full, exc)
    if registered:
        logger.info("notion tools: auto-discovered %d tool module(s)", registered)
    return registered


__all__ = ["register_all"]
