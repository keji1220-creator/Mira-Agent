"""macOS PIM plugin tools: registration sanity tests.

Verifies that:
  - ``plugins.macos_pim.register_all`` exposes all tools once the connector is
    explicitly enabled; the surface is not split into read/write subsets.
  - Every tool module exports the required surface (NAME, SCHEMA, register).
  - Tool names match exactly the 8 mac-app supportedMethods so that
    fg_tool reverse-RPC routes correctly.
"""
from __future__ import annotations

from typing import Any, Dict, List

import pytest


EXPECTED_TOOL_NAMES = {
    "macos_pim_reminders_list",
    "macos_pim_reminders_create",
    "macos_pim_reminders_complete",
    "macos_pim_calendar_events_today",
    "macos_pim_calendar_events_upcoming",
    "macos_pim_calendar_event_create",
    "macos_pim_calendar_event_cancel",
    "macos_pim_lists_summary",
}


class _FakeRegistry:
    """Stand-in for the hermes ToolRegistry — captures every register call
    so tests can assert the count + names + per-tool schemas without
    pulling in the real registry."""

    def __init__(self):
        self.registered: List[Dict[str, Any]] = []

    def register(
        self,
        *,
        name: str,
        toolset: str,
        schema: Dict[str, Any],
        handler,
        check_fn=None,
        is_async: bool = False,
        description: str = "",
        emoji: str = "",
    ) -> None:
        self.registered.append({
            "name": name,
            "toolset": toolset,
            "schema": schema,
            "handler": handler,
            "is_async": is_async,
        })


def test_register_all_registers_all_authorized_pim_tools():
    """plugin entry point + auto-discovery should yield all PIM tools."""
    from plugins.macos_pim import register_all
    reg = _FakeRegistry()
    count = register_all(reg)
    assert count == 8, f"expected 8 tools, got {count}"
    assert len(reg.registered) == 8


def test_register_all_names_match_authorized_tool_surface():
    """All Mac PIM tools should appear after connector authorization."""
    from plugins.macos_pim import register_all
    reg = _FakeRegistry()
    register_all(reg)
    actual_names = {e["name"] for e in reg.registered}
    assert actual_names == EXPECTED_TOOL_NAMES, (
        f"tool name drift detected — extra: {actual_names - EXPECTED_TOOL_NAMES}, "
        f"missing: {EXPECTED_TOOL_NAMES - actual_names}"
    )


def test_every_tool_is_in_macos_pim_toolset():
    """toolset 字段必须统一是 'macos_pim' (UI 按 toolset 分组, 别让其中一个
    跑到 feishu / focus_guardian 桶里)."""
    from plugins.macos_pim import register_all
    reg = _FakeRegistry()
    register_all(reg)
    for entry in reg.registered:
        assert entry["toolset"] == "macos_pim", (
            f"tool {entry['name']} has wrong toolset: {entry['toolset']}"
        )


def test_every_tool_handler_is_callable():
    """handler 必须是可调用 (registry 后续会调它)."""
    from plugins.macos_pim import register_all
    reg = _FakeRegistry()
    register_all(reg)
    for entry in reg.registered:
        assert callable(entry["handler"]), (
            f"tool {entry['name']} handler not callable: {entry['handler']!r}"
        )


def test_every_tool_module_exports_required_surface():
    """每个 tool 模块必须暴露 NAME / SCHEMA / register — 否则 auto-discovery
    会 silently skip 它, debug 起来很痛."""
    from plugins.macos_pim import tools as tools_pkg
    import importlib
    import pkgutil

    required_attrs = ["NAME", "SCHEMA", "register"]
    found_modules = []
    for finder, modname, ispkg in pkgutil.iter_modules(tools_pkg.__path__):
        if modname.startswith("_"):
            continue
        found_modules.append(modname)
        mod = importlib.import_module(f"plugins.macos_pim.tools.{modname}")
        for attr in required_attrs:
            assert hasattr(mod, attr), (
                f"module {modname} missing required attribute '{attr}'"
            )
    assert len(found_modules) == 8, (
        f"expected 8 tool modules under plugins/macos_pim/tools/, got {len(found_modules)}: {found_modules}"
    )
