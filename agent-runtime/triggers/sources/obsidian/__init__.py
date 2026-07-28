"""Obsidian event source — passive listener for mac-app FSEvents envelopes.

跟 feishu / screen 不同: obsidian connector 的 producer **不在 daemon 这里**.

  - **screen** 源: mac-app 的 ``ScreenTriggerEngine`` 发, daemon 这边只是
    被动接收。
  - **feishu** 源: daemon 自己跑 ``FeishuListenerHost`` poll lark-cli。
  - **obsidian** 源: mac-app 的 ``ObsidianEmitter`` 用 FSEvents 监听 vault
    目录, 把变化 envelope 发到 daemon。daemon 这边**只接收**, 不主动 poll
    (vault 在用户本机, 没必要 daemon 走文件 IO 重复扫一遍)。

所以这个文件夹只有一个非常薄的 :class:`ObsidianListener` (lifecycle stub,
没真正的 background task) — 实际 routing 走的是 :func:`triggers.engine.
handle_event` 已经在 gateway 入口被调到了。这里保留 listener 主要是给:

  1. macapp_stdio adapter 在 ``connect()`` 时调 ``ObsidianListener.start()``
     做 vault 初始化检查 (config 里有没有 vault? 路径存不存在? 发一次性
     ``service_notice`` 提醒用户配置)。
  2. 如果未来增加 daemon-side 兜底扫描（FSEvents 可能合并或漏发事件），
     应放在这个 listener 里。
"""
from .listener import ObsidianListener

__all__ = ["ObsidianListener"]
