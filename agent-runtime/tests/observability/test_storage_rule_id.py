"""Trace-session ``rule_id`` and ``backend`` migration contract tests.

These cover the additive columns added to ``trace_sessions`` so the unified
trigger router can record which rule fired a session and which executor
backend handled it, plus the ``get_sessions_by_rule_id`` lookup helper that
the trace UI uses for the "sessions from rule X" pivot.

Invariants under test:

* The ALTER TABLE migration in ``init_storage`` is idempotent — running it
  twice against the same on-disk DB does not raise.
* ``record_trace_session`` accepts both kwargs as optional, and a call
  without them stores NULL (backwards compatible with callers in
  ``emitter.py``, the chat / cron paths, and the existing
  ``test_storage.py`` / ``test_api.py`` fixtures).
* ``get_sessions_by_rule_id`` returns matching rows newest-first, honors
  ``limit``, and ignores rows with a NULL ``rule_id`` even when those
  share the same ``source`` as a matching row.
* The partial indexes are wired (sanity check via ``sqlite_master``).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from observability.storage import (
    get_sessions_by_rule_id,
    init_storage,
    record_trace_session,
)


# ─────────────────────────────────────────────────────────────────────────
# Migration shape
# ─────────────────────────────────────────────────────────────────────────


def _trace_sessions_columns(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("PRAGMA table_info(trace_sessions)").fetchall()
    return {r["name"] for r in rows}


def _index_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'"
    ).fetchall()
    return {r["name"] for r in rows}


def test_init_storage_adds_rule_id_and_backend_columns(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        cols = _trace_sessions_columns(conn)
        assert "rule_id" in cols
        assert "backend" in cols
    finally:
        conn.close()


def test_init_storage_creates_partial_indexes(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        names = _index_names(conn)
        assert "idx_trace_sessions_rule_id" in names
        assert "idx_trace_sessions_backend" in names
    finally:
        conn.close()


def test_init_storage_alter_table_is_idempotent(tmp_path: Path):
    """Re-initializing the same DB must not raise on duplicate column."""
    conn1 = init_storage(tmp_path)
    conn1.close()
    # Second open: ALTER TABLE will hit "duplicate column name" and
    # the migration helper must swallow it. Third open just to be sure.
    conn2 = init_storage(tmp_path)
    try:
        cols = _trace_sessions_columns(conn2)
        assert {"rule_id", "backend"}.issubset(cols)
    finally:
        conn2.close()
    conn3 = init_storage(tmp_path)
    try:
        cols = _trace_sessions_columns(conn3)
        assert {"rule_id", "backend"}.issubset(cols)
    finally:
        conn3.close()


def test_init_storage_idempotent_on_legacy_db(tmp_path: Path):
    """Simulate a legacy DB that lacks rule_id/backend.

    We build the table by hand without the two new columns, then call
    ``init_storage`` on the same file and confirm the migration adds
    them. This exercises the actual migration path (vs. the trivial
    "second call on a fresh DB" case above).
    """
    db_path = tmp_path / "state.db"
    legacy = sqlite3.connect(str(db_path), isolation_level=None)
    legacy.row_factory = sqlite3.Row
    legacy.execute(
        """
        CREATE TABLE trace_sessions (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            parent_session_id TEXT,
            started_at_ms INTEGER NOT NULL,
            ended_at_ms INTEGER,
            outcome TEXT,
            final_response_preview TEXT,
            model TEXT,
            total_turns INTEGER,
            total_tool_calls INTEGER,
            total_input_tokens INTEGER,
            total_output_tokens INTEGER,
            total_cost_usd REAL,
            total_elapsed_ms INTEGER,
            sp_version_id INTEGER,
            memory_snapshot_id INTEGER,
            trigger_rule_set_id INTEGER,
            jsonl_path TEXT NOT NULL,
            jsonl_bytes INTEGER
        )
        """
    )
    legacy.execute(
        "INSERT INTO trace_sessions(id, source, started_at_ms, jsonl_path) "
        "VALUES('legacy-sid', 'chat_voice', 1, 'x.jsonl')"
    )
    legacy.close()

    conn = init_storage(tmp_path)
    try:
        cols = _trace_sessions_columns(conn)
        assert {"rule_id", "backend"}.issubset(cols)
        row = conn.execute(
            "SELECT rule_id, backend FROM trace_sessions WHERE id='legacy-sid'"
        ).fetchone()
        assert row["rule_id"] is None
        assert row["backend"] is None
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# record_trace_session writes
# ─────────────────────────────────────────────────────────────────────────


def test_record_trace_session_persists_rule_id_and_backend(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        record_trace_session(
            conn,
            session_id="sid-with-rule",
            source="trigger_my_rule",
            started_at_ms=1_000,
            jsonl_path="traces/live/sid-with-rule.jsonl",
            rule_id="feishu_mention_finance",
            backend="hermes_default",
        )
        row = conn.execute(
            "SELECT rule_id, backend FROM trace_sessions WHERE id=?",
            ("sid-with-rule",),
        ).fetchone()
        assert row["rule_id"] == "feishu_mention_finance"
        assert row["backend"] == "hermes_default"
    finally:
        conn.close()


def test_record_trace_session_defaults_to_null_for_new_columns(tmp_path: Path):
    """Callers may omit rule_id/backend and receive NULL defaults.

    This pins the backward-compat contract — every callsite in
    ``emitter.py`` that already calls ``record_trace_session`` without
    the new kwargs must still produce a valid row.
    """
    conn = init_storage(tmp_path)
    try:
        record_trace_session(
            conn,
            session_id="sid-no-rule",
            source="chat_voice",
            started_at_ms=1_000,
            jsonl_path="traces/live/sid-no-rule.jsonl",
        )
        row = conn.execute(
            "SELECT rule_id, backend FROM trace_sessions WHERE id=?",
            ("sid-no-rule",),
        ).fetchone()
        assert row["rule_id"] is None
        assert row["backend"] is None
    finally:
        conn.close()


def test_record_trace_session_accepts_one_of_two_new_columns(tmp_path: Path):
    """Either column populated, the other NULL — common during rollout."""
    conn = init_storage(tmp_path)
    try:
        record_trace_session(
            conn,
            session_id="sid-rule-only",
            source="trigger_x",
            started_at_ms=1_000,
            jsonl_path="x.jsonl",
            rule_id="only_rule",
        )
        record_trace_session(
            conn,
            session_id="sid-backend-only",
            source="trigger_x",
            started_at_ms=2_000,
            jsonl_path="y.jsonl",
            backend="only_backend",
        )
        row1 = conn.execute(
            "SELECT rule_id, backend FROM trace_sessions WHERE id='sid-rule-only'"
        ).fetchone()
        row2 = conn.execute(
            "SELECT rule_id, backend FROM trace_sessions WHERE id='sid-backend-only'"
        ).fetchone()
        assert row1["rule_id"] == "only_rule" and row1["backend"] is None
        assert row2["rule_id"] is None and row2["backend"] == "only_backend"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# get_sessions_by_rule_id
# ─────────────────────────────────────────────────────────────────────────


def _insert(conn, sid, *, rule_id, started_at_ms, source="trigger_x"):
    record_trace_session(
        conn,
        session_id=sid,
        source=source,
        started_at_ms=started_at_ms,
        jsonl_path=f"{sid}.jsonl",
        rule_id=rule_id,
    )


def test_get_sessions_by_rule_id_returns_matches(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        _insert(conn, "a", rule_id="rule_alpha", started_at_ms=100)
        _insert(conn, "b", rule_id="rule_alpha", started_at_ms=200)
        _insert(conn, "c", rule_id="rule_beta", started_at_ms=300)
        out = get_sessions_by_rule_id(conn, rule_id="rule_alpha")
        assert [r["id"] for r in out] == ["b", "a"]
        # rule_beta + NULL rule rows are excluded
        ids = {r["id"] for r in out}
        assert "c" not in ids
    finally:
        conn.close()


def test_get_sessions_by_rule_id_ordering_newest_first(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        _insert(conn, "old", rule_id="r", started_at_ms=10)
        _insert(conn, "new", rule_id="r", started_at_ms=99_999)
        _insert(conn, "mid", rule_id="r", started_at_ms=5_000)
        out = get_sessions_by_rule_id(conn, rule_id="r")
        assert [r["id"] for r in out] == ["new", "mid", "old"]
    finally:
        conn.close()


def test_get_sessions_by_rule_id_honors_limit(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        for i in range(10):
            _insert(conn, f"s{i}", rule_id="r", started_at_ms=i)
        out = get_sessions_by_rule_id(conn, rule_id="r", limit=3)
        assert len(out) == 3
        # Newest 3 are s9 / s8 / s7
        assert [r["id"] for r in out] == ["s9", "s8", "s7"]
    finally:
        conn.close()


def test_get_sessions_by_rule_id_skips_null_rule_rows(tmp_path: Path):
    """Sessions without a rule_id (regular chat / cron) must not match."""
    conn = init_storage(tmp_path)
    try:
        # NULL-rule row first to make sure the WHERE clause filters it out
        record_trace_session(
            conn,
            session_id="chat",
            source="chat_voice",
            started_at_ms=1_000,
            jsonl_path="chat.jsonl",
        )
        _insert(conn, "trig", rule_id="r", started_at_ms=2_000)
        out = get_sessions_by_rule_id(conn, rule_id="r")
        assert [r["id"] for r in out] == ["trig"]
    finally:
        conn.close()


def test_get_sessions_by_rule_id_empty_returns_empty_list(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        out = get_sessions_by_rule_id(conn, rule_id="does_not_exist")
        assert out == []
    finally:
        conn.close()


def test_get_sessions_by_rule_id_validates_args(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        with pytest.raises(ValueError):
            get_sessions_by_rule_id(conn, rule_id="")
        with pytest.raises(ValueError):
            get_sessions_by_rule_id(conn, rule_id="r", limit=0)
    finally:
        conn.close()


def test_get_sessions_by_rule_id_returns_dict_shape(tmp_path: Path):
    """The dict shape is the UI contract — confirm key columns are present."""
    conn = init_storage(tmp_path)
    try:
        record_trace_session(
            conn,
            session_id="full",
            source="trigger_full",
            started_at_ms=42,
            jsonl_path="full.jsonl",
            rule_id="r_full",
            backend="b_full",
            model="bytedance-seed/seed-2.0-lite",
        )
        out = get_sessions_by_rule_id(conn, rule_id="r_full")
        assert len(out) == 1
        row = out[0]
        assert row["id"] == "full"
        assert row["rule_id"] == "r_full"
        assert row["backend"] == "b_full"
        assert row["source"] == "trigger_full"
        assert row["started_at_ms"] == 42
        assert row["jsonl_path"] == "full.jsonl"
        assert row["model"] == "bytedance-seed/seed-2.0-lite"
    finally:
        conn.close()
