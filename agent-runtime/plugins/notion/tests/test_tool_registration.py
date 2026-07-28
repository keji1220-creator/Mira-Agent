"""Notion agent tools 自动发现 + 注册到 registry 测试。

期望:
  - ``register_all`` 返回 2
  - 名字集合 = {notion_api_call, notion_query_database}
  - 全部 sync (subprocess 同步), 全部 toolset='notion'
  - notion_api_call (写场景) dangerous=True 含 confirm; notion_query_database
    (只读 wrapper) dangerous=False
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List

import pytest


# ============================================================
# 测试用的 mock registry
# ============================================================


class _MockRegistry:
    """记录每次 register 调用。"""

    def __init__(self) -> None:
        self.registrations: List[Dict[str, Any]] = []

    def register(self, *args: Any, **kwargs: Any) -> None:
        self.registrations.append(dict(kwargs))


EXPECTED_TOOLS = {"notion_api_call", "notion_query_database"}


def test_register_all_returns_two_tools() -> None:
    """``plugins.notion.tools.register_all`` 自动发现两个 tool 模块。"""
    from plugins.notion.tools import register_all
    reg = _MockRegistry()
    count = register_all(reg)
    assert count == 2, f"expected 2 tools, got {count}"


def test_register_all_registers_expected_names() -> None:
    from plugins.notion.tools import register_all
    reg = _MockRegistry()
    register_all(reg)
    names = {r["name"] for r in reg.registrations}
    assert names == EXPECTED_TOOLS, (
        f"missing or extra tools: missing={EXPECTED_TOOLS - names}, "
        f"extra={names - EXPECTED_TOOLS}"
    )


def test_register_all_top_level_plugin() -> None:
    """``plugins.notion.register_all`` (顶层 plugin entry) 也走 tool discovery."""
    from plugins.notion import register_all
    reg = _MockRegistry()
    count = register_all(reg)
    assert count == 2


def test_all_tools_have_toolset_notion() -> None:
    from plugins.notion.tools import register_all
    reg = _MockRegistry()
    register_all(reg)
    for r in reg.registrations:
        assert r["toolset"] == "notion", (
            f"{r['name']} registered to toolset={r['toolset']!r}, expected 'notion'"
        )


def test_all_tools_are_sync() -> None:
    """ntn subprocess 同步; 跟 lark-cli 路径一致。"""
    from plugins.notion.tools import register_all
    reg = _MockRegistry()
    register_all(reg)
    for r in reg.registrations:
        assert r["is_async"] is False, f"{r['name']} unexpectedly async"


def test_register_all_idempotent_double_call() -> None:
    from plugins.notion.tools import register_all
    reg = _MockRegistry()
    count1 = register_all(reg)
    count2 = register_all(reg)
    assert count1 == count2 == 2


def test_handler_is_callable_and_returns_str() -> None:
    """每个 handler 是 callable, 接 args dict 返 str (即便 error 也返 JSON 字符串)。"""
    from plugins.notion.tools import register_all
    reg = _MockRegistry()
    register_all(reg)
    for r in reg.registrations:
        handler = r["handler"]
        assert callable(handler), f"{r['name']} handler is not callable"
        out = handler({})
        assert isinstance(out, str), (
            f"{r['name']} handler returned {type(out).__name__}, not str"
        )
