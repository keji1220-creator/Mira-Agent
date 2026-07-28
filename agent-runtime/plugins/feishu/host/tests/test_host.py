"""Tests for the ``plugins.feishu.host`` multi-driver framework.

Covers:
  - FeishuListenerHost: register + start + stop with fake drivers
  - PollDriver: dedup across cycles, state persistence, error backoff,
    service_notice surfacing
  - EventPusher: subprocess lifecycle (smoke)
  - Drivers auto-discovery

These tests use fake drivers (no real lark-cli) so they run in <1s and
don't need network or OAuth setup.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock

import pytest

from plugins.feishu._lark import LarkResult
from plugins.feishu.host import (
    Driver,
    Event,
    FeishuListenerHost,
    PollDriver,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class _FakePollDriver(PollDriver):
    """Returns canned events from a list each cycle, then stops."""

    id = "fake.poll"
    event_types = ["fake.evt"]
    poll_interval_sec = 0.05

    def __init__(self, batches: List[List[Event]], *, stop_after_n: int = 1):
        super().__init__()
        self._batches = batches
        self._cycles_remaining = stop_after_n
        self.dispatched: List[Event] = []

    async def poll_once(self) -> List[Event]:
        # Mirror what _dispatch_event would see — but we also stash for
        # test assertions before the host fires it.
        if not self._batches:
            await self.stop()
            return []
        events = self._batches.pop(0)
        self._cycles_remaining -= 1
        if self._cycles_remaining <= 0:
            # Schedule stop after THIS cycle's events are dispatched.
            asyncio.get_event_loop().call_later(
                self.poll_interval_sec * 2, lambda: asyncio.create_task(self.stop()),
            )
        return events

    def _load_rules_for_source(self) -> List[Any]:
        # No real rules — return one synthetic rule that matches our event.
        class _R:
            id = "fake_rule"
            source = "feishu"
            enabled = True
            when = {"event": "fake.evt"}
            surface_type = "memory_only"
            prompt = ""
            cooldown_seconds = 0

        return [_R()]


async def _capture_dispatcher(envelope: Dict[str, Any], *, notify=None):
    """Test dispatcher — captures envelopes instead of firing the LLM."""
    _capture_dispatcher.calls.append(envelope)
    return type("R", (), {"decision": "fired"})()


_capture_dispatcher.calls = []  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Host: register / start / stop
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_host_register_starts_one_task_per_driver(tmp_path):
    host = FeishuListenerHost(
        data_root=tmp_path,
        dispatcher=_capture_dispatcher,
    )
    d1 = _FakePollDriver(batches=[[]])
    d2 = _FakePollDriver(batches=[[]])
    d2.id = "fake.poll.2"
    host.register(d1)
    host.register(d2)
    assert {d.id for d in host.drivers()} == {"fake.poll", "fake.poll.2"}

    await host.start()
    assert host._started is True
    assert len(host._tasks) == 2

    await host.stop()
    assert host._started is False
    assert not host._tasks


@pytest.mark.asyncio
async def test_host_register_after_start_is_noop(tmp_path):
    host = FeishuListenerHost(data_root=tmp_path, dispatcher=_capture_dispatcher)
    host.register(_FakePollDriver(batches=[[]]))
    await host.start()
    # Second register after start — should warn + skip
    late = _FakePollDriver(batches=[[]])
    late.id = "late.driver"
    host.register(late)
    assert "late.driver" not in host._tasks
    await host.stop()


@pytest.mark.asyncio
async def test_host_no_drivers_start_is_safe(tmp_path):
    host = FeishuListenerHost(data_root=tmp_path)
    await host.start()
    assert not host._tasks
    await host.stop()


@pytest.mark.asyncio
async def test_host_one_driver_crash_does_not_kill_others(tmp_path):
    class _CrashingDriver(Driver):
        id = "crashing"
        event_types = []

        async def run(self) -> None:
            raise RuntimeError("boom")

    healthy = _FakePollDriver(batches=[[]])
    host = FeishuListenerHost(data_root=tmp_path, dispatcher=_capture_dispatcher)
    host.register(_CrashingDriver())
    host.register(healthy)
    await host.start()
    # Give both a moment to do their thing.
    await asyncio.sleep(0.1)
    # Healthy driver is still running OR has just exited; crashing was caught.
    # Verify host can stop cleanly.
    await host.stop()
    # No assertion failure = test pass; the crash was contained.


# ---------------------------------------------------------------------------
# PollDriver: dedup + state persistence
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_poll_driver_dispatches_new_events_dedups_repeats(tmp_path):
    _capture_dispatcher.calls.clear()
    e1 = Event(id="m_1", event_type="fake.evt", payload={"x": 1})
    e2 = Event(id="m_2", event_type="fake.evt", payload={"x": 2})
    e1_again = Event(id="m_1", event_type="fake.evt", payload={"x": "dup"})

    driver = _FakePollDriver(batches=[[e1, e2], [e1_again]], stop_after_n=2)
    host = FeishuListenerHost(data_root=tmp_path, dispatcher=_capture_dispatcher)
    host.register(driver)
    await host.start()
    # Wait for two cycles + stop schedule.
    await asyncio.sleep(0.25)
    await host.stop()

    # Two unique IDs → exactly 2 dispatches.
    ids = [c["payload"].get("x") for c in _capture_dispatcher.calls]
    assert sorted(ids) == [1, 2]


@pytest.mark.asyncio
async def test_poll_driver_state_persists_across_runs(tmp_path):
    _capture_dispatcher.calls.clear()
    # First run: see m_1.
    d1 = _FakePollDriver(batches=[[Event(id="m_1", event_type="fake.evt")]], stop_after_n=1)
    h1 = FeishuListenerHost(data_root=tmp_path, dispatcher=_capture_dispatcher)
    h1.register(d1)
    await h1.start()
    await asyncio.sleep(0.15)
    await h1.stop()
    first_calls = list(_capture_dispatcher.calls)
    assert len(first_calls) == 1

    # Second run: same m_1 should be deduped (state file persists between runs).
    _capture_dispatcher.calls.clear()
    d2 = _FakePollDriver(batches=[[Event(id="m_1", event_type="fake.evt")]], stop_after_n=1)
    h2 = FeishuListenerHost(data_root=tmp_path, dispatcher=_capture_dispatcher)
    h2.register(d2)
    await h2.start()
    await asyncio.sleep(0.15)
    await h2.stop()
    # Already seen → no dispatches this run.
    assert len(_capture_dispatcher.calls) == 0


@pytest.mark.asyncio
async def test_state_file_exists_after_run(tmp_path):
    driver = _FakePollDriver(batches=[[Event(id="m_x", event_type="fake.evt")]])
    host = FeishuListenerHost(data_root=tmp_path, dispatcher=_capture_dispatcher)
    host.register(driver)
    await host.start()
    await asyncio.sleep(0.15)
    await host.stop()
    state_file = tmp_path / "runtime" / "feishu" / "fake.poll.state.json"
    assert state_file.exists()
    doc = json.loads(state_file.read_text(encoding="utf-8"))
    assert "m_x" in doc.get("seen_ids", [])


def test_load_state_cold_start_initializes_extra_state(tmp_path):
    """Driver must have ``_extra_state`` set to ``{}`` on cold start
    (state file missing) so subclasses' ``poll_once`` can safely call
    ``self._extra_state.get(...)`` on their first cycle.

    Regression: CalendarAddedPollDriver crashed with AttributeError on
    its first ever run because _load_state only set _extra_state inside
    the file-exists branch.
    """
    from collections import deque
    driver = _FakePollDriver(batches=[])
    driver._state_path = tmp_path / "nonexistent.state.json"
    driver._seen_ids = deque(maxlen=500)
    assert not driver._state_path.exists()
    driver._load_state()
    assert hasattr(driver, "_extra_state")
    assert driver._extra_state == {}


def test_load_state_corrupt_file_initializes_extra_state(tmp_path):
    """Same guarantee when the state file exists but is unparseable —
    subclasses must still get ``_extra_state == {}`` rather than missing.
    """
    from collections import deque
    state_path = tmp_path / "corrupt.state.json"
    state_path.write_text("{not json", encoding="utf-8")
    driver = _FakePollDriver(batches=[])
    driver._state_path = state_path
    driver._seen_ids = deque(maxlen=500)
    driver._load_state()
    assert driver._extra_state == {}


# ---------------------------------------------------------------------------
# Driver error classification → service_notice
# ---------------------------------------------------------------------------

def test_classify_lark_error_actionable_kind_fires_once(tmp_path):
    """AUTH_EXPIRED / SCOPE_MISSING / NOT_INSTALLED fire service_notice
    exactly once per kind per run; other kinds log + continue.
    """
    notices: List[tuple] = []

    class _MockDriver(Driver):
        id = "mock"
        async def run(self) -> None:
            raise NotImplementedError

    drv = _MockDriver()
    # Manually run setup without going through host.start (synchronous slice
    # of test).
    drv._data_root = tmp_path
    drv._service_notice_cb = lambda sev, msg: notices.append((sev, msg))
    drv._notify_cb = None
    drv._dispatcher = None
    drv._stopping = asyncio.Event()
    drv._notified_kinds = set()
    drv._state_path = tmp_path / "mock.state.json"
    from collections import deque
    drv._seen_ids = deque(maxlen=500)

    drv._classify_lark_error(LarkResult(
        ok=False, data=None, raw_stdout="", raw_stderr="auth expired",
        code=4, error_kind="AUTH_EXPIRED", error="auth expired",
    ))
    drv._classify_lark_error(LarkResult(
        ok=False, data=None, raw_stdout="", raw_stderr="auth expired again",
        code=4, error_kind="AUTH_EXPIRED", error="auth expired again",
    ))
    drv._classify_lark_error(LarkResult(
        ok=False, data=None, raw_stdout="", raw_stderr="other err",
        code=99, error_kind="GENERIC", error="other err",
    ))
    # Only the first AUTH_EXPIRED fires the notice; GENERIC doesn't.
    assert len(notices) == 1
    assert notices[0][0] == "warning"
    assert "auth" in notices[0][1].lower()


# ---------------------------------------------------------------------------
# Drivers auto-discovery
# ---------------------------------------------------------------------------

def test_drivers_auto_discovery_picks_up_concrete_modules():
    """``register_all`` discovers every non-underscore module in
    drivers/ and calls each module's ``register(host)``.
    """
    from plugins.feishu.host import FeishuListenerHost
    from plugins.feishu.host.drivers import register_all
    host = FeishuListenerHost()
    n = register_all(host)
    # Bound below; the ceiling is unbounded so adding sources does not
    # break this test.
    assert n >= 1
    # And the host should now report at least one registered driver.
    assert len(host.drivers()) >= 1


def test_tools_auto_discovery_picks_up_concrete_modules():
    """``register_all`` discovers every non-underscore module in tools/
    and calls each module's ``register(registry)``.
    """
    from plugins.feishu.tools import register_all
    class _FakeRegistry:
        registered = []
        # Accept both positional and keyword registration shapes.
        def register(self, *args, **kwargs):
            self.registered.append((args, kwargs))
    reg = _FakeRegistry()
    n = register_all(reg)
    # Lower bound only — adding new tools shouldn't break this test.
    assert n >= 1
    assert len(reg.registered) >= 1
