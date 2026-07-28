"""Connector-agnostic daemon-side listener primitives.

The module provides shared driver, polling, streaming, state, deduplication,
dispatch, and error-classification machinery. Concrete connector packages may
adopt these pieces independently; their presence does not imply that every
planned connector or ingest schedule ships in the Developer Preview.

公共 export:
  - :class:`BaseListenerHost` — 多 driver 任务 supervisor
  - :class:`PollDriver` — 周期 poll 抽象 (子类实现 ``poll_once``)
  - :class:`EventPusher` — 长跑 subprocess streaming 抽象 (子类实现
    ``build_cmd`` + ``parse_line``)
  - :class:`Event` — driver 派发给 router 的 envelope payload
  - :class:`Driver` — 通用接口 (一般继承 ``PollDriver`` / ``EventPusher``)
  - :class:`ConnectorResult` — CLI/SDK 返回值的鸭子接口 (用于错误分类)
  - :func:`clean_subprocess_env` — 通用 env 清洗 helper
  - :data:`SUBPROCESS_NAMESPACE_VARS` — 基础 namespace 变量集合

Example use::

    from connectors._base import BaseListenerHost, PollDriver, Event

    class NotionListenerHost(BaseListenerHost):
        connector_name = "notion"

    class NotionMentionPollDriver(PollDriver):
        connector_name = "notion"
        id = "notion.mention.poll"
        event_types = ["notion.page_mentioned"]
        poll_interval_sec = 60.0

        async def poll_once(self) -> list[Event]:
            ...

**Compatibility boundary:**

The Feishu connector retains its established host classes under
``plugins/feishu/host/base.py``. This shared base exists alongside that path.

具体不破坏的 import path:
  - ``from plugins.feishu.host import FeishuListenerHost, Driver, ...``
  - ``from plugins.feishu.host.base import PollDriver, EventPusher, Event``
  - ``from plugins.feishu._lark import _clean_env_for_lark_cli``
  - ``from plugins.feishu._lark import _LARK_CLI_NAMESPACE_VARS``

The final two compatibility names delegate to
:func:`connectors._base._subprocess_env.clean_subprocess_env`.
"""
from __future__ import annotations

from ._subprocess_env import (
    SUBPROCESS_NAMESPACE_VARS,
    clean_subprocess_env,
)
from .base_listener_host import (
    BaseListenerHost,
    ConnectorResult,
    DispatcherCallback,
    Driver,
    Event,
    EventPusher,
    NotifyCallback,
    PollDriver,
    ServiceNoticeCallback,
)


__all__ = [
    # listener / driver
    "BaseListenerHost",
    "Driver",
    "PollDriver",
    "EventPusher",
    "Event",
    "ConnectorResult",
    # callback type aliases
    "ServiceNoticeCallback",
    "NotifyCallback",
    "DispatcherCallback",
    # subprocess env
    "SUBPROCESS_NAMESPACE_VARS",
    "clean_subprocess_env",
]
