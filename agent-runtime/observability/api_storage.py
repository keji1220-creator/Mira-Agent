"""Read-only SQLite query helpers backing the HTTP API.

Why this exists
---------------
The emitter and storage modules own a long-lived autocommit connection on the
writer thread. The HTTP API runs on a different thread (the
``ThreadingHTTPServer`` worker pool) and needs read-only access to the same
DB.

Two design rules:

1. **No long-lived connection.** Each request opens its own
   ``sqlite3.connect(uri="file:...?mode=ro", uri=True)`` connection and
   closes it before returning. SQLite's journal mode and
   shared-cache rules) tolerates concurrent reads while a writer is
   active. We accept the tiny per-request open cost (~0.5ms on a warm
   page cache) for the simplicity of zero shared state.

2. **All SQL lives here.** Route handlers in ``api_routes.py`` build
   filter dicts; this module turns them into parameterized queries.
   That keeps the route layer free of SQL knowledge and makes the
   query module trivially unit-testable against an in-memory DB.

The functions here never accept user-controlled string interpolation
into SQL — every filter goes through ``?`` placeholders. Filter
columns are validated against an allowlist (``_ALLOWED_*`` frozensets)
before they reach the query.

Body-inlining for ``/api/events?body_inline=1``: open the JSONL file,
``seek(jsonl_byte_offset)``, ``readline()``, ``json.loads``, close. We
do NOT load the whole JSONL into memory. The event rows in
``trace_events_meta`` already carry the offset, so this is an O(1) per-event
filesystem syscall.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────
# Connection management
# ─────────────────────────────────────────────────────────────────────────

def open_ro_conn(db_path: Path) -> sqlite3.Connection:
    """Open a read-only connection to the trace DB.

    Uses SQLite's URI mode (``file:...?mode=ro``) so the API can never
    accidentally write — even a bad ``UPDATE`` would raise
    ``OperationalError`` rather than mutate data.

    Returns a connection with ``row_factory = sqlite3.Row`` so handlers
    can use dict-style access. The caller owns ``close()``.
    """
    if not db_path.exists():
        # Open as read-only against a missing file is a fast 404 path.
        raise FileNotFoundError(f"trace DB not found: {db_path}")
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    """Convert a ``sqlite3.Row`` to a plain dict (JSON-serializable).

    Returns ``None`` if ``row`` is ``None``. We use this rather than
    ``dict(row)`` directly so any future row-mangling lives in one place
    (e.g. coercing INTEGER 0/1 → bool for ``tool_ok``).
    """
    if row is None:
        return None
    out: Dict[str, Any] = {}
    for key in row.keys():
        out[key] = row[key]
    return out


# ─────────────────────────────────────────────────────────────────────────
# Filter validation
# ─────────────────────────────────────────────────────────────────────────

# Columns we'll accept as filters on the sessions query. Anything outside
# this set is silently ignored — better to drop unknown query params than
# 400 the user for a typo (the UI may add fields ahead of the server).
_SESSION_FILTER_COLUMNS = frozenset({
    "source", "outcome", "model",
})

# The ``q`` filter does a substring match against these columns.
_SESSION_SEARCH_COLUMNS = ("id", "source", "final_response_preview")


def _coerce_limit_offset(
    limit: Any,
    offset: Any,
    *,
    default_limit: int = 50,
    max_limit: int = 500,
) -> Tuple[int, int]:
    """Clamp + validate limit/offset query params.

    Raises ``ValueError`` if either is non-int or out of range. The route
    layer turns this into a 400 response.
    """
    try:
        lim = int(limit) if limit is not None else default_limit
    except (TypeError, ValueError):
        raise ValueError(f"limit must be an integer; got {limit!r}")
    try:
        off = int(offset) if offset is not None else 0
    except (TypeError, ValueError):
        raise ValueError(f"offset must be an integer; got {offset!r}")
    if lim < 1:
        raise ValueError(f"limit must be >= 1; got {lim}")
    if lim > max_limit:
        lim = max_limit
    if off < 0:
        raise ValueError(f"offset must be >= 0; got {off}")
    return lim, off


# ─────────────────────────────────────────────────────────────────────────
# trace_sessions queries
# ─────────────────────────────────────────────────────────────────────────

def list_sessions(
    conn: sqlite3.Connection,
    *,
    filters: Optional[Mapping[str, Any]] = None,
    from_ms: Optional[int] = None,
    to_ms: Optional[int] = None,
    q: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """List trace_sessions rows newest-first with filters.

    ``filters`` accepts ``source`` / ``outcome`` / ``model`` (column =
    value). Unknown keys are silently dropped.

    ``from_ms`` / ``to_ms`` (unix ms) gate ``started_at_ms``. Either
    may be None (means open-ended).

    ``q`` is a substring search against ``id``, ``source``, and
    ``final_response_preview``. Matched via ``LIKE '%q%'`` with
    LIKE-special chars escaped so a literal ``%`` user query doesn't
    blow up.

    Returns a list of dicts (JSON-serializable rows).
    """
    where: List[str] = []
    params: List[Any] = []
    f = filters or {}
    for col in _SESSION_FILTER_COLUMNS:
        v = f.get(col)
        if v is not None and v != "":
            where.append(f"{col} = ?")
            params.append(v)
    if from_ms is not None:
        where.append("started_at_ms >= ?")
        params.append(int(from_ms))
    if to_ms is not None:
        where.append("started_at_ms <= ?")
        params.append(int(to_ms))
    if q:
        escaped = _escape_like(q)
        # ESCAPE '\\' so % and _ in the user query are literal.
        like_clauses = " OR ".join(
            f"{col} LIKE ? ESCAPE '\\'" for col in _SESSION_SEARCH_COLUMNS
        )
        where.append(f"({like_clauses})")
        like_param = f"%{escaped}%"
        params.extend([like_param] * len(_SESSION_SEARCH_COLUMNS))

    sql = "SELECT * FROM trace_sessions"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY started_at_ms DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])

    rows = conn.execute(sql, tuple(params)).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore[misc]


def get_session(
    conn: sqlite3.Connection,
    session_id: str,
) -> Optional[Dict[str, Any]]:
    """Return the full ``trace_sessions`` row for ``session_id``, or None.

    LEFT JOINs the referenced ``sp_versions`` and ``memory_snapshots``
    rows so the response carries the *full* SP layer text + the three
    memory markdown blobs inline, without forcing the caller (or the
    editor UI) to issue follow-up requests against
    ``/api/versions/sp/<id>`` etc.

    Fields added to the returned dict (in addition to every
    ``trace_sessions`` column):

    * ``sp_content`` — full text of the row's ``sp_version_id`` (None
      if FK is NULL or row missing).
    * ``memory_md`` / ``user_md`` / ``soul_md`` — three markdown blobs
      from the row's ``memory_snapshot_id`` (None if FK is NULL or row
      missing).

    Backwards compatible: every previously-returned key is still present
    and unchanged. Callers that only read the old fields are unaffected;
    new fields are read by the editor UI and ignored elsewhere.

    Implementation: single LEFT JOIN against both version tables — no
    N+1. If a session has NULL ``sp_version_id`` / ``memory_snapshot_id``
    (older rows, or sessions started before bootstrap wrote any
    versions), the corresponding fields come back as ``None`` rather
    than raising.
    """
    if not session_id:
        return None
    row = conn.execute(
        """
        SELECT
            ts.*,
            sp.content        AS sp_content,
            ms.memory_md_content AS memory_md,
            ms.user_md_content   AS user_md,
            ms.soul_md_content   AS soul_md
        FROM trace_sessions AS ts
        LEFT JOIN sp_versions       AS sp ON sp.id = ts.sp_version_id
        LEFT JOIN memory_snapshots  AS ms ON ms.id = ts.memory_snapshot_id
        WHERE ts.id = ?
        """,
        (session_id,),
    ).fetchone()
    return row_to_dict(row)


def get_session_tool_versions(
    conn: sqlite3.Connection,
    session_id: str,
) -> List[Dict[str, Any]]:
    """Return ``trace_session_tool_sp_versions`` rows for a session.

    Used by ``get_session`` callers that want the full per-session bundle
    (root row + the set of tool descriptions in use).

    LEFT JOINs ``tool_sp_versions`` so each entry carries the full
    ``description`` + ``schema_json`` for the version that this session
    used. Same rationale as ``get_session``: collapse the trace UI's
    "advertised tools" panel into a single round trip, no per-tool
    fetch needed. Backwards compatible — the original ``tool_name`` and
    ``tool_sp_version_id`` fields are still present.

    If the FK doesn't resolve (e.g. the version row was deleted out
    from under us) the new fields come back as ``None`` rather than
    dropping the row.
    """
    rows = conn.execute(
        """
        SELECT
            tstv.tool_name,
            tstv.tool_sp_version_id,
            tsv.description AS description,
            tsv.schema_json AS schema_json
        FROM trace_session_tool_sp_versions AS tstv
        LEFT JOIN tool_sp_versions AS tsv ON tsv.id = tstv.tool_sp_version_id
        WHERE tstv.session_id = ?
        ORDER BY tstv.tool_name
        """,
        (session_id,),
    ).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore[misc]


# ─────────────────────────────────────────────────────────────────────────
# trace_events_meta queries
# ─────────────────────────────────────────────────────────────────────────

def list_events(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    since_id: Optional[int] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """Return events for a session ordered by id ASC, optionally past ``since_id``.

    ``since_id`` enables live-tail (UI polls with the last seen id).
    Returns events in monotonically ascending id order so the UI can
    append. Each row carries ``jsonl_byte_offset`` so an optional second
    pass can inline the body.
    """
    if not session_id:
        return []
    where: List[str] = ["session_id = ?"]
    params: List[Any] = [session_id]
    if since_id is not None:
        where.append("id > ?")
        params.append(int(since_id))
    sql = (
        "SELECT * FROM trace_events_meta "
        "WHERE " + " AND ".join(where) +
        " ORDER BY id ASC LIMIT ?"
    )
    params.append(limit)
    rows = conn.execute(sql, tuple(params)).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore[misc]


def read_event_body(
    jsonl_path: Path,
    byte_offset: int,
) -> Optional[Dict[str, Any]]:
    """Read a single JSONL event body by seeking to ``byte_offset``.

    Returns the parsed JSON object, or None if the file is missing /
    truncated / the line at offset is not valid JSON. We deliberately do
    NOT raise: an unreadable body shouldn't crash the request, only the
    body inline for that one event drops to None.

    The byte_offset semantics match ``emitter._apply_event``: the offset
    is the start of the event's line in the JSONL file (UTF-8 bytes).
    ``readline()`` then returns up to the trailing ``\\n``.
    """
    if byte_offset < 0:
        return None
    try:
        with open(jsonl_path, "rb") as fh:
            fh.seek(byte_offset)
            line_bytes = fh.readline()
    except (OSError, FileNotFoundError):
        return None
    if not line_bytes:
        return None
    try:
        text = line_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    text = text.rstrip("\r\n")
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, json.JSONDecodeError):
        return None


# ─────────────────────────────────────────────────────────────────────────
# Version table queries
# ─────────────────────────────────────────────────────────────────────────

_VERSION_TABLES = {
    "sp": ("sp_versions", "layer_name"),
    "tool_sp": ("tool_sp_versions", "tool_name"),
    "memory_snapshot": ("memory_snapshots", None),
    "trigger_rule_set": ("trigger_rule_sets", None),
}


def list_versions(
    conn: sqlite3.Connection,
    *,
    kind: str,
    subkey_filter: Optional[str] = None,
    status_filter: Optional[str] = None,
    limit: int = 200,
) -> List[Dict[str, Any]]:
    """List rows from one of the 4 version tables, newest-first.

    ``kind`` must be one of ``sp`` / ``tool_sp`` / ``memory_snapshot``
    / ``trigger_rule_set``. ``subkey_filter`` filters on the per-kind
    subkey column (``layer_name`` for sp, ``tool_name`` for tool_sp);
    ignored for memory_snapshot / trigger_rule_set.
    """
    if kind not in _VERSION_TABLES:
        raise ValueError(f"unknown kind {kind!r}")
    table, subkey_col = _VERSION_TABLES[kind]

    where: List[str] = []
    params: List[Any] = []
    if subkey_col is not None and subkey_filter:
        where.append(f"{subkey_col} = ?")
        params.append(subkey_filter)
    if status_filter:
        where.append("status = ?")
        params.append(status_filter)

    sql = f"SELECT * FROM {table}"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(sql, tuple(params)).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore[misc]


def list_active_versions(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Return every row in ``active_versions``.

    The table is small (≤ ~100 rows: 4 kinds × ~25 subkeys × source
    filters). Returning everything in one shot keeps the UI single-call.
    """
    rows = conn.execute(
        "SELECT * FROM active_versions "
        "ORDER BY kind, subkey, source_filter"
    ).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore[misc]


# ─────────────────────────────────────────────────────────────────────────
# Aggregated metrics
# ─────────────────────────────────────────────────────────────────────────

def aggregate_metrics(
    conn: sqlite3.Connection,
    *,
    now_ms: int,
) -> Dict[str, Any]:
    """Compute the small bundle of KPIs for ``/api/metrics``.

    Returns::

        {
          "count_24h": int,
          "count_7d": int,
          "success_rate_24h": float (0..1) | None,
          "avg_latency_ms_24h": float | None,
          "by_source_24h": {"chat_voice": 12, "chat_text": 4, ...},
          "now_ms": int,
        }

    Definitions:

    * ``count_*`` — number of trace_sessions with started_at_ms within
      the window.
    * ``success_rate_24h`` — fraction of trace_sessions in the 24h
      window with ``outcome='success'``. ``None`` if no sessions
      reached an outcome (denominator excludes still-in-flight rows
      with NULL outcome — those aren't a failure, they just haven't
      ended yet).
    * ``avg_latency_ms_24h`` — average of ``total_elapsed_ms`` for
      sessions in the 24h window that have one (in-flight rows
      excluded).
    """
    twenty_four_h = 24 * 60 * 60 * 1000
    seven_d = 7 * 24 * 60 * 60 * 1000
    floor_24 = now_ms - twenty_four_h
    floor_7d = now_ms - seven_d

    c24 = conn.execute(
        "SELECT COUNT(*) AS c FROM trace_sessions WHERE started_at_ms >= ?",
        (floor_24,),
    ).fetchone()
    c7 = conn.execute(
        "SELECT COUNT(*) AS c FROM trace_sessions WHERE started_at_ms >= ?",
        (floor_7d,),
    ).fetchone()

    completed = conn.execute(
        "SELECT outcome, COUNT(*) AS c FROM trace_sessions "
        "WHERE started_at_ms >= ? AND outcome IS NOT NULL "
        "GROUP BY outcome",
        (floor_24,),
    ).fetchall()
    total_completed = 0
    total_success = 0
    for r in completed:
        total_completed += int(r["c"])
        if r["outcome"] == "success":
            total_success += int(r["c"])
    success_rate: Optional[float] = (
        (total_success / total_completed) if total_completed > 0 else None
    )

    lat = conn.execute(
        "SELECT AVG(total_elapsed_ms) AS avg_ms FROM trace_sessions "
        "WHERE started_at_ms >= ? AND total_elapsed_ms IS NOT NULL",
        (floor_24,),
    ).fetchone()
    avg_lat = lat["avg_ms"] if lat and lat["avg_ms"] is not None else None

    by_src = conn.execute(
        "SELECT source, COUNT(*) AS c FROM trace_sessions "
        "WHERE started_at_ms >= ? GROUP BY source",
        (floor_24,),
    ).fetchall()
    by_source = {r["source"]: int(r["c"]) for r in by_src}

    return {
        "count_24h": int(c24["c"]) if c24 else 0,
        "count_7d": int(c7["c"]) if c7 else 0,
        "success_rate_24h": float(success_rate) if success_rate is not None else None,
        "avg_latency_ms_24h": float(avg_lat) if avg_lat is not None else None,
        "by_source_24h": by_source,
        "now_ms": now_ms,
    }


# ─────────────────────────────────────────────────────────────────────────
# Misc helpers
# ─────────────────────────────────────────────────────────────────────────

def _escape_like(s: str) -> str:
    """Escape ``%`` / ``_`` / ``\\`` so a literal user query stays literal.

    Used with ``LIKE ? ESCAPE '\\\\'`` so each special char is preceded
    by a backslash in the bound value.
    """
    return (
        s.replace("\\", "\\\\")
         .replace("%", "\\%")
         .replace("_", "\\_")
    )


__all__ = [
    "_coerce_limit_offset",
    "aggregate_metrics",
    "get_session",
    "get_session_tool_versions",
    "list_active_versions",
    "list_events",
    "list_sessions",
    "list_versions",
    "open_ro_conn",
    "read_event_body",
    "row_to_dict",
]
