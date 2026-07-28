"""Proactive LLM call instrumentation.

Wraps an OpenAI-compatible client so ``chat.completions.create()``
invocations from proactive contexts (cron / heartbeat / dream / screen-
event) emit detailed log lines.

Instrumentation captures the request shape and response status inside the
running daemon so provider failures can be diagnosed without exposing
sensitive request content.

The wrapper preserves the underlying client's return and exception semantics,
apart from bounded retries for connection-layer failures.

Usage::

    from plugins.memory.focus_guardian.proactive.llm_instrument import wrap_for_proactive
    client = OpenAI(api_key=..., base_url=...)
    client = wrap_for_proactive(client, label="cron-fg.heartbeat")
    # subsequent client.chat.completions.create(...) calls log entry+exit
"""
from __future__ import annotations

import logging
from typing import Any, Dict

logger = logging.getLogger(__name__)


def _redact_for_log(value: Any) -> str:
    try:
        from agent.redact import redact_sensitive_text
        return redact_sensitive_text(str(value), force=True)
    except Exception:
        return str(value)


def wrap_for_proactive(client: Any, *, label: str) -> Any:
    """Return ``client`` wrapped so ``chat.completions.create`` logs.

    Other attributes (``responses``, ``embeddings``, ``models``, ``models.list``,
    etc.) pass through unchanged. Wrapper is transparent — same return /
    exception semantics as the underlying client.
    """
    return _InstrumentedOpenAI(client, label)


class _InstrumentedOpenAI:
    """Transparent wrapper. Forwards all attribute access to the base client;
    only ``chat`` is intercepted (so ``chat.completions.create`` can be hooked).
    """

    __slots__ = ("_base", "_label")

    def __init__(self, base: Any, label: str) -> None:
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "_label", label)

    def __getattr__(self, name: str) -> Any:
        if name == "chat":
            return _InstrumentedChat(self._base.chat, self._label)
        return getattr(self._base, name)


class _InstrumentedChat:
    __slots__ = ("_base", "_label")

    def __init__(self, base: Any, label: str) -> None:
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "_label", label)

    def __getattr__(self, name: str) -> Any:
        if name == "completions":
            return _InstrumentedCompletions(self._base.completions, self._label)
        return getattr(self._base, name)


class _InstrumentedCompletions:
    __slots__ = ("_base", "_label")

    def __init__(self, base: Any, label: str) -> None:
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "_label", label)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def create(self, **kwargs: Any) -> Any:
        model = kwargs.get("model", "?")
        msgs = kwargs.get("messages") or []
        tools = kwargs.get("tools") or []
        stream = bool(kwargs.get("stream"))

        logger.info(
            "[proactive-llm] [%s] →call: model=%s msgs=%d tools=%d stream=%s",
            self._label, model, len(msgs), len(tools), stream,
        )
        # Connection-layer retry. APIConnectionError typically means
        # the local proxy (Clash / VPN tunnel / ISP middlebox) dropped the
        # TCP connection. httpx may reuse a poisoned pool entry, so a brief
        # sleep gives httpx + the proxy a chance to recover before the next
        # try acquires a fresh connection. Limited to 2 extra attempts.
        # Real upstream errors (5xx / 4xx / region 403) bypass this retry
        # and surface immediately to hermes' built-in retry layer (which
        # handles 5xx with backoff at a higher level).
        connection_retries_left = 2
        while True:
            try:
                result = self._base.create(**kwargs)
                if stream:
                    logger.info(
                        "[proactive-llm] [%s] ←stream-start (model=%s)",
                        self._label, model,
                    )
                    return _InstrumentedStreamIter(result, self._label, model)
                # Non-stream response
                response_id = getattr(result, "id", "?")
                choices = getattr(result, "choices", None) or []
                finish = (
                    getattr(choices[0], "finish_reason", "?") if choices else "?"
                )
                logger.info(
                    "[proactive-llm] [%s] ←ok: id=%s finish=%s",
                    self._label, response_id, finish,
                )
                return result
            except Exception as e:
                err_type = type(e).__name__
                err_msg = str(e)
                status_code = getattr(e, "status_code", None)
                # APIConnectionError doesn't have status_code (no HTTP response).
                # Treat connection-layer errors specially — retry up to 2x.
                is_connection_error = (
                    err_type in ("APIConnectionError", "APITimeoutError")
                    or status_code is None
                )
                if is_connection_error and connection_retries_left > 0:
                    connection_retries_left -= 1
                    logger.warning(
                        "[proactive-llm] [%s] connection error (retry %d left): "
                        "type=%s msg=%s — sleeping 0.5s then retrying",
                        self._label, connection_retries_left, err_type,
                        _redact_for_log(err_msg)[:120],
                    )
                    import time
                    time.sleep(0.5)
                    continue
                # Pull the diagnostics exposed by the OpenAI-compatible SDK
                # exposes on ``APIStatusError`` so we can correlate hermes-internal
                # failures with OpenRouter / upstream Bedrock routing info.
                err_body = getattr(e, "body", None)
                err_request_id = getattr(e, "request_id", None)
                response_obj = getattr(e, "response", None)
                response_headers: Dict[str, str] = {}
                try:
                    raw_hdrs = getattr(response_obj, "headers", None)
                    if raw_hdrs:
                        # Filter to routing / cache / debug headers only — full
                        # header dump leaks internal infra. These are the ones
                        # OpenRouter / CloudFlare / Bedrock add for tracing:
                        interesting = {
                            "x-ratelimit-limit-requests", "x-ratelimit-remaining-requests",
                            "x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens",
                            "x-openrouter-id", "x-openrouter-provider",
                            "x-openrouter-model", "openrouter-provider", "openrouter-model",
                            "cf-ray", "cf-cache-status", "server", "x-cache",
                            "x-request-id", "anthropic-ratelimit-requests-remaining",
                            "via", "x-amzn-requestid", "x-amzn-bedrock-trace-id",
                        }
                        for key, val in dict(raw_hdrs).items():
                            if key.lower() in interesting:
                                response_headers[key] = str(val)[:200]
                except Exception:
                    pass
                logger.error(
                    "[proactive-llm] [%s] ←FAIL: type=%s status=%s request_id=%s "
                    "msg=%s body=%r resp_headers=%r — request was: model=%s "
                    "msgs=%d tools=%d stream=%s",
                    self._label, err_type, status_code, err_request_id,
                    _redact_for_log(err_msg)[:200],
                    _redact_for_log(err_body)[:300] if err_body else None,
                    response_headers, model, len(msgs), len(tools), stream,
                )
                raise


class _InstrumentedStreamIter:
    """Wraps a streaming iterator so first-chunk + termination + failures log.

    Stream interruptions (ConnectionError mid-stream / upstream 5xx mid-stream)
    are notoriously hard to debug because they aren't surfaced by the initial
    ``create()`` call. Logging chunk count at termination is enough to
    distinguish "no chunks → upstream rejected immediately" from "N chunks
    → mid-stream drop".
    """

    __slots__ = ("_base", "_label", "_model", "_chunks_seen", "_logged_first")

    def __init__(self, base: Any, label: str, model: str) -> None:
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "_label", label)
        object.__setattr__(self, "_model", model)
        object.__setattr__(self, "_chunks_seen", 0)
        object.__setattr__(self, "_logged_first", False)

    def __iter__(self) -> "_InstrumentedStreamIter":
        return self

    def __next__(self) -> Any:
        try:
            chunk = next(self._base)
            object.__setattr__(self, "_chunks_seen", self._chunks_seen + 1)
            if not self._logged_first:
                object.__setattr__(self, "_logged_first", True)
                logger.info(
                    "[proactive-llm] [%s] ←first-chunk: model=%s",
                    self._label, self._model,
                )
            return chunk
        except StopIteration:
            logger.info(
                "[proactive-llm] [%s] ←stream-end: chunks=%d",
                self._label, self._chunks_seen,
            )
            raise
        except Exception as e:
            logger.error(
                "[proactive-llm] [%s] ←stream-FAIL: chunks_seen=%d type=%s msg=%s",
                self._label, self._chunks_seen, type(e).__name__,
                _redact_for_log(e)[:200],
            )
            raise

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


__all__ = ["wrap_for_proactive"]
