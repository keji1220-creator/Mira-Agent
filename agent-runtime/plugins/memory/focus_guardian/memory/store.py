"""MemoryStore: low-level CRUD over the L2 SQLite schema.

This is the write-side and per-id read-side of the memory layer. The
high-level filter queries (query_commitments / query_people / etc) live
in query.py — they share a single MemoryStore instance internally.

Design notes:
  - One connection per MemoryStore instance, opened lazily on first use.
    Tests and short-lived callers must call `close()`; long-lived consumers
    (the daemon) keep one open for the process lifetime.
  - `row_factory = sqlite3.Row` everywhere so models.*.from_row() can index
    columns by name.
  - WAL mode + busy_timeout=5s — multiple ingesters (mac-app screen ingest,
    feishu listener, B3 cron skills) can write without blocking each other.
  - upsert_person merges JSON-array fields across calls so that a feishu
    ingester adding `feishu_open_ids=["ou_alice"]` and a slack ingester
    adding `slack_ids=["U123"]` to the same canonical `id` end up with both
    populated. Cross-source identity resolution is outside this store's
    responsibility; callers provide the canonical id.
"""
from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional, Set

from .models import (
    Citation,
    Commitment,
    Document,
    Event,
    Person,
    Relation,
    SemanticRecord,
    SourceRef,
    StateChange,
    SurfaceEvent,
    Thread,
)
from .schema import get_default_db_path, initialize_schema

logger = logging.getLogger(__name__)


class MemoryStore:
    """Single-process handle on the L2 memory SQLite DB."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path: Path = db_path if db_path is not None else get_default_db_path()
        # Ensure parent directory exists — first run may have an empty
        # ~/.focusguardian/memory tree.
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[sqlite3.Connection] = None
        # Eagerly open + initialize so first use surfaces filesystem /
        # permission issues at construction time rather than mid-query.
        self._ensure_open()

    # ----- connection lifecycle -----

    def _ensure_open(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            # WAL keeps readers and writers from blocking each other; the
            # FG daemon has multiple ingesters writing concurrently.
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError as e:
                # Falling back to default journal mode is fine — WAL is an
                # optimization, not a correctness requirement.
                logger.warning("WAL pragma failed (%s); using default journal", e)
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=OFF")  # we don't enforce FKs yet
            initialize_schema(conn)
            self._conn = conn
        return self._conn

    @contextmanager
    def _cursor(self) -> Iterator[sqlite3.Cursor]:
        conn = self._ensure_open()
        cur = conn.cursor()
        try:
            yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                logger.exception("MemoryStore.close: failed to close conn")
            finally:
                self._conn = None

    # ----- people -----

    def upsert_person(self, person: Person) -> str:
        """Upsert by `id`. JSON-array fields (emails / *_ids) are union-merged
        with whatever existed, so cross-source ingest of the same canonical
        person accumulates source identifiers across calls. Scalars (display
        name, last_seen_at, importance_score, meta) take the incoming value
        when truthy / non-None; otherwise keep the existing.
        """
        with self._cursor() as cur:
            existing = cur.execute(
                "SELECT * FROM people WHERE id = ?", (person.id,)
            ).fetchone()
            if existing is None:
                cur.execute(
                    """
                    INSERT INTO people
                      (id, display_name, emails, feishu_open_ids, notion_ids,
                       slack_ids, google_ids, last_seen_at, importance_score, meta)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    person.to_db_tuple(),
                )
                return person.id

            cur_person = Person.from_row(existing)
            merged = Person(
                id=person.id,
                display_name=person.display_name or cur_person.display_name,
                emails=_merge_lists(cur_person.emails, person.emails),
                feishu_open_ids=_merge_lists(
                    cur_person.feishu_open_ids, person.feishu_open_ids
                ),
                notion_ids=_merge_lists(cur_person.notion_ids, person.notion_ids),
                slack_ids=_merge_lists(cur_person.slack_ids, person.slack_ids),
                google_ids=_merge_lists(cur_person.google_ids, person.google_ids),
                last_seen_at=_max_or_none(
                    cur_person.last_seen_at, person.last_seen_at
                ),
                importance_score=max(
                    cur_person.importance_score, person.importance_score
                ),
                meta={**cur_person.meta, **person.meta},
            )
            cur.execute(
                """
                UPDATE people SET
                  display_name = ?,
                  emails = ?,
                  feishu_open_ids = ?,
                  notion_ids = ?,
                  slack_ids = ?,
                  google_ids = ?,
                  last_seen_at = ?,
                  importance_score = ?,
                  meta = ?
                WHERE id = ?
                """,
                merged.to_db_tuple()[1:] + (merged.id,),
            )
            return merged.id

    def get_person(self, person_id: str) -> Optional[Person]:
        cur = self._ensure_open().cursor()
        row = cur.execute(
            "SELECT * FROM people WHERE id = ?", (person_id,)
        ).fetchone()
        cur.close()
        return Person.from_row(row) if row else None

    # ----- threads -----

    def upsert_thread(self, thread: Thread) -> str:
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT 1 FROM threads WHERE id = ?", (thread.id,)
            ).fetchone()
            if row is None:
                cur.execute(
                    """
                    INSERT INTO threads
                      (id, source, source_thread_id, title, participants,
                       last_activity_at, created_at, meta)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    thread.to_db_tuple(),
                )
            else:
                cur.execute(
                    """
                    UPDATE threads SET
                      source = ?, source_thread_id = ?, title = ?,
                      participants = ?, last_activity_at = ?, created_at = ?,
                      meta = ?
                    WHERE id = ?
                    """,
                    thread.to_db_tuple()[1:] + (thread.id,),
                )
            return thread.id

    def get_thread(self, thread_id: str) -> Optional[Thread]:
        cur = self._ensure_open().cursor()
        row = cur.execute(
            "SELECT * FROM threads WHERE id = ?", (thread_id,)
        ).fetchone()
        cur.close()
        return Thread.from_row(row) if row else None

    # ----- commitments -----

    def insert_commitment(self, commitment: Commitment) -> str:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO commitments
                  (id, text, owner_person_id, partner_person_ids,
                   source_thread_id, source_event_id, status, due_at,
                   created_at, resolved_at, importance_score, meta)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                commitment.to_db_tuple(),
            )
            return commitment.id

    def update_commitment(self, commitment: Commitment) -> None:
        """Update an existing commitment by id. Raises KeyError if missing."""
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT 1 FROM commitments WHERE id = ?", (commitment.id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"commitment not found: {commitment.id}")
            cur.execute(
                """
                UPDATE commitments SET
                  text = ?, owner_person_id = ?, partner_person_ids = ?,
                  source_thread_id = ?, source_event_id = ?, status = ?,
                  due_at = ?, created_at = ?, resolved_at = ?,
                  importance_score = ?, meta = ?
                WHERE id = ?
                """,
                commitment.to_db_tuple()[1:] + (commitment.id,),
            )

    def get_commitment(self, commitment_id: str) -> Optional[Commitment]:
        cur = self._ensure_open().cursor()
        row = cur.execute(
            "SELECT * FROM commitments WHERE id = ?", (commitment_id,)
        ).fetchone()
        cur.close()
        return Commitment.from_row(row) if row else None

    # ----- documents -----

    def upsert_document(self, document: Document) -> str:
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT 1 FROM documents WHERE id = ?", (document.id,)
            ).fetchone()
            if row is None:
                cur.execute(
                    """
                    INSERT INTO documents
                      (id, source, source_doc_id, title, url,
                       owner_person_id, last_modified_at, meta)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    document.to_db_tuple(),
                )
            else:
                cur.execute(
                    """
                    UPDATE documents SET
                      source = ?, source_doc_id = ?, title = ?, url = ?,
                      owner_person_id = ?, last_modified_at = ?, meta = ?
                    WHERE id = ?
                    """,
                    document.to_db_tuple()[1:] + (document.id,),
                )
            return document.id

    def get_document(self, document_id: str) -> Optional[Document]:
        cur = self._ensure_open().cursor()
        row = cur.execute(
            "SELECT * FROM documents WHERE id = ?", (document_id,)
        ).fetchone()
        cur.close()
        return Document.from_row(row) if row else None

    # ----- events -----

    def insert_event(self, event: Event) -> str:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO events
                  (id, source, event_type, payload, related_person_ids,
                   related_thread_id, occurred_at, ingested_at,
                   importance_score, meta)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                event.to_db_tuple(),
            )
            return event.id

    def get_event(self, event_id: str) -> Optional[Event]:
        cur = self._ensure_open().cursor()
        row = cur.execute(
            "SELECT * FROM events WHERE id = ?", (event_id,)
        ).fetchone()
        cur.close()
        return Event.from_row(row) if row else None

    # ----- relations -----

    def insert_relation(self, relation: Relation) -> str:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO relations
                  (id, source_entity_type, source_entity_id,
                   target_entity_type, target_entity_id, relation_type,
                   strength, established_at, meta)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                relation.to_db_tuple(),
            )
            return relation.id

    def get_relation(self, relation_id: str) -> Optional[Relation]:
        cur = self._ensure_open().cursor()
        row = cur.execute(
            "SELECT * FROM relations WHERE id = ?", (relation_id,)
        ).fetchone()
        cur.close()
        return Relation.from_row(row) if row else None

    # ----- state changes -----

    def insert_state_change(self, state_change: StateChange) -> str:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO state_changes
                  (id, entity_type, entity_id, field, old_value, new_value,
                   detected_at, source_event_id, meta)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                state_change.to_db_tuple(),
            )
            return state_change.id

    def get_state_change(self, state_change_id: str) -> Optional[StateChange]:
        cur = self._ensure_open().cursor()
        row = cur.execute(
            "SELECT * FROM state_changes WHERE id = ?", (state_change_id,)
        ).fetchone()
        cur.close()
        return StateChange.from_row(row) if row else None

    # ----- citations -----

    def insert_citation(self, citation: Citation) -> str:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO citations
                  (id, citing_entity_type, citing_entity_id, cited_event_id,
                   citation_strength, meta)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                citation.to_db_tuple(),
            )
            return citation.id

    def get_citation(self, citation_id: str) -> Optional[Citation]:
        cur = self._ensure_open().cursor()
        row = cur.execute(
            "SELECT * FROM citations WHERE id = ?", (citation_id,)
        ).fetchone()
        cur.close()
        return Citation.from_row(row) if row else None

    # ----- source refs -----

    def upsert_source_ref(self, source_ref: SourceRef) -> str:
        """Upsert connector provenance by native identity when available.

        For connector ingest, ``(source, domain, native_id)`` is the stable
        external identity. We keep the first L2 row id and refresh the entity
        link, URL/path, timestamp and metadata on subsequent observations.
        """
        with self._cursor() as cur:
            existing = None
            if source_ref.native_id:
                existing = cur.execute(
                    """
                    SELECT * FROM source_refs
                    WHERE source = ? AND domain = ? AND native_id = ?
                    """,
                    (source_ref.source, source_ref.domain, source_ref.native_id),
                ).fetchone()
            if existing is None:
                existing = cur.execute(
                    "SELECT * FROM source_refs WHERE id = ?",
                    (source_ref.id,),
                ).fetchone()

            if existing is None:
                cur.execute(
                    """
                    INSERT INTO source_refs
                      (id, source, domain, native_id, entity_type, entity_id,
                       url, raw_path, observed_at, meta)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    source_ref.to_db_tuple(),
                )
                return source_ref.id

            cur_ref = SourceRef.from_row(existing)
            merged = SourceRef(
                id=cur_ref.id,
                source=source_ref.source or cur_ref.source,
                domain=source_ref.domain or cur_ref.domain,
                native_id=source_ref.native_id or cur_ref.native_id,
                entity_type=source_ref.entity_type or cur_ref.entity_type,
                entity_id=source_ref.entity_id or cur_ref.entity_id,
                url=source_ref.url or cur_ref.url,
                raw_path=source_ref.raw_path or cur_ref.raw_path,
                observed_at=_max_or_none(cur_ref.observed_at, source_ref.observed_at),
                meta={**cur_ref.meta, **source_ref.meta},
            )
            cur.execute(
                """
                UPDATE source_refs SET
                  source = ?, domain = ?, native_id = ?, entity_type = ?,
                  entity_id = ?, url = ?, raw_path = ?, observed_at = ?,
                  meta = ?
                WHERE id = ?
                """,
                merged.to_db_tuple()[1:] + (merged.id,),
            )
            return merged.id

    def get_source_ref(self, source_ref_id: str) -> Optional[SourceRef]:
        cur = self._ensure_open().cursor()
        row = cur.execute(
            "SELECT * FROM source_refs WHERE id = ?", (source_ref_id,)
        ).fetchone()
        cur.close()
        return SourceRef.from_row(row) if row else None

    # ----- semantic records -----

    def upsert_semantic_record(self, record: SemanticRecord) -> str:
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT 1 FROM semantic_records WHERE id = ?", (record.id,)
            ).fetchone()
            if row is None:
                cur.execute(
                    """
                    INSERT INTO semantic_records
                      (id, record_type, title, body, source, writer_type,
                       confidence, status, subject_type, subject_id,
                       source_ref_id, source_session_id, source_message_id,
                       raw_path, observed_at, created_at, updated_at, meta)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    record.to_db_tuple(),
                )
            else:
                cur.execute(
                    """
                    UPDATE semantic_records SET
                      record_type = ?, title = ?, body = ?, source = ?,
                      writer_type = ?, confidence = ?, status = ?,
                      subject_type = ?, subject_id = ?, source_ref_id = ?,
                      source_session_id = ?, source_message_id = ?,
                      raw_path = ?, observed_at = ?, created_at = ?,
                      updated_at = ?, meta = ?
                    WHERE id = ?
                    """,
                    record.to_db_tuple()[1:] + (record.id,),
                )
            return record.id

    def get_semantic_record(self, record_id: str) -> Optional[SemanticRecord]:
        cur = self._ensure_open().cursor()
        row = cur.execute(
            "SELECT * FROM semantic_records WHERE id = ?", (record_id,)
        ).fetchone()
        cur.close()
        return SemanticRecord.from_row(row) if row else None

    # ----- surface events -----

    def upsert_surface_event(self, event: SurfaceEvent) -> str:
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT 1 FROM surface_events WHERE id = ?", (event.id,)
            ).fetchone()
            if row is None:
                cur.execute(
                    """
                    INSERT INTO surface_events
                      (id, surface_kind, title, body, source, source_kind,
                       source_ref, event_type, session_id, status, priority,
                       due_at, confidence, evidence, agent_can_do, created_at,
                       updated_at, expires_at, debug_meta)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    event.to_db_tuple(),
                )
            else:
                cur.execute(
                    """
                    UPDATE surface_events SET
                      surface_kind = ?, title = ?, body = ?, source = ?,
                      source_kind = ?, source_ref = ?, event_type = ?,
                      session_id = ?, status = ?, priority = ?, due_at = ?,
                      confidence = ?, evidence = ?, agent_can_do = ?,
                      created_at = ?, updated_at = ?, expires_at = ?,
                      debug_meta = ?
                    WHERE id = ?
                    """,
                    event.to_db_tuple()[1:] + (event.id,),
                )
            return event.id

    def query_surface_events(
        self,
        *,
        surface_kind: str = "today",
        status: str = "active",
        now_ms: Optional[int] = None,
        limit: int = 50,
    ) -> List[SurfaceEvent]:
        sql = """
            SELECT * FROM surface_events
            WHERE surface_kind = ?
              AND status = ?
              AND (expires_at IS NULL OR expires_at >= ?)
            ORDER BY
              CASE priority
                WHEN 'urgent' THEN 0
                WHEN 'high' THEN 1
                WHEN 'medium' THEN 2
                WHEN 'low' THEN 3
                ELSE 4
              END,
              COALESCE(due_at, 9223372036854775807) ASC,
              created_at DESC
            LIMIT ?
        """
        if now_ms is None:
            import time
            now_ms = int(time.time() * 1000)
        cur = self._ensure_open().cursor()
        try:
            rows = cur.execute(sql, (surface_kind, status, int(now_ms), int(limit))).fetchall()
            return [SurfaceEvent.from_row(row) for row in rows]
        finally:
            cur.close()

    # ----- query helpers (used by query.py) -----

    def execute_query(self, sql: str, params: tuple) -> List[sqlite3.Row]:
        cur = self._ensure_open().cursor()
        try:
            return cur.execute(sql, params).fetchall()
        finally:
            cur.close()


# ============================================================
# Internal merge helpers (upsert_person uses these)
# ============================================================

def _merge_lists(existing: List[str], incoming: List[str]) -> List[str]:
    """Union-merge two ordered lists preserving the existing order, then
    appending any new items from incoming in the order they appear."""
    if not incoming:
        return list(existing)
    seen: Set[str] = set(existing)
    out: List[str] = list(existing)
    for item in incoming:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _max_or_none(a: Optional[int], b: Optional[int]) -> Optional[int]:
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)
