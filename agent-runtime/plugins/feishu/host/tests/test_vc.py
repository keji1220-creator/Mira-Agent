"""Tests for the feishu vc driver.

Covers the VcRecordedDriver poll path: a canned lark-cli response →
normalized payload → dispatched envelope, with no real lark-cli /
network involved.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from plugins.feishu._lark import LarkResult
from plugins.feishu.host import FeishuListenerHost
from plugins.feishu.host.drivers.vc_recorded import VcRecordedDriver


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------

class _CapturingDispatcher:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def __call__(self, envelope: Dict[str, Any], *, notify=None):
        self.calls.append(envelope)
        return type("R", (), {"decision": "fired"})()


class _FakeRule:
    id = "vc_recording_rule"
    source = "feishu"
    enabled = True
    when = {"event": "vc.meeting_recorded"}
    surface_type = "memory_only"
    prompt = ""
    cooldown_seconds = 0


class _StubVcDriver(VcRecordedDriver):
    """Driver instance that returns a canned LarkResult instead of shelling
    out to lark-cli, and stops itself after one cycle.
    """

    poll_interval_sec = 0.05

    def __init__(self, canned: LarkResult) -> None:
        super().__init__()
        self._canned = canned
        self._cycles_left = 1

    async def _run_lark_async(self, args, **kwargs) -> LarkResult:
        return self._canned

    async def poll_once(self):
        events = await super().poll_once()
        self._cycles_left -= 1
        if self._cycles_left <= 0:
            # Stop after this cycle's events have been dispatched.
            asyncio.get_event_loop().call_later(
                self.poll_interval_sec * 2,
                lambda: asyncio.create_task(self.stop()),
            )
        return events

    def _load_rules_for_source(self) -> List[Any]:
        return [_FakeRule()]


# ---------------------------------------------------------------------------
# Driver: one canned recording → one matching envelope
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_vc_driver_dispatches_recorded_meeting(tmp_path):
    canned = LarkResult(
        ok=True,
        data={
            "data": {
                "meetings": [
                    {
                        "meeting_id": "vc_meeting_abc",
                        "title": "Weekly sync",
                        "recording_url": "https://meetings.feishu.cn/recording/abc",
                        "duration_min": 42,
                        "participants": [
                            {"open_id": "ou_alice", "name": "Alice"},
                            {"open_id": "ou_bob", "name": "Bob"},
                        ],
                    },
                ],
            },
        },
        raw_stdout="",
        raw_stderr="",
        code=0,
    )

    dispatcher = _CapturingDispatcher()
    driver = _StubVcDriver(canned)
    host = FeishuListenerHost(data_root=tmp_path, dispatcher=dispatcher)
    host.register(driver)

    await host.start()
    # Wait long enough for one poll cycle + the scheduled stop.
    await asyncio.sleep(0.3)
    await host.stop()

    assert len(dispatcher.calls) == 1
    env = dispatcher.calls[0]
    assert env["source"] == "feishu"
    assert env["rule_id"] == "vc_recording_rule"
    assert env["event_type"] == "vc.meeting_recorded"
    payload = env["payload"]
    assert payload["meeting_id"] == "vc_meeting_abc"
    assert payload["title"] == "Weekly sync"
    assert payload["recording_url"] == "https://meetings.feishu.cn/recording/abc"
    assert payload["duration_min"] == 42
    assert sorted(payload["participants"]) == ["ou_alice", "ou_bob"]
    assert payload["event_type"] == "vc.meeting_recorded"
