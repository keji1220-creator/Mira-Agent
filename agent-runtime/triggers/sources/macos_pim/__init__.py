"""macos_pim event source — Reminders + Calendar 合一.

**架构差异 — 不需要 daemon-side polling listener**

跟 ``triggers.sources.feishu`` 不同, macos_pim 不需要 daemon 这边主动 poll
数据源:

  - feishu = HTTP API 数据源, daemon 必须 lark-cli poll, 所以有
    ``FeishuListener`` 用 PollDriver 链。
  - macos_pim = EventKit framework 本地数据源, **只能从 mac-app 进程读取**
    (Python daemon 没有 TCC 授权 / Apple framework 句柄)。
    所以走"mac-app 侧 emitter push → daemon 侧 ``_handle_trigger``" 路径,
    daemon 这边只是被动接收 + 路由到 ``triggers.engine.handle_event``。

具体路径:

    mac-app 侧:
        Connectors/MacosPim/MacosPimEmitter.swift
        ├─ EKEventStoreChanged observer + 60s poll
        ├─ diff → BaseEmitter.emitEnvelope
        └─ HermesBackend.sendTriggerEvent
                                    ↓ Unix socket method="trigger"
    daemon 侧:
        gateway/platforms/macapp_stdio.py::_handle_trigger
        ├─ 接 {source: "macos_pim", type, time, payload}
        └─ await triggers.engine.handle_event(...)
                                    ↓
        triggers.engine.match.match()  ← source-agnostic, 不需要 macos_pim 专用 matcher
                                    ↓
        agent_runner / surface

**本模块只起 documentation marker 作用** — 说明 macos_pim 为什么没有
daemon-side listener.py。
"""
from __future__ import annotations

# 故意不 export 任何 symbol — 本模块是 marker / doc, 没 runtime API。
# 加 __all__ = [] 防止 ``from triggers.sources.macos_pim import *`` 把
# 内部细节带出去。
__all__: list[str] = []
