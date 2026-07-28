"""Shared LLM-call core for hourly + daily dream tiers.

Tier → slot mapping:
  hourly → 'dream_hourly'
  daily  → 'dream_daily'
"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from ..helper_agent import HelperAgentFactory, default_factory, resolve_slot_api
from ..store import DistilledStore

logger = logging.getLogger(__name__)


@dataclass
class LLMResponse:
    """Result of a dream LLM call, including its traceable session id."""
    raw: str
    parsed: Optional[Dict[str, Any]]
    elapsed_seconds: float
    model_used: str
    error: Optional[str] = None
    session_id: Optional[str] = None


# ============================================================
# Tier ↔ slot
# ============================================================

def _slot_for_tier(tier: str) -> str:
    return f"dream_{tier}"


def resolve_dream_api(tier: str):
    """Compat shim — old API. Returns (api_key, base_url, model) for the
    helper slot. Tests + status reports introspect this without actually
    calling the LLM."""
    return resolve_slot_api(_slot_for_tier(tier))


# ============================================================
# Single-shot LLM call via HelperAgent
# ============================================================

def call_dream_llm(
    *,
    tier: str,
    system_prompt: str,
    user_payload: Dict[str, Any],
    factory: Optional[HelperAgentFactory] = None,
    timeout: float = 120.0,    # noqa: ARG001 — accepted for API compat
    max_tokens: int = 4000,    # noqa: ARG001 — accepted for API compat
    temperature: float = 0.2,  # noqa: ARG001 — accepted for API compat
) -> LLMResponse:
    """Call the dream LLM via HelperAgentFactory and parse JSON response.

    Backed by hermes AIAgent in the slot ``dream_<tier>``. Single-shot
    semantics: messages reset on every call so this dream's payload is
    not contaminated by the previous one.
    """
    fac = factory or default_factory()
    slot = _slot_for_tier(tier)
    t0 = time.time()
    # Use call_full so we get the session_id back — Dream FKs digests to it
    # via digests.dream_session_id, and the post-process flips outcome →
    # 'completed' + pre-seeds messages_history for sidebar interaction.
    result = fac.call_full(
        slot=slot,
        ephemeral_system_prompt=system_prompt,
        user_message=json.dumps(user_payload, ensure_ascii=False),
        enabled_toolsets=[],         # dream is single-shot generative; no tools
        reasoning_disabled=True,
    )
    raw = result.response
    elapsed = time.time() - t0
    model = result.model or fac.model_for_slot(slot) or f"slot:{slot}"

    if raw is None:
        return LLMResponse(
            raw="", parsed=None, elapsed_seconds=elapsed, model_used=model,
            error="helper agent unavailable or call failed (check API key)",
            session_id=result.session_id,
        )

    parsed = _parse_json_response(raw)
    return LLMResponse(
        raw=raw, parsed=parsed, elapsed_seconds=elapsed, model_used=model,
        error=None if parsed is not None else "unparseable JSON",
        session_id=result.session_id,
    )


def _parse_json_response(raw: str) -> Optional[Dict[str, Any]]:
    """Tolerant JSON parse: strip markdown code fences if present."""
    if not raw:
        return None
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\n?", "", s)
        s = re.sub(r"\n?```\s*$", "", s)
    if not s.startswith("{"):
        idx = s.find("{")
        if idx >= 0:
            s = s[idx:]
    try:
        return json.loads(s)
    except json.JSONDecodeError as e:
        logger.warning("dream LLM response unparseable JSON: %s | head=%r", e, raw[:200])
        return None


# ============================================================
# Digest writer
# ============================================================

class DistillEngine:
    """Writes digest rows + applies side-effects (entity upsert, commitment
    state, core block updates) common to both hourly and daily tiers."""

    def __init__(self, distilled: DistilledStore):
        self.distilled = distilled

    def write_digest(
        self,
        *,
        tier: str,
        window_start_ms: int,
        window_end_ms: int,
        generated_by: str,
        summary: str,
        key_events: Optional[List[Dict[str, Any]]] = None,
        top_apps: Optional[List[Any]] = None,
        top_topics: Optional[List[str]] = None,
        people_interacted: Optional[List[str]] = None,
        commitments_made: Optional[List[str]] = None,
        commitments_completed: Optional[List[str]] = None,
        user_state_distribution: Optional[Dict[str, Any]] = None,
        source_event_count_dialog: int = 0,
        source_event_count_screen: int = 0,
        source_event_count_connector: int = 0,
    ) -> str:
        digest_id = "dig_" + uuid.uuid4().hex[:16]
        now = int(time.time() * 1000)
        with self.distilled._conn() as conn:
            conn.execute(
                "INSERT INTO digests(digest_id, tier, window_start, window_end, "
                "generated_at, generated_by, summary, key_events, "
                "user_state_distribution, top_apps, top_topics, people_interacted, "
                "commitments_made, commitments_completed, "
                "source_event_count_dialog, source_event_count_screen, "
                "source_event_count_connector) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    digest_id, tier, window_start_ms, window_end_ms, now, generated_by,
                    summary or "",
                    json.dumps(key_events or [], ensure_ascii=False),
                    json.dumps(user_state_distribution or {}, ensure_ascii=False),
                    json.dumps(top_apps or [], ensure_ascii=False),
                    json.dumps(top_topics or [], ensure_ascii=False),
                    json.dumps(people_interacted or [], ensure_ascii=False),
                    json.dumps(commitments_made or [], ensure_ascii=False),
                    json.dumps(commitments_completed or [], ensure_ascii=False),
                    source_event_count_dialog,
                    source_event_count_screen,
                    source_event_count_connector,
                ),
            )
            conn.execute(
                "INSERT INTO digests_fts(digest_id, summary, top_topics) "
                "VALUES (?, ?, ?)",
                (digest_id, summary or "",
                 json.dumps(top_topics or [], ensure_ascii=False)),
            )
            conn.commit()
        self.distilled.audit(
            actor=generated_by, action="add", target_table="digests",
            target_id=digest_id, detail=f"tier={tier} summary[:80]={summary[:80]!r}",
        )
        return digest_id

    def upsert_entities_from_dream(
        self,
        entities: List[Dict[str, Any]],
        source: str = "dialog",
        importance_delta: float = 1.5,
    ) -> List[str]:
        """Bulk-upsert from a dream's `entities_to_upsert` field."""
        out: List[str] = []
        # Collect successful distilled-store writes and mirror them into the
        # active semantic-memory database after the loop.
        r5_mirror_queue: List[Dict[str, Any]] = []
        for ent in entities or []:
            if not isinstance(ent, dict):
                continue
            t = ent.get("type")
            name = ent.get("canonical_name") or ent.get("name")
            if not (t and name):
                continue
            try:
                eid = self.distilled.upsert_entity(
                    type_=t, canonical_name=name,
                    aliases=ent.get("aliases") or [],
                    attributes=ent.get("attributes") or {},
                    importance_delta=importance_delta,
                    source=source if source in ("dialog", "screen", "connector") else "dialog",
                )
                out.append(eid)
                r5_mirror_queue.append({
                    "type": t,
                    "canonical_name": name,
                    "distilled_entity_id": eid,
                    "aliases": ent.get("aliases") or [],
                    "attributes": ent.get("attributes") or {},
                })
            except Exception as e:
                logger.warning("upsert entity failed for %r: %s", ent, e)
        # ── Entity mirror, best-effort ───────────────────────────────
        if r5_mirror_queue:
            try:
                from ..memory.ingest_bridge import mirror_entity_to_r5
            except Exception as e:
                logger.debug(
                    "dream.distill_engine: ingest_bridge import failed (%s); skip mirror",
                    e,
                )
            else:
                for item in r5_mirror_queue:
                    mirror_entity_to_r5(
                        entity_type=item["type"],
                        canonical_name=item["canonical_name"],
                        distilled_entity_id=item["distilled_entity_id"],
                        aliases=item["aliases"],
                        attributes=item["attributes"],
                        source=source if source in ("dialog", "screen", "connector") else "dialog",
                    )
        return out

    def upsert_relations_from_dream(
        self,
        relations: List[Dict[str, Any]],
    ) -> int:
        """UPSERT entity relations from daily dream output.

        Each relation dict expected:
          - from_canonical (str, required): canonical_name of the source entity
          - from_type (str, default "person"): used to resolve entity_id when
            the entity doesn't yet exist (we auto-upsert it as a light shell)
          - to_canonical (str, required)
          - to_type (str, default "person")
          - relation_type (str, required): free-form for now
            ('collaborates_with' | 'interested_in' | 'owns' | ...)
          - evidence (str, optional): ≤200 chars verbatim quote

        Returns:
            int — number of rows that were either INSERTed or UPDATEd
            (PK update on last_observed → counts).

        Idempotency:
            PRIMARY KEY = (from_entity, to_entity, relation_type). Repeat
            calls update weight/last_observed/evidence; new evidence is
            appended (capped at 5 evidence items, like entities).
        """
        if not relations:
            return 0
        written = 0
        now = int(time.time() * 1000)

        for r in relations:
            if not isinstance(r, dict):
                continue
            from_name = (r.get("from_canonical") or "").strip()
            to_name = (r.get("to_canonical") or "").strip()
            rel_type = (r.get("relation_type") or "").strip()
            if not (from_name and to_name and rel_type):
                continue
            from_type = (r.get("from_type") or "person").strip() or "person"
            to_type = (r.get("to_type") or "person").strip() or "person"
            evidence_text = (r.get("evidence") or "").strip()[:200]

            try:
                # Resolve entity_ids — auto-upsert if missing. We mark them
                # as 'dialog'-sourced (daily is mixed source by spec; arch
                # doc allows this since 'source' is just a counter).
                from_id = self.distilled.upsert_entity(
                    type_=from_type, canonical_name=from_name,
                    aliases=[], attributes={},
                    importance_delta=0.5, source="dialog",
                )
                to_id = self.distilled.upsert_entity(
                    type_=to_type, canonical_name=to_name,
                    aliases=[], attributes={},
                    importance_delta=0.5, source="dialog",
                )

                # UPSERT entity_relations. PK = (from_entity, to_entity, relation_type).
                # On conflict: bump weight + last_observed, append evidence.
                with self.distilled._conn() as conn:
                    existing = conn.execute(
                        "SELECT weight, evidence FROM entity_relations "
                        "WHERE from_entity=? AND to_entity=? AND relation_type=?",
                        (from_id, to_id, rel_type),
                    ).fetchone()
                    if existing is None:
                        conn.execute(
                            "INSERT INTO entity_relations(from_entity, to_entity, "
                            "relation_type, weight, first_observed, last_observed, "
                            "evidence) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (
                                from_id, to_id, rel_type, 1.0, now, now,
                                json.dumps(
                                    [{"ts": now, "text": evidence_text}]
                                    if evidence_text else [],
                                    ensure_ascii=False,
                                ),
                            ),
                        )
                        written += 1
                    else:
                        cur_weight = existing["weight"] or 0.0
                        try:
                            cur_ev = json.loads(existing["evidence"] or "[]")
                        except Exception:
                            cur_ev = []
                        if evidence_text:
                            cur_ev.append({"ts": now, "text": evidence_text})
                            cur_ev = cur_ev[-5:]  # cap 5 evidence items
                        conn.execute(
                            "UPDATE entity_relations "
                            "SET weight=?, last_observed=?, evidence=? "
                            "WHERE from_entity=? AND to_entity=? AND relation_type=?",
                            (
                                cur_weight + 1.0, now,
                                json.dumps(cur_ev, ensure_ascii=False),
                                from_id, to_id, rel_type,
                            ),
                        )
                        written += 1
                    conn.commit()
            except Exception as e:
                logger.warning("upsert relation failed for %r: %s", r, e)
        return written

    def create_commitments_from_dream(
        self,
        commitments: List[Dict[str, Any]],
    ) -> List[str]:
        out: List[str] = []
        # Collect successful writes for best-effort semantic-memory mirroring.
        r5_mirror_queue: List[Dict[str, Any]] = []
        for c in commitments or []:
            if not isinstance(c, dict):
                continue
            text = c.get("text") or ""
            if not text:
                continue
            try:
                due_at_ms: Optional[int] = None
                due_iso = c.get("due_at_iso")
                if due_iso:
                    try:
                        dt = datetime.fromisoformat(str(due_iso).replace("Z", "+00:00"))
                        due_at_ms = int(dt.timestamp() * 1000)
                    except Exception:
                        due_at_ms = None
                cid = self.distilled.upsert_commitment(
                    text=text,
                    committer=c.get("committer") or "user",
                    committee=c.get("committee"),
                    due_at=due_at_ms,
                    due_type=c.get("due_type") or "open",
                    source=c.get("source") or "dialog",
                    source_event_id=c.get("source_event_id") or "",
                    importance=float(c.get("importance") or 6.0),
                )
                out.append(cid)
                r5_mirror_queue.append({
                    "distilled_commitment_id": cid,
                    "text": text,
                    "committer": c.get("committer") or "user",
                    "committee": c.get("committee"),
                    "source_event_id": c.get("source_event_id") or "",
                    "due_at_ms": due_at_ms,
                    "created_at_ms": int(time.time() * 1000),
                    "importance": float(c.get("importance") or 6.0),
                    "connector_source": (c.get("source") or "dialog"),
                })
            except Exception as e:
                logger.warning("create commitment failed for %r: %s", c, e)
        # ── Commitment mirror, best-effort ───────────────────────────
        if r5_mirror_queue:
            try:
                from ..memory.ingest_bridge import mirror_commitment_to_r5
            except Exception as e:
                logger.debug(
                    "dream.distill_engine: ingest_bridge import failed (%s); skip mirror",
                    e,
                )
            else:
                for item in r5_mirror_queue:
                    mirror_commitment_to_r5(
                        distilled_commitment_id=item["distilled_commitment_id"],
                        text=item["text"],
                        committer=item["committer"],
                        committee=item.get("committee"),
                        source_event_id=item["source_event_id"],
                        due_at_ms=item["due_at_ms"],
                        created_at_ms=item["created_at_ms"],
                        importance=item["importance"],
                        connector_source=item["connector_source"],
                    )
        return out
