from __future__ import annotations

from types import SimpleNamespace

import pytest

from gateway.platforms.macapp_stdio import _ChatSession
from triggers.engine.agent_runner import AgentRunResult


@pytest.fixture(autouse=True)
def enable_trigger_engine(monkeypatch):
    monkeypatch.setenv("MIRA_TRIGGER_ENGINE_ENABLED", "1")


@pytest.mark.asyncio
async def test_handle_trigger_emits_trigger_result_for_agent_output(monkeypatch):
    """A fired trigger with visible agent output must surface to mac-app.

    JSON-RPC response alone is not enough: the app's proactive surface listens
    for a `trigger_result` event.
    """
    import triggers.engine as engine

    async def fake_handle_event(event, *, agent_factory=None, trace_writer=None, **_kwargs):
        assert event["source"] == "screen"
        assert trace_writer == "trace-writer"
        return [
            AgentRunResult(
                rule_id="rule_screen",
                backend="our_agent",
                session_id="trigger_session_1",
                ok=True,
                final_response="需要提醒用户处理一下",
                total_turns=1,
            )
        ]

    monkeypatch.setattr(engine, "handle_event", fake_handle_event)

    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = SimpleNamespace(
        _agent="legacy-agent",
        _trigger_trace_writer=lambda: "trace-writer",
    )
    responses = []
    events = []
    sess.emit_response = lambda req_id, result=None, error=None: responses.append(
        (req_id, result, error)
    )
    sess.emit_event = lambda kind, **fields: events.append((kind, fields))

    await sess._handle_trigger(9, {
        "source": "screen",
        "type": "app_activated",
        "payload": {"bundle_id": "com.example"},
    })

    assert responses == [(
        9,
        {
            "ok": True,
            "fired": [{
                "rule_id": "rule_screen",
                "session_id": "trigger_session_1",
                "ok": True,
                "backend": "our_agent",
            }],
        },
        None,
    )]
    assert events == [(
        "trigger_result",
        {
            "source": "screen",
            "rule_id": "rule_screen",
            "decision": "fired",
            "surface_type": "user_notify",
            "session_id": "trigger_session_1",
            "final_response": "需要提醒用户处理一下",
            "event_type": "app_activated",
        },
    )]


@pytest.mark.asyncio
async def test_handle_trigger_emits_trigger_result_for_agent_failure(monkeypatch):
    """Failed trigger agent runs must be visible to mac-app diagnostics."""
    import triggers.engine as engine

    async def fake_handle_event(event, *, agent_factory=None, trace_writer=None, **_kwargs):
        assert event["source"] == "screen"
        return [
            AgentRunResult(
                rule_id="rule_screen",
                backend="our_agent",
                session_id="trigger_session_1",
                ok=False,
                final_response="",
                error="provider 429 account org-secret key ak-secret exhausted",
                total_turns=0,
            )
        ]

    monkeypatch.setattr(engine, "handle_event", fake_handle_event)

    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = SimpleNamespace(
        _agent="legacy-agent",
        _trigger_trace_writer=lambda: "trace-writer",
    )
    responses = []
    events = []
    sess.emit_response = lambda req_id, result=None, error=None: responses.append(
        (req_id, result, error)
    )
    sess.emit_event = lambda kind, **fields: events.append((kind, fields))

    await sess._handle_trigger(10, {
        "source": "screen",
        "type": "app_activated",
        "payload": {"bundle_id": "com.example"},
    })

    assert responses == [(
        10,
        {
            "ok": True,
            "fired": [{
                "rule_id": "rule_screen",
                "session_id": "trigger_session_1",
                "ok": False,
                "backend": "our_agent",
            }],
        },
        None,
    )]
    visible_error = "模型调用失败：模型服务返回 429 / 额度或频控异常，请检查当前 provider 的余额、额度或频率限制。"
    assert events == [(
        "trigger_result",
        {
            "source": "screen",
            "rule_id": "rule_screen",
            "decision": "failed",
            "surface_type": "diagnostic",
            "session_id": "trigger_session_1",
            "final_response": visible_error,
            "error": visible_error,
            "event_type": "app_activated",
        },
    )]


@pytest.mark.asyncio
async def test_handle_trigger_preserves_non_user_notify_surface(monkeypatch):
    """Non-user_notify trigger results must still reach mac-app for local
    history/diagnostics instead of being silently collapsed or dropped."""
    import triggers.engine as engine

    async def fake_handle_event(event, *, agent_factory=None, trace_writer=None, **_kwargs):
        result = AgentRunResult(
            rule_id="rule_memory_only",
            backend="our_agent",
            session_id="trigger_session_memory",
            ok=True,
            final_response="记忆已更新",
            total_turns=1,
        )
        result.surface_type = "memory_only"
        return [result]

    monkeypatch.setattr(engine, "handle_event", fake_handle_event)

    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = SimpleNamespace(
        _agent="legacy-agent",
        _trigger_trace_writer=lambda: "trace-writer",
    )
    responses = []
    events = []
    sess.emit_response = lambda req_id, result=None, error=None: responses.append(
        (req_id, result, error)
    )
    sess.emit_event = lambda kind, **fields: events.append((kind, fields))

    await sess._handle_trigger(11, {
        "source": "screen",
        "type": "app_activated",
        "payload": {"bundle_id": "com.example"},
    })

    assert responses[0][1]["ok"] is True
    assert events == [(
        "trigger_result",
        {
            "source": "screen",
            "rule_id": "rule_memory_only",
            "decision": "fired",
            "surface_type": "memory_only",
            "session_id": "trigger_session_memory",
            "final_response": "记忆已更新",
            "event_type": "app_activated",
        },
    )]
