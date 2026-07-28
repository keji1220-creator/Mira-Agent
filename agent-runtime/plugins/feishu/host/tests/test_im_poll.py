"""Tests for ``plugins.feishu.host.drivers.im_poll``.

Framework-owned behavior such as state persistence and listener lifecycle is
covered by :mod:`plugins.feishu.host.tests.test_host`; this file focuses on
the IM driver contract.

Covers:

1. Payload normalization: lark-cli message → trigger envelope payload.
2. Cold-start window uses 5min lookback; subsequent cycles use
   ``last_poll - 60s`` overlap.
3. Dedupe by message_id: same message across consecutive cycles fires
   once (framework dedup via ``_seen_ids``).
4. Self-echo suppression: messages from the driver's own open_id are
   marked seen but not dispatched.
5. Rule fan-out: one message fires once per matching rule (framework
   ``_dispatch_event`` fans out per rule).
6. Unsupported event types log a one-shot warning + skip.
7. Auth/scope errors emit ``service_notice_cb`` exactly once.
8. End-to-end: host + driver dispatches events through the dispatcher
   in the correct envelope shape.
9. Driver id + event_types are stable (so the matcher's
   ``SUPPORTED_EVENTS`` keys keep matching).

No real lark-cli / no real triggers; FakeLark is the only injection
surface.
"""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from plugins.feishu._lark import LarkResult
from plugins.feishu.host import Event, FeishuListenerHost
from plugins.feishu.host.drivers import im_poll
from plugins.feishu.host.drivers.im_poll import (
    IMPollDriver,
    SUPPORTED_EVENT_TYPES,
)


# =============================================================================
# Test doubles
# =============================================================================

@dataclass
class FakeRule:
    """Mimics TriggerRule (only fields the driver reads)."""
    id: str
    source: str = "feishu"
    when: Dict[str, Any] = field(default_factory=dict)
    enabled: bool = True


def _make_lark_messages(*messages: Dict[str, Any]) -> LarkResult:
    return LarkResult(
        ok=True,
        data={
            "ok": True,
            "identity": "user",
            "data": {
                "has_more": False,
                "messages": list(messages),
                "page_token": "",
                "total": len(messages),
            },
        },
        raw_stdout="",
        raw_stderr="",
        code=0,
    )


def _auth_status_result(user_open_id: str = "ou_self") -> LarkResult:
    return LarkResult(
        ok=True,
        data={
            "identity": "user",
            "userOpenId": user_open_id,
            "userName": "Test User",
            "scope": "im:message.p2p_msg:get_as_user im:message.group_msg:get_as_user",
            "tokenStatus": "valid",
        },
        raw_stdout="",
        raw_stderr="",
        code=0,
    )


def _empty_search() -> LarkResult:
    return _make_lark_messages()


def _make_msg(
    message_id: str,
    *,
    sender_id: str = "ou_other",
    content: str = "hello",
    chat_id: str = "oc_chat1",
    chat_type: str = "p2p",
    msg_type: str = "text",
    mentions: Optional[List[Dict[str, Any]]] = None,
    create_time: str = "2026-05-11 21:00",
) -> Dict[str, Any]:
    return {
        "chat_id": chat_id,
        "content": content,
        "create_time": create_time,
        "deleted": False,
        "mentions": mentions or [],
        "message_id": message_id,
        "msg_type": msg_type,
        "sender": {
            "id": sender_id,
            "id_type": "open_id",
            "sender_type": "user",
            "tenant_key": "test_tenant",
        },
        "thread_id": "",
        "message_app_link": f"https://applink.feishu.cn/{message_id}",
    }


class FakeLark:
    """Records every run_lark call + returns scripted results.

    Tests inject this via ``driver._run_lark_sync = fake`` after setup.
    """

    def __init__(self):
        self.calls: List[List[str]] = []
        self.auth_status_result: LarkResult = _auth_status_result()
        self.search_responses_at_me: List[LarkResult] = []
        self.search_responses_p2p: List[LarkResult] = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if args and args[0] == "auth" and args[1:2] == ["status"]:
            return self.auth_status_result
        if args[:2] == ["im", "+messages-search"]:
            if "--is-at-me" in args:
                if self.search_responses_at_me:
                    return self.search_responses_at_me.pop(0)
            elif "--chat-type" in args:
                if self.search_responses_p2p:
                    return self.search_responses_p2p.pop(0)
            return _empty_search()
        return LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=1, error_kind="GENERIC", error="unexpected",
        )


async def _setup_driver(
    driver: IMPollDriver,
    *,
    data_root: Path,
    service_notice_cb=None,
    notify_cb=None,
    dispatcher=None,
) -> None:
    """setup() driver — fake lark must be wired before this is called
    because setup() invokes _refresh_user_open_id()."""
    await driver.setup(
        data_root=data_root,
        service_notice_cb=service_notice_cb,
        notify_cb=notify_cb,
        dispatcher=dispatcher,
    )


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture
def captured_dispatches():
    return []


@pytest.fixture
def captured_notices():
    return []


@pytest.fixture
def fake_dispatcher(captured_dispatches):
    @dataclass
    class _Result:
        decision: str = "fired"
        rule_id: str = ""
        source: str = "feishu"

    async def _disp(envelope, *, notify=None):
        captured_dispatches.append(envelope)
        return _Result(decision="fired", rule_id=envelope["rule_id"])

    return _disp


@pytest.fixture
def driver_factory(tmp_path: Path):
    """Build an IMPollDriver wired to a FakeLark + injected rules.

    Returns ``(driver, fake_lark)`` after ``setup()`` ran.
    """
    async def _make(
        *,
        rules: List[FakeRule],
        fake: Optional[FakeLark] = None,
        service_notice_cb=None,
        notify_cb=None,
        dispatcher=None,
    ):
        fake = fake or FakeLark()
        drv = IMPollDriver()
        drv._run_lark_sync = fake
        drv._rules_loader_override = lambda: list(rules)
        # Short poll interval for tests that fall back to the run loop.
        drv.poll_interval_sec = 999.0
        await _setup_driver(
            drv,
            data_root=tmp_path,
            service_notice_cb=service_notice_cb,
            notify_cb=notify_cb,
            dispatcher=dispatcher,
        )
        return drv, fake

    return _make


# =============================================================================
# 1. Payload normalization (static — no driver instance needed)
# =============================================================================

def test_build_payload_for_mention():
    msg = _make_msg(
        "om_1",
        content="@me 求确认",
        mentions=[{"id": "ou_self", "key": "@_user_1", "name": "Me"}],
    )
    out = IMPollDriver._build_payload("im_mention", msg)
    assert out["chat_id"] == "oc_chat1"
    assert out["chat_type"] == "group"        # mention → group
    assert out["sender_open_id"] == "ou_other"
    assert out["preview"] == "@me 求确认"
    assert out["message_id"] == "om_1"
    assert out["message_type"] == "text"
    assert out["mentions"] == [{"open_id": "ou_self", "name": "Me"}]
    assert out["event_type"] == "im_mention"
    assert out["message_app_link"].endswith("om_1")


def test_build_payload_for_p2p():
    msg = _make_msg("om_2", chat_type="p2p", content="hi")
    out = IMPollDriver._build_payload("im_p2p_received", msg)
    assert out["chat_type"] == "p2p"
    assert out["event_type"] == "im_p2p_received"


def test_build_payload_truncates_long_content():
    msg = _make_msg("om_3", content="x" * 1000)
    out = IMPollDriver._build_payload("im_p2p_received", msg)
    assert len(out["preview"]) == 500


def test_msg_create_time_ms_parses_minute_precision():
    msg = _make_msg("om_4", create_time="2026-05-11 21:00")
    ms = IMPollDriver._msg_create_time_ms(msg)
    assert ms is not None
    assert ms > 0


def test_msg_create_time_ms_handles_unparseable():
    assert IMPollDriver._msg_create_time_ms({"create_time": "not a date"}) is None
    assert IMPollDriver._msg_create_time_ms({}) is None
    assert IMPollDriver._msg_create_time_ms({"create_time": None}) is None


# =============================================================================
# 2. poll_once with fake lark-cli
# =============================================================================

@pytest.mark.asyncio
async def test_one_poll_cycle_yields_mention_event(driver_factory):
    rules = [FakeRule(id="r1", when={"event": "im_mention"})]
    fake = FakeLark()
    fake.search_responses_at_me.append(_make_lark_messages(
        _make_msg("om_1", content="@me 看下"),
    ))
    drv, _ = await driver_factory(rules=rules, fake=fake)

    events = await drv.poll_once()
    assert len(events) == 1
    ev = events[0]
    assert ev.id == "om_1"
    assert ev.event_type == "im_mention"
    assert ev.payload["chat_id"] == "oc_chat1"
    assert ev.payload["message_id"] == "om_1"


@pytest.mark.asyncio
async def test_dedupe_by_message_id_across_cycles(
    driver_factory, captured_dispatches, fake_dispatcher,
):
    rules = [FakeRule(id="r1", when={"event": "im_p2p_received"})]
    fake = FakeLark()
    # Both cycles return the same message
    fake.search_responses_p2p.append(_make_lark_messages(
        _make_msg("om_dup", content="ping"),
    ))
    fake.search_responses_p2p.append(_make_lark_messages(
        _make_msg("om_dup", content="ping"),
    ))
    drv, _ = await driver_factory(
        rules=rules, fake=fake, dispatcher=fake_dispatcher,
    )

    # Frame the framework's run-loop semantics: poll_once returns Event
    # list; the run loop is what dedupes. Simulate the run loop's per-
    # event dedupe by hand here.
    for _ in range(2):
        events = await drv.poll_once()
        for ev in events:
            if ev.id and ev.id not in drv._seen_ids:
                drv._seen_ids.append(ev.id)
                await drv._dispatch_event(ev, rules)

    assert len(captured_dispatches) == 1


@pytest.mark.asyncio
async def test_self_echo_suppression(driver_factory):
    rules = [FakeRule(id="r1", when={"event": "im_p2p_received"})]
    fake = FakeLark()
    # Listener's user_open_id = ou_self (from auth status default)
    fake.search_responses_p2p.append(_make_lark_messages(
        _make_msg("om_self", sender_id="ou_self", content="i sent this"),
        _make_msg("om_other", sender_id="ou_other", content="from someone else"),
    ))
    drv, _ = await driver_factory(rules=rules, fake=fake)

    events = await drv.poll_once()
    # Only the foreign message fires.
    assert len(events) == 1
    assert events[0].payload["message_id"] == "om_other"
    # Self-echo is marked seen so the framework's dedup never reconsiders
    # it.
    assert "om_self" in drv._seen_ids


@pytest.mark.asyncio
async def test_rule_fanout_via_dispatch(
    driver_factory, captured_dispatches, fake_dispatcher,
):
    rules = [
        FakeRule(id="r1", when={"event": "im_mention"}),
        FakeRule(id="r2", when={"event": "im_mention", "keyword_contains": "ignored"}),
    ]
    fake = FakeLark()
    fake.search_responses_at_me.append(_make_lark_messages(
        _make_msg("om_1", content="@me 看下"),
    ))
    drv, _ = await driver_factory(
        rules=rules, fake=fake, dispatcher=fake_dispatcher,
    )

    events = await drv.poll_once()
    assert len(events) == 1  # one message → one event
    # Framework's _dispatch_event fans out per rule.
    await drv._dispatch_event(events[0], rules)
    assert len(captured_dispatches) == 2
    assert {e["rule_id"] for e in captured_dispatches} == {"r1", "r2"}


@pytest.mark.asyncio
async def test_no_rules_means_no_lark_calls(driver_factory):
    fake = FakeLark()
    drv, _ = await driver_factory(rules=[], fake=fake)

    events = await drv.poll_once()
    assert events == []
    # No search calls should be made when no feishu rules exist (auth
    # status was already called during setup, so we filter on search).
    search_calls = [c for c in fake.calls if c[:2] == ["im", "+messages-search"]]
    assert search_calls == []


@pytest.mark.asyncio
async def test_unsupported_event_logs_once(driver_factory, caplog):
    rules = [FakeRule(id="future", when={"event": "doc_share_added"})]
    fake = FakeLark()
    drv, _ = await driver_factory(rules=rules, fake=fake)

    with caplog.at_level("WARNING", logger="feishu.host.im"):
        await drv.poll_once()
        await drv.poll_once()
    warnings = [r for r in caplog.records if "not implemented" in r.getMessage()]
    assert len(warnings) == 1


# =============================================================================
# 3. Time window
# =============================================================================

@pytest.mark.asyncio
async def test_cold_start_lookback_5min(driver_factory):
    """First poll cycle (no prior last_poll_ms) looks back 5 minutes."""
    rules = [FakeRule(id="r1", when={"event": "im_mention"})]
    fake = FakeLark()
    drv, _ = await driver_factory(rules=rules, fake=fake)

    await drv.poll_once()
    # Find the search call argv and inspect --start / --end.
    search_calls = [c for c in fake.calls if c[:2] == ["im", "+messages-search"]]
    assert len(search_calls) >= 1
    argv = search_calls[0]
    start_idx = argv.index("--start") + 1
    end_idx = argv.index("--end") + 1
    start_iso = argv[start_idx]
    end_iso = argv[end_idx]
    # Parse loosely — they should differ by ~5 minutes (300s) on cold
    # start.
    from datetime import datetime as _dt
    s = _dt.fromisoformat(start_iso)
    e = _dt.fromisoformat(end_iso)
    delta_sec = (e - s).total_seconds()
    assert 299 <= delta_sec <= 301


@pytest.mark.asyncio
async def test_warm_window_uses_last_poll_minus_overlap(driver_factory):
    """Second cycle uses last_poll - 60s overlap, not the 5min cold
    lookback."""
    rules = [FakeRule(id="r1", when={"event": "im_mention"})]
    fake = FakeLark()
    drv, _ = await driver_factory(rules=rules, fake=fake)

    await drv.poll_once()  # cold; sets last_poll_ms
    fake.calls.clear()
    await drv.poll_once()  # warm

    search_calls = [c for c in fake.calls if c[:2] == ["im", "+messages-search"]]
    assert len(search_calls) >= 1
    argv = search_calls[0]
    start_iso = argv[argv.index("--start") + 1]
    end_iso = argv[argv.index("--end") + 1]
    from datetime import datetime as _dt
    s = _dt.fromisoformat(start_iso)
    e = _dt.fromisoformat(end_iso)
    delta_sec = (e - s).total_seconds()
    # Should be close to 60s overlap (not 300s cold lookback).
    assert 50 <= delta_sec <= 75


# =============================================================================
# 4. Service notices (auth / scope errors)
# =============================================================================

@pytest.mark.asyncio
async def test_scope_missing_emits_service_notice_once(
    tmp_path, captured_notices,
):
    rules = [FakeRule(id="r1", when={"event": "im_mention"})]

    def fake_lark(args, **kwargs):
        if args[:2] == ["auth", "status"]:
            return _auth_status_result()
        return LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="scope required",
            code=1, error_kind="SCOPE_MISSING",
            error="scope required for im:message.group_msg",
        )

    drv = IMPollDriver()
    drv._run_lark_sync = fake_lark
    drv._rules_loader_override = lambda: list(rules)
    drv.poll_interval_sec = 999.0
    await drv.setup(
        data_root=tmp_path,
        service_notice_cb=lambda sev, msg: captured_notices.append((sev, msg)),
        notify_cb=None,
        dispatcher=None,
    )
    await drv.poll_once()
    await drv.poll_once()

    assert len(captured_notices) == 1
    assert captured_notices[0][0] == "warning"
    assert "lark-cli auth login --scope" in captured_notices[0][1]


@pytest.mark.asyncio
async def test_auth_expired_emits_clear_remediation(tmp_path, captured_notices):
    rules = [FakeRule(id="r1", when={"event": "im_mention"})]

    def fake_lark(args, **kwargs):
        if args[:2] == ["auth", "status"]:
            return _auth_status_result()
        return LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="token expired",
            code=1, error_kind="AUTH_EXPIRED", error="token expired",
        )

    drv = IMPollDriver()
    drv._run_lark_sync = fake_lark
    drv._rules_loader_override = lambda: list(rules)
    drv.poll_interval_sec = 999.0
    await drv.setup(
        data_root=tmp_path,
        service_notice_cb=lambda sev, msg: captured_notices.append((sev, msg)),
        notify_cb=None,
        dispatcher=None,
    )
    await drv.poll_once()
    msgs = [m for _, m in captured_notices]
    assert any("auth login --recommend" in m for m in msgs)


# =============================================================================
# 5. End-to-end: host + driver dispatches events
# =============================================================================

@pytest.mark.asyncio
async def test_im_poll_end_to_end_dispatches_through_host(tmp_path):
    """Wire IMPollDriver into the host; verify one cycle's events flow
    through the dispatcher in the correct envelope shape and dedupes
    across cycles."""

    calls: List[Dict[str, Any]] = []

    async def capture(envelope, *, notify=None):
        calls.append(envelope)
        return type("R", (), {"decision": "fired", "rule_id": envelope["rule_id"]})()

    rules = [FakeRule(id="r_e2e", when={"event": "im_mention"})]

    fake = FakeLark()

    class _Drv(IMPollDriver):
        poll_interval_sec = 0.05

        def _load_rules_for_source(self):
            return list(rules)

    drv = _Drv()
    drv._run_lark_sync = fake

    # Script two cycles: same message both times → dedupe → 1 dispatch.
    fake.search_responses_at_me.append(_make_lark_messages(
        _make_msg("om_e2e", content="@me e2e"),
    ))
    fake.search_responses_at_me.append(_make_lark_messages(
        _make_msg("om_e2e", content="@me e2e"),
    ))

    host = FeishuListenerHost(data_root=tmp_path, dispatcher=capture)
    host.register(drv)
    await host.start()
    # Let two cycles run.
    await asyncio.sleep(0.2)
    await asyncio.wait_for(host.stop(), timeout=5.0)

    # One unique message → one dispatch even across two cycles.
    assert len(calls) == 1
    env = calls[0]
    assert env["source"] == "feishu"
    assert env["rule_id"] == "r_e2e"
    assert env["event_type"] == "im_mention"
    assert env["payload"]["message_id"] == "om_e2e"


# =============================================================================
# 6. Driver shape sanity
# =============================================================================

def test_driver_id_and_event_types():
    drv = IMPollDriver()
    assert drv.id == "im.poll"
    assert sorted(drv.event_types) == ["im_mention", "im_p2p_received"]
    assert SUPPORTED_EVENT_TYPES == {"im_mention", "im_p2p_received"}


def test_im_poll_register_hooks_into_host(tmp_path):
    host = FeishuListenerHost(data_root=tmp_path)
    im_poll.register(host)
    ids = {d.id for d in host.drivers()}
    assert "im.poll" in ids


def test_env_override_poll_interval(monkeypatch):
    monkeypatch.setenv("FG_FEISHU_POLL_INTERVAL_SEC", "5")
    drv = IMPollDriver()
    assert drv.poll_interval_sec == 5.0


def test_env_override_unparseable_falls_back(monkeypatch):
    monkeypatch.setenv("FG_FEISHU_POLL_INTERVAL_SEC", "not_a_number")
    drv = IMPollDriver()
    # Falls back to default 30s.
    assert drv.poll_interval_sec == 30.0
