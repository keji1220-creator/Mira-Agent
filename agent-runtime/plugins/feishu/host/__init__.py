"""Feishu listener host — multi-driver asyncio scaffolding.

The IM polling implementation lives in
``plugins/feishu/host/drivers/im_poll.py`` as an :class:`IMPollDriver`
extending :class:`PollDriver`. All domain drivers
(im / mail / calendar / task / approval / drive / docs / wiki / vc /
minutes / bitable / sheets / slides / okr / etc.) now share the same
host supervisor + state machinery.

Architecture::

    MacappStdioAdapter.connect()
        │
        └── FeishuListenerHost (this module)
                 │
                 ├── IMPollDriver
                 ├── MailPollDriver
                 ├── CalendarPollDriver
                 ├── ...
                 └── BitableEventPusher

Each driver runs as its OWN asyncio.Task. One driver crashing in its
``run()`` does NOT take down the rest; the host catches per-task
exceptions and logs. ``stop()`` drains all drivers cleanly (cancelling
the task only after the driver's stop-event signaled, so subprocesses
get a chance to terminate cleanly).

Driver registration mirrors ``plugins.focus_guardian.register_all``:
each driver module exports a ``register(host)`` function that calls
``host.register(MyDriver())``. ``plugins.feishu.host.drivers.register_all``
imports every driver module under ``drivers/`` and calls register
on each — so adding a new driver = drop a file + nothing else changes.

See ``ARCHITECTURE.md`` for the design.
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .base import (
    Driver,
    DispatcherCallback,
    Event,
    EventPusher,
    NotifyCallback,
    PollDriver,
    ServiceNoticeCallback,
)

logger = logging.getLogger("feishu.host")


class FeishuListenerHost:
    """Owns the lifetime of multiple :class:`Driver` instances.

    Spawned at ``MacappStdioAdapter.connect()``; drained at
    ``disconnect()``. The host is itself lifecycle-light: registration
    happens once; ``start()`` fans out one task per driver; ``stop()``
    drains everything.

    Drivers are registered via :meth:`register` (idempotent by
    ``driver.id``). Typical sequence::

        host = FeishuListenerHost(
            notify_cb=on_trigger_result,
            service_notice_cb=on_service_notice,
            data_root=Path("~/.focusguardian").expanduser(),
        )
        from plugins.feishu.host.drivers import register_all
        register_all(host)
        await host.start()
        ...
        await host.stop()
    """

    def __init__(
        self,
        *,
        notify_cb: Optional[NotifyCallback] = None,
        service_notice_cb: Optional[ServiceNoticeCallback] = None,
        dispatcher: Optional[DispatcherCallback] = None,
        data_root: Optional[Path] = None,
    ) -> None:
        env_root = os.environ.get("FG_DATA_ROOT")
        if data_root is not None:
            self._data_root = Path(data_root).expanduser()
        elif env_root:
            self._data_root = Path(env_root).expanduser()
        else:
            self._data_root = Path.home() / ".focusguardian"

        self._notify_cb = notify_cb
        self._service_notice_cb = service_notice_cb
        self._dispatcher = dispatcher

        self._drivers: Dict[str, Driver] = {}
        self._tasks: Dict[str, asyncio.Task] = {}
        self._started = False

    # ---- registration ----------------------------------------------------

    def register(self, driver: Driver) -> None:
        """Register a driver. Idempotent by ``driver.id`` — a second
        registration overwrites the first (useful for tests).

        Must be called BEFORE :meth:`start`; registering after start
        is a no-op (logs a warning) since the new driver won't be
        spawned.
        """
        if not driver.id:
            raise ValueError("Driver.id must be a non-empty string")
        if self._started:
            logger.warning(
                "feishu host: register(%s) after start — no-op",
                driver.id,
            )
            return
        if driver.id in self._drivers:
            logger.info(
                "feishu host: re-registering driver %s (replacing prior)",
                driver.id,
            )
        self._drivers[driver.id] = driver

    def drivers(self) -> List[Driver]:
        """Snapshot of registered drivers; ordering preserved."""
        return list(self._drivers.values())

    # ---- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        """Spawn one asyncio.Task per registered driver. Idempotent."""
        if self._started:
            return
        self._started = True
        if not self._drivers:
            logger.info("feishu host: no drivers registered — start is a no-op")
            return
        for did, driver in self._drivers.items():
            try:
                await driver.setup(
                    data_root=self._data_root,
                    service_notice_cb=self._service_notice_cb,
                    notify_cb=self._notify_cb,
                    dispatcher=self._dispatcher,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "feishu host: driver %s setup crashed; skipping: %s",
                    did, exc,
                )
                continue
            task = asyncio.create_task(
                self._driver_supervisor(driver), name=f"feishu-driver-{did}",
            )
            self._tasks[did] = task
        logger.info(
            "feishu host: started %d driver(s): %s",
            len(self._tasks), sorted(self._tasks.keys()),
        )

    async def stop(self, *, timeout_sec: float = 5.0) -> None:
        """Drain all drivers cleanly. Each driver's stop event is set;
        if the driver doesn't exit within ``timeout_sec``, its task is
        cancelled.
        """
        if not self._started:
            return
        # Signal stop on every driver.
        for driver in self._drivers.values():
            try:
                await driver.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "feishu host: driver %s stop() crashed: %s",
                    driver.id, exc,
                )
        # Wait for tasks to drain. Cancel anything still running past
        # the timeout so adapter.disconnect doesn't hang.
        if self._tasks:
            done, pending = await asyncio.wait(
                self._tasks.values(),
                timeout=timeout_sec,
                return_when=asyncio.ALL_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                logger.warning(
                    "feishu host: %d driver task(s) didn't drain in %.0fs; cancelled",
                    len(pending), timeout_sec,
                )
                try:
                    await asyncio.wait(pending, timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass
        self._tasks.clear()
        self._started = False
        logger.info("feishu host: stopped")

    async def reload_rules(self) -> None:
        """Notify every driver that rules may have changed. Drivers that
        cache filtered rules call their own loader to refresh.

        Rule reads use ``triggers.engine.rule_store`` so this matches what
        each driver's ``_load_rules_for_source`` and the engine itself read.
        """
        try:
            from triggers.engine.rule_store import load_rules
            rules = [r for r in load_rules() if r.source == "feishu"]
        except Exception as exc:  # noqa: BLE001
            logger.warning("feishu host: reload_rules — load failed: %s", exc)
            rules = []
        for driver in self._drivers.values():
            try:
                await driver.on_rules_changed(rules)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "feishu host: driver %s on_rules_changed crashed: %s",
                    driver.id, exc,
                )

    # ---- supervisor (per-driver isolation) -------------------------------

    async def _driver_supervisor(self, driver: Driver) -> None:
        """Wrap one driver's run() so a per-driver crash doesn't crash
        the host. Logs + swallows; the driver is now offline until next
        adapter.connect().
        """
        try:
            await driver.run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "feishu host: driver %s.run() crashed permanently: %s",
                driver.id, exc,
            )


__all__ = [
    "Driver",
    "PollDriver",
    "EventPusher",
    "Event",
    "FeishuListenerHost",
    "ServiceNoticeCallback",
    "NotifyCallback",
    "DispatcherCallback",
]
