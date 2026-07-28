"""Dataclass models for the L2 memory layer.

One dataclass per SQLite table. Each model:
  - has typed fields matching the schema (see schema.py)
  - provides `from_row(sqlite3.Row)` to materialize from a query result,
    JSON-decoding the multi-valued TEXT columns transparently
  - provides `to_dict()` for serialization to wire / log / tool output

Multi-valued fields (e.g. emails, participants, related_person_ids) are
exposed as List[str] / Dict[str, Any] in Python but stored as JSON text
in SQLite. The boundary between the two lives entirely in these from_row
/ to_dict methods; query.py and store.py never have to know.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


# ============================================================
# ID helpers (one prefix per entity type; uuid4 hex tail)
# ============================================================

def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def new_person_id() -> str:
    return _new_id("per")


def new_thread_id() -> str:
    return _new_id("thr")


def new_commitment_id() -> str:
    return _new_id("com")


def new_document_id() -> str:
    return _new_id("doc")


def new_event_id() -> str:
    return _new_id("evt")


def new_relation_id() -> str:
    return _new_id("rel")


def new_state_change_id() -> str:
    return _new_id("sch")


def new_citation_id() -> str:
    return _new_id("cit")


def new_source_ref_id() -> str:
    return _new_id("src")


def new_semantic_record_id() -> str:
    return _new_id("sem")


def new_surface_event_id() -> str:
    return _new_id("sev")


# ============================================================
# JSON helpers — defensive both ways so callers don't have to
# remember which columns store JSON
# ============================================================

def _json_dumps(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _json_loads_list(value: Optional[str]) -> List[Any]:
    if not value:
        return []
    try:
        out = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return []
    return out if isinstance(out, list) else []


def _json_loads_dict(value: Optional[str]) -> Dict[str, Any]:
    if not value:
        return {}
    try:
        out = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return {}
    return out if isinstance(out, dict) else {}


# ============================================================
# Person
# ============================================================

@dataclass
class Person:
    id: str
    display_name: str
    emails: List[str] = field(default_factory=list)
    feishu_open_ids: List[str] = field(default_factory=list)
    notion_ids: List[str] = field(default_factory=list)
    slack_ids: List[str] = field(default_factory=list)
    google_ids: List[str] = field(default_factory=list)
    last_seen_at: Optional[int] = None
    importance_score: float = 0.0
    meta: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Person":
        return cls(
            id=row["id"],
            display_name=row["display_name"],
            emails=_json_loads_list(row["emails"]),
            feishu_open_ids=_json_loads_list(row["feishu_open_ids"]),
            notion_ids=_json_loads_list(row["notion_ids"]),
            slack_ids=_json_loads_list(row["slack_ids"]),
            google_ids=_json_loads_list(row["google_ids"]),
            last_seen_at=row["last_seen_at"],
            importance_score=row["importance_score"] or 0.0,
            meta=_json_loads_dict(row["meta"]),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "emails": list(self.emails),
            "feishu_open_ids": list(self.feishu_open_ids),
            "notion_ids": list(self.notion_ids),
            "slack_ids": list(self.slack_ids),
            "google_ids": list(self.google_ids),
            "last_seen_at": self.last_seen_at,
            "importance_score": self.importance_score,
            "meta": dict(self.meta),
        }

    def to_db_tuple(self) -> tuple:
        """Tuple ordered for the INSERT/REPLACE statement in store.upsert_person."""
        return (
            self.id,
            self.display_name,
            _json_dumps(self.emails) if self.emails else None,
            _json_dumps(self.feishu_open_ids) if self.feishu_open_ids else None,
            _json_dumps(self.notion_ids) if self.notion_ids else None,
            _json_dumps(self.slack_ids) if self.slack_ids else None,
            _json_dumps(self.google_ids) if self.google_ids else None,
            self.last_seen_at,
            self.importance_score,
            _json_dumps(self.meta) if self.meta else None,
        )


# ============================================================
# Thread
# ============================================================

@dataclass
class Thread:
    id: str
    source: str
    source_thread_id: Optional[str] = None
    title: Optional[str] = None
    participants: List[str] = field(default_factory=list)
    last_activity_at: Optional[int] = None
    created_at: Optional[int] = None
    meta: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Thread":
        return cls(
            id=row["id"],
            source=row["source"],
            source_thread_id=row["source_thread_id"],
            title=row["title"],
            participants=_json_loads_list(row["participants"]),
            last_activity_at=row["last_activity_at"],
            created_at=row["created_at"],
            meta=_json_loads_dict(row["meta"]),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "source_thread_id": self.source_thread_id,
            "title": self.title,
            "participants": list(self.participants),
            "last_activity_at": self.last_activity_at,
            "created_at": self.created_at,
            "meta": dict(self.meta),
        }

    def to_db_tuple(self) -> tuple:
        return (
            self.id,
            self.source,
            self.source_thread_id,
            self.title,
            _json_dumps(self.participants) if self.participants else None,
            self.last_activity_at,
            self.created_at,
            _json_dumps(self.meta) if self.meta else None,
        )


# ============================================================
# Commitment
# ============================================================

@dataclass
class Commitment:
    id: str
    text: str
    owner_person_id: Optional[str] = None
    partner_person_ids: List[str] = field(default_factory=list)
    source_thread_id: Optional[str] = None
    source_event_id: Optional[str] = None
    status: Optional[str] = None   # "open" | "done" | "cancelled" | "expired"
    due_at: Optional[int] = None
    created_at: Optional[int] = None
    resolved_at: Optional[int] = None
    importance_score: float = 0.0
    meta: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Commitment":
        return cls(
            id=row["id"],
            text=row["text"],
            owner_person_id=row["owner_person_id"],
            partner_person_ids=_json_loads_list(row["partner_person_ids"]),
            source_thread_id=row["source_thread_id"],
            source_event_id=row["source_event_id"],
            status=row["status"],
            due_at=row["due_at"],
            created_at=row["created_at"],
            resolved_at=row["resolved_at"],
            importance_score=row["importance_score"] or 0.0,
            meta=_json_loads_dict(row["meta"]),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "owner_person_id": self.owner_person_id,
            "partner_person_ids": list(self.partner_person_ids),
            "source_thread_id": self.source_thread_id,
            "source_event_id": self.source_event_id,
            "status": self.status,
            "due_at": self.due_at,
            "created_at": self.created_at,
            "resolved_at": self.resolved_at,
            "importance_score": self.importance_score,
            "meta": dict(self.meta),
        }

    def to_db_tuple(self) -> tuple:
        return (
            self.id,
            self.text,
            self.owner_person_id,
            _json_dumps(self.partner_person_ids) if self.partner_person_ids else None,
            self.source_thread_id,
            self.source_event_id,
            self.status,
            self.due_at,
            self.created_at,
            self.resolved_at,
            self.importance_score,
            _json_dumps(self.meta) if self.meta else None,
        )


# ============================================================
# Document
# ============================================================

@dataclass
class Document:
    id: str
    source: str
    source_doc_id: Optional[str] = None
    title: Optional[str] = None
    url: Optional[str] = None
    owner_person_id: Optional[str] = None
    last_modified_at: Optional[int] = None
    meta: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Document":
        return cls(
            id=row["id"],
            source=row["source"],
            source_doc_id=row["source_doc_id"],
            title=row["title"],
            url=row["url"],
            owner_person_id=row["owner_person_id"],
            last_modified_at=row["last_modified_at"],
            meta=_json_loads_dict(row["meta"]),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "source_doc_id": self.source_doc_id,
            "title": self.title,
            "url": self.url,
            "owner_person_id": self.owner_person_id,
            "last_modified_at": self.last_modified_at,
            "meta": dict(self.meta),
        }

    def to_db_tuple(self) -> tuple:
        return (
            self.id,
            self.source,
            self.source_doc_id,
            self.title,
            self.url,
            self.owner_person_id,
            self.last_modified_at,
            _json_dumps(self.meta) if self.meta else None,
        )


# ============================================================
# Event
# ============================================================

@dataclass
class Event:
    id: str
    source: str
    event_type: str
    occurred_at: int
    ingested_at: int
    payload: Dict[str, Any] = field(default_factory=dict)
    related_person_ids: List[str] = field(default_factory=list)
    related_thread_id: Optional[str] = None
    importance_score: float = 0.0
    meta: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Event":
        return cls(
            id=row["id"],
            source=row["source"],
            event_type=row["event_type"],
            payload=_json_loads_dict(row["payload"]),
            related_person_ids=_json_loads_list(row["related_person_ids"]),
            related_thread_id=row["related_thread_id"],
            occurred_at=row["occurred_at"],
            ingested_at=row["ingested_at"],
            importance_score=row["importance_score"] or 0.0,
            meta=_json_loads_dict(row["meta"]),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "event_type": self.event_type,
            "payload": dict(self.payload),
            "related_person_ids": list(self.related_person_ids),
            "related_thread_id": self.related_thread_id,
            "occurred_at": self.occurred_at,
            "ingested_at": self.ingested_at,
            "importance_score": self.importance_score,
            "meta": dict(self.meta),
        }

    def to_db_tuple(self) -> tuple:
        return (
            self.id,
            self.source,
            self.event_type,
            _json_dumps(self.payload) if self.payload else None,
            _json_dumps(self.related_person_ids) if self.related_person_ids else None,
            self.related_thread_id,
            self.occurred_at,
            self.ingested_at,
            self.importance_score,
            _json_dumps(self.meta) if self.meta else None,
        )


# ============================================================
# Relation
# ============================================================

@dataclass
class Relation:
    id: str
    source_entity_type: str
    source_entity_id: str
    target_entity_type: str
    target_entity_id: str
    relation_type: str
    strength: float = 1.0
    established_at: Optional[int] = None
    meta: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Relation":
        return cls(
            id=row["id"],
            source_entity_type=row["source_entity_type"],
            source_entity_id=row["source_entity_id"],
            target_entity_type=row["target_entity_type"],
            target_entity_id=row["target_entity_id"],
            relation_type=row["relation_type"],
            strength=row["strength"] or 1.0,
            established_at=row["established_at"],
            meta=_json_loads_dict(row["meta"]),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "source_entity_type": self.source_entity_type,
            "source_entity_id": self.source_entity_id,
            "target_entity_type": self.target_entity_type,
            "target_entity_id": self.target_entity_id,
            "relation_type": self.relation_type,
            "strength": self.strength,
            "established_at": self.established_at,
            "meta": dict(self.meta),
        }

    def to_db_tuple(self) -> tuple:
        return (
            self.id,
            self.source_entity_type,
            self.source_entity_id,
            self.target_entity_type,
            self.target_entity_id,
            self.relation_type,
            self.strength,
            self.established_at,
            _json_dumps(self.meta) if self.meta else None,
        )


# ============================================================
# StateChange
# ============================================================

@dataclass
class StateChange:
    id: str
    entity_type: str
    entity_id: str
    field_name: str           # "status" / "due_at" / "title" / etc
    detected_at: int
    old_value: Optional[str] = None    # JSON string for non-scalars
    new_value: Optional[str] = None
    source_event_id: Optional[str] = None
    meta: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "StateChange":
        return cls(
            id=row["id"],
            entity_type=row["entity_type"],
            entity_id=row["entity_id"],
            field_name=row["field"],
            old_value=row["old_value"],
            new_value=row["new_value"],
            detected_at=row["detected_at"],
            source_event_id=row["source_event_id"],
            meta=_json_loads_dict(row["meta"]),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "field": self.field_name,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "detected_at": self.detected_at,
            "source_event_id": self.source_event_id,
            "meta": dict(self.meta),
        }

    def to_db_tuple(self) -> tuple:
        # Note: column order matches the INSERT in store.insert_state_change
        return (
            self.id,
            self.entity_type,
            self.entity_id,
            self.field_name,
            self.old_value,
            self.new_value,
            self.detected_at,
            self.source_event_id,
            _json_dumps(self.meta) if self.meta else None,
        )


# ============================================================
# Citation (provenance: which events back which distilled facts)
# ============================================================

@dataclass
class Citation:
    id: str
    citing_entity_type: str
    citing_entity_id: str
    cited_event_id: str
    citation_strength: float = 1.0
    meta: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Citation":
        return cls(
            id=row["id"],
            citing_entity_type=row["citing_entity_type"],
            citing_entity_id=row["citing_entity_id"],
            cited_event_id=row["cited_event_id"],
            citation_strength=row["citation_strength"] or 1.0,
            meta=_json_loads_dict(row["meta"]),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "citing_entity_type": self.citing_entity_type,
            "citing_entity_id": self.citing_entity_id,
            "cited_event_id": self.cited_event_id,
            "citation_strength": self.citation_strength,
            "meta": dict(self.meta),
        }

    def to_db_tuple(self) -> tuple:
        return (
            self.id,
            self.citing_entity_type,
            self.citing_entity_id,
            self.cited_event_id,
            self.citation_strength,
            _json_dumps(self.meta) if self.meta else None,
        )


# ============================================================
# SourceRef (connector provenance: native object -> L2 entity)
# ============================================================

@dataclass
class SourceRef:
    id: str
    source: str
    domain: str
    entity_type: str
    entity_id: str
    native_id: Optional[str] = None
    url: Optional[str] = None
    raw_path: Optional[str] = None
    observed_at: Optional[int] = None
    meta: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "SourceRef":
        return cls(
            id=row["id"],
            source=row["source"],
            domain=row["domain"],
            native_id=row["native_id"],
            entity_type=row["entity_type"],
            entity_id=row["entity_id"],
            url=row["url"],
            raw_path=row["raw_path"],
            observed_at=row["observed_at"],
            meta=_json_loads_dict(row["meta"]),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "domain": self.domain,
            "native_id": self.native_id,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "url": self.url,
            "raw_path": self.raw_path,
            "observed_at": self.observed_at,
            "meta": dict(self.meta),
        }

    def to_db_tuple(self) -> tuple:
        return (
            self.id,
            self.source,
            self.domain,
            self.native_id,
            self.entity_type,
            self.entity_id,
            self.url,
            self.raw_path,
            self.observed_at,
            _json_dumps(self.meta) if self.meta else None,
        )


# ============================================================
# SemanticRecord (distilled L2 claims/preferences/project state)
# ============================================================

@dataclass
class SemanticRecord:
    id: str
    record_type: str
    body: str
    source: str
    writer_type: str
    created_at: int
    updated_at: int
    title: Optional[str] = None
    confidence: float = 0.0
    status: str = "active"
    subject_type: Optional[str] = None
    subject_id: Optional[str] = None
    source_ref_id: Optional[str] = None
    source_session_id: Optional[str] = None
    source_message_id: Optional[str] = None
    raw_path: Optional[str] = None
    observed_at: Optional[int] = None
    meta: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "SemanticRecord":
        return cls(
            id=row["id"],
            record_type=row["record_type"],
            title=row["title"],
            body=row["body"],
            source=row["source"],
            writer_type=row["writer_type"],
            confidence=row["confidence"] or 0.0,
            status=row["status"] or "active",
            subject_type=row["subject_type"],
            subject_id=row["subject_id"],
            source_ref_id=row["source_ref_id"],
            source_session_id=row["source_session_id"],
            source_message_id=row["source_message_id"],
            raw_path=row["raw_path"],
            observed_at=row["observed_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            meta=_json_loads_dict(row["meta"]),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "record_type": self.record_type,
            "title": self.title,
            "body": self.body,
            "source": self.source,
            "writer_type": self.writer_type,
            "confidence": self.confidence,
            "status": self.status,
            "subject_type": self.subject_type,
            "subject_id": self.subject_id,
            "source_ref_id": self.source_ref_id,
            "source_session_id": self.source_session_id,
            "source_message_id": self.source_message_id,
            "raw_path": self.raw_path,
            "observed_at": self.observed_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "meta": dict(self.meta),
        }

    def to_db_tuple(self) -> tuple:
        return (
            self.id,
            self.record_type,
            self.title,
            self.body,
            self.source,
            self.writer_type,
            self.confidence,
            self.status,
            self.subject_type,
            self.subject_id,
            self.source_ref_id,
            self.source_session_id,
            self.source_message_id,
            self.raw_path,
            self.observed_at,
            self.created_at,
            self.updated_at,
            _json_dumps(self.meta) if self.meta else None,
        )


# ============================================================
# SurfaceEvent (agent-declared user attention surface)
# ============================================================

@dataclass
class SurfaceEvent:
    id: str
    surface_kind: str
    title: str
    source: str
    source_kind: str
    created_at: int
    updated_at: int
    body: Optional[str] = None
    source_ref: Optional[str] = None
    event_type: Optional[str] = None
    session_id: Optional[str] = None
    status: str = "active"
    priority: Optional[str] = None
    due_at: Optional[int] = None
    confidence: float = 0.0
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    agent_can_do: List[Dict[str, Any]] = field(default_factory=list)
    expires_at: Optional[int] = None
    debug_meta: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "SurfaceEvent":
        return cls(
            id=row["id"],
            surface_kind=row["surface_kind"],
            title=row["title"],
            body=row["body"],
            source=row["source"],
            source_kind=row["source_kind"],
            source_ref=row["source_ref"],
            event_type=row["event_type"],
            session_id=row["session_id"],
            status=row["status"] or "active",
            priority=row["priority"],
            due_at=row["due_at"],
            confidence=row["confidence"] or 0.0,
            evidence=_json_loads_list(row["evidence"]),
            agent_can_do=_json_loads_list(row["agent_can_do"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            expires_at=row["expires_at"],
            debug_meta=_json_loads_dict(row["debug_meta"]),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "surface_kind": self.surface_kind,
            "title": self.title,
            "body": self.body,
            "source": self.source,
            "source_kind": self.source_kind,
            "source_ref": self.source_ref,
            "event_type": self.event_type,
            "session_id": self.session_id,
            "status": self.status,
            "priority": self.priority,
            "due_at": self.due_at,
            "confidence": self.confidence,
            "evidence": list(self.evidence),
            "agent_can_do": list(self.agent_can_do),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "debug_meta": dict(self.debug_meta),
        }

    def to_db_tuple(self) -> tuple:
        return (
            self.id,
            self.surface_kind,
            self.title,
            self.body,
            self.source,
            self.source_kind,
            self.source_ref,
            self.event_type,
            self.session_id,
            self.status,
            self.priority,
            self.due_at,
            self.confidence,
            _json_dumps(self.evidence) if self.evidence else None,
            _json_dumps(self.agent_can_do) if self.agent_can_do else None,
            self.created_at,
            self.updated_at,
            self.expires_at,
            _json_dumps(self.debug_meta) if self.debug_meta else None,
        )
