"""Auto-discovery of Feishu agent tools.

Each non-underscore Python module under this directory is treated as one
agent tool. The module must export ``register(registry)``; the
``register_all`` function below imports every such module and calls
``register`` on each. Add a new tool = drop a file; no central edit
needed. See ``_template.py`` for the per-tool shape.

Compatibility tools (``send_message`` / ``search_docs`` / ``create_doc`` /
``calendar_create_event`` / ``calendar_search``) live at the
``plugins/feishu/`` top level and are registered by
``plugins/feishu/__init__.py``.
"""
from __future__ import annotations

import importlib
import logging
import pkgutil
from typing import Any

logger = logging.getLogger("feishu.tools")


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
            logger.warning("feishu tools: import %s failed: %s", full, exc)
            continue
        register_fn = getattr(module, "register", None)
        if register_fn is None:
            logger.debug(
                "feishu tools: %s has no register() — skipping", full,
            )
            continue
        try:
            register_fn(registry)
            registered += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "feishu tools: register(%s) crashed: %s", full, exc,
            )
    if registered:
        logger.info("feishu tools: auto-discovered %d tool module(s)", registered)
    return registered


__all__ = ["register_all"]
