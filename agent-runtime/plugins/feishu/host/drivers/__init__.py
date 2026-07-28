"""Auto-discovery of feishu drivers.

Every file under this directory whose name doesn't start with ``_``
becomes a registered driver iff it exports a ``register(host)`` function.
Adding a new driver = drop a file. No central registry edits needed.

Standard driver-module shape::

    # plugins/feishu/host/drivers/mail_poll.py
    from ..base import PollDriver, Event
    from typing import List

    class MailPollDriver(PollDriver):
        id = "mail.poll"
        event_types = ["mail.new"]
        poll_interval_sec = 60.0

        async def poll_once(self) -> List[Event]:
            ...

    def register(host) -> None:
        host.register(MailPollDriver())

The ``register_all`` function below does ``os.listdir`` + ``importlib``
to find every module, then calls its ``register(host)`` — same pattern
``plugins.focus_guardian.register_all`` uses for hermes plugins.
"""
from __future__ import annotations

import importlib
import logging
import pkgutil
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .. import FeishuListenerHost

logger = logging.getLogger("feishu.host.drivers")


def register_all(host: "FeishuListenerHost") -> int:
    """Iterate driver modules under this package and call each's
    ``register(host)``. Returns the count of drivers registered.

    Driver modules that fail to import or whose ``register`` raises
    are logged + skipped (one bad driver doesn't break the rest).
    """
    registered = 0
    for finder, modname, ispkg in pkgutil.iter_modules(__path__):
        if modname.startswith("_"):
            continue
        full = f"{__name__}.{modname}"
        try:
            module = importlib.import_module(full)
        except Exception as exc:  # noqa: BLE001
            logger.warning("feishu drivers: import %s failed: %s", full, exc)
            continue
        register_fn = getattr(module, "register", None)
        if register_fn is None:
            logger.debug(
                "feishu drivers: %s has no register() — skipping", full,
            )
            continue
        try:
            register_fn(host)
            registered += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "feishu drivers: register(%s) crashed: %s", full, exc,
            )
    logger.info("feishu drivers: registered %d driver module(s)", registered)
    return registered


__all__ = ["register_all"]
