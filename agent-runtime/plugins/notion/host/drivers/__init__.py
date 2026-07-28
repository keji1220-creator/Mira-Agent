"""Notion driver 自动发现 (mirror feishu pattern)。

任何 ``notion/host/drivers/<name>.py`` (非下划线开头) 只要 export
``register(host)`` 就被 ``register_all`` 自动加载。

新 driver shape::

    # plugins/notion/host/drivers/my_poll.py
    from connectors._base import PollDriver, Event
    from typing import List

    class MyPollDriver(PollDriver):
        connector_name = "notion"   # 可省略 — host 会注入
        id = "notion.my.poll"
        event_types = ["notion.my_event"]
        poll_interval_sec = 60.0

        async def poll_once(self) -> List[Event]:
            ...

    def register(host):
        host.register(MyPollDriver())
"""
from __future__ import annotations

import importlib
import logging
import pkgutil
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .. import NotionListenerHost

logger = logging.getLogger("notion.host.drivers")


def register_all(host: "NotionListenerHost") -> int:
    """import 每个非下划线模块 + 调它的 ``register(host)``。

    failure-isolated — 单个 driver 导入失败只 log, 不影响别的。返回成功
    注册的 driver 数。
    """
    registered = 0
    for finder, modname, ispkg in pkgutil.iter_modules(__path__):
        if modname.startswith("_"):
            continue
        full = f"{__name__}.{modname}"
        try:
            module = importlib.import_module(full)
        except Exception as exc:  # noqa: BLE001
            logger.warning("notion drivers: import %s failed: %s", full, exc)
            continue
        register_fn = getattr(module, "register", None)
        if register_fn is None:
            logger.debug("notion drivers: %s has no register() — skipping", full)
            continue
        try:
            register_fn(host)
            registered += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("notion drivers: register(%s) crashed: %s", full, exc)
    logger.info("notion drivers: registered %d driver module(s)", registered)
    return registered


__all__ = ["register_all"]
