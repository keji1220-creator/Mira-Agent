"""Notion event source — REST polling 抓 mention + page change。

实现在 :mod:`triggers.sources.notion.listener`。``NotionListener`` 类
wrap :class:`plugins.notion.host.NotionListenerHost` (BaseListenerHost 子类),
注入 dispatcher 把每个 driver 观察到的 event 路由进
:func:`triggers.engine.handle_event`。
"""
from .listener import NotionListener

__all__ = ["NotionListener"]
