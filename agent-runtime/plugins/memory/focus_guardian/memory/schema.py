"""SQLite schema for the structured memory layer.

This is the *new* memory layer query target (see
ARCHITECTURE.md). It coexists with the
existing L1/L2 distilled store (../store.py) for compatibility.

The structured layer models a 7-entity graph (Person / Thread / Commitment /
Document / Event / Relation / Citation), plus an optional StateChange table,
SourceRef provenance rows that link connector-native ids to structured
entities, and SemanticRecord rows for distilled claims/preferences/project
state that do not fit the graph tables cleanly.

DB lives at ~/.focusguardian/memory/db/memory.sqlite (override via
FG_DATA_ROOT). Creation is idempotent — every initialize() runs
`CREATE TABLE IF NOT EXISTS` for every table and `CREATE INDEX IF NOT
EXISTS` for every index, so re-opening the same DB never fails or
corrupts existing rows.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import List

# Bumped whenever the on-disk schema shape changes incompatibly. Ingest
# callers should refuse to write at a higher version than they understand;
# readers should remain permissive.
SCHEMA_VERSION = 4


def get_default_db_path() -> Path:
    """Return the default DB path, honoring FG_DATA_ROOT.

    Default: ~/.focusguardian/memory/db/memory.sqlite
    Env var FG_DATA_ROOT overrides ~/.focusguardian (the parent); the DB
    always lives at <root>/memory/db/memory.sqlite under it.
    """
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        root = Path(explicit).expanduser()
    else:
        root = Path.home() / ".focusguardian"
    return root / "memory" / "db" / "memory.sqlite"


# ============================================================
# Schema
# ============================================================
#
# Ten tables (people / threads / commitments / documents / events /
# relations / state_changes / citations / source_refs / semantic_records)
# + indexes. Each table
# has a TEXT primary key (we issue uuid4-derived IDs at the model
# layer), unix-ms timestamps, and JSON blobs in TEXT columns for the
# multi-valued fields that don't justify their own normalized table
# at this stage. We can always normalize later — the query API hides
# the storage shape from callers.
#
# Wire the schema to the data model in models.py: every column here
# has a typed counterpart there, and from_row()/to_dict() are the only
# layer that knows the column ↔ field mapping.

SCHEMA_STATEMENTS: List[str] = [
    # ----- people -----
    """
    CREATE TABLE IF NOT EXISTS people (
      id                  TEXT PRIMARY KEY,
      display_name        TEXT NOT NULL,
      emails              TEXT,
      feishu_open_ids     TEXT,
      notion_ids          TEXT,
      slack_ids           TEXT,
      google_ids          TEXT,
      last_seen_at        INTEGER,
      importance_score    REAL DEFAULT 0.0,
      meta                TEXT
    )
    """,
    # ----- threads -----
    """
    CREATE TABLE IF NOT EXISTS threads (
      id                  TEXT PRIMARY KEY,
      source              TEXT NOT NULL,
      source_thread_id    TEXT,
      title               TEXT,
      participants        TEXT,
      last_activity_at    INTEGER,
      created_at          INTEGER,
      meta                TEXT
    )
    """,
    # ----- commitments -----
    """
    CREATE TABLE IF NOT EXISTS commitments (
      id                  TEXT PRIMARY KEY,
      text                TEXT NOT NULL,
      owner_person_id     TEXT,
      partner_person_ids  TEXT,
      source_thread_id    TEXT,
      source_event_id     TEXT,
      status              TEXT,
      due_at              INTEGER,
      created_at          INTEGER,
      resolved_at         INTEGER,
      importance_score    REAL DEFAULT 0.0,
      meta                TEXT
    )
    """,
    # ----- documents -----
    """
    CREATE TABLE IF NOT EXISTS documents (
      id                  TEXT PRIMARY KEY,
      source              TEXT NOT NULL,
      source_doc_id       TEXT,
      title               TEXT,
      url                 TEXT,
      owner_person_id     TEXT,
      last_modified_at    INTEGER,
      meta                TEXT
    )
    """,
    # ----- events -----
    """
    CREATE TABLE IF NOT EXISTS events (
      id                   TEXT PRIMARY KEY,
      source               TEXT NOT NULL,
      event_type           TEXT NOT NULL,
      payload              TEXT,
      related_person_ids   TEXT,
      related_thread_id    TEXT,
      occurred_at          INTEGER NOT NULL,
      ingested_at          INTEGER NOT NULL,
      importance_score     REAL DEFAULT 0.0,
      meta                 TEXT
    )
    """,
    # ----- relations -----
    """
    CREATE TABLE IF NOT EXISTS relations (
      id                  TEXT PRIMARY KEY,
      source_entity_type  TEXT NOT NULL,
      source_entity_id    TEXT NOT NULL,
      target_entity_type  TEXT NOT NULL,
      target_entity_id    TEXT NOT NULL,
      relation_type       TEXT NOT NULL,
      strength            REAL DEFAULT 1.0,
      established_at      INTEGER,
      meta                TEXT
    )
    """,
    # ----- state_changes -----
    """
    CREATE TABLE IF NOT EXISTS state_changes (
      id                  TEXT PRIMARY KEY,
      entity_type         TEXT NOT NULL,
      entity_id           TEXT NOT NULL,
      field               TEXT NOT NULL,
      old_value           TEXT,
      new_value           TEXT,
      detected_at         INTEGER NOT NULL,
      source_event_id     TEXT,
      meta                TEXT
    )
    """,
    # ----- citations (provenance: which events back which claims) -----
    """
    CREATE TABLE IF NOT EXISTS citations (
      id                    TEXT PRIMARY KEY,
      citing_entity_type    TEXT NOT NULL,
      citing_entity_id      TEXT NOT NULL,
      cited_event_id        TEXT NOT NULL,
      citation_strength     REAL DEFAULT 1.0,
      meta                  TEXT
    )
    """,
# ----- source_refs (connector provenance: native object -> L2 entity) -----
    """
    CREATE TABLE IF NOT EXISTS source_refs (
      id                  TEXT PRIMARY KEY,
      source              TEXT NOT NULL,
      domain              TEXT NOT NULL,
      native_id           TEXT,
      entity_type         TEXT NOT NULL,
      entity_id           TEXT NOT NULL,
      url                 TEXT,
      raw_path            TEXT,
      observed_at         INTEGER,
      meta                TEXT
    )
    """,
    # ----- semantic_records (distilled claims/preferences/project state) -----
    """
    CREATE TABLE IF NOT EXISTS semantic_records (
      id                  TEXT PRIMARY KEY,
      record_type         TEXT NOT NULL,
      title               TEXT,
      body                TEXT NOT NULL,
      source              TEXT NOT NULL,
      writer_type         TEXT NOT NULL,
      confidence          REAL DEFAULT 0.0,
      status              TEXT DEFAULT 'active',
      subject_type        TEXT,
      subject_id          TEXT,
      source_ref_id       TEXT,
      source_session_id   TEXT,
      source_message_id   TEXT,
      raw_path            TEXT,
      observed_at         INTEGER,
      created_at          INTEGER NOT NULL,
      updated_at          INTEGER NOT NULL,
      meta                TEXT
    )
    """,
    # ----- surface_events (agent-declared user attention surface) -----
    """
    CREATE TABLE IF NOT EXISTS surface_events (
      id                  TEXT PRIMARY KEY,
      surface_kind        TEXT NOT NULL,
      title               TEXT NOT NULL,
      body                TEXT,
      source              TEXT NOT NULL,
      source_kind         TEXT NOT NULL,
      source_ref          TEXT,
      event_type          TEXT,
      session_id          TEXT,
      status              TEXT DEFAULT 'active',
      priority            TEXT,
      due_at              INTEGER,
      confidence          REAL DEFAULT 0.0,
      evidence            TEXT,
      agent_can_do        TEXT,
      created_at          INTEGER NOT NULL,
      updated_at          INTEGER NOT NULL,
      expires_at          INTEGER,
      debug_meta          TEXT
    )
    """,
]


INDEX_STATEMENTS: List[str] = [
    # Events query patterns: by source+time, by time alone
    "CREATE INDEX IF NOT EXISTS idx_events_source_occurred "
    "ON events(source, occurred_at)",
    "CREATE INDEX IF NOT EXISTS idx_events_occurred "
    "ON events(occurred_at)",
    # Commitments: status+due (most common: open + due-soon scan)
    "CREATE INDEX IF NOT EXISTS idx_commitments_status_due "
    "ON commitments(status, due_at)",
    # Commitments by owner
    "CREATE INDEX IF NOT EXISTS idx_commitments_owner "
    "ON commitments(owner_person_id)",
    # Threads: per-source most-recent
    "CREATE INDEX IF NOT EXISTS idx_threads_source_activity "
    "ON threads(source, last_activity_at)",
    # People: most-recently-seen
    "CREATE INDEX IF NOT EXISTS idx_people_lastseen "
    "ON people(last_seen_at)",
    # State changes: timeline for a specific entity
    "CREATE INDEX IF NOT EXISTS idx_state_changes_entity_detected "
    "ON state_changes(entity_type, entity_id, detected_at)",
    # Source refs: connector-native lookup and reverse entity lookup.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_source_refs_source_domain_native "
    "ON source_refs(source, domain, native_id)",
    "CREATE INDEX IF NOT EXISTS idx_source_refs_entity "
    "ON source_refs(entity_type, entity_id)",
    "CREATE INDEX IF NOT EXISTS idx_semantic_records_type_status "
    "ON semantic_records(record_type, status)",
    "CREATE INDEX IF NOT EXISTS idx_semantic_records_source_observed "
    "ON semantic_records(source, observed_at)",
    "CREATE INDEX IF NOT EXISTS idx_semantic_records_subject "
    "ON semantic_records(subject_type, subject_id)",
    "CREATE INDEX IF NOT EXISTS idx_surface_events_surface_status_created "
    "ON surface_events(surface_kind, status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_surface_events_source_kind_created "
    "ON surface_events(source_kind, created_at)",
]


def initialize_schema(conn: sqlite3.Connection) -> None:
    """Create all tables + indexes idempotently.

    Safe to call repeatedly on the same connection / DB. Commits on
    success. Caller owns the connection.
    """
    cur = conn.cursor()
    for stmt in SCHEMA_STATEMENTS:
        cur.execute(stmt)
    for stmt in INDEX_STATEMENTS:
        cur.execute(stmt)
    conn.commit()


# Spec-friendly alias: ARCHITECTURE.md
# references `ensure_schema(conn)`. Same function, kinder name.
def ensure_schema(conn: sqlite3.Connection) -> None:
    initialize_schema(conn)


# Public list of table names in creation order. Tests use it to assert
# presence and migration code can use it to walk the schema.
TABLE_NAMES: List[str] = [
    "people",
    "threads",
    "commitments",
    "documents",
    "events",
    "relations",
    "state_changes",
    "citations",
    "source_refs",
    "semantic_records",
    "surface_events",
]

INDEX_NAMES: List[str] = [
    "idx_events_source_occurred",
    "idx_events_occurred",
    "idx_commitments_status_due",
    "idx_commitments_owner",
    "idx_threads_source_activity",
    "idx_people_lastseen",
    "idx_state_changes_entity_detected",
    "idx_source_refs_source_domain_native",
    "idx_source_refs_entity",
    "idx_semantic_records_type_status",
    "idx_semantic_records_source_observed",
    "idx_semantic_records_subject",
    "idx_surface_events_surface_status_created",
    "idx_surface_events_source_kind_created",
]
