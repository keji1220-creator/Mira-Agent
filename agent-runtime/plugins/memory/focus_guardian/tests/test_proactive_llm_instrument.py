"""Tests for plugins.memory.focus_guardian.proactive.llm_instrument.

The wrapper must:
- be transparent for non-chat attribute access (forward to base client)
- intercept chat.completions.create and log entry / exit / fail
- preserve the underlying return value + exception semantics
- handle streaming iterators (log first-chunk, end, mid-stream fail)
"""
from __future__ import annotations

import logging
from typing import Any, Iterator
from unittest.mock import MagicMock

import pytest

from plugins.memory.focus_guardian.proactive.llm_instrument import (
    wrap_for_proactive,
)

INSTRUMENT_LOGGER = "plugins.memory.focus_guardian.proactive.llm_instrument"


# ---------------------------------------------------------------------------
# Transparent forwarding
# ---------------------------------------------------------------------------


def test_non_chat_attrs_forward_to_base():
    base = MagicMock()
    base.embeddings = "stub-embeddings"
    base.models.list = MagicMock(return_value=["model-a"])

    wrapped = wrap_for_proactive(base, label="t")

    assert wrapped.embeddings == "stub-embeddings"
    assert wrapped.models.list() == ["model-a"]


def test_non_create_chat_attrs_forward_to_base():
    """``chat.something_else`` should not be intercepted (only ``completions``)."""
    base = MagicMock()
    base.chat.summary = "stub-summary"

    wrapped = wrap_for_proactive(base, label="t")

    assert wrapped.chat.summary == "stub-summary"


def test_non_create_completions_attrs_forward_to_base():
    base = MagicMock()
    base.chat.completions.list_models = "stub-list"

    wrapped = wrap_for_proactive(base, label="t")

    assert wrapped.chat.completions.list_models == "stub-list"


# ---------------------------------------------------------------------------
# Successful non-stream call: logs entry + ok with response id
# ---------------------------------------------------------------------------


def test_successful_non_stream_logs_entry_and_ok(caplog):
    base = MagicMock()
    response = MagicMock()
    response.id = "resp_abc123"
    response.choices = [MagicMock(finish_reason="stop")]
    base.chat.completions.create.return_value = response

    wrapped = wrap_for_proactive(base, label="cron-fg.heartbeat")

    with caplog.at_level(logging.INFO, logger=INSTRUMENT_LOGGER):
        result = wrapped.chat.completions.create(
            model="anthropic/claude-haiku-4-5",
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "echo"}}],
        )

    assert result is response
    log_text = " ".join(r.message for r in caplog.records)
    assert "→call" in log_text
    assert "cron-fg.heartbeat" in log_text
    assert "model=anthropic/claude-haiku-4-5" in log_text
    assert "msgs=2" in log_text
    assert "tools=1" in log_text
    assert "stream=False" in log_text
    assert "←ok" in log_text
    assert "id=resp_abc123" in log_text
    assert "finish=stop" in log_text


# ---------------------------------------------------------------------------
# Failure path: logs error with request context, re-raises
# ---------------------------------------------------------------------------


def test_failure_logs_request_context_and_reraises(caplog):
    base = MagicMock()
    err = RuntimeError("HTTP 500: Internal Server Error")
    err.status_code = 500  # type: ignore[attr-defined]
    base.chat.completions.create.side_effect = err

    wrapped = wrap_for_proactive(base, label="cron-fg.heartbeat")

    with caplog.at_level(logging.ERROR, logger=INSTRUMENT_LOGGER):
        with pytest.raises(RuntimeError, match="HTTP 500"):
            wrapped.chat.completions.create(
                model="anthropic/claude-haiku-4-5",
                messages=[{"role": "user", "content": "hi"}],
                tools=[
                    {"type": "function", "function": {"name": f"t{i}"}}
                    for i in range(23)
                ],
            )

    log_text = " ".join(r.message for r in caplog.records)
    assert "←FAIL" in log_text
    assert "status=500" in log_text
    assert "tools=23" in log_text
    assert "msgs=1" in log_text
    assert "cron-fg.heartbeat" in log_text


# ---------------------------------------------------------------------------
# Streaming path: wraps iterator, logs first chunk + end
# ---------------------------------------------------------------------------


def _stream_three_chunks() -> Iterator[Any]:
    for i in range(3):
        yield MagicMock(id=f"chunk-{i}")


def test_stream_logs_start_first_chunk_and_end(caplog):
    base = MagicMock()
    base.chat.completions.create.return_value = _stream_three_chunks()

    wrapped = wrap_for_proactive(base, label="cron-fg.dream_hourly")

    with caplog.at_level(logging.INFO, logger=INSTRUMENT_LOGGER):
        stream = wrapped.chat.completions.create(
            model="anthropic/claude-haiku-4-5",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
        )
        chunks = list(stream)

    assert len(chunks) == 3
    log_text = " ".join(r.message for r in caplog.records)
    assert "stream=True" in log_text
    assert "←stream-start" in log_text
    assert "←first-chunk" in log_text
    assert "←stream-end" in log_text
    assert "chunks=3" in log_text


def test_stream_mid_stream_failure_logs_chunks_seen(caplog):
    """If the stream iterator raises mid-stream, log chunk count seen so far."""

    def _failing_stream() -> Iterator[Any]:
        yield MagicMock(id="chunk-0")
        yield MagicMock(id="chunk-1")
        raise ConnectionError("Upstream dropped connection")

    base = MagicMock()
    base.chat.completions.create.return_value = _failing_stream()

    wrapped = wrap_for_proactive(base, label="cron-fg.heartbeat")

    with caplog.at_level(logging.ERROR, logger=INSTRUMENT_LOGGER):
        with pytest.raises(ConnectionError, match="dropped"):
            stream = wrapped.chat.completions.create(
                model="anthropic/claude-haiku-4-5",
                messages=[{"role": "user", "content": "hi"}],
                stream=True,
            )
            list(stream)

    log_text = " ".join(r.message for r in caplog.records)
    assert "←stream-FAIL" in log_text
    assert "chunks_seen=2" in log_text
    assert "ConnectionError" in log_text


# ---------------------------------------------------------------------------
# Defensiveness: response without choices / id still logs (don't crash)
# ---------------------------------------------------------------------------


def test_response_without_choices_does_not_crash(caplog):
    base = MagicMock()
    response = MagicMock(spec=["id"])
    response.id = "resp_no_choices"
    base.chat.completions.create.return_value = response

    wrapped = wrap_for_proactive(base, label="t")

    with caplog.at_level(logging.INFO, logger=INSTRUMENT_LOGGER):
        result = wrapped.chat.completions.create(
            model="x", messages=[{"role": "user", "content": "y"}],
        )

    assert result is response
    log_text = " ".join(r.message for r in caplog.records)
    assert "←ok" in log_text
    assert "resp_no_choices" in log_text
    assert "finish=?" in log_text  # placeholder when no choices


# ---------------------------------------------------------------------------
# APIConnectionError retry path
# ---------------------------------------------------------------------------


class APIConnectionError(Exception):
    """Mimics openai.APIConnectionError shape (no status_code attribute)."""
    pass


class InternalServerError(Exception):
    """Mimics openai.InternalServerError — has status_code."""
    def __init__(self, msg: str, status_code: int = 500) -> None:
        super().__init__(msg)
        self.status_code = status_code


def test_connection_error_retries_then_succeeds(caplog, monkeypatch):
    """APIConnectionError on first call → wrapper retries with sleep → succeeds."""
    sleep_calls: list = []
    monkeypatch.setattr("time.sleep", lambda s: sleep_calls.append(s))

    base = MagicMock()
    response = MagicMock()
    response.id = "resp_after_retry"
    response.choices = [MagicMock(finish_reason="stop")]

    # First call: raise APIConnectionError. Second call: return success.
    base.chat.completions.create.side_effect = [
        APIConnectionError("Connection error"),
        response,
    ]

    wrapped = wrap_for_proactive(base, label="cron-fg.heartbeat")

    with caplog.at_level(logging.WARNING, logger=INSTRUMENT_LOGGER):
        result = wrapped.chat.completions.create(
            model="deepseek/deepseek-v4-pro",
            messages=[{"role": "user", "content": "hi"}],
        )

    assert result is response
    assert base.chat.completions.create.call_count == 2
    assert sleep_calls == [0.5]  # one retry sleep
    log_text = " ".join(r.message for r in caplog.records)
    assert "connection error (retry 1 left)" in log_text


def test_connection_error_exhausts_retries_then_raises(caplog, monkeypatch):
    """3 consecutive APIConnectionError → after 2 retries, raise + log FAIL."""
    monkeypatch.setattr("time.sleep", lambda s: None)

    base = MagicMock()
    base.chat.completions.create.side_effect = APIConnectionError("Connection error")

    wrapped = wrap_for_proactive(base, label="cron-fg.dream_hourly")

    with caplog.at_level(logging.ERROR, logger=INSTRUMENT_LOGGER):
        with pytest.raises(APIConnectionError, match="Connection error"):
            wrapped.chat.completions.create(
                model="x", messages=[{"role": "user", "content": "y"}],
            )

    # 1 initial + 2 retries = 3 total attempts
    assert base.chat.completions.create.call_count == 3
    log_text = " ".join(r.message for r in caplog.records)
    assert "←FAIL" in log_text


def test_5xx_does_not_trigger_connection_retry(caplog, monkeypatch):
    """HTTP 500 has status_code → NOT a connection error → no wrapper retry.

    Hermes' built-in retry handles 5xx at a higher layer; wrapper retrying
    too would multiply request count and hit rate limits.
    """
    sleep_calls: list = []
    monkeypatch.setattr("time.sleep", lambda s: sleep_calls.append(s))

    base = MagicMock()
    base.chat.completions.create.side_effect = InternalServerError("HTTP 500", 500)

    wrapped = wrap_for_proactive(base, label="cron-fg.heartbeat")

    with caplog.at_level(logging.ERROR, logger=INSTRUMENT_LOGGER):
        with pytest.raises(InternalServerError, match="HTTP 500"):
            wrapped.chat.completions.create(
                model="x", messages=[{"role": "user", "content": "y"}],
            )

    assert base.chat.completions.create.call_count == 1  # no wrapper retry
    assert sleep_calls == []
