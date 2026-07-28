"""Obsidian source 的 daemon-side listener.

设计要点 (跟 feishu listener 的对比)
-----------------------------------

feishu listener 在 daemon 这边主动 poll lark-cli, 是 producer; obsidian
**正好相反**: mac-app 端 ``ObsidianEmitter`` 用 FSEvents 在用户机器上监听
vault 目录, 把 envelope 发到 daemon. daemon 不需要重复 IO 扫一遍 — 它
只是个 envelope 接收方。

那么这个 listener 干嘛?

  1. **启动期 sanity check**: 读 config, 看用户有没有配 vault. 没配 → 发
     一次性 ``service_notice`` 提醒用户 (mac-app UN banner).

Lifecycle:

    listener = ObsidianListener(service_notice_cb=...)
    await listener.start()    # 一次性 sanity check
    ...
    await listener.stop()     # no-op (没 background task)

mac-app 端发来的 envelope 走的是 ``method: "trigger"`` 路径, 由
``MacappStdioAdapter`` 的 ``_handle_trigger`` 直接调 ``triggers.engine.
handle_event`` — **不经过这个 listener**。这个 listener 不在 envelope 流
里, 是个 setup-time helper。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)


class ObsidianListener:
    """Obsidian source 的 daemon-side lifecycle stub.

    启动时检查 vault 配置。真正的 envelope 处理在
    ``MacappStdioAdapter._handle_trigger``,
    匹配 + dispatch 在 ``triggers.engine.handle_event``.
    """

    def __init__(
        self,
        *,
        service_notice_cb: Optional[Callable[[str, str], None]] = None,
        config_path: Optional[Path] = None,
    ) -> None:
        self._service_notice_cb = service_notice_cb
        self._config_path = config_path
        self._started = False

    async def start(self) -> None:
        """启动期 sanity check. Idempotent."""
        if self._started:
            return
        self._started = True
        try:
            self._sanity_check_config()
        except Exception as exc:  # noqa: BLE001
            # 这条 sanity check 不该 fail; 真 fail 也不应该让 daemon 起不来
            logger.warning("ObsidianListener: sanity_check crashed: %s", exc)

    async def stop(self) -> None:
        """No-op — listener 没 background task."""
        self._started = False

    def running(self) -> bool:
        return self._started

    # ---- internals ------------------------------------------------------

    def _sanity_check_config(self) -> None:
        """读 config, 报告 vault 状态. user-facing notice 只发一次."""
        # lazy import — 测试时 mock 起来轻松
        try:
            from plugins.obsidian._obsidian import load_vaults  # type: ignore
        except Exception as exc:
            logger.warning("ObsidianListener: cannot import _obsidian: %s", exc)
            return

        cfg = load_vaults(self._config_path)
        if not cfg.vaults:
            logger.info(
                "ObsidianListener: no obsidian vault configured — connector inert until user adds one"
            )
            # 不发 service_notice — "用户没配 obsidian" 不是 error, 是 user
            # 还没用 obsidian connector. 发 banner 反而骚扰。
            return

        # 检查每个 vault 目录是不是真的存在
        missing = [v for v in cfg.vaults if not v.exists()]
        present = [v for v in cfg.vaults if v.exists()]

        logger.info(
            "ObsidianListener: %d vault(s) configured, %d present on disk",
            len(cfg.vaults), len(present),
        )

        if missing and self._service_notice_cb is not None:
            try:
                names = ", ".join(v.id for v in missing)
                self._service_notice_cb(
                    "warning",
                    f"Obsidian vault(s) {names} configured but not found on disk. "
                    "Open Settings → Connectors → Obsidian to fix.",
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("ObsidianListener: service_notice_cb crashed: %s", exc)


__all__ = ["ObsidianListener"]
