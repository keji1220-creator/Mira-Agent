"""L2 memory layer — graph-shaped SQLite store + typed query API.

Public surface (one-shot import for callers):

    from plugins.memory.focus_guardian.memory import (
        # models
        Person, Thread, Commitment, Document, Event,
        Relation, StateChange, Citation, SourceRef, SemanticRecord,
        SurfaceEvent,
        # low-level CRUD
        MemoryStore,
        # high-level filter queries
        query_commitments, query_people, query_threads,
        query_state_changes, query_events, query_documents,
        query_source_refs,
        # schema introspection
        SCHEMA_VERSION, ensure_schema, get_default_db_path,
    )

See ARCHITECTURE.md for the design.
The legacy distilled store at ``../store.py`` remains the source of truth.
Current ingestion paths best-effort mirror selected records into this store;
this module does not shadow or replace the distilled store.
"""
from __future__ import annotations

from .models import (
    Citation,
    Commitment,
    Document,
    Event,
    Person,
    Relation,
    SourceRef,
    StateChange,
    SemanticRecord,
    SurfaceEvent,
    Thread,
    new_citation_id,
    new_commitment_id,
    new_document_id,
    new_event_id,
    new_person_id,
    new_relation_id,
    new_semantic_record_id,
    new_source_ref_id,
    new_state_change_id,
    new_surface_event_id,
    new_thread_id,
)
from .query import (
    query_commitments,
    query_documents,
    query_events,
    query_people,
    query_source_refs,
    query_semantic_records,
    query_state_changes,
    query_threads,
    reset_default_store,
)
from .schema import (
    SCHEMA_VERSION,
    TABLE_NAMES,
    INDEX_NAMES,
    ensure_schema,
    get_default_db_path,
    initialize_schema,
)
from .store import MemoryStore

__all__ = [
    # models
    "Person",
    "Thread",
    "Commitment",
    "Document",
    "Event",
    "Relation",
    "StateChange",
    "Citation",
    "SourceRef",
    "SemanticRecord",
    "SurfaceEvent",
    # id helpers
    "new_person_id",
    "new_thread_id",
    "new_commitment_id",
    "new_document_id",
    "new_event_id",
    "new_relation_id",
    "new_state_change_id",
    "new_citation_id",
    "new_source_ref_id",
    "new_semantic_record_id",
    "new_surface_event_id",
    # low-level CRUD
    "MemoryStore",
    # high-level filter queries
    "query_commitments",
    "query_people",
    "query_threads",
    "query_state_changes",
    "query_events",
    "query_documents",
    "query_source_refs",
    "query_semantic_records",
    "reset_default_store",
    # schema introspection
    "SCHEMA_VERSION",
    "TABLE_NAMES",
    "INDEX_NAMES",
    "ensure_schema",
    "get_default_db_path",
    "initialize_schema",
]
