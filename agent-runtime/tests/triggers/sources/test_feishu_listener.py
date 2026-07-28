"""Tests for ``triggers.sources.feishu.listener``.

Validates that the new ``FeishuListener`` facade:

1. Composes :class:`FeishuListenerHost` with a custom dispatcher that
   routes per-rule envelopes to :func:`triggers.engine.handle_event`
   (instead of the legacy
   ``plugins.memory.focus_guardian.triggers.handle_trigger_async`` router).
2. Translates the host's per-rule envelope shape
   (``{source, rule_id, event_type, fired_at_ms, payload}``) into the
   engine's source-agnostic event shape (``{source, type, time,
   payload}``) — note ``event_type`` → ``type``.
3. Deduplicates within the host's per-rule fan-out so each observed
   event triggers exactly one ``handle_event`` call (the engine itself
   handles per-rule matching downstream).
4. Forwards ``agent_factory`` + ``trace_writer`` from the listener's
   constructor through to every ``handle_event`` invocation.
5. Lifecycle: ``start()`` is idempotent; ``stop()`` drains; ``running()``
   reflects state.

Test seams:
  - ``host_factory`` lets us inject a stub host instead of the real
    :class:`FeishuListenerHost` (avoids importing lark-cli machinery).
  - ``drivers_register_all`` lets us inject a no-op driver registrar.
  - We monkey-patch ``triggers.engine.handle_event`` at the module
    level inside the engine package so the listener's lazy import
    picks up the test stub.

No real lark-cli, no real disk state, no real engine — every external
dependency is mocked / stubbed.
"""
from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

# Ensure agent-runtime root is importable (matches the pattern used by
# tests/triggers/test_engine_handle_event.py).
import os
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from triggers.sources.feishu.listener import (  # noqa: E402
    FeishuListener,
    _DispatchResult,
    _DEDUP_WINDOW_SEC,
    _envelope_to_engine_event,
    _event_dedup_key,
)


# =============================================================================
# Stub host — mirrors the FeishuListenerHost surface the listener calls
# =============================================================================

@dataclass
class _StubHost:
    """Records every call the listener makes against ``FeishuListenerHost``.

    Captures ``__init__`` kwargs (including the engine-bound dispatcher),
    plus ``start()`` / ``stop()`` invocations. Tests interrogate the
    captured dispatcher directly to confirm routing semantics.
    """
    notify_cb: Optional[Callable[[Any], None]] = None
    service_notice_cb: Optional[Callable[[str, str], None]] = None
    dispatcher: Optional[Callable[..., Any]] = None
    data_root: Optional[Any] = None
    started: int = 0
    stopped: int = 0
    drivers_registered: int = 0

    async def start(self) -> None:
        self.started += 1

    async def stop(self) -> None:
        self.stopped += 1


def _build_listener(
    *,
    captured_host: List[_StubHost],
    engine_call_recorder: List[Dict[str, Any]],
    engine_results: Optional[List[Any]] = None,
    engine_raises: Optional[Exception] = None,
    agent_factory: Optional[Callable[[], Any]] = None,
    trace_writer: Optional[Any] = None,
    data_root: Optional[Any] = None,
) -> FeishuListener:
    """Build a listener + monkey-patch the engine module the listener
    will lazy-import inside its dispatcher closure.

    Returns the (un-started) listener; tests call ``start()``.
    """
    if engine_results is None:
        engine_results = []

    async def _fake_handle_event(event, **kwargs):
        engine_call_recorder.append({"event": event, **kwargs})
        if engine_raises is not None:
            raise engine_raises
        return engine_results

    # Replace handle_event in the already-imported engine module so the
    # listener's ``from triggers.engine import handle_event`` lookup
    # picks up our stub.
    import triggers.engine as _engine_mod
    _engine_mod.handle_event = _fake_handle_event  # type: ignore[attr-defined]

    def _host_factory(**kwargs):
        host = _StubHost(**kwargs)
        captured_host.append(host)
        return host

    def _drivers_register_all(host):
        # Stamp the registration count so the listener's log doesn't
        # complain about zero drivers; otherwise no-op.
        host.drivers_registered = 1
        return 1

    return FeishuListener(
        agent_factory=agent_factory,
        trace_writer=trace_writer,
        data_root=data_root,
        host_factory=_host_factory,
        drivers_register_all=_drivers_register_all,
    )


# =============================================================================
# 1. Envelope translation — event_type → type, fired_at_ms → iso time
# =============================================================================

def test_envelope_to_engine_event_basic_shape():
    envelope = {
        "source": "feishu",
        "rule_id": "ignored_at_this_layer",
        "event_type": "im_mention",
        "fired_at_ms": 1715600000000,
        "payload": {"chat_id": "oc_xx", "preview": "hi"},
    }
    event = _envelope_to_engine_event(envelope)

    assert event["source"] == "feishu"
    assert event["type"] == "im_mention"          # event_type -> type
    assert event["payload"] == {"chat_id": "oc_xx", "preview": "hi"}
    assert "rule_id" not in event                  # dropped intentionally
    # time is ISO8601 — just sanity-check the format
    assert isinstance(event["time"], str)
    assert event["time"].startswith("20")


def test_envelope_to_engine_event_falls_back_to_payload_event_type():
    envelope = {
        "source": "feishu",
        "fired_at_ms": 1715600000000,
        "payload": {"event_type": "im_p2p_received", "preview": "hi"},
    }
    event = _envelope_to_engine_event(envelope)
    assert event["type"] == "im_p2p_received"


def test_envelope_to_engine_event_requires_source():
    with pytest.raises(ValueError):
        _envelope_to_engine_event({"event_type": "im_mention"})


def test_envelope_to_engine_event_tolerates_missing_fired_at_ms():
    event = _envelope_to_engine_event({
        "source": "feishu",
        "event_type": "im_mention",
        "payload": {},
    })
    assert isinstance(event["time"], str)


def test_envelope_to_engine_event_normalizes_non_dict_payload():
    event = _envelope_to_engine_event({
        "source": "feishu",
        "event_type": "im_mention",
        "fired_at_ms": 1715600000000,
        "payload": "not a dict",
    })
    assert event["payload"] == {"raw": "not a dict"}


# =============================================================================
# 2. Dedup key — message_id wins, falls back to content fingerprint
# =============================================================================

def test_dedup_key_uses_message_id_from_payload():
    key = _event_dedup_key({
        "source": "feishu",
        "event_type": "im_mention",
        "fired_at_ms": 1,
        "payload": {"message_id": "om_123"},
    })
    assert "om_123" in key
    assert "feishu" in key
    assert "im_mention" in key


def test_dedup_key_falls_back_when_no_id_in_payload():
    key = _event_dedup_key({
        "source": "feishu",
        "event_type": "im_mention",
        "fired_at_ms": 42,
        "payload": {"foo": "bar"},
    })
    # No id; falls back to fired_at_ms-based key.
    assert "42" in key


def test_dedup_key_distinguishes_event_types():
    base_payload = {"message_id": "om_xyz"}
    k1 = _event_dedup_key({
        "source": "feishu", "event_type": "im_mention",
        "fired_at_ms": 1, "payload": base_payload,
    })
    k2 = _event_dedup_key({
        "source": "feishu", "event_type": "im_p2p_received",
        "fired_at_ms": 1, "payload": base_payload,
    })
    assert k1 != k2


# =============================================================================
# 3. Lifecycle — start() + stop() + running()
# =============================================================================

@pytest.mark.asyncio
async def test_start_is_idempotent():
    captured_host: List[_StubHost] = []
    engine_calls: List[Dict[str, Any]] = []
    listener = _build_listener(
        captured_host=captured_host,
        engine_call_recorder=engine_calls,
    )

    await listener.start()
    await listener.start()  # second call should be a no-op

    assert len(captured_host) == 1
    assert captured_host[0].started == 1


@pytest.mark.asyncio
async def test_stop_when_not_started_is_safe():
    captured_host: List[_StubHost] = []
    engine_calls: List[Dict[str, Any]] = []
    listener = _build_listener(
        captured_host=captured_host,
        engine_call_recorder=engine_calls,
    )
    # Never started — must not raise.
    await listener.stop()
    assert listener.running() is False


@pytest.mark.asyncio
async def test_start_stop_lifecycle():
    captured_host: List[_StubHost] = []
    engine_calls: List[Dict[str, Any]] = []
    listener = _build_listener(
        captured_host=captured_host,
        engine_call_recorder=engine_calls,
    )

    await listener.start()
    assert listener.running() is True
    assert captured_host[0].drivers_registered == 1

    await listener.stop()
    assert listener.running() is False
    assert captured_host[0].stopped == 1


@pytest.mark.asyncio
async def test_start_is_inert_when_feishu_connector_disabled(tmp_path):
    (tmp_path / "config.json").write_text(
        '{"connectors":{"feishu":{"enabled":false}}}',
        encoding="utf-8",
    )
    captured_host: List[_StubHost] = []
    engine_calls: List[Dict[str, Any]] = []
    listener = _build_listener(
        captured_host=captured_host,
        engine_call_recorder=engine_calls,
        data_root=tmp_path,
    )

    await listener.start()

    assert listener.running() is False
    assert captured_host == []


# =============================================================================
# 4. Dispatcher — routes to engine.handle_event with translated envelope
# =============================================================================

@pytest.mark.asyncio
async def test_dispatcher_routes_to_handle_event_with_translated_envelope():
    captured_host: List[_StubHost] = []
    engine_calls: List[Dict[str, Any]] = []

    fake_agent = MagicMock(name="agent")
    fake_trace = MagicMock(name="trace_writer")

    @dataclass
    class _FakeAgentRunResult:
        rule_id: str = "r1"
        backend: str = "our_agent"
        session_id: str = "trigger_r1_xyz"
        ok: bool = True
        final_response: str = "done"
        error: Optional[str] = None

    listener = _build_listener(
        captured_host=captured_host,
        engine_call_recorder=engine_calls,
        engine_results=[_FakeAgentRunResult()],
        agent_factory=lambda: fake_agent,
        trace_writer=fake_trace,
    )
    await listener.start()

    dispatcher = captured_host[0].dispatcher
    assert dispatcher is not None

    envelope = {
        "source": "feishu",
        "rule_id": "r1",
        "event_type": "im_mention",
        "fired_at_ms": 1715600000000,
        "payload": {"message_id": "om_A", "chat_id": "oc_x"},
    }
    result = await dispatcher(envelope)

    # Engine was called exactly once with the translated event shape.
    assert len(engine_calls) == 1
    call = engine_calls[0]
    event = call["event"]
    assert event["source"] == "feishu"
    assert event["type"] == "im_mention"      # event_type -> type
    assert event["payload"]["message_id"] == "om_A"
    assert "rule_id" not in event              # dropped from envelope

    # agent_factory + trace_writer flow through.
    assert call["agent_factory"] is listener._agent_factory
    assert call["trace_writer"] is fake_trace

    # _DispatchResult exposes the legacy attribute set the host expects.
    assert isinstance(result, _DispatchResult)
    assert result.decision == "fired"
    assert result.rule_id == "r1"
    assert result.source == "feishu"
    assert result.session_id == "trigger_r1_xyz"


@pytest.mark.asyncio
async def test_dispatcher_skips_disabled_feishu_without_mirror_or_engine(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text(
        '{"connectors":{"feishu":{"enabled":true}}}',
        encoding="utf-8",
    )
    captured_host: List[_StubHost] = []
    engine_calls: List[Dict[str, Any]] = []
    mirror = MagicMock()

    import plugins.memory.focus_guardian.memory.ingest_bridge as bridge

    monkeypatch.setattr(bridge, "mirror_feishu_im_event_to_r5", mirror)

    listener = _build_listener(
        captured_host=captured_host,
        engine_call_recorder=engine_calls,
        data_root=tmp_path,
    )
    await listener.start()
    dispatcher = captured_host[0].dispatcher
    (tmp_path / "config.json").write_text(
        '{"connectors":{"feishu":{"enabled":false}}}',
        encoding="utf-8",
    )

    result = await dispatcher({
        "source": "feishu",
        "rule_id": "r1",
        "event_type": "im_mention",
        "fired_at_ms": 1715600000000,
        "payload": {"message_id": "om_disabled"},
    })

    assert result.decision == "source_disabled"
    assert engine_calls == []
    mirror.assert_not_called()


@pytest.mark.asyncio
async def test_dispatcher_dedups_per_event_id_within_window():
    """Host fans out per-rule for each event; the listener must collapse
    those calls into one ``handle_event`` per event_id within the dedup
    window."""
    captured_host: List[_StubHost] = []
    engine_calls: List[Dict[str, Any]] = []
    listener = _build_listener(
        captured_host=captured_host,
        engine_call_recorder=engine_calls,
        engine_results=[],
    )
    await listener.start()
    dispatcher = captured_host[0].dispatcher

    base_envelope = {
        "source": "feishu",
        "event_type": "im_mention",
        "fired_at_ms": 1715600000000,
        "payload": {"message_id": "om_dedupe"},
    }
    # Same event, three different fan-out rule_ids.
    await dispatcher({**base_envelope, "rule_id": "r1"})
    await dispatcher({**base_envelope, "rule_id": "r2"})
    await dispatcher({**base_envelope, "rule_id": "r3"})

    # Engine should have fired exactly ONCE for this event.
    assert len(engine_calls) == 1

    # And the dedup result decision is "deduped" on the second + third.
    res2 = await dispatcher({**base_envelope, "rule_id": "r2"})
    assert res2.decision == "deduped"


@pytest.mark.asyncio
async def test_dispatcher_returns_no_match_when_engine_returns_empty():
    captured_host: List[_StubHost] = []
    engine_calls: List[Dict[str, Any]] = []
    listener = _build_listener(
        captured_host=captured_host,
        engine_call_recorder=engine_calls,
        engine_results=[],
    )
    await listener.start()
    dispatcher = captured_host[0].dispatcher

    res = await dispatcher({
        "source": "feishu",
        "rule_id": "r1",
        "event_type": "im_mention",
        "fired_at_ms": 1715600000000,
        "payload": {"message_id": "om_xx"},
    })
    assert res.decision == "no_match"


@pytest.mark.asyncio
async def test_dispatcher_handles_engine_exception_gracefully():
    captured_host: List[_StubHost] = []
    engine_calls: List[Dict[str, Any]] = []
    listener = _build_listener(
        captured_host=captured_host,
        engine_call_recorder=engine_calls,
        engine_raises=RuntimeError("boom"),
    )
    await listener.start()
    dispatcher = captured_host[0].dispatcher

    res = await dispatcher({
        "source": "feishu",
        "rule_id": "r1",
        "event_type": "im_mention",
        "fired_at_ms": 1715600000000,
        "payload": {"message_id": "om_xx"},
    })
    assert res.decision == "error"
    assert "boom" in (res.error or "")


@pytest.mark.asyncio
async def test_dispatcher_reports_failed_when_first_result_not_ok():
    captured_host: List[_StubHost] = []
    engine_calls: List[Dict[str, Any]] = []

    @dataclass
    class _Bad:
        rule_id: str = "r1"
        backend: str = "our_agent"
        session_id: str = "sess_bad"
        ok: bool = False
        final_response: str = ""
        error: str = "timeout"

    listener = _build_listener(
        captured_host=captured_host,
        engine_call_recorder=engine_calls,
        engine_results=[_Bad()],
    )
    await listener.start()
    dispatcher = captured_host[0].dispatcher

    res = await dispatcher({
        "source": "feishu",
        "rule_id": "r1",
        "event_type": "im_mention",
        "fired_at_ms": 1715600000000,
        "payload": {"message_id": "om_fail"},
    })
    assert res.decision == "failed"
    assert res.error == "timeout"


@pytest.mark.asyncio
async def test_dispatcher_rejects_envelope_without_source():
    captured_host: List[_StubHost] = []
    engine_calls: List[Dict[str, Any]] = []
    listener = _build_listener(
        captured_host=captured_host,
        engine_call_recorder=engine_calls,
    )
    await listener.start()
    dispatcher = captured_host[0].dispatcher

    res = await dispatcher({
        "event_type": "im_mention",
        "fired_at_ms": 1715600000000,
        "payload": {"message_id": "om_x"},
    })
    assert res.decision == "error"
    # No engine call should have happened.
    assert len(engine_calls) == 0
