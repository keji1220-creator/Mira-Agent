"""Trace platform path conventions.

Single source of truth for "where on disk does a JSONL trace go". Runtime
tracing and archive maintenance consume these helpers.

The bucket is derived from ``source`` so that filesystem listing is already
a coarse filter (you can ``ls traces/live/chat_voice/2026-05`` to count
voice turns in a month without touching SQLite).

Layout::

    ~/.focusguardian/
    └── traces/
        ├── live/
        │   └── <bucket>/<yyyy-mm>/<session_id>.jsonl
        └── archive/
            └── <yyyy>/<session_id>.jsonl.gz
"""

from __future__ import annotations

import datetime as _dt
import re
from pathlib import Path
from typing import Optional


# The trace data root. Daemon callers pass an explicit ``data_root`` to all
# storage primitives, so this constant is the documented default for tests
# and bootstrap scripts that want the production location.
DEFAULT_DATA_ROOT = Path.home() / ".focusguardian"

# Recognized source prefixes. Anything outside this list is treated as
# free-form (still bucketed under its raw prefix).
_KNOWN_BUCKETS = frozenset({
    "chat_voice",
    "chat_text",
    "cron",
    "trigger",
    "subagent",
    "eval",
})

# Allowed characters in a session_id when used as a filesystem path. session_ids
# are daemon-assigned and historically include underscores, hyphens, and
# alphanumerics. We sanitize anyway so a malformed id never escapes the
# directory.
_SAFE_SID_RE = re.compile(r"[^A-Za-z0-9_\-]")


def traces_root(data_root: Path | None = None) -> Path:
    """Return ``<data_root>/traces``."""
    return (data_root or DEFAULT_DATA_ROOT) / "traces"


def live_root(data_root: Path | None = None) -> Path:
    """Return ``<data_root>/traces/live``."""
    return traces_root(data_root) / "live"


def archive_root(data_root: Path | None = None) -> Path:
    """Return ``<data_root>/traces/archive``."""
    return traces_root(data_root) / "archive"


def source_bucket(source: str) -> str:
    """Map a session ``source`` string to a directory bucket.

    Compound sources like ``cron_heartbeat`` or ``trigger_feishu_im_xyz`` are
    bucketed by their leading token (``cron`` / ``trigger``). Plain sources
    like ``chat_voice`` stay as-is. Unknown prefixes pass through unchanged
    so a typo lands somewhere visible rather than silently in the wrong
    directory.

    Returns a non-empty string; raises :class:`ValueError` on empty input.
    """
    if not source:
        raise ValueError("source must be non-empty")
    head = source.split("_", 1)[0]
    if head in _KNOWN_BUCKETS:
        return head
    # Pass through unknown sources verbatim. This is a forward-compat hatch
    # for source kinds we add later (e.g. notion_*, slack_*) without
    # touching this helper.
    return source


def _sanitize_session_id(session_id: str) -> str:
    if not session_id:
        raise ValueError("session_id must be non-empty")
    safe = _SAFE_SID_RE.sub("_", session_id)
    if not safe:
        raise ValueError(f"session_id sanitized to empty: {session_id!r}")
    return safe


def jsonl_path_for(
    session_id: str,
    source: str,
    *,
    started_at: Optional[_dt.datetime] = None,
    data_root: Path | None = None,
) -> Path:
    """Return the canonical JSONL path for a trace session.

    ``started_at`` selects the ``yyyy-mm`` month bucket. Callers pass the
    session start time (UTC) so archived data stays under the month it was
    produced, not the month it was archived. When ``started_at`` is omitted
    we use ``datetime.utcnow()`` — fine for live emit, wrong for backfill;
    callers backfilling old data MUST pass an explicit ``started_at``.

    The returned path's parent directory is NOT created; the tracer worker
    thread is responsible for ``mkdir(parents=True, exist_ok=True)`` so the
    filesystem syscall happens off the hot path.
    """
    bucket = source_bucket(source)
    when = started_at or _dt.datetime.now(_dt.timezone.utc)
    # Always render the month bucket in UTC to keep sorting stable across DST.
    if when.tzinfo is None:
        # naive datetime — treat as UTC for backward compat
        when = when.replace(tzinfo=_dt.timezone.utc)
    else:
        when = when.astimezone(_dt.timezone.utc)
    yyyymm = when.strftime("%Y-%m")
    safe_sid = _sanitize_session_id(session_id)
    return live_root(data_root) / bucket / yyyymm / f"{safe_sid}.jsonl"


def archive_jsonl_path_for(
    session_id: str,
    started_at: _dt.datetime,
    *,
    data_root: Path | None = None,
) -> Path:
    """Return the canonical archived JSONL path (``<yyyy>/<sid>.jsonl.gz``)."""
    when = started_at
    if when.tzinfo is None:
        when = when.replace(tzinfo=_dt.timezone.utc)
    else:
        when = when.astimezone(_dt.timezone.utc)
    yyyy = when.strftime("%Y")
    safe_sid = _sanitize_session_id(session_id)
    return archive_root(data_root) / yyyy / f"{safe_sid}.jsonl.gz"
