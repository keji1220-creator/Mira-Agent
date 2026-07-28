"""
Per-attempt LLM failure dumps for cron / trigger jobs.

Background
----------
Cron and trigger jobs can fail with provider or network errors. The
existing log line ``"API call failed (attempt N/3)"`` in run_agent.py
tells us *that* it failed but not *which provider*, *which HTTP code*,
*which retry-after header*, *which OpenRouter edge served the request*.

This module captures, per attempt, a JSON dump under

    HERMES_HOME / logs / llm_failures / <ts>-<jobid>-<attempt>.json

so that later diagnosis can inspect structured dumps directly instead of
tailing several log files for an hour.

Scope
-----
* Only dumps when the caller is an AIAgent running on the ``cron``
  platform (or one of its derivatives such as ``trigger``). General
  user-facing chat failures are noisy and not the target of this
  instrumentation.
* Existing ``stdout.log`` lines are untouched — this is purely additive.
* No image bytes / no secrets are written (see ``_mask_authorization``
  + the 16KB body cap).

Design choices
--------------
* Self-contained: no import-time dependency on ``cron/`` machinery so
  ``run_agent.py`` can call ``dump_failure_attempt(...)`` without
  inviting an import cycle. The only project import is
  ``hermes_constants.get_hermes_home`` which is a stable leaf.
* "Soft" failures: every failure-path writes catch broad exceptions and
  log at warning level. Instrumentation must never break the agent.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


# Maximum body size we will persist (request OR response). 16 KB chosen as a
# compromise: most useful failure responses (``"error": {...}`` JSON, OpenAI
# guardrail messages, Cloudflare HTML pages) fit comfortably; runaway tool
# call generations (which are not relevant here anyway) are truncated.
MAX_BODY_BYTES = 16 * 1024


# --------------------------------------------------------------------------- #
# Failure kind classification                                                  #
# --------------------------------------------------------------------------- #

def classify_failure_kind(
    error: Optional[Exception],
    *,
    status_code: Optional[int] = None,
) -> str:
    """Map an exception (and optional HTTP status) to a coarse kind string.

    The output is one of:
        ``http_5xx``    server-side, including provider routing failures
        ``http_4xx``    client error (auth, bad params, payload too large)
        ``rate_limited``    429 specifically — separate bucket because the
                            mitigation is different (retry-after vs fallback)
        ``network``     ConnectionError / SSL / DNS-level failure
        ``timeout``     httpx ReadTimeout / explicit TimeoutError
        ``parse_error`` provider returned 200 but the body wasn't usable
        ``auth``        401/403 explicitly — separated from ``http_4xx``
        ``other``       anything we can't bucket
    """
    if status_code is None and error is not None:
        status_code = getattr(error, "status_code", None)

    if status_code:
        sc = int(status_code)
        if sc == 429:
            return "rate_limited"
        if sc in (401, 403):
            return "auth"
        if 500 <= sc < 600:
            return "http_5xx"
        if 400 <= sc < 500:
            return "http_4xx"

    if error is None:
        return "other"

    name = type(error).__name__.lower()
    msg = (str(error) or "").lower()

    if "timeout" in name or "timeout" in msg:
        return "timeout"
    if (
        "connection" in name
        or "connection" in msg
        or "ssl" in name
        or "dns" in msg
        or "network" in msg
    ):
        return "network"
    if "parse" in name or "decode" in name or "json" in name:
        return "parse_error"
    return "other"


def summarize_failure(
    error: Optional[Exception],
    *,
    status_code: Optional[int] = None,
    max_len: int = 240,
) -> str:
    """Return a one-line summary suitable for last_failure_summary in jobs.json."""
    if status_code is None and error is not None:
        status_code = getattr(error, "status_code", None)

    parts = []
    if status_code:
        parts.append(f"HTTP {status_code}")
    if error is not None:
        parts.append(type(error).__name__)
        emsg = (str(error) or "").strip()
        if emsg:
            parts.append(emsg)
    text = ": ".join(parts) if parts else "unknown failure"
    text = text.replace("\n", " ").replace("\r", " ")
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text


# --------------------------------------------------------------------------- #
# Helpers — masking + truncation                                               #
# --------------------------------------------------------------------------- #

def _mask_authorization(value: Any) -> str:
    """Redact a ``Bearer <key>`` (or similar) header.

    Keep only the first 8 characters of the token (after any ``Bearer``
    prefix) so we can correlate failures to a credential pool without
    leaking the full key. Anything we can't parse is replaced wholesale.
    """
    if value is None:
        return ""
    raw = str(value)
    parts = raw.split(" ", 1)
    if len(parts) == 2:
        scheme, tok = parts
        if not tok:
            return f"{scheme} ..."
        head = tok[:8]
        return f"{scheme} {head}..."
    head = raw[:8]
    return f"{head}..."


_SENSITIVE_HEADER_NAMES = frozenset({
    "authorization",
    "x-api-key",
    "openai-organization",
    "x-anthropic-api-key",
    "x-goog-api-key",
    "anthropic-api-key",
    "x-openrouter-api-key",
    "cookie",
    "set-cookie",
})


def _scrub_headers(headers: Any) -> Dict[str, str]:
    """Return a copy of ``headers`` with sensitive values masked.

    Accepts any mapping-like object — httpx Headers, dict, list-of-pairs.
    Always returns plain dict[str, str] for JSON-serializability.
    """
    out: Dict[str, str] = {}
    if headers is None:
        return out
    try:
        if hasattr(headers, "items"):
            items = list(headers.items())
        elif hasattr(headers, "__iter__"):
            items = list(headers)
        else:
            return out
    except Exception:  # pragma: no cover — defensive
        return out

    for entry in items:
        try:
            k, v = entry
        except (TypeError, ValueError):
            continue
        name = str(k)
        lname = name.lower()
        if lname in _SENSITIVE_HEADER_NAMES:
            out[name] = _mask_authorization(v)
        else:
            out[name] = str(v)
    return out


def _truncate_text(value: Any, *, limit: int = MAX_BODY_BYTES) -> tuple[str, bool]:
    """Return ``(text, truncated)`` — UTF-8 byte-budget aware.

    Pass any object through ``str()`` first (so a dict body gets repr'd as
    JSON-ish text rather than crashing the dumper). The returned text is
    always a ``str``; ``truncated`` is True when we cut bytes.
    """
    try:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = str(value)
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text, False
    cut = raw[:limit]
    # Avoid splitting in the middle of a multi-byte UTF-8 char.
    while cut and (cut[-1] & 0xC0) == 0x80:
        cut = cut[:-1]
    return cut.decode("utf-8", errors="replace") + "...[truncated]", True


_PROVIDER_ROUTE_HEADERS = (
    # OpenRouter
    "or-region", "x-or-server-edge", "x-clerk-auth-status",
    # Generic
    "x-served-by", "cf-ray", "cf-cache-status", "via", "x-cache",
    "x-edge-location", "server",
    # Provider-specific
    "openai-version", "openai-organization", "x-request-id",
)


def _extract_provider_route(headers: Dict[str, str]) -> Dict[str, str]:
    """Pick out the headers most useful for routing / region triage."""
    if not headers:
        return {}
    lower_lookup = {k.lower(): k for k in headers}
    out: Dict[str, str] = {}
    for name in _PROVIDER_ROUTE_HEADERS:
        orig = lower_lookup.get(name)
        if orig is not None:
            out[name] = headers[orig]
    return out


# --------------------------------------------------------------------------- #
# AttemptContext — accumulates per-attempt state                               #
# --------------------------------------------------------------------------- #

@dataclass
class AttemptContext:
    """Caller-built record of one LLM round-trip.

    The caller (run_agent.py) fills in what it knows and passes the
    context to ``dump_failure_attempt`` along with the exception.
    """

    job_id: str
    attempt_number: int
    max_attempts: int
    request_start_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    url: str = ""
    method: str = "POST"
    request_headers: Dict[str, Any] = field(default_factory=dict)
    request_body: Any = None
    # Optional metadata
    provider: str = ""
    model: str = ""
    session_id: str = ""
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])

    def elapsed_ms(self) -> int:
        return max(0, int(time.time() * 1000) - self.request_start_ms)


# --------------------------------------------------------------------------- #
# Dump entry point                                                             #
# --------------------------------------------------------------------------- #

def _resolve_dump_dir() -> Path:
    """Resolve the dump directory at call time so HERMES_HOME overrides apply.

    Imported lazily so this module remains importable even when
    ``hermes_constants`` is unavailable (e.g. fresh tests that mock the
    home dir via env var alone).
    """
    # Resolve through the shared home helper because the daemon environment
    # may not retain HERMES_HOME.
    try:
        from hermes_constants import get_hermes_home
        base = get_hermes_home()
    except Exception:
        base = Path.home() / ".hermes"
    return Path(base) / "logs" / "llm_failures"


def dump_failure_attempt(
    ctx: AttemptContext,
    *,
    error: Optional[Exception] = None,
    response: Any = None,
) -> Optional[Path]:
    """Persist one attempt's failure to disk. Returns the file path or None.

    ``ctx``     pre-populated AttemptContext from the caller.
    ``error``   the raised exception, if the attempt threw.
    ``response`` optional raw response object (httpx.Response, openai
                APIError.response, or anything with status_code / headers /
                text attributes). Used as a fallback when ``error`` is None
                (e.g. parse_error path) or doesn't carry response details.

    Failure to write the dump is logged at WARNING and swallowed — we
    never want instrumentation to take down the agent loop.
    """
    try:
        dump_dir = _resolve_dump_dir()
        dump_dir.mkdir(parents=True, exist_ok=True)
        # Best-effort owner-only perms; harmless on Windows.
        try:
            os.chmod(dump_dir, 0o700)
        except Exception:
            pass

        # Pull response metadata from error if attached
        resp = response
        if resp is None and error is not None:
            resp = getattr(error, "response", None)

        status_code = None
        response_headers: Dict[str, str] = {}
        response_body_truncated = False
        response_body_text = ""
        network_error_class: Optional[str] = None

        if resp is not None:
            try:
                status_code = getattr(resp, "status_code", None)
                response_headers = _scrub_headers(getattr(resp, "headers", None))
                # Prefer .text — works for httpx.Response and most openai bodies.
                text_attr = getattr(resp, "text", None)
                if callable(text_attr):
                    try:
                        text_attr = text_attr()
                    except Exception:
                        text_attr = None
                body_source = text_attr if isinstance(text_attr, str) else getattr(resp, "content", None)
                if isinstance(body_source, (bytes, bytearray)):
                    body_source = body_source.decode("utf-8", errors="replace")
                if body_source is None:
                    body_source = getattr(error, "body", None) if error is not None else None
                if body_source is not None:
                    response_body_text, response_body_truncated = _truncate_text(body_source)
            except Exception as inner:  # pragma: no cover — defensive
                logger.debug("failure_dump: response extract failed: %s", inner)

        if status_code is None and error is not None:
            status_code = getattr(error, "status_code", None)

        if error is not None and status_code is None:
            # network/timeout path — no HTTP code means transport-level fail
            network_error_class = type(error).__name__

        kind = classify_failure_kind(error, status_code=status_code)

        request_body_text, request_body_truncated = _truncate_text(ctx.request_body)

        payload: Dict[str, Any] = {
            "request_id": ctx.request_id,
            "timestamp_ms": int(time.time() * 1000),
            "job_id": ctx.job_id,
            "attempt_number": ctx.attempt_number,
            "max_attempts": ctx.max_attempts,
            "kind": kind,
            "session_id": ctx.session_id,
            "provider": ctx.provider,
            "model": ctx.model,
            "request": {
                "url": ctx.url,
                "method": ctx.method,
                "headers": _scrub_headers(ctx.request_headers),
                "body": request_body_text,
                "body_truncated": request_body_truncated,
            },
            "response": {
                "status_code": status_code,
                "headers": response_headers,
                "body": response_body_text,
                "body_truncated": response_body_truncated,
                "network_error_class": network_error_class,
            },
            "timing_ms": {
                "from_request_start": ctx.elapsed_ms(),
            },
            "provider_route": _extract_provider_route(response_headers),
            "error_summary": summarize_failure(error, status_code=status_code),
        }

        ts = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f".{int((time.time() % 1) * 1000):03d}"
        safe_job_id = "".join(c if c.isalnum() or c in "._-" else "_" for c in ctx.job_id) or "nojob"
        filename = f"{ts}-{safe_job_id}-a{ctx.attempt_number}-{ctx.request_id[:8]}.json"
        path = dump_dir / filename
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass

        # Single info line for the stdout log so operators see something
        # happened. Existing API-call-failed line is left untouched.
        logger.info(
            "llm_failure_dump: wrote %s (job=%s attempt=%s/%s kind=%s)",
            path.name, ctx.job_id, ctx.attempt_number, ctx.max_attempts, kind,
        )
        return path
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("llm_failure_dump: failed to write dump: %s", exc)
        return None
