"""Public L2 memory query API.

Five high-level filter queries over the L2 SQLite schema. Each one
returns a list of dataclass models (see models.py) — callers never
see raw rows. Filters are AND-composed; no joins are exposed.

Two call shapes:

  # 1. Convenience — uses the lazy process-wide default store.
  from plugins.memory.focus_guardian.memory import query as q
  open_commits = q.query_commitments(status="open", limit=20)

  # 2. Explicit store (tests, daemons that want to share a connection).
  store = MemoryStore(db_path=Path("..."))
  rows = q.query_commitments(status="open", store=store)

The convenience form is what the agent's tools.py registration will
call. The explicit form is what tests use to avoid touching the user's
~/.focusguardian tree.
"""
from __future__ import annotations

import json
import threading
from typing import Iterable, List, Optional, Sequence

from .models import (
    Commitment,
    Document,
    Event,
    Person,
    SemanticRecord,
    SourceRef,
    StateChange,
    Thread,
)
from .store import MemoryStore


# ============================================================
# Default-store glue
# ============================================================

_DEFAULT_STORE: Optional[MemoryStore] = None
_DEFAULT_STORE_LOCK = threading.Lock()


def _resolve_store(store: Optional[MemoryStore]) -> MemoryStore:
    if store is not None:
        return store
    global _DEFAULT_STORE
    with _DEFAULT_STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = MemoryStore()
        return _DEFAULT_STORE


def reset_default_store() -> None:
    """Test hook: drop the process-wide default store so the next call
    re-opens (against a freshly monkeypatched FG_DATA_ROOT, typically)."""
    global _DEFAULT_STORE
    with _DEFAULT_STORE_LOCK:
        if _DEFAULT_STORE is not None:
            try:
                _DEFAULT_STORE.close()
            except Exception:
                pass
        _DEFAULT_STORE = None


# ============================================================
# Query helpers
# ============================================================

def _enforce_limit(limit: int) -> int:
    # Defensive: limit can be huge but must be a positive int. Tools
    # shouldn't be able to OOM the daemon by passing limit=10**9.
    if limit <= 0:
        return 1
    return min(int(limit), 10_000)


def _json_array_contains(column: str, needle: str) -> str:
    """Return a SQL fragment that matches if `needle` is one element of
    the JSON-encoded array stored in `column`. We use LIKE on the
    encoded form rather than json_each because:
      - We don't ship the json1 extension as a hard dep
      - The array values are quoted strings — LIKE is correct
    Caller binds `?` with the wrapped value (the wrapping happens at
    the call site to keep the parameter list explicit)."""
    return f"{column} LIKE ?"


def _quoted_needle(value: str) -> str:
    """Wrap a value to match it as a JSON-encoded string element of an
    array column. For value 'ou_abc' we look for '"ou_abc"' anywhere
    inside the JSON blob — works because the only way a quoted token
    appears in an array column is as an element (we always encode with
    ensure_ascii=False, json.dumps escapes embedded quotes)."""
    encoded = json.dumps(value, ensure_ascii=False)
    return f"%{encoded}%"


# ============================================================
# query_semantic_records
# ============================================================

def query_semantic_records(
    *,
    record_types: Optional[Sequence[str]] = None,
    source: Optional[str] = None,
    writer_type: Optional[str] = None,
    status: Optional[str] = "active",
    subject_type: Optional[str] = None,
    subject_id: Optional[str] = None,
    query: Optional[str] = None,
    min_confidence: float = 0.0,
    since: Optional[int] = None,
    until: Optional[int] = None,
    limit: int = 100,
    store: Optional[MemoryStore] = None,
) -> List[SemanticRecord]:
    """List distilled semantic memory records.

    These records hold L2 claims/preferences/project state/digests that do
    not fit the graph tables. Filters are AND-composed. ``query`` searches
    title and body with a simple LIKE match; richer ranking belongs in the
    agent-facing memory_search tool, not this low-level API.
    """
    s = _resolve_store(store)
    where: List[str] = []
    params: List = []

    if record_types:
        placeholders = ",".join("?" for _ in record_types)
        where.append(f"record_type IN ({placeholders})")
        params.extend(record_types)
    if source is not None:
        where.append("source = ?")
        params.append(source)
    if writer_type is not None:
        where.append("writer_type = ?")
        params.append(writer_type)
    if status is not None:
        where.append("status = ?")
        params.append(status)
    if subject_type is not None:
        where.append("subject_type = ?")
        params.append(subject_type)
    if subject_id is not None:
        where.append("subject_id = ?")
        params.append(subject_id)
    if query:
        like = f"%{query}%"
        where.append("(title LIKE ? OR body LIKE ?)")
        params.extend([like, like])
    if min_confidence > 0.0:
        where.append("confidence >= ?")
        params.append(float(min_confidence))
    if since is not None:
        where.append("COALESCE(observed_at, created_at) >= ?")
        params.append(int(since))
    if until is not None:
        where.append("COALESCE(observed_at, created_at) < ?")
        params.append(int(until))

    sql = "SELECT * FROM semantic_records"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += (
        " ORDER BY COALESCE(observed_at, updated_at, created_at) DESC, "
        "confidence DESC LIMIT ?"
    )
    params.append(_enforce_limit(limit))

    rows = s.execute_query(sql, tuple(params))
    return [SemanticRecord.from_row(r) for r in rows]


# ============================================================
# query_commitments
# ============================================================

def query_commitments(
    *,
    since: Optional[int] = None,
    until: Optional[int] = None,
    status: Optional[str] = None,
    owner_person_id: Optional[str] = None,
    due_within_seconds: Optional[int] = None,
    limit: int = 100,
    store: Optional[MemoryStore] = None,
) -> List[Commitment]:
    """List commitments matching the filters.

    Filter semantics:
      - since / until: filter on `created_at` (unix ms). since is
        inclusive lower bound, until exclusive upper.
      - status: exact match on the status column (e.g. "open", "done",
        "cancelled", "expired").
      - owner_person_id: exact match.
      - due_within_seconds: returns only rows where `due_at` is within
        N seconds of `now`. `now` is sampled at call time. Rows whose
        due_at is NULL are excluded.
      - limit: cap on result size (default 100, max 10000).

    Ordering: by `due_at ASC` when present (tie-break by created_at
    DESC), else by created_at DESC. The intent is "show me what's
    coming up next first."
    """
    import time

    s = _resolve_store(store)
    where: List[str] = []
    params: List = []

    if since is not None:
        where.append("created_at >= ?")
        params.append(int(since))
    if until is not None:
        where.append("created_at < ?")
        params.append(int(until))
    if status is not None:
        where.append("status = ?")
        params.append(status)
    if owner_person_id is not None:
        where.append("owner_person_id = ?")
        params.append(owner_person_id)
    if due_within_seconds is not None:
        now_ms = int(time.time() * 1000)
        horizon_ms = now_ms + int(due_within_seconds) * 1000
        where.append("due_at IS NOT NULL AND due_at <= ?")
        params.append(horizon_ms)

    sql = "SELECT * FROM commitments"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += (
        " ORDER BY "
        "  CASE WHEN due_at IS NULL THEN 1 ELSE 0 END, "
        "  due_at ASC, "
        "  COALESCE(created_at, 0) DESC "
        "LIMIT ?"
    )
    params.append(_enforce_limit(limit))

    rows = s.execute_query(sql, tuple(params))
    return [Commitment.from_row(r) for r in rows]


# ============================================================
# query_people
# ============================================================

def query_people(
    *,
    active_since: Optional[int] = None,
    sources: Optional[Sequence[str]] = None,
    min_importance: float = 0.0,
    limit: int = 100,
    store: Optional[MemoryStore] = None,
) -> List[Person]:
    """List people matching the filters.

    Filter semantics:
      - active_since: filter `last_seen_at >= active_since` (unix ms).
      - sources: list of source names ("feishu" / "slack" / "notion" /
        "google" / "email"). Returns people who have at least one
        identifier in any of the named sources. Source → column map:
          feishu  -> feishu_open_ids
          slack   -> slack_ids
          notion  -> notion_ids
          google  -> google_ids
          email   -> emails
        Unknown source names are silently ignored.
      - min_importance: floor on importance_score (default 0.0 = no
        filter).
      - limit: cap on result size.

    Ordering: importance_score DESC, last_seen_at DESC.
    """
    s = _resolve_store(store)
    where: List[str] = []
    params: List = []

    if active_since is not None:
        where.append("last_seen_at IS NOT NULL AND last_seen_at >= ?")
        params.append(int(active_since))

    if sources:
        source_column_map = {
            "feishu": "feishu_open_ids",
            "slack": "slack_ids",
            "notion": "notion_ids",
            "google": "google_ids",
            "email": "emails",
        }
        ored: List[str] = []
        for src in sources:
            col = source_column_map.get(src)
            if col is None:
                continue
            # Column is non-empty / non-null JSON array. We treat "has
            # at least one element" as "starts with [ and contains a
            # value past the opening bracket" — cheap to express as
            # `<col> IS NOT NULL AND <col> != '[]'`.
            ored.append(f"({col} IS NOT NULL AND {col} != '[]' AND {col} != '')")
        if ored:
            where.append("(" + " OR ".join(ored) + ")")

    if min_importance > 0.0:
        where.append("importance_score >= ?")
        params.append(float(min_importance))

    sql = "SELECT * FROM people"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += (
        " ORDER BY importance_score DESC, COALESCE(last_seen_at, 0) DESC "
        "LIMIT ?"
    )
    params.append(_enforce_limit(limit))

    rows = s.execute_query(sql, tuple(params))
    return [Person.from_row(r) for r in rows]


# ============================================================
# query_threads
# ============================================================

def query_threads(
    *,
    source: Optional[str] = None,
    days: Optional[int] = None,
    participant_person_id: Optional[str] = None,
    limit: int = 100,
    store: Optional[MemoryStore] = None,
) -> List[Thread]:
    """List threads matching the filters.

    Filter semantics:
      - source: exact match on source column ("feishu" / "slack" / ...).
      - days: only threads with last_activity_at within the last N days
        from now. Threads with NULL last_activity_at are excluded.
      - participant_person_id: returns threads where the given person
        appears in the JSON `participants` array.
      - limit: cap on result size.

    Ordering: last_activity_at DESC.
    """
    import time

    s = _resolve_store(store)
    where: List[str] = []
    params: List = []

    if source is not None:
        where.append("source = ?")
        params.append(source)
    if days is not None:
        cutoff = int((time.time() - int(days) * 86400) * 1000)
        where.append("last_activity_at IS NOT NULL AND last_activity_at >= ?")
        params.append(cutoff)
    if participant_person_id is not None:
        where.append(_json_array_contains("participants", participant_person_id))
        params.append(_quoted_needle(participant_person_id))

    sql = "SELECT * FROM threads"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY COALESCE(last_activity_at, 0) DESC LIMIT ?"
    params.append(_enforce_limit(limit))

    rows = s.execute_query(sql, tuple(params))
    return [Thread.from_row(r) for r in rows]


# ============================================================
# query_state_changes
# ============================================================

def query_state_changes(
    *,
    since: int,
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
    fields: Optional[Sequence[str]] = None,
    limit: int = 100,
    store: Optional[MemoryStore] = None,
) -> List[StateChange]:
    """List state-change records since the given timestamp.

    `since` is REQUIRED (unix ms) so callers cannot accidentally issue an
    unbounded state-change query.

    Filter semantics:
      - since: REQUIRED. Inclusive lower bound on detected_at (unix ms).
      - entity_type: "commitment" / "thread" / "person" / "document" / ...
      - entity_id: target a specific entity (combine with entity_type
        for efficient index hit).
      - fields: only changes touching one of the named fields
        (`field` column on state_changes).
      - limit: cap on result size.

    Ordering: detected_at DESC (most recent first).
    """
    # since is positional-keyword required — let TypeError fire naturally
    # if caller omits.
    if since is None:
        raise TypeError(
            "query_state_changes(): 'since' is required (unix ms)"
        )

    s = _resolve_store(store)
    where: List[str] = ["detected_at >= ?"]
    params: List = [int(since)]

    if entity_type is not None:
        where.append("entity_type = ?")
        params.append(entity_type)
    if entity_id is not None:
        where.append("entity_id = ?")
        params.append(entity_id)
    if fields:
        # IN (?, ?, ...) — generate placeholders matching len(fields).
        placeholders = ",".join("?" for _ in fields)
        where.append(f"field IN ({placeholders})")
        params.extend(fields)

    sql = (
        "SELECT * FROM state_changes WHERE "
        + " AND ".join(where)
        + " ORDER BY detected_at DESC LIMIT ?"
    )
    params.append(_enforce_limit(limit))

    rows = s.execute_query(sql, tuple(params))
    return [StateChange.from_row(r) for r in rows]


# ============================================================
# query_events
# ============================================================

def query_events(
    *,
    source: Optional[str] = None,
    event_types: Optional[Sequence[str]] = None,
    since: Optional[int] = None,
    until: Optional[int] = None,
    related_person_id: Optional[str] = None,
    related_thread_id: Optional[str] = None,
    min_importance: float = 0.0,
    limit: int = 100,
    store: Optional[MemoryStore] = None,
) -> List[Event]:
    """List events matching the filters.

    Filter semantics:
      - source: exact match on the source column ("screen" / "feishu" /
        "voice" / ...).
      - event_types: IN-list of event_type values.
      - since / until: range on occurred_at (unix ms). since inclusive,
        until exclusive.
      - related_person_id: returns events whose related_person_ids JSON
        array contains the given person id.
      - related_thread_id: exact match on related_thread_id.
      - min_importance: floor on importance_score.
      - limit: cap on result size.

    Ordering: occurred_at DESC (most recent first).
    """
    s = _resolve_store(store)
    where: List[str] = []
    params: List = []

    if source is not None:
        where.append("source = ?")
        params.append(source)
    if event_types:
        placeholders = ",".join("?" for _ in event_types)
        where.append(f"event_type IN ({placeholders})")
        params.extend(event_types)
    if since is not None:
        where.append("occurred_at >= ?")
        params.append(int(since))
    if until is not None:
        where.append("occurred_at < ?")
        params.append(int(until))
    if related_person_id is not None:
        where.append(_json_array_contains("related_person_ids", related_person_id))
        params.append(_quoted_needle(related_person_id))
    if related_thread_id is not None:
        where.append("related_thread_id = ?")
        params.append(related_thread_id)
    if min_importance > 0.0:
        where.append("importance_score >= ?")
        params.append(float(min_importance))

    sql = "SELECT * FROM events"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY occurred_at DESC LIMIT ?"
    params.append(_enforce_limit(limit))

    rows = s.execute_query(sql, tuple(params))
    return [Event.from_row(r) for r in rows]


# ============================================================
# query_documents
# ============================================================

def query_documents(
    *,
    source: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 100,
    store: Optional[MemoryStore] = None,
) -> List[Document]:
    """List documents matching source and title/id/url substring filters."""
    s = _resolve_store(store)
    where: List[str] = []
    params: List = []

    if source is not None:
        where.append("source = ?")
        params.append(source)
    if query:
        like = f"%{query}%"
        where.append("(title LIKE ? OR source_doc_id LIKE ? OR url LIKE ?)")
        params.extend([like, like, like])

    sql = "SELECT * FROM documents"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY COALESCE(last_modified_at, 0) DESC LIMIT ?"
    params.append(_enforce_limit(limit))

    rows = s.execute_query(sql, tuple(params))
    return [Document.from_row(r) for r in rows]


# ============================================================
# query_source_refs
# ============================================================

def query_source_refs(
    *,
    source: Optional[str] = None,
    domain: Optional[str] = None,
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
    native_id: Optional[str] = None,
    limit: int = 100,
    store: Optional[MemoryStore] = None,
) -> List[SourceRef]:
    """List connector provenance rows."""
    s = _resolve_store(store)
    where: List[str] = []
    params: List = []

    if source is not None:
        where.append("source = ?")
        params.append(source)
    if domain is not None:
        where.append("domain = ?")
        params.append(domain)
    if entity_type is not None:
        where.append("entity_type = ?")
        params.append(entity_type)
    if entity_id is not None:
        where.append("entity_id = ?")
        params.append(entity_id)
    if native_id is not None:
        where.append("native_id = ?")
        params.append(native_id)

    sql = "SELECT * FROM source_refs"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY COALESCE(observed_at, 0) DESC LIMIT ?"
    params.append(_enforce_limit(limit))

    rows = s.execute_query(sql, tuple(params))
    return [SourceRef.from_row(r) for r in rows]


__all__ = [
    "query_commitments",
    "query_semantic_records",
    "query_people",
    "query_threads",
    "query_state_changes",
    "query_events",
    "query_documents",
    "query_source_refs",
    "reset_default_store",
]
