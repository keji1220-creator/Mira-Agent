"""Pure-function storage primitives for the trace platform.

This module owns the trace platform's SQLite writes. It is deliberately
stateless: every helper takes an open ``sqlite3.Connection`` and returns. The
caller decides when to commit. This keeps the module trivially unit-testable
against an in-memory DB (``sqlite3.connect(":memory:")``) and removes any
implicit dependency on ``hermes_state.SessionDB`` connection management.

The emitter wraps a long-lived writer-thread connection around these helpers;
the HTTP server uses a separate read-only connection.

Conventions:

* Times are stored as integer **unix milliseconds**, never floats. This
  matches the existing ``trace_logger.py`` field (``ts_ms``).
* ``content_sha256`` is the lowercase hex digest of UTF-8 bytes of
  ``content``. The unique index on ``(layer_name, content_sha256)`` and
  friends gives us idempotent "insert if new" semantics:
  ``insert_version`` swallows the ``UNIQUE`` violation and returns the
  existing row id, so callers can re-import in-tree constants on every
  daemon start without bloating the table.
* ``active_versions`` is a one-row-per-(kind, subkey, source_filter)
  pointer table. Resolution order: exact-source-match, then ``'*'``.
* No table here is owned by ``hermes_state.SessionDB``. This module does not touch
  the ``sessions`` / ``messages`` / ``state_meta`` tables.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple


SCHEMA_FILE = Path(__file__).resolve().parent / "schema.sql"

# Trace platform schema version. Independent of hermes_state SCHEMA_VERSION.
# Bumped any time schema.sql is changed in a way that requires migration.
TRACE_SCHEMA_VERSION = 1

# Valid `kind` values for version tables. Used by both insert + get_active.
VERSION_KINDS = frozenset({"sp", "tool_sp", "memory_snapshot", "trigger_rule_set"})

# Valid `status` values for version rows.
VERSION_STATUSES = frozenset({"draft", "active", "archived"})

# Wildcard source filter that means "applies to all sources unless an
# explicit source override is present".
SOURCE_FILTER_ANY = "*"


# ─────────────────────────────────────────────────────────────────────────
# Init
# ─────────────────────────────────────────────────────────────────────────

def init_storage(data_root: Path, *, db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Create the trace platform tables under ``data_root``.

    * Creates ``<data_root>/state.db`` (or ``db_path`` override) if absent.
    * Runs ``schema.sql`` against the connection. Every CREATE is
      ``IF NOT EXISTS`` so re-running is a no-op (idempotent — covered by
      ``test_init_storage_idempotent``).
    * Writes / overwrites ``trace_schema_meta(version)`` so future
      migrations have a discoverable starting point.
    * Returns a live ``sqlite3.Connection`` with row factory ``Row``. Caller
      owns ``close()``. The connection has ``isolation_level=None``
      (autocommit) so test code doesn't need to remember ``conn.commit()``;
      production callers can wrap their own transactions.

    The trace data directory (``<data_root>/traces/live``) is **not** created
    here. The tracer worker creates it lazily on first write so this function
    stays a pure schema operation.
    """
    data_root.mkdir(parents=True, exist_ok=True)
    if db_path is None:
        db_path = data_root / "state.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    schema_sql = SCHEMA_FILE.read_text(encoding="utf-8")
    conn.executescript(schema_sql)
    # Additive columns + indexes for the unified trigger engine. We ALTER +
    # CREATE INDEX outside schema.sql so both fresh
    # installs and legacy DBs end up with the same shape. Each step is
    # individually idempotent: ADD COLUMN raises OperationalError on
    # second run (swallowed), CREATE INDEX uses IF NOT EXISTS.
    _ensure_trace_sessions_rule_id_backend(conn)
    conn.execute(
        "INSERT INTO trace_schema_meta(key, value) VALUES('version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(TRACE_SCHEMA_VERSION),),
    )
    return conn


def _ensure_trace_sessions_rule_id_backend(conn: sqlite3.Connection) -> None:
    """Additive migration for ``rule_id`` + ``backend`` columns.

    SQLite's ``ALTER TABLE ... ADD COLUMN`` is the most-supported migration
    primitive (no transactional DDL caveats since 3.25). We don't put the
    columns directly in ``schema.sql`` because:

    * Fresh installs need them — adding to schema.sql would work, but
      callers wired with that file alone wouldn't migrate legacy DBs.
    * Keeping the migration here makes every ``init_storage`` call a
      pure idempotent up-migration, regardless of how the DB was first
      created (production daemon vs. unit-test in-memory).

    The columns are NULL-able and ``DEFAULT NULL`` so existing rows
    auto-populate without rewrites.
    """
    for column in ("rule_id", "backend"):
        try:
            conn.execute(
                f"ALTER TABLE trace_sessions ADD COLUMN {column} TEXT DEFAULT NULL"
            )
        except sqlite3.OperationalError as exc:
            # "duplicate column name: rule_id" — column already exists on
            # a previously-migrated DB. Any other OperationalError is a
            # real schema problem and should surface.
            if "duplicate column name" not in str(exc).lower():
                raise
    # Partial indexes (WHERE col IS NOT NULL) keep the indexes tiny — the
    # vast majority of legacy trace_sessions rows will have NULL here.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trace_sessions_rule_id "
        "ON trace_sessions(rule_id) WHERE rule_id IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trace_sessions_backend "
        "ON trace_sessions(backend) WHERE backend IS NOT NULL"
    )


# ─────────────────────────────────────────────────────────────────────────
# Version tables: insert + activate + resolve active
# ─────────────────────────────────────────────────────────────────────────

def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now_ms() -> int:
    return int(time.time() * 1000)


def _kind_table(kind: str) -> str:
    if kind not in VERSION_KINDS:
        raise ValueError(f"unknown kind {kind!r}; expected one of {sorted(VERSION_KINDS)}")
    return {
        "sp": "sp_versions",
        "tool_sp": "tool_sp_versions",
        "memory_snapshot": "memory_snapshots",
        "trigger_rule_set": "trigger_rule_sets",
    }[kind]


def _kind_subkey_column(kind: str) -> Optional[str]:
    """Return the per-kind "what does this version belong to" column.

    SP versions belong to a layer (``layer_name``); tool versions belong to
    a tool (``tool_name``). Memory and trigger rule set versions are
    "singletons" — there's only one MEMORY pack and one triggers.yaml — so
    they have no subkey column.
    """
    return {
        "sp": "layer_name",
        "tool_sp": "tool_name",
        "memory_snapshot": None,
        "trigger_rule_set": None,
    }[kind]


def insert_version(
    conn: sqlite3.Connection,
    *,
    kind: str,
    subkey: str,
    content: str,
    status: str = "draft",
    author: str = "user",
    note: Optional[str] = None,
    parent_version_id: Optional[int] = None,
    # tool_sp only:
    schema_json: Optional[str] = None,
    # memory_snapshot only (memory_snapshots stores 3 markdown blobs):
    user_md_content: Optional[str] = None,
    soul_md_content: Optional[str] = None,
    created_at_ms: Optional[int] = None,
) -> int:
    """Insert a new version row. Idempotent on ``content_sha256``.

    Returns the row id. If a row with the same ``(subkey, sha256)`` already
    exists this is a no-op insert and we return the existing id. This is
    how bootstrap can ``sync_in_tree_constants`` on every daemon start
    without bloating the table.

    The shape of the row depends on ``kind``:

    * ``sp``: ``content`` = the SP layer text.
    * ``tool_sp``: ``content`` = the tool description; ``schema_json`` =
      the JSON schema source. The composite sha is computed over both.
    * ``memory_snapshot``: ``content`` = MEMORY.md text; pass
      ``user_md_content`` + ``soul_md_content`` for USER.md / SOUL.md. The
      composite sha covers all three.
    * ``trigger_rule_set``: ``content`` = full triggers.yaml text.

    ``status`` must be one of ``{'draft', 'active', 'archived'}``. Inserting
    with ``status='active'`` does **not** flip ``active_versions``; promotion
    is a separate call to :func:`activate_version`. This way "import an
    in-tree constant" and "switch the live pointer" stay decoupled.
    """
    if status not in VERSION_STATUSES:
        raise ValueError(
            f"unknown status {status!r}; expected one of {sorted(VERSION_STATUSES)}"
        )
    table = _kind_table(kind)
    subkey_col = _kind_subkey_column(kind)
    created_ts = created_at_ms if created_at_ms is not None else _now_ms()

    # Per-kind sha + insert SQL. We compute sha from the canonical content
    # blob so identical re-imports hit the unique index.
    if kind == "sp":
        sha = _sha256_hex(content)
        try:
            cur = conn.execute(
                """
                INSERT INTO sp_versions(
                    layer_name, content, content_sha256, parent_version_id,
                    status, author, note, created_at_ms
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (subkey, content, sha, parent_version_id, status, author, note, created_ts),
            )
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT id FROM sp_versions WHERE layer_name=? AND content_sha256=?",
                (subkey, sha),
            ).fetchone()
            return int(row["id"])

    if kind == "tool_sp":
        if schema_json is None:
            raise ValueError("tool_sp inserts require schema_json")
        # Composite hash over description + schema so a description-only
        # change vs. schema-only change both produce new rows.
        sha = _sha256_hex(content + "\x1f" + schema_json)
        try:
            cur = conn.execute(
                """
                INSERT INTO tool_sp_versions(
                    tool_name, description, schema_json, content_sha256,
                    parent_version_id, status, author, note, created_at_ms
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (subkey, content, schema_json, sha, parent_version_id,
                 status, author, note, created_ts),
            )
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT id FROM tool_sp_versions WHERE tool_name=? AND content_sha256=?",
                (subkey, sha),
            ).fetchone()
            return int(row["id"])

    if kind == "memory_snapshot":
        # memory_snapshot is a 3-blob pack. subkey is unused (the table is a
        # singleton — there's only one MEMORY pack). Callers may pass '' or
        # any string; we ignore it. The composite sha covers all three.
        umd = user_md_content or ""
        smd = soul_md_content or ""
        sha = _sha256_hex(content + "\x1f" + umd + "\x1f" + smd)
        try:
            cur = conn.execute(
                """
                INSERT INTO memory_snapshots(
                    memory_md_content, user_md_content, soul_md_content,
                    content_sha256, parent_version_id, status, author, note,
                    created_at_ms
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (content, umd, smd, sha, parent_version_id, status, author, note, created_ts),
            )
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT id FROM memory_snapshots WHERE content_sha256=?",
                (sha,),
            ).fetchone()
            return int(row["id"])

    if kind == "trigger_rule_set":
        sha = _sha256_hex(content)
        try:
            cur = conn.execute(
                """
                INSERT INTO trigger_rule_sets(
                    yaml_content, content_sha256, parent_version_id,
                    status, author, note, created_at_ms
                ) VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (content, sha, parent_version_id, status, author, note, created_ts),
            )
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT id FROM trigger_rule_sets WHERE content_sha256=?",
                (sha,),
            ).fetchone()
            return int(row["id"])

    # Unreachable — _kind_table already validated.
    raise AssertionError(f"unhandled kind {kind!r}")


def activate_version(
    conn: sqlite3.Connection,
    *,
    kind: str,
    subkey: str,
    version_id: int,
    source_filter: str = SOURCE_FILTER_ANY,
    rollout_pct: int = 100,
    activated_by: str = "user",
    activated_at_ms: Optional[int] = None,
) -> None:
    """UPSERT the active pointer for ``(kind, subkey, source_filter)``.

    Consumers resolve this through :func:`get_active_version`. Setting a row
    here does NOT flip the underlying version row's ``status``; drafts and
    active pointers remain independent.

    ``source_filter='*'`` is the default ("applies to every source"); use
    a precise filter like ``'chat_voice'`` for an A/B that scopes to one
    surface. The resolver in :func:`get_active_version` prefers an exact
    source match over ``'*'``.
    """
    if kind not in VERSION_KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    if rollout_pct < 0 or rollout_pct > 100:
        raise ValueError(f"rollout_pct must be in [0, 100]; got {rollout_pct}")
    if not source_filter:
        raise ValueError("source_filter must be non-empty (use '*' for any)")
    # Confirm the version row actually exists; foreign keys catch this too
    # but the explicit check gives a better error message.
    table = _kind_table(kind)
    exists = conn.execute(
        f"SELECT 1 FROM {table} WHERE id=?", (version_id,)
    ).fetchone()
    if exists is None:
        raise ValueError(f"version_id={version_id} not present in {table}")
    when = activated_at_ms if activated_at_ms is not None else _now_ms()
    conn.execute(
        """
        INSERT INTO active_versions(
            kind, subkey, source_filter, version_id, rollout_pct,
            activated_at_ms, activated_by
        ) VALUES(?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(kind, subkey, source_filter) DO UPDATE SET
            version_id=excluded.version_id,
            rollout_pct=excluded.rollout_pct,
            activated_at_ms=excluded.activated_at_ms,
            activated_by=excluded.activated_by
        """,
        (kind, subkey, source_filter, version_id, rollout_pct, when, activated_by),
    )


def get_active_version(
    conn: sqlite3.Connection,
    *,
    kind: str,
    subkey: str,
    source: str = SOURCE_FILTER_ANY,
) -> Optional[Dict[str, Any]]:
    """Resolve the active version for a given ``(kind, subkey)`` and ``source``.

    Lookup priority (encoded in the SQL ``ORDER BY``):

    1. Exact source match (``active_versions.source_filter = source``).
    2. ``source_filter = '*'`` (the cluster-wide default).

    If neither hits, returns ``None`` — the prompt builder is
    responsible for falling back to the in-tree constant.

    Returns a dict with the version-table row joined to the active-pointer
    row::

        {
          "kind": "sp",
          "subkey": "DEFAULT_AGENT_IDENTITY",
          "version_id": 42,
          "source_filter": "chat_voice",  # which pointer hit (precise or '*')
          "rollout_pct": 100,
          "activated_at_ms": 1746345600000,
          "activated_by": "user",
          "content": "...",           # version-table content column
          "status": "active",
          "author": "user",
          "note": "removed nagging line",
          "created_at_ms": 1746000000000,
          # for tool_sp only:
          "schema_json": "...",
          # for memory_snapshot only:
          "user_md_content": "...",
          "soul_md_content": "...",
        }
    """
    if kind not in VERSION_KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    if not source:
        raise ValueError("source must be non-empty (use '*' to request the default)")

    table = _kind_table(kind)
    # Look up the pointer first. ORDER BY puts exact-source matches before
    # the wildcard. LIMIT 1 picks the winner.
    pointer = conn.execute(
        """
        SELECT * FROM active_versions
        WHERE kind=? AND subkey=? AND source_filter IN (?, ?)
        ORDER BY CASE WHEN source_filter=? THEN 0 ELSE 1 END
        LIMIT 1
        """,
        (kind, subkey, source, SOURCE_FILTER_ANY, source),
    ).fetchone()
    if pointer is None:
        return None

    version_row = conn.execute(
        f"SELECT * FROM {table} WHERE id=?", (int(pointer["version_id"]),)
    ).fetchone()
    if version_row is None:
        # Pointer references a deleted version — shouldn't happen under
        # foreign-key constraints, but be defensive.
        return None

    out: Dict[str, Any] = {
        "kind": kind,
        "subkey": subkey,
        "version_id": int(pointer["version_id"]),
        "source_filter": pointer["source_filter"],
        "rollout_pct": int(pointer["rollout_pct"]),
        "activated_at_ms": int(pointer["activated_at_ms"]),
        "activated_by": pointer["activated_by"],
        "status": version_row["status"],
        "author": version_row["author"],
        "note": version_row["note"],
        "created_at_ms": int(version_row["created_at_ms"]),
        "content_sha256": version_row["content_sha256"],
        "parent_version_id": version_row["parent_version_id"],
    }
    # Per-kind content columns:
    if kind == "sp":
        out["content"] = version_row["content"]
        out["layer_name"] = version_row["layer_name"]
    elif kind == "tool_sp":
        out["content"] = version_row["description"]
        out["schema_json"] = version_row["schema_json"]
        out["tool_name"] = version_row["tool_name"]
    elif kind == "memory_snapshot":
        out["content"] = version_row["memory_md_content"]
        out["user_md_content"] = version_row["user_md_content"]
        out["soul_md_content"] = version_row["soul_md_content"]
    elif kind == "trigger_rule_set":
        out["content"] = version_row["yaml_content"]
    return out


# ─────────────────────────────────────────────────────────────────────────
# Trace session + event meta inserts
# ─────────────────────────────────────────────────────────────────────────

def record_trace_session(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    source: str,
    started_at_ms: int,
    jsonl_path: str,
    parent_session_id: Optional[str] = None,
    model: Optional[str] = None,
    sp_version_id: Optional[int] = None,
    memory_snapshot_id: Optional[int] = None,
    trigger_rule_set_id: Optional[int] = None,
    rule_id: Optional[str] = None,
    backend: Optional[str] = None,
) -> None:
    """Insert a ``trace_sessions`` row at session start.

    The remaining fields (``ended_at_ms``, ``outcome``, ``total_*``, etc.)
    are filled in by :func:`update_trace_session_end` when the session
    terminates. Splitting start vs. end means an in-flight session is
    visible in the UI immediately even if the daemon crashes.

    ``rule_id`` and ``backend`` are optional, so chat, cron and sub-agent
    callers do not need to populate them. The trigger router sets them so the
    trace UI can group by
    "what rule fired this session?" and "which executor handled it?".
    """
    if not session_id:
        raise ValueError("session_id must be non-empty")
    if not source:
        raise ValueError("source must be non-empty")
    if not jsonl_path:
        raise ValueError("jsonl_path must be non-empty")
    conn.execute(
        """
        INSERT INTO trace_sessions(
            id, source, parent_session_id, started_at_ms, model,
            sp_version_id, memory_snapshot_id, trigger_rule_set_id,
            jsonl_path, rule_id, backend
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_id, source, parent_session_id, started_at_ms, model,
            sp_version_id, memory_snapshot_id, trigger_rule_set_id, jsonl_path,
            rule_id, backend,
        ),
    )


def get_sessions_by_rule_id(
    conn: sqlite3.Connection,
    *,
    rule_id: str,
    limit: int = 50,
) -> list:
    """Return ``trace_sessions`` rows for ``rule_id``, newest first.

    Used by the trace UI's "what fired from rule X" view. Sort
    key is ``started_at_ms DESC`` because that's the only ts column
    guaranteed populated at row creation; ``ended_at_ms`` is NULL until
    :func:`update_trace_session_end`.
    """
    if not rule_id:
        raise ValueError("rule_id must be non-empty")
    if limit < 1:
        raise ValueError("limit must be >= 1")
    rows = conn.execute(
        """
        SELECT id, source, parent_session_id, started_at_ms, ended_at_ms,
               outcome, final_response_preview, model, total_turns,
               total_tool_calls, total_input_tokens, total_output_tokens,
               total_cost_usd, total_elapsed_ms, sp_version_id,
               memory_snapshot_id, trigger_rule_set_id, jsonl_path,
               jsonl_bytes, rule_id, backend
        FROM trace_sessions
        WHERE rule_id = ?
        ORDER BY started_at_ms DESC, id DESC
        LIMIT ?
        """,
        (rule_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def record_trace_session_tool_versions(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    tool_versions: Mapping[str, int],
) -> None:
    """Bulk-insert into ``trace_session_tool_sp_versions``.

    Idempotent on ``(session_id, tool_name)`` via ``INSERT OR REPLACE`` —
    callers may re-run for the same session if the tool inventory list is
    rebuilt mid-session.
    """
    if not session_id:
        raise ValueError("session_id must be non-empty")
    if not tool_versions:
        return
    conn.executemany(
        """
        INSERT OR REPLACE INTO trace_session_tool_sp_versions(
            session_id, tool_name, tool_sp_version_id
        ) VALUES(?, ?, ?)
        """,
        [(session_id, name, vid) for name, vid in tool_versions.items()],
    )


def update_trace_session_end(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    ended_at_ms: int,
    outcome: str,
    final_response_preview: Optional[str] = None,
    total_turns: Optional[int] = None,
    total_tool_calls: Optional[int] = None,
    total_input_tokens: Optional[int] = None,
    total_output_tokens: Optional[int] = None,
    total_cost_usd: Optional[float] = None,
    total_elapsed_ms: Optional[int] = None,
    jsonl_bytes: Optional[int] = None,
) -> None:
    """Patch the end-of-session fields on an existing ``trace_sessions`` row.

    Raises :class:`KeyError` if ``session_id`` was never started — caller
    bug. We don't auto-insert because a session_end without a session_start
    would have a NULL ``jsonl_path`` and that's a NOT NULL column.
    """
    if not session_id:
        raise ValueError("session_id must be non-empty")
    # NOTE: the column is historically named ``final_response_preview`` and
    # was originally clipped to 500 chars. We now store the entire response
    # in this column so the trace editor UI can show
    # what the user actually said + what the model actually replied. The
    # column name is now a misnomer (it's the full text) but renaming the
    # column would force a schema migration AND break every existing
    # reader that selects this field by name (api_storage, viewer.html,
    # tests). Keeping the name, dropping the clip, costs nothing — SQLite
    # TEXT has no length limit and the trace_sessions row is fetched at
    # most once per session-detail view.
    cur = conn.execute(
        """
        UPDATE trace_sessions
        SET ended_at_ms=?, outcome=?, final_response_preview=?,
            total_turns=?, total_tool_calls=?, total_input_tokens=?,
            total_output_tokens=?, total_cost_usd=?, total_elapsed_ms=?,
            jsonl_bytes=?
        WHERE id=?
        """,
        (
            ended_at_ms, outcome, final_response_preview,
            total_turns, total_tool_calls, total_input_tokens,
            total_output_tokens, total_cost_usd, total_elapsed_ms,
            jsonl_bytes, session_id,
        ),
    )
    if cur.rowcount == 0:
        raise KeyError(f"trace_sessions row not found: session_id={session_id!r}")


def record_event_meta(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    ts_ms: int,
    type: str,
    jsonl_byte_offset: int,
    turn_id: Optional[int] = None,
    tool_name: Optional[str] = None,
    tool_call_id: Optional[str] = None,
    tool_ok: Optional[bool] = None,
    elapsed_ms: Optional[int] = None,
    request_count: Optional[int] = None,
) -> int:
    """Insert a row into ``trace_events_meta``. Returns the new event id.

    The event *body* is **not** stored here — it goes into the JSONL file at
    ``trace_sessions.jsonl_path``, offset ``jsonl_byte_offset``. The meta
    row contains enough indexed columns for multi-dimensional filtering
    without scanning every JSONL.
    """
    if not session_id:
        raise ValueError("session_id must be non-empty")
    if not type:
        raise ValueError("type must be non-empty")
    if jsonl_byte_offset < 0:
        raise ValueError(f"jsonl_byte_offset must be >= 0; got {jsonl_byte_offset}")
    ok_int: Optional[int] = None
    if tool_ok is not None:
        ok_int = 1 if tool_ok else 0
    cur = conn.execute(
        """
        INSERT INTO trace_events_meta(
            session_id, ts_ms, turn_id, type,
            tool_name, tool_call_id, tool_ok, elapsed_ms, request_count,
            jsonl_byte_offset
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_id, ts_ms, turn_id, type,
            tool_name, tool_call_id, ok_int, elapsed_ms, request_count,
            jsonl_byte_offset,
        ),
    )
    return int(cur.lastrowid)


# ─────────────────────────────────────────────────────────────────────────
# Editor-facing helpers: draft / promote / archive / list history
#
# These wrap insert_version + activate_version with the exact shape the
# editor UI POST handlers need. They also fire the version-change hook on
# activation so prompt_builder's prefix cache can invalidate. The hook is
# imported lazily to keep the storage module hook-agnostic when only the
# pure SQL helpers are exercised (e.g. test_storage.py).
# ─────────────────────────────────────────────────────────────────────────


def _maybe_fire_version_change(*, kind: str, subkey: str, source_filter: str,
                                version_id: int) -> None:
    """Notify subscribers (e.g. prompt_builder cache) of a new active version.

    Lazy-imports the hook module so this function is a no-op when the hook
    module isn't loaded (e.g. unit tests for raw storage).
    """
    try:
        from observability.version_change_hook import notify_active_version_change
    except Exception:
        return
    try:
        notify_active_version_change(
            kind=kind, subkey=subkey, source_filter=source_filter,
            version_id=version_id,
        )
    except Exception as exc:  # pragma: no cover — defensive
        # Hook failure must never break the editor write path.
        import logging as _logging
        _logging.getLogger(__name__).debug(
            "version_change_hook fire failed (non-fatal): %s", exc
        )


def insert_sp_draft(
    conn: sqlite3.Connection,
    *,
    layer_name: str,
    content: str,
    note: Optional[str] = None,
    author: str = "user",
    parent_version_id: Optional[int] = None,
) -> Tuple[int, bool]:
    """Insert a new SP version with ``status='draft'``.

    Returns ``(version_id, existing)``. When ``existing=True``, the content
    already matched a prior version (any status) by ``content_sha256`` so
    no new row was inserted. Callers use this to surface "you wrote what
    we already have, here's the id" in the UI.
    """
    if not layer_name:
        raise ValueError("layer_name must be non-empty")
    sha = _sha256_hex(content)
    existing_row = conn.execute(
        "SELECT id FROM sp_versions WHERE layer_name=? AND content_sha256=?",
        (layer_name, sha),
    ).fetchone()
    if existing_row is not None:
        return int(existing_row["id"]), True
    vid = insert_version(
        conn,
        kind="sp",
        subkey=layer_name,
        content=content,
        status="draft",
        author=author,
        note=note,
        parent_version_id=parent_version_id,
    )
    return vid, False


def promote_sp(
    conn: sqlite3.Connection,
    *,
    version_id: int,
    source_filter: str = SOURCE_FILTER_ANY,
    rollout_pct: int = 100,
    activated_by: str = "user",
) -> None:
    """Promote an SP version to ``active`` and stamp the active_versions pointer.

    Also flips ``status='active'`` on the version row. We do *not* archive
    the previously-active version automatically because multiple active rows
    can coexist with different source_filter A/B targets. Archival remains an
    explicit caller action via
    :func:`archive_sp`.
    """
    row = conn.execute(
        "SELECT layer_name FROM sp_versions WHERE id=?", (version_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"sp_versions row not found: id={version_id}")
    layer_name = row["layer_name"]
    activate_version(
        conn,
        kind="sp",
        subkey=layer_name,
        version_id=version_id,
        source_filter=source_filter,
        rollout_pct=rollout_pct,
        activated_by=activated_by,
    )
    conn.execute(
        "UPDATE sp_versions SET status='active' WHERE id=?", (version_id,),
    )
    _maybe_fire_version_change(
        kind="sp", subkey=layer_name, source_filter=source_filter,
        version_id=version_id,
    )


def archive_sp(conn: sqlite3.Connection, *, version_id: int) -> None:
    """Mark an SP version row as ``archived``.

    Archival does NOT remove an active_versions pointer that references
    this version — that would orphan ``get_active_version()``. If the
    caller wants to switch active, they should call :func:`promote_sp`
    with another version first.
    """
    cur = conn.execute(
        "UPDATE sp_versions SET status='archived' WHERE id=?", (version_id,),
    )
    if cur.rowcount == 0:
        raise ValueError(f"sp_versions row not found: id={version_id}")


def list_sp_history(
    conn: sqlite3.Connection,
    *,
    layer_name: str,
    limit: int = 20,
) -> list:
    """Return the last *limit* SP versions for a layer, newest first.

    Each entry is a dict with id, status, author, note, created_at_ms,
    content_sha256, content (truncated for UI safety), parent_version_id.
    """
    if not layer_name:
        raise ValueError("layer_name must be non-empty")
    if limit < 1:
        raise ValueError("limit must be >= 1")
    rows = conn.execute(
        """
        SELECT id, status, author, note, created_at_ms, content_sha256,
               content, parent_version_id
        FROM sp_versions
        WHERE layer_name=?
        ORDER BY created_at_ms DESC, id DESC
        LIMIT ?
        """,
        (layer_name, limit),
    ).fetchall()
    out = []
    for r in rows:
        content = r["content"] or ""
        out.append({
            "id": int(r["id"]),
            "status": r["status"],
            "author": r["author"],
            "note": r["note"],
            "created_at_ms": int(r["created_at_ms"]),
            "content_sha256": r["content_sha256"],
            "content": content,
            "parent_version_id": (
                int(r["parent_version_id"]) if r["parent_version_id"] is not None else None
            ),
        })
    return out


def list_sp_layers(conn: sqlite3.Connection) -> list:
    """Return one row per distinct SP layer with its active version metadata.

    Layers without an active_versions pointer are still returned (they may
    exist as draft-only). Active resolution uses the '*' wildcard.
    """
    rows = conn.execute(
        """
        SELECT DISTINCT layer_name FROM sp_versions
        ORDER BY layer_name
        """
    ).fetchall()
    out = []
    for r in rows:
        layer = r["layer_name"]
        active = get_active_version(conn, kind="sp", subkey=layer, source="*")
        out.append({
            "layer_name": layer,
            "active_version_id": active["version_id"] if active else None,
            "active_author": active["author"] if active else None,
            "active_note": active.get("note") if active else None,
            "active_created_at_ms": active["created_at_ms"] if active else None,
            "version_count": int(conn.execute(
                "SELECT COUNT(*) AS c FROM sp_versions WHERE layer_name=?",
                (layer,),
            ).fetchone()["c"]),
        })
    return out


def get_sp_version(conn: sqlite3.Connection, *, version_id: int) -> Optional[Dict[str, Any]]:
    """Fetch a single sp_versions row by id. Returns None if not found."""
    row = conn.execute(
        """
        SELECT id, layer_name, content, content_sha256, parent_version_id,
               status, author, note, created_at_ms
        FROM sp_versions WHERE id=?
        """,
        (version_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "layer_name": row["layer_name"],
        "content": row["content"],
        "content_sha256": row["content_sha256"],
        "parent_version_id": (
            int(row["parent_version_id"]) if row["parent_version_id"] is not None else None
        ),
        "status": row["status"],
        "author": row["author"],
        "note": row["note"],
        "created_at_ms": int(row["created_at_ms"]),
    }


# ─────────────────────────────────────────────────────────────────────────
# Tool SP variants — mirror SP shape but composite hash + schema_json
# ─────────────────────────────────────────────────────────────────────────


def insert_tool_sp_draft(
    conn: sqlite3.Connection,
    *,
    tool_name: str,
    description: str,
    schema_json: str,
    note: Optional[str] = None,
    author: str = "user",
    parent_version_id: Optional[int] = None,
) -> Tuple[int, bool]:
    """Insert a new tool SP version with ``status='draft'``.

    Returns ``(version_id, existing)``. Composite hash covers
    description + schema_json (matching insert_version), so a no-op edit
    (same desc AND same schema) returns the existing row.
    """
    if not tool_name:
        raise ValueError("tool_name must be non-empty")
    sha = _sha256_hex(description + "\x1f" + schema_json)
    existing_row = conn.execute(
        "SELECT id FROM tool_sp_versions WHERE tool_name=? AND content_sha256=?",
        (tool_name, sha),
    ).fetchone()
    if existing_row is not None:
        return int(existing_row["id"]), True
    vid = insert_version(
        conn,
        kind="tool_sp",
        subkey=tool_name,
        content=description,
        schema_json=schema_json,
        status="draft",
        author=author,
        note=note,
        parent_version_id=parent_version_id,
    )
    return vid, False


def promote_tool_sp(
    conn: sqlite3.Connection,
    *,
    version_id: int,
    source_filter: str = SOURCE_FILTER_ANY,
    rollout_pct: int = 100,
    activated_by: str = "user",
) -> None:
    """Promote a tool SP version to active. See :func:`promote_sp`."""
    row = conn.execute(
        "SELECT tool_name FROM tool_sp_versions WHERE id=?", (version_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"tool_sp_versions row not found: id={version_id}")
    tool_name = row["tool_name"]
    activate_version(
        conn,
        kind="tool_sp",
        subkey=tool_name,
        version_id=version_id,
        source_filter=source_filter,
        rollout_pct=rollout_pct,
        activated_by=activated_by,
    )
    conn.execute(
        "UPDATE tool_sp_versions SET status='active' WHERE id=?", (version_id,),
    )
    _maybe_fire_version_change(
        kind="tool_sp", subkey=tool_name, source_filter=source_filter,
        version_id=version_id,
    )


def archive_tool_sp(conn: sqlite3.Connection, *, version_id: int) -> None:
    cur = conn.execute(
        "UPDATE tool_sp_versions SET status='archived' WHERE id=?", (version_id,),
    )
    if cur.rowcount == 0:
        raise ValueError(f"tool_sp_versions row not found: id={version_id}")


def list_tool_sp_history(
    conn: sqlite3.Connection,
    *,
    tool_name: str,
    limit: int = 20,
) -> list:
    if not tool_name:
        raise ValueError("tool_name must be non-empty")
    if limit < 1:
        raise ValueError("limit must be >= 1")
    rows = conn.execute(
        """
        SELECT id, status, author, note, created_at_ms, content_sha256,
               description, schema_json, parent_version_id
        FROM tool_sp_versions
        WHERE tool_name=?
        ORDER BY created_at_ms DESC, id DESC
        LIMIT ?
        """,
        (tool_name, limit),
    ).fetchall()
    out = []
    for r in rows:
        out.append({
            "id": int(r["id"]),
            "status": r["status"],
            "author": r["author"],
            "note": r["note"],
            "created_at_ms": int(r["created_at_ms"]),
            "content_sha256": r["content_sha256"],
            "description": r["description"] or "",
            "schema_json": r["schema_json"] or "{}",
            "parent_version_id": (
                int(r["parent_version_id"]) if r["parent_version_id"] is not None else None
            ),
        })
    return out


def list_tool_sp_tools(conn: sqlite3.Connection) -> list:
    """Return one row per distinct tool with its active version metadata."""
    rows = conn.execute(
        """
        SELECT DISTINCT tool_name FROM tool_sp_versions
        ORDER BY tool_name
        """
    ).fetchall()
    out = []
    for r in rows:
        tname = r["tool_name"]
        active = get_active_version(conn, kind="tool_sp", subkey=tname, source="*")
        out.append({
            "tool_name": tname,
            "active_version_id": active["version_id"] if active else None,
            "active_author": active["author"] if active else None,
            "active_note": active.get("note") if active else None,
            "active_created_at_ms": active["created_at_ms"] if active else None,
            "version_count": int(conn.execute(
                "SELECT COUNT(*) AS c FROM tool_sp_versions WHERE tool_name=?",
                (tname,),
            ).fetchone()["c"]),
        })
    return out


def get_tool_sp_version(conn: sqlite3.Connection, *, version_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        """
        SELECT id, tool_name, description, schema_json, content_sha256,
               parent_version_id, status, author, note, created_at_ms
        FROM tool_sp_versions WHERE id=?
        """,
        (version_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "tool_name": row["tool_name"],
        "description": row["description"],
        "schema_json": row["schema_json"],
        "content_sha256": row["content_sha256"],
        "parent_version_id": (
            int(row["parent_version_id"]) if row["parent_version_id"] is not None else None
        ),
        "status": row["status"],
        "author": row["author"],
        "note": row["note"],
        "created_at_ms": int(row["created_at_ms"]),
    }
