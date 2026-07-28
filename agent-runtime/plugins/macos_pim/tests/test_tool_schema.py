"""macOS PIM plugin tools: SCHEMA shape + validation tests.

For every tool module, verifies:
  - SCHEMA is a dict with name + description + parameters
  - parameters is a JSON Schema 'object' with properties + required arrays
  - required fields are subset of properties (no typos)
  - destructive tools have a `confirm` parameter in required[]
  - description is non-trivial (>= 50 chars; the model literally relies on
    this string to decide when to call)
  - handler signature accepts at least one positional arg (args dict)
"""
from __future__ import annotations

import json
import importlib
import inspect
import pkgutil
from typing import Any, Dict, List

import pytest


# Tools that mutate user state. handler 必须有 confirm gate OR the SCHEMA
# 要求 confirm 在 required[] 里。
DESTRUCTIVE_TOOLS = {
    "macos_pim_calendar_event_cancel",  # 删 event, 通知 attendees
}

WRITE_BLOCKED_TOOLS = {
    "macos_pim_reminders_create",
    "macos_pim_reminders_complete",
    "macos_pim_calendar_event_create",
    "macos_pim_calendar_event_cancel",
}


def _all_tool_modules():
    """Yield (modname, module) for each non-underscore tool module."""
    from plugins.macos_pim import tools as tools_pkg
    out = []
    for finder, modname, ispkg in pkgutil.iter_modules(tools_pkg.__path__):
        if modname.startswith("_"):
            continue
        mod = importlib.import_module(f"plugins.macos_pim.tools.{modname}")
        out.append((modname, mod))
    return out


def test_schema_has_required_top_keys():
    for modname, mod in _all_tool_modules():
        schema: Dict[str, Any] = mod.SCHEMA
        assert isinstance(schema, dict), f"{modname}: SCHEMA must be dict"
        for k in ("name", "description", "parameters"):
            assert k in schema, f"{modname}: SCHEMA missing top-level '{k}'"
        assert isinstance(schema["name"], str) and schema["name"] == mod.NAME, (
            f"{modname}: SCHEMA.name should equal module.NAME"
        )
        assert isinstance(schema["description"], str), (
            f"{modname}: description must be string"
        )
        assert len(schema["description"]) >= 50, (
            f"{modname}: description too short ({len(schema['description'])} chars) — "
            "model relies on this to pick the tool"
        )


def test_schema_parameters_is_object_with_props_and_required():
    for modname, mod in _all_tool_modules():
        params: Dict[str, Any] = mod.SCHEMA["parameters"]
        assert isinstance(params, dict), f"{modname}: parameters must be dict"
        assert params.get("type") == "object", (
            f"{modname}: parameters.type must be 'object'"
        )
        assert "properties" in params and isinstance(params["properties"], dict), (
            f"{modname}: parameters.properties must be dict"
        )
        assert "required" in params and isinstance(params["required"], list), (
            f"{modname}: parameters.required must be list"
        )


def test_required_fields_are_subset_of_properties():
    """required 里出现但 properties 没声明的字段 = typo / 漏写; LLM 会 crash。"""
    for modname, mod in _all_tool_modules():
        params = mod.SCHEMA["parameters"]
        props = set(params["properties"].keys())
        required = set(params["required"])
        unknown = required - props
        assert not unknown, (
            f"{modname}: required fields not in properties: {unknown}"
        )


def test_destructive_tools_require_confirm():
    """删除 / 取消类操作必须把 confirm 列进 required[]。否则 LLM 一不留神就
    擅自删用户东西。"""
    for modname, mod in _all_tool_modules():
        if mod.NAME not in DESTRUCTIVE_TOOLS:
            continue
        required = mod.SCHEMA["parameters"]["required"]
        assert "confirm" in required, (
            f"{modname}: destructive tool must require 'confirm' field"
        )
        # 也得在 properties 里声明
        assert "confirm" in mod.SCHEMA["parameters"]["properties"], (
            f"{modname}: destructive tool must declare 'confirm' in properties"
        )


def test_handler_accepts_args_dict():
    """每个 handler 必须能用 dict 调 (registry 调用方式)。"""
    for modname, mod in _all_tool_modules():
        sig = inspect.signature(mod._handler)
        params = list(sig.parameters.values())
        # 至少一个 positional/positional-or-keyword 参数
        positional = [p for p in params
                      if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                    inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        assert len(positional) >= 1, (
            f"{modname}: _handler must accept at least one positional arg (args dict)"
        )


def test_destructive_handler_refuses_without_confirm(monkeypatch):
    """destructive tool 在 confirm 缺失时不应该往 mac-app 发请求, 直接 short-circuit
    返 CONFIRMATION_REQUIRED."""
    from plugins.macos_pim.tools import macos_pim_calendar_event_cancel as cancel_mod
    # 把 call_macos_pim monkeypatch — handler 路径走到这里就说明 short-circuit 失败
    calls = []
    def _no_op_call(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("call_macos_pim should not be invoked when confirm is missing")
    monkeypatch.setattr(cancel_mod, "call_macos_pim", _no_op_call, raising=False)
    out = cancel_mod._handler({"id": "evt_123"})
    assert len(calls) == 0, "destructive handler called mac-app without confirm"
    # 应该返一个 JSON string 含 error_kind=CONFIRMATION_REQUIRED
    import json
    parsed = json.loads(out)
    assert parsed.get("ok") is False
    assert parsed.get("error_kind") in {"CONFIRMATION_REQUIRED", "READ_ONLY_MODE"}


def test_write_capable_handlers_are_blocked_in_read_only_mode(monkeypatch):
    """Beta Mac PIM acceptance is read-only: handlers must not RPC writes."""
    from plugins.macos_pim.tools import (
        macos_pim_calendar_event_cancel,
        macos_pim_calendar_event_create,
        macos_pim_reminders_complete,
        macos_pim_reminders_create,
    )

    modules = [
        (macos_pim_reminders_create, {"title": "do not create"}),
        (macos_pim_reminders_complete, {"id": "rem_123"}),
        (
            macos_pim_calendar_event_create,
            {
                "title": "do not create event",
                "start": "2026-05-31T10:00:00+08:00",
                "end": "2026-05-31T10:30:00+08:00",
            },
        ),
        (macos_pim_calendar_event_cancel, {"id": "evt_123", "confirm": True}),
    ]

    for mod, args in modules:
        calls = []

        def _no_rpc(*rpc_args, **rpc_kwargs):
            calls.append((rpc_args, rpc_kwargs))
            raise AssertionError(f"{mod.NAME} attempted a real write RPC")

        monkeypatch.setattr(mod, "call_macos_pim", _no_rpc, raising=False)
        parsed = json.loads(mod._handler(args))

        assert calls == []
        assert parsed["ok"] is False
        assert parsed["error_kind"] == "READ_ONLY_MODE"
        assert parsed["status"] == "ACTION_REQUIRED"


def test_required_title_tools_refuse_empty_title(monkeypatch):
    """title required 的 tool, 空 title 应该不发 RPC."""
    from plugins.macos_pim.tools import (
        macos_pim_reminders_create as create_rem,
        macos_pim_calendar_event_create as create_evt,
    )
    for mod in (create_rem, create_evt):
        calls = []
        def _no_op(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("should not call RPC on empty title")
        monkeypatch.setattr(mod, "call_macos_pim", _no_op, raising=False)
        out = mod._handler({"title": "  "})
        import json
        parsed = json.loads(out)
        assert parsed.get("ok") is False, f"{mod.NAME}: empty title should fail validation"
        assert len(calls) == 0, f"{mod.NAME}: short-circuited validation should not RPC"
