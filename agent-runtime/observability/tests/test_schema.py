"""Schema integrity tests for the trace platform.

Goals:

* Every table named in `ARCHITECTURE.md` exists after
  ``init_storage`` runs (8 core tables + 2 join/meta tables).
* Every documented index is created.
* ``init_storage`` is idempotent — running twice does not error or
  duplicate rows.
* The schema-version meta row is written and matches
  ``TRACE_SCHEMA_VERSION``.
* Foreign-key enforcement is on.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from observability.storage import (
    SCHEMA_FILE,
    TRACE_SCHEMA_VERSION,
    init_storage,
)


# Canonical table order, including the supporting tables in the same file.
EXPECTED_TABLES = [
    "trace_sessions",
    "trace_session_tool_sp_versions",
    "trace_events_meta",
    "sp_versions",
    "tool_sp_versions",
    "memory_snapshots",
    "trigger_rule_sets",
    "active_versions",
    "notification_events",
    "trace_schema_meta",
]

EXPECTED_INDEXES = [
    "idx_trace_sessions_started",
    "idx_trace_sessions_source",
    "idx_trace_sessions_outcome",
    "idx_trace_sessions_parent",
    "idx_trace_events_session_ts",
    "idx_trace_events_type",
    "idx_trace_events_tool",
    "idx_sp_versions_layer",
    "idx_sp_versions_sha",
    "idx_tool_sp_versions_name",
    "idx_tool_sp_versions_sha",
    "idx_notification_ts",
]


def _list_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    return [r["name"] for r in rows]


def _list_indexes(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name"
    ).fetchall()
    return [r["name"] for r in rows]


def test_schema_file_exists_and_nonempty():
    """The schema.sql sidecar must exist next to storage.py."""
    assert SCHEMA_FILE.exists(), f"schema file missing: {SCHEMA_FILE}"
    text = SCHEMA_FILE.read_text(encoding="utf-8")
    assert len(text) > 200, "schema file looks too small to be real"
    # Sanity: every expected table is referenced in the SQL text.
    for table in EXPECTED_TABLES:
        assert f"CREATE TABLE IF NOT EXISTS {table}" in text, (
            f"schema.sql missing CREATE for {table}"
        )


def test_init_storage_creates_all_tables(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        tables = set(_list_tables(conn))
        for expected in EXPECTED_TABLES:
            assert expected in tables, f"missing table: {expected}"
    finally:
        conn.close()


def test_init_storage_creates_all_indexes(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        indexes = set(_list_indexes(conn))
        for expected in EXPECTED_INDEXES:
            assert expected in indexes, f"missing index: {expected}"
    finally:
        conn.close()


def test_init_storage_idempotent(tmp_path: Path):
    """Running init twice on the same dir must not raise or duplicate tables."""
    c1 = init_storage(tmp_path)
    tables_first = sorted(_list_tables(c1))
    c1.close()

    c2 = init_storage(tmp_path)
    try:
        tables_second = sorted(_list_tables(c2))
        assert tables_first == tables_second
        # And a third time to be thorough.
        # We reopen via the same path; pre-existing rows must persist.
        # Insert a sentinel and confirm it survives the next init.
        c2.execute(
            "INSERT INTO sp_versions(layer_name, content, content_sha256, "
            "status, author, created_at_ms) VALUES(?, ?, ?, ?, ?, ?)",
            ("idemp", "x", "sha-idemp", "draft", "user", 1),
        )
    finally:
        c2.close()

    c3 = init_storage(tmp_path)
    try:
        row = c3.execute(
            "SELECT content FROM sp_versions WHERE layer_name=?", ("idemp",)
        ).fetchone()
        assert row is not None, "row from first session disappeared after re-init"
        assert row["content"] == "x"
    finally:
        c3.close()


def test_schema_version_meta_row(tmp_path: Path):
    """``trace_schema_meta`` must hold the current schema version."""
    conn = init_storage(tmp_path)
    try:
        row = conn.execute(
            "SELECT value FROM trace_schema_meta WHERE key='version'"
        ).fetchone()
        assert row is not None, "trace_schema_meta has no 'version' key"
        assert int(row["value"]) == TRACE_SCHEMA_VERSION
    finally:
        conn.close()


def test_schema_version_constant_is_positive():
    """Catch a future refactor that accidentally zeros the constant."""
    assert isinstance(TRACE_SCHEMA_VERSION, int)
    assert TRACE_SCHEMA_VERSION >= 1


def test_foreign_keys_enforced(tmp_path: Path):
    """``init_storage`` must turn on FK enforcement."""
    conn = init_storage(tmp_path)
    try:
        cur = conn.execute("PRAGMA foreign_keys")
        val = cur.fetchone()[0]
        assert val == 1, "foreign_keys pragma not enabled by init_storage"
    finally:
        conn.close()


def test_active_versions_primary_key_composite(tmp_path: Path):
    """``active_versions`` is keyed on (kind, subkey, source_filter)."""
    conn = init_storage(tmp_path)
    try:
        rows = conn.execute(
            "PRAGMA table_info(active_versions)"
        ).fetchall()
        pk_cols = sorted([r["name"] for r in rows if r["pk"] > 0])
        assert pk_cols == sorted(["kind", "subkey", "source_filter"]), pk_cols
    finally:
        conn.close()


def test_db_path_override(tmp_path: Path):
    """Caller can place the SQLite file outside the data root."""
    custom = tmp_path / "subdir" / "custom.db"
    conn = init_storage(tmp_path, db_path=custom)
    try:
        assert custom.exists(), "custom db path was not created"
        # And the schema landed there.
        tables = _list_tables(conn)
        assert "trace_sessions" in tables
    finally:
        conn.close()
