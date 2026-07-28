from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock
import inspect

import pytest

from gateway.platforms.macapp_stdio import (
    _ChatSession,
    _final_text_from_agent_result,
    _usage_delta_from_result,
    _visible_chat_exception_text,
)


@pytest.fixture
def real_store(tmp_path):
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore

    return SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())


def test_run_chat_blocking_persists_usage_to_session_store_and_emits_usage(real_store):
    mock_agent = MagicMock()
    mock_agent.messages = []
    mock_agent.session_id = ""
    mock_agent._session_db = None
    mock_agent._session_db_created = False
    mock_agent._last_flushed_db_idx = 0
    mock_agent.run_conversation = MagicMock(return_value={
        "final_response": "ok",
        "input_tokens": 123,
        "output_tokens": 45,
        "cache_read_tokens": 7,
        "cache_write_tokens": 3,
        "last_prompt_tokens": 130,
        "estimated_cost_usd": 0.0123,
        "cost_status": "estimated",
    })

    fake_adapter = SimpleNamespace(_session_store=real_store)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    emitted = []
    sess.emit_event = lambda event_type, **fields: emitted.append((event_type, fields))

    final_text, resolved_sid = sess._run_chat_blocking(
        agent=mock_agent,
        system_prompt="sys",
        message="hello",
        req_id=99,
        chat_id_param="default",
        resume_session_id="",
        session_kind="chat",
        input_modality="text",
    )

    assert final_text == "ok"
    entry = next(e for e in real_store.list_sessions() if e.session_id == resolved_sid)
    assert entry.input_tokens == 123
    assert entry.output_tokens == 45
    assert entry.cache_read_tokens == 7
    assert entry.cache_write_tokens == 3
    assert entry.total_tokens == 178
    assert entry.last_prompt_tokens == 130
    assert entry.estimated_cost_usd == 0.0123
    assert entry.cost_status == "estimated"

    usage_events = [fields for event_type, fields in emitted if event_type == "usage"]
    assert usage_events == [{
        "request_id": 99,
        "session_id": resolved_sid,
        "input_tokens": 123,
        "output_tokens": 45,
        "cache_read_tokens": 7,
        "cache_write_tokens": 3,
        "total_tokens": 178,
    }]


def test_run_chat_blocking_uses_request_scoped_agent(real_store):
    request_agent = MagicMock()
    request_agent.messages = []
    request_agent.session_id = ""
    request_agent._session_db = None
    request_agent._session_db_created = False
    request_agent._last_flushed_db_idx = 0
    request_agent.run_conversation = MagicMock(return_value={"final_response": "request ok"})

    shared_agent = MagicMock()
    shared_agent.run_conversation = MagicMock(return_value={"final_response": "shared wrong"})

    fake_adapter = SimpleNamespace(_session_store=real_store, agent=shared_agent)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    sess.emit_event = lambda *args, **kwargs: None

    final_text, _ = sess._run_chat_blocking(
        agent=request_agent,
        system_prompt="sys",
        message="hello",
        req_id=101,
        chat_id_param="session-a",
        resume_session_id="",
        session_kind="chat",
        input_modality="text",
    )

    assert final_text == "request ok"
    request_agent.run_conversation.assert_called_once()
    shared_agent.run_conversation.assert_not_called()


def test_handle_chat_does_not_global_serialize_or_share_agent():
    source = inspect.getsource(_ChatSession._handle_chat)

    assert "async with self._chat_lock" not in source
    assert "_build_chat_agent" in source
    assert "self.adapter.agent" not in source


def test_usage_delta_falls_back_to_agent_counters_when_result_omits_usage():
    agent = SimpleNamespace(
        session_input_tokens=225,
        session_output_tokens=90,
        session_cache_read_tokens=11,
        session_cache_write_tokens=4,
        session_estimated_cost_usd=0.025,
        session_cost_status="estimated",
    )
    before = {
        "input_tokens": 200,
        "output_tokens": 80,
        "cache_read_tokens": 10,
        "cache_write_tokens": 1,
        "estimated_cost_usd": 0.020,
    }

    delta = _usage_delta_from_result({"final_response": "ok"}, before, agent)

    assert delta["input_tokens"] == 25
    assert delta["output_tokens"] == 10
    assert delta["cache_read_tokens"] == 1
    assert delta["cache_write_tokens"] == 3
    assert delta["total_tokens"] == 39
    assert delta["estimated_cost_usd"] > 0


def test_trace_llm_payload_replaces_inline_image_base64_with_file_ref(tmp_path):
    import base64
    import hashlib
    import json

    from run_agent import build_trace_llm_payload

    raw = b"trace-hotkey-screen"
    encoded = base64.b64encode(raw).decode("ascii")
    image_path = tmp_path / "hotkey.png"
    image_path.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()

    payload = build_trace_llm_payload(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "look"},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/png;base64,{encoded}",
                            },
                        },
                    ],
                },
            ],
        },
        image_refs=[{
            "path": str(image_path),
            "media_type": "image/png",
            "bytes": len(raw),
            "sha256": sha,
        }],
    )

    serialized = json.dumps(payload)
    assert "data:image" not in serialized
    assert encoded not in serialized
    image_url = payload["body"]["messages"][0]["content"][1]["image_url"]
    assert image_url["url"] == "[image omitted: see image_ref]"
    assert image_url["image_ref"] == {
        "path": str(image_path),
        "media_type": "image/png",
        "bytes": len(raw),
        "sha256": sha,
    }


def test_provider_error_text_is_visible_and_redacted():
    raw = (
        "HTTP 429: account org-1887366241239789568 is suspended; "
        "key ak-1888888888888888888 exhausted; Authorization: Bearer sk-secret"
    )

    visible = _final_text_from_agent_result({
        "failed": True,
        "completed": False,
        "error": raw,
    })

    assert "模型调用失败" in visible
    assert "429" in visible
    assert "额度" in visible or "频控" in visible
    assert "org-1887366241239789568" not in visible
    assert "ak-1888888888888888888" not in visible
    assert "sk-secret" not in visible
    assert "Authorization" not in visible


def test_provider_exception_text_is_visible_and_redacted():
    visible = _visible_chat_exception_text(
        RuntimeError("HTTP 403: Authorization: Bearer sk-secret account org-abc denied")
    )

    assert "模型调用失败" in visible
    assert "403" in visible
    assert "权限" in visible or "拒绝" in visible
    assert "sk-secret" not in visible
    assert "org-abc" not in visible
    assert "Authorization" not in visible


@pytest.mark.asyncio
async def test_handle_chat_emits_final_text_when_no_stream_delta(monkeypatch):
    """Provider errors may return final_response without streamed tokens.

    Swift's HermesBackend renders text_delta events and ignores the JSON-RPC
    final_response body for chat content, so macapp_stdio must bridge a
    non-empty final_text into one text_delta when the agent produced no stream.
    """
    async def build_chat_agent(run_profile=None):
        return MagicMock()

    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = SimpleNamespace(
        system_prompt="",
        _build_chat_agent=build_chat_agent,
    )
    sess._active_chat_agents = {}
    emitted = []
    responses = []
    sess.emit_event = lambda event_type, **fields: emitted.append((event_type, fields))
    sess.emit_response = lambda req_id, result=None, error=None: responses.append(
        (req_id, result, error)
    )
    sess._run_chat_blocking = lambda *args, **kwargs: (
        "模型调用失败：HTTP 429: insufficient balance",
        "session-visible-error",
    )

    await sess._handle_chat(7, {"message": "你好"})

    assert emitted == [
        (
            "text_delta",
            {
                "request_id": 7,
                "text": "模型调用失败：HTTP 429: insufficient balance",
            },
        ),
        (
            "done",
            {
                "request_id": 7,
                "ok": True,
                "session_id": "session-visible-error",
            },
        ),
    ]
    assert responses == [
        (
            7,
            {
                "ok": True,
                "final_response": "模型调用失败：HTTP 429: insufficient balance",
                "session_id": "session-visible-error",
            },
            None,
        )
    ]


@pytest.mark.asyncio
async def test_handle_chat_does_not_duplicate_streamed_final_text(monkeypatch):
    async def build_chat_agent(run_profile=None):
        return MagicMock()

    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = SimpleNamespace(
        system_prompt="",
        _build_chat_agent=build_chat_agent,
    )
    sess._active_chat_agents = {}
    emitted = []
    responses = []
    sess.emit_event = lambda event_type, **fields: emitted.append((event_type, fields))
    sess.emit_response = lambda req_id, result=None, error=None: responses.append(
        (req_id, result, error)
    )

    def fake_run(*args, **kwargs):
        sess._make_stream_delta_cb(8)("hello")
        return "hello", "session-streamed"

    sess._run_chat_blocking = fake_run

    await sess._handle_chat(8, {"message": "hello"})

    text_events = [fields["text"] for event_type, fields in emitted if event_type == "text_delta"]
    assert text_events == ["hello"]


@pytest.mark.asyncio
async def test_handle_cancel_marks_request_and_interrupts_active_agent(monkeypatch):
    """Swift cancellation must reach the daemon instead of being a local drop."""
    interrupted = []
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = SimpleNamespace()
    responses = []
    sess.emit_response = lambda req_id, result=None, error=None: responses.append(
        (req_id, result, error)
    )
    sess._active_chat_agents = {
        "42": SimpleNamespace(interrupt=lambda message=None: interrupted.append(message))
    }
    sess._cancelled_request_ids = set()

    await sess.handle_message({
        "id": 99,
        "direction": "request",
        "from": "mac",
        "method": "cancel",
        "params": {"request_id": 42},
    })

    assert sess._is_request_cancelled(42)
    assert interrupted == ["User cancelled this desktop chat run."]
    assert responses == [(99, {"ok": True, "cancelled": True, "request_id": 42}, None)]


@pytest.mark.asyncio
async def test_cancelled_chat_suppresses_late_text_done_and_final_response(monkeypatch):
    """Late worker-thread output from a cancelled chat must not revive stale UI."""

    async def build_chat_agent(run_profile=None):
        return MagicMock()

    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = SimpleNamespace(
        system_prompt="",
        _build_chat_agent=build_chat_agent,
    )
    sess._active_chat_agents = {}
    emitted = []
    responses = []
    sess.emit_event = lambda event_type, **fields: emitted.append((event_type, fields))
    sess.emit_response = lambda req_id, result=None, error=None: responses.append(
        (req_id, result, error)
    )

    def fake_run(*args, **kwargs):
        sess._mark_request_cancelled(8)
        sess._make_stream_delta_cb(8)("late token")
        return "late final", "session-cancelled"

    sess._run_chat_blocking = fake_run

    await sess._handle_chat(8, {"message": "hello"})

    assert emitted == []
    assert responses == [(8, {"ok": False, "cancelled": True}, None)]
