"""NotionListenerHost + NotionListener 端到端测试。

不打真 ntn CLI / Notion API; 注入 fake driver / fake host_factory 验证生命周期 +
dispatch 路径。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from connectors._base import Event, PollDriver


# ============================================================
# Fake driver
# ============================================================


class _FakeNotionDriver(PollDriver):
    """每 cycle 返一组固定 events, 然后 stop。"""

    connector_name = "notion"
    id = "fake.notion.poll"
    event_types = ["notion.fake_event"]
    poll_interval_sec = 0.02

    def __init__(self, batches: List[List[Event]], *, stop_after: int = 1):
        super().__init__()
        self._batches = list(batches)
        self._remaining = stop_after
        self._cycles_done = 0

    async def poll_once(self) -> List[Event]:
        self._cycles_done += 1
        if not self._batches:
            await self.stop()
            return []
        events = self._batches.pop(0)
        self._remaining -= 1
        if self._remaining <= 0:
            # 让本轮 dispatch 完成再 stop
            loop = asyncio.get_event_loop()
            loop.call_later(0.05, lambda: asyncio.create_task(self.stop()))
        return events

    def _load_rules_for_source(self) -> List[Any]:
        # 一条假规则 — 让 _dispatch_event 真的 fire 一次
        class _R:
            id = "notion_fake_rule"
            source = "notion"
            enabled = True
            when = {"event": "notion.fake_event"}
            surface_type = "memory_only"
            prompt = ""

        return [_R()]


# ============================================================
# Tests
# ============================================================


@pytest.mark.asyncio
async def test_host_start_stop_lifecycle(tmp_path: Path) -> None:
    """``NotionListenerHost.start()`` → fan task; ``stop()`` drain。"""
    from plugins.notion.host import NotionListenerHost

    captured: List[Dict[str, Any]] = []

    async def _capture(envelope, *, notify=None):
        captured.append(envelope)
        return MagicMock(decision="fired")

    host = NotionListenerHost(
        data_root=tmp_path,
        dispatcher=_capture,
    )
    assert host.connector_name == "notion"

    events = [Event(id="e1", event_type="notion.fake_event", payload={"x": 1})]
    d = _FakeNotionDriver([events])
    host.register(d)

    await host.start()
    # 等 driver 跑 1 cycle + dispatch
    await asyncio.sleep(0.2)
    await host.stop()

    assert len(captured) == 1
    env = captured[0]
    assert env["source"] == "notion"
    assert env["event_type"] == "notion.fake_event"
    assert env["payload"] == {"x": 1}


@pytest.mark.asyncio
async def test_host_state_path_is_per_connector(tmp_path: Path) -> None:
    """driver state 文件路径必须落在 ``<data_root>/runtime/notion/`` 下,
    不污染 feishu 目录。"""
    from plugins.notion.host import NotionListenerHost

    host = NotionListenerHost(
        data_root=tmp_path,
        dispatcher=lambda *a, **kw: None,
    )
    d = _FakeNotionDriver([[]])
    host.register(d)
    await host.start()
    await asyncio.sleep(0.1)
    await host.stop()

    # state 文件应该存在
    expected_dir = tmp_path / "runtime" / "notion"
    assert expected_dir.exists(), (
        f"expected state dir {expected_dir} not created"
    )


@pytest.mark.asyncio
async def test_host_register_after_start_is_noop(tmp_path: Path) -> None:
    from plugins.notion.host import NotionListenerHost

    host = NotionListenerHost(
        data_root=tmp_path,
        dispatcher=lambda *a, **kw: None,
    )
    d1 = _FakeNotionDriver([[]])
    host.register(d1)
    await host.start()

    d2 = _FakeNotionDriver([[]])
    d2.id = "fake.notion.poll.2"
    host.register(d2)  # after start — should warn, not add
    assert len(host.drivers()) == 1

    await host.stop()


# ============================================================
# NotionListener — listener.py 包装
# ============================================================


@pytest.mark.asyncio
async def test_listener_start_stop_idempotent(tmp_path: Path) -> None:
    from triggers.sources.notion import NotionListener

    captured_host_kwargs: Dict[str, Any] = {}

    class _FakeHost:
        def __init__(self, **kwargs):
            captured_host_kwargs.update(kwargs)
            self.connector_name = "notion"
            self._started = False

        async def start(self):
            self._started = True

        async def stop(self):
            self._started = False

    listener = NotionListener(
        host_factory=_FakeHost,
        drivers_register_all=lambda h: 0,
        data_root=tmp_path,
    )
    assert listener.running() is False
    await listener.start()
    assert listener.running() is True
    # 第二次 start — no-op
    await listener.start()
    assert listener.running() is True
    await listener.stop()
    assert listener.running() is False
    # 第二次 stop — no-op
    await listener.stop()


@pytest.mark.asyncio
async def test_listener_passes_dispatcher_to_host(tmp_path: Path) -> None:
    """listener 必须给 host 注入一个 callable dispatcher。"""
    from triggers.sources.notion import NotionListener

    captured_kwargs: Dict[str, Any] = {}

    class _FakeHost:
        def __init__(self, **kwargs):
            captured_kwargs.update(kwargs)
            self.connector_name = "notion"

        async def start(self):
            pass

        async def stop(self):
            pass

    listener = NotionListener(
        host_factory=_FakeHost,
        drivers_register_all=lambda h: 0,
        data_root=tmp_path,
    )
    await listener.start()
    assert "dispatcher" in captured_kwargs
    assert callable(captured_kwargs["dispatcher"])


@pytest.mark.asyncio
async def test_listener_dispatcher_dedupe_same_event(tmp_path: Path) -> None:
    """同一 event 被 host 按 rule fan-out 调多次 → 我们只 fire handle_event 一次。"""
    from triggers.sources.notion import NotionListener
    import triggers.sources.notion.listener as listener_mod

    fire_count = [0]

    async def _fake_handle_event(event, *, agent_factory=None, trace_writer=None):
        fire_count[0] += 1
        # 不依赖真 TriggerResult dataclass — listener 用 duck typing 读
        # ok / rule_id / session_id / final_response / error 五个字段
        return [MagicMock(
            ok=True, rule_id="r1", session_id="s", final_response="ok", error=None,
        )]

    # monkey-patch triggers.engine.handle_event 入口
    import triggers.engine as engine_mod
    original = engine_mod.handle_event
    engine_mod.handle_event = _fake_handle_event  # type: ignore[assignment]
    try:
        captured_kwargs: Dict[str, Any] = {}

        class _FakeHost:
            def __init__(self, **kwargs):
                captured_kwargs.update(kwargs)

            async def start(self):
                pass

            async def stop(self):
                pass

        listener = NotionListener(
            host_factory=_FakeHost,
            drivers_register_all=lambda h: 0,
            data_root=tmp_path,
        )
        await listener.start()
        dispatcher = captured_kwargs["dispatcher"]
        env = {
            "source": "notion",
            "rule_id": "r_alpha",
            "event_type": "notion.page_mentioned",
            "fired_at_ms": 1715000000000,
            "payload": {"page_id": "p_xyz", "page_title": "x"},
        }
        env2 = dict(env)
        env2["rule_id"] = "r_beta"  # 同 event 不同 rule
        r1 = await dispatcher(env)
        r2 = await dispatcher(env2)
        await listener.stop()

        assert fire_count[0] == 1, f"handle_event fired {fire_count[0]} times, expected 1"
        assert r1.decision == "fired"
        assert r2.decision == "deduped"
    finally:
        engine_mod.handle_event = original  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_listener_envelope_to_engine_event_shape() -> None:
    """envelope_to_engine_event 翻译形态正确 — engine 的 match.py 依赖这个 shape。"""
    from triggers.sources.notion.listener import _envelope_to_engine_event

    env = {
        "source": "notion",
        "rule_id": "r1",
        "event_type": "notion.page_created",
        "fired_at_ms": 1715000000000,
        "payload": {"page_id": "p1", "page_title": "X"},
    }
    e = _envelope_to_engine_event(env)
    assert e["source"] == "notion"
    assert e["type"] == "notion.page_created"
    assert "T" in e["time"]  # ISO 8601
    assert e["payload"]["page_id"] == "p1"
    # ``rule_id`` 字段被刻意丢弃 (engine 自己 match)
    assert "rule_id" not in e
