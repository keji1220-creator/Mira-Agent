"""Focus Guardian plugin pack: episodic-memory tool surface.

Computer-use tools 不 register 给 LLM,LLM 看不到
take_ui_snapshot / click_element / type_text / keyboard_shortcut / launch_app。
implementation file 保留(stdio_bridge 仍被 voice / screen capture 路径用),
但不再进 ToolRegistry。Episodic-memory tools 仍 register。

Use :func:`register_all` to add tools to a hermes ``ToolRegistry``.
"""
from __future__ import annotations

from typing import Any

from . import episodic
from . import episodic_writer  # re-exported so cron skill can import it
from . import stdio_bridge  # re-exported for fg_runtime import convenience
from plugins.memory.focus_guardian import tools as memory_tools

# computer-use modules 保留 import-able (capture / voice 路径仍调用 stdio_bridge
# 跑 take_ui_snapshot,但 LLM 看不到 schema),不再 register。
from . import (
    click_element,
    keyboard_shortcut,
    launch_app,
    take_ui_snapshot,
    type_text,
)

TOOLSET_NAME = "focus_guardian"

# 只 register episodic memory tool。computer-use tools (take_ui_snapshot
# / click_element / type_text / keyboard_shortcut / launch_app) 已从 LLM tool
# registry 摘掉。
_REGISTRARS = (
    episodic.register,
    memory_tools.register,
)


def register_all(registry: Any) -> None:
    """Register every Focus Guardian tool with a hermes ToolRegistry.

    Idempotent: re-registering the same tool with the same toolset is a
    no-op upstream.
    """
    for r in _REGISTRARS:
        r(registry)


__all__ = [
    "register_all",
    "stdio_bridge",
    "TOOLSET_NAME",
    "take_ui_snapshot",
    "click_element",
    "type_text",
    "keyboard_shortcut",
    "launch_app",
    "episodic",
    "episodic_writer",
]
