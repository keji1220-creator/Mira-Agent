"""Tests for the feishu bitable driver.

Covers the BitableRecordChangedDriver poll path: synthetic record sets
exercise the checksum-based dedup. Two cycles where cycle-1 returns
``{r1, r2}`` (both first-sighting) and cycle-2 returns ``{r1, r2'}``
(r1 unchanged, r2 fields edited) — only the edited record should fire
on cycle-2.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from plugins.feishu._lark import LarkResult
from plugins.feishu.host import FeishuListenerHost
from plugins.feishu.host.drivers.bitable_record_changed import (
    BitableRecordChangedDriver,
)


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------

class _CapturingDispatcher:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def __call__(self, envelope: Dict[str, Any], *, notify=None):
        self.calls.append(envelope)
        return type("R", (), {"decision": "fired"})()


class _FakeBitableRule:
    """Opted-in rule for table (bascn_test, tbl_test)."""
    id = "bitable_watch_test"
    source = "feishu"
    enabled = True
    when = {
        "event": "bitable.record_changed",
        "app_token": "bascn_test",
        "table_id": "tbl_test",
    }
    surface_type = "memory_only"
    prompt = ""
    cooldown_seconds = 0


def _records_response(records: List[Dict[str, Any]]) -> LarkResult:
    return LarkResult(
        ok=True,
        data={"data": {"records": records}},
        raw_stdout="",
        raw_stderr="",
        code=0,
    )


class _StubBitableDriver(BitableRecordChangedDriver):
    """Driver instance that returns scripted LarkResult batches instead
    of shelling out to lark-cli, and stops itself after N cycles.
    """

    poll_interval_sec = 0.05

    def __init__(self, batches: List[LarkResult]) -> None:
        super().__init__()
        self._batches = list(batches)

    async def _run_lark_async(self, args, **kwargs) -> LarkResult:
        # Pop the next scripted response per table call. If the driver
        # makes more lark-cli calls than batches we've provided, return
        # an empty record set rather than crashing.
        if self._batches:
            return self._batches.pop(0)
        return _records_response([])

    async def poll_once(self):
        events = await super().poll_once()
        if not self._batches:
            # No more scripted batches — schedule shutdown after this
            # cycle's dispatch finishes.
            asyncio.get_event_loop().call_later(
                self.poll_interval_sec * 2,
                lambda: asyncio.create_task(self.stop()),
            )
        return events

    def _load_rules_for_source(self) -> List[Any]:
        return [_FakeBitableRule()]


# ---------------------------------------------------------------------------
# Driver: checksum-based dedup across cycles
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bitable_driver_checksum_dedup_across_cycles(tmp_path):
    """First cycle: both records are new → 2 dispatches. Second cycle:
    r1 unchanged + r2 has a different field value → 1 dispatch (only
    the changed r2)."""
    # Cycle 1: both records first-sighting.
    cycle1 = _records_response([
        {"record_id": "rec_1", "fields": {"name": "alice", "status": "open"}},
        {"record_id": "rec_2", "fields": {"name": "bob",   "status": "open"}},
    ])
    # Cycle 2: r1 byte-identical, r2 status flipped to closed.
    cycle2 = _records_response([
        {"record_id": "rec_1", "fields": {"name": "alice", "status": "open"}},
        {"record_id": "rec_2", "fields": {"name": "bob",   "status": "closed"}},
    ])

    dispatcher = _CapturingDispatcher()
    driver = _StubBitableDriver([cycle1, cycle2])
    host = FeishuListenerHost(data_root=tmp_path, dispatcher=dispatcher)
    host.register(driver)

    await host.start()
    # Two poll cycles @ 50ms each + scheduled stop ~200ms after second.
    await asyncio.sleep(0.4)
    await host.stop()

    # Expected: 2 from cycle-1 (rec_1, rec_2 first-sighting) + 1 from
    # cycle-2 (rec_2 changed). rec_1 in cycle-2 is suppressed by the
    # checksum match.
    assert len(dispatcher.calls) == 3, dispatcher.calls

    by_record: Dict[str, List[Dict[str, Any]]] = {}
    for env in dispatcher.calls:
        by_record.setdefault(env["payload"]["record_id"], []).append(env)
    # rec_1 fires once (first sighting). rec_2 fires twice (first
    # sighting + edit).
    assert len(by_record["rec_1"]) == 1
    assert len(by_record["rec_2"]) == 2

    # Verify envelope shape on the cycle-2 rec_2 edit dispatch.
    rec2_edit = by_record["rec_2"][-1]
    assert rec2_edit["source"] == "feishu"
    assert rec2_edit["rule_id"] == "bitable_watch_test"
    assert rec2_edit["event_type"] == "bitable.record_changed"
    p = rec2_edit["payload"]
    assert p["app_token"] == "bascn_test"
    assert p["table_id"] == "tbl_test"
    assert p["record_id"] == "rec_2"
    assert p["record_fields"]["status"] == "closed"
    # prev_checksum is the cycle-1 checksum, not None (we've seen rec_2 before).
    assert isinstance(p["prev_checksum"], str)
    assert p["prev_checksum"]  # non-empty hex digest
    assert p["event_type"] == "bitable.record_changed"


@pytest.mark.asyncio
async def test_bitable_driver_skips_when_no_rule_opts_in(tmp_path):
    """No rule with bitable.record_changed → driver returns [] without
    even calling lark-cli (zero scopes ⇒ early exit)."""
    call_count = {"n": 0}

    class _NoRulesDriver(_StubBitableDriver):
        async def _run_lark_async(self, args, **kwargs) -> LarkResult:
            call_count["n"] += 1
            return await super()._run_lark_async(args, **kwargs)

        def _load_rules_for_source(self) -> List[Any]:
            # Empty rule list — bitable opt-in scope is also empty.
            return []

    dispatcher = _CapturingDispatcher()
    driver = _NoRulesDriver([_records_response([])])
    host = FeishuListenerHost(data_root=tmp_path, dispatcher=dispatcher)
    host.register(driver)
    await host.start()
    await asyncio.sleep(0.25)
    await host.stop()

    assert dispatcher.calls == []
    assert call_count["n"] == 0
