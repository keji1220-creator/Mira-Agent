"""Feishu event source — connector event polling.

Implementation lives in :mod:`triggers.sources.feishu.listener`. The
``FeishuListener`` class wraps the multi-driver
:class:`plugins.feishu.host.FeishuListenerHost` framework and injects a
dispatcher that routes every observed event through
:func:`triggers.engine.handle_event`.
"""
from .listener import FeishuListener

__all__ = ["FeishuListener"]
