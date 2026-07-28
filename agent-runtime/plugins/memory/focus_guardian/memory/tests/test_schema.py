"""L2 schema tests — DDL + indexes + idempotency.

These are the lowest level — they bypass MemoryStore and exercise
`ensure_schema()` / `initialize_schema()` on a raw sqlite3 connection.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from plugins.memory.focus_guardian.memory import schema as schema_mod
from plugins.memory.focus_guardian.memory.schema import (
    INDEX_NAMES,
    SCHEMA_VERSION,
    TABLE_NAMES,
    ensure_schema,
    get_default_db_path,
    initialize_schema,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _open(tmp_path: Path) -> sqlite3.Connection:
    db = tmp_path / "memory.sqlite"
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    return conn


def _existing_tables(conn: sqlite3.Connection) -> set:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    return {r["name"] for r in rows}


def _existing_indexes(conn: sqlite3.Connection, table: str) -> set:
    rows = conn.execute(f"PRAGMA index_list({table})").fetchall()
    # PRAGMA index_list returns auto-generated indexes too (primary keys).
    # We only count explicit named ones.
    return {r[1] for r in rows if not r[1].startswith("sqlite_autoindex_")}


# ---------------------------------------------------------------------------
# tests
# ---------------------------------------------------------------------------

class TestSchemaCreation:

    def test_ensure_schema_creates_all_tables(self, tmp_path):
        conn = _open(tmp_path)
        ensure_schema(conn)
        present = _existing_tables(conn)
        for table in TABLE_NAMES:
            assert table in present, f"missing table: {table}"
        assert "source_refs" in present
        assert "semantic_records" in present
        assert "surface_events" in present
        assert len(TABLE_NAMES) == 11

    def test_all_explicit_indexes_created(self, tmp_path):
        conn = _open(tmp_path)
        ensure_schema(conn)
        # Walk the per-table index list and collect every named one.
        all_named: set = set()
        for table in TABLE_NAMES:
            all_named.update(_existing_indexes(conn, table))
        for idx in INDEX_NAMES:
            assert idx in all_named, f"missing index: {idx}"
        assert "idx_source_refs_source_domain_native" in all_named
        assert "idx_source_refs_entity" in all_named
        assert "idx_semantic_records_type_status" in all_named
        assert "idx_semantic_records_source_observed" in all_named
        assert "idx_semantic_records_subject" in all_named
        assert "idx_surface_events_surface_status_created" in all_named
        assert "idx_surface_events_source_kind_created" in all_named
        assert len(INDEX_NAMES) == 14

    def test_ensure_schema_alias_matches_initialize_schema(self, tmp_path):
        # ensure_schema is just a kinder name for initialize_schema —
        # both should produce identical schemas.
        (tmp_path / "a").mkdir()
        conn_a = sqlite3.connect(str(tmp_path / "a" / "db.sqlite"))
        conn_a.row_factory = sqlite3.Row
        initialize_schema(conn_a)
        (tmp_path / "b").mkdir()
        conn_b = sqlite3.connect(str(tmp_path / "b" / "db.sqlite"))
        conn_b.row_factory = sqlite3.Row
        ensure_schema(conn_b)

        # Same table set
        assert _existing_tables(conn_a) == _existing_tables(conn_b)
        # Same per-table index sets
        for table in TABLE_NAMES:
            assert _existing_indexes(conn_a, table) == _existing_indexes(
                conn_b, table
            ), f"index mismatch on {table}"


class TestSchemaIdempotency:

    def test_running_ensure_schema_twice_is_safe(self, tmp_path):
        conn = _open(tmp_path)
        ensure_schema(conn)
        # Insert a row so we can verify the second call doesn't wipe data.
        conn.execute(
            "INSERT INTO people (id, display_name) VALUES (?, ?)",
            ("per_test", "alice"),
        )
        conn.commit()
        # Second invocation must NOT raise and must NOT drop the row.
        ensure_schema(conn)
        row = conn.execute(
            "SELECT display_name FROM people WHERE id = ?", ("per_test",)
        ).fetchone()
        assert row is not None
        assert row["display_name"] == "alice"

    def test_three_consecutive_initializations_idempotent(self, tmp_path):
        conn = _open(tmp_path)
        for _ in range(3):
            ensure_schema(conn)
        # Tables and indexes still all there.
        present = _existing_tables(conn)
        for table in TABLE_NAMES:
            assert table in present


class TestSchemaVersion:

    def test_schema_version_constant_present_and_int(self):
        assert isinstance(SCHEMA_VERSION, int)
        assert SCHEMA_VERSION >= 1

    def test_schema_version_current(self):
        # Any future bump must update tests + ingestors. Locking this
        # value for the current release reminds future authors to add
        # a migration test alongside the bump.
        assert SCHEMA_VERSION == 4


class TestDefaultPath:

    def test_get_default_db_path_honors_fg_data_root(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path / "fg"))
        p = get_default_db_path()
        assert p == tmp_path / "fg" / "memory" / "db" / "memory.sqlite"

    def test_get_default_db_path_falls_back_to_home(self, monkeypatch):
        monkeypatch.delenv("FG_DATA_ROOT", raising=False)
        p = get_default_db_path()
        # Should be under the real $HOME/.focusguardian — don't assert
        # the absolute path (CI / dev machines differ), but assert
        # structure.
        assert p.name == "memory.sqlite"
        assert p.parent.name == "db"
        assert p.parent.parent.name == "memory"
        assert p.parent.parent.parent.name == ".focusguardian"
