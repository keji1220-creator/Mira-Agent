"""Experimental Notion multi-driver listener host.

This Developer Preview contains the listener implementation, but Notion is
experimental and hidden from the normal beta connector UI. The host inherits
:class:`connectors._base.BaseListenerHost`; state, deduplication, dispatch, and
lifecycle behavior come from that base.

Architecture::

    triggers.sources.notion.NotionListener (bridge to engine)
        │
        └── NotionListenerHost (this module)
                 │
                 ├── NotionMentionPollDriver        (drivers/mention_poll.py)
                 │   - notion.page_mentioned
                 │   - notion.comment_received
                 └── NotionPageChangePollDriver     (drivers/page_change_poll.py)
                     - notion.page_created
                     - notion.page_updated

Each driver runs in its own asyncio task, and the base supervisor isolates
driver failures.
"""
from __future__ import annotations

from connectors._base import BaseListenerHost, Event, PollDriver


class NotionListenerHost(BaseListenerHost):
    """Notion connector 的多 driver host。

    类属性 ``connector_name`` 是关键 — base 框架靠它:

      - 给 envelope 的 ``source`` 字段填 ``"notion"``
      - state 文件落 ``runtime/notion/<driver.id>.state.json``
      - 从统一 rule store 拉规则时按 ``rule.source == "notion"`` 过滤

子类必须保持 connector_name 类属性, 不要在实例上覆盖 (会破坏 base host
的 rule filter)。
    """

    connector_name = "notion"


__all__ = ["NotionListenerHost", "PollDriver", "Event"]
