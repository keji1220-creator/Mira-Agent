"""T3.2 — Daily Dream pipeline.

Legacy sidecar implementation kept for tests/backfills. Product cron now
starts a Hermes Agent Run with the daily dream RunProfile; this module should
not be treated as the official scheduled dream path.

Side effects:
  - Apply high-confidence `memory_patches` through native MEMORY.md / USER.md
    policy and audit path
  - Upsert entities from explicit model output
  - Upsert entity relations from explicit model output
  - Create commitments only from explicit model output
  - Write daily digest row
  - Audit-log every dream extraction success/failure
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..prompts import load_prompt
from ..memory import MemoryStore as L2MemoryStore, SemanticRecord
from ..screen_adapter import ScreenAdapter
from ..store import CoreStore, DialogStore, DistilledStore
from .distill_engine import DistillEngine, call_dream_llm
from tools.memory_tool import MemoryStore as NativeMemoryStore, get_memory_dir, memory_tool

logger = logging.getLogger(__name__)


class DailyDream:
    """Run the daily 4-phase dream once."""

    MEMORY_PATCH_CONFIDENCE_THRESHOLD = 0.82
    # Cap dialog excerpts for token cost and surface high-importance recent
    # turns first.
    DIALOG_EXCERPTS_FOR_DAILY = 30
    DIALOG_EXCERPT_MAX_CHARS = 600   # per-turn truncation

    def __init__(
        self,
        distilled: DistilledStore,
        dialog: DialogStore,
        screen: ScreenAdapter,
        core: CoreStore,
    ):
        self.distilled = distilled
        self.dialog = dialog
        self.screen = screen
        self.core = core
        self.engine = DistillEngine(distilled)

    def _audit_memory_patch_skip(
        self,
        *,
        model_used: str,
        dream_session_id: str,
        detail: str,
    ) -> None:
        try:
            self.distilled.audit(
                actor=f"daily_dream:{model_used}",
                action="skip",
                target_table="memory_patches",
                target_id=dream_session_id or "no_session",
                detail=detail[:200],
            )
        except Exception as e:
            logger.warning("daily memory patch skip audit failed: %s", e)

    @staticmethod
    def _read_native_memory_file(filename: str) -> str:
        path = get_memory_dir() / filename
        try:
            return path.read_text(encoding="utf-8") if path.exists() else ""
        except (OSError, UnicodeDecodeError) as e:
            logger.warning("daily native memory read failed for %s: %s", filename, e)
            return ""

    def _apply_memory_patches(
        self,
        patches: List[Dict[str, Any]],
        *,
        dream_session_id: str,
        model_used: str,
    ) -> Dict[str, int]:
        applied = 0
        skipped = 0
        if not patches:
            return {"memory_patches_applied": 0, "memory_patches_skipped": 0}

        store = NativeMemoryStore()
        store.load_from_disk()
        metadata = {
            "write_origin": "daily_dream",
            "execution_context": "background",
            "session_id": dream_session_id or "",
            "platform": "cron",
        }

        for patch in patches:
            if not isinstance(patch, dict):
                skipped += 1
                self._audit_memory_patch_skip(
                    model_used=model_used,
                    dream_session_id=dream_session_id,
                    detail=f"malformed_patch type={type(patch).__name__}",
                )
                continue
            try:
                confidence = float(patch.get("confidence") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            if confidence < self.MEMORY_PATCH_CONFIDENCE_THRESHOLD:
                skipped += 1
                self._audit_memory_patch_skip(
                    model_used=model_used,
                    dream_session_id=dream_session_id,
                    detail=f"low_confidence={confidence} target={patch.get('target')}",
                )
                continue

            action = str(patch.get("action") or "add").strip()
            target = str(patch.get("target") or "").strip()
            content = str(patch.get("content") or "").strip()
            old_text = str(patch.get("old_text") or "").strip() or None
            if action not in {"add", "replace"}:
                skipped += 1
                self._audit_memory_patch_skip(
                    model_used=model_used,
                    dream_session_id=dream_session_id,
                    detail=f"invalid_action={action} target={target}",
                )
                continue
            if target not in {"memory", "user"}:
                skipped += 1
                self._audit_memory_patch_skip(
                    model_used=model_used,
                    dream_session_id=dream_session_id,
                    detail=f"invalid_target={target} action={action}",
                )
                continue
            if not content:
                skipped += 1
                self._audit_memory_patch_skip(
                    model_used=model_used,
                    dream_session_id=dream_session_id,
                    detail=f"empty_content action={action} target={target}",
                )
                continue

            try:
                result = json.loads(memory_tool(
                    action=action,
                    target=target,
                    content=content,
                    old_text=old_text,
                    store=store,
                    metadata=metadata,
                ))
            except Exception as e:
                result = {"success": False, "error": str(e)}

            if result.get("success") and result.get("mutated") is not False:
                applied += 1
            else:
                skipped += 1
                detail = str(result.get("error") or "")
                if result.get("success") and result.get("mutated") is False:
                    detail = (
                        f"no_op action={action} target={target} "
                        f"message={str(result.get('message') or '')}"
                    )
                self._audit_memory_patch_skip(
                    model_used=model_used,
                    dream_session_id=dream_session_id,
                    detail=detail,
                )

        return {
            "memory_patches_applied": applied,
            "memory_patches_skipped": skipped,
        }

    def gather(self, day: Optional[datetime] = None) -> Dict[str, Any]:
        """Build user-payload for daily dream LLM call.

        `day` defaults to today (in local time). The window is
        [day 00:00, day 23:59:59].
        """
        d = day or datetime.now()
        day_start = d.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        day_start_ms = int(day_start.timestamp() * 1000)
        day_end_ms = int(day_end.timestamp() * 1000)

        # Today's hourly digests
        today_hourly = self.distilled.query_digests(
            tier="hourly", from_ts=day_start_ms, to_ts=day_end_ms,
        )
        # Project to LLM-friendly shape
        for h in today_hourly:
            for k in ("key_events", "top_topics", "people_interacted",
                      "user_state_distribution", "top_apps"):
                if k in h and isinstance(h[k], str):
                    try:
                        import json as _json
                        h[k] = _json.loads(h[k])
                    except Exception:
                        pass

        # active commitments at day start (LLM may transition them)
        active = (self.distilled.query_commitments(status="open") +
                  self.distilled.query_commitments(status="in_progress"))

        # Counts and excerpts of today's dialog events provide enough context
        # for the model to recognize explicit commitment language.
        today_dialog_count = 0
        today_dialog_excerpts: List[Dict[str, Any]] = []
        try:
            for sid in self.dialog.list_sessions():
                for ev in self.dialog.read_session(sid):
                    ts = ev.get("ts", 0)
                    if not (day_start_ms <= ts < day_end_ms):
                        continue
                    today_dialog_count += 1
                    content = ev.get("content") or ""
                    if isinstance(content, list):
                        # multimodal — keep text parts only
                        content = " ".join(
                            b.get("text", "") for b in content
                            if isinstance(b, dict) and b.get("type") == "text"
                        )
                    if not isinstance(content, str) or not content.strip():
                        continue
                    if len(content) > self.DIALOG_EXCERPT_MAX_CHARS:
                        content = content[: self.DIALOG_EXCERPT_MAX_CHARS] + "…"
                    today_dialog_excerpts.append({
                        "role": ev.get("role"),
                        "content": content,
                        "ts": ts,
                        "event_id": ev.get("event_id"),
                        "importance": ev.get("importance", 0),
                    })
        except Exception as e:
            logger.warning("daily gather dialog excerpts failed: %s", e)
        # Sort newest-first by ts, then cap. Higher-importance turns get
        # priority via second-level sort key.
        today_dialog_excerpts.sort(
            key=lambda x: (x.get("importance", 0), x.get("ts", 0)),
            reverse=True,
        )
        today_dialog_excerpts = today_dialog_excerpts[: self.DIALOG_EXCERPTS_FOR_DAILY]

        today_screen_count = 0
        if self.screen and self.screen.is_available():
            try:
                # quick stat: query_session_summary doesn't take a day
                # window — we approximate via large minute window
                # capped to one day
                minutes_today = max(1, int((d - day_start).total_seconds() / 60))
                summary = self.screen.query_session_summary(minutes_today)
                today_screen_count = summary.get("total_events", 0) if summary.get("available") else 0
            except Exception:
                pass

        return {
            "today_date": d.strftime("%Y-%m-%d"),
            "current_user_md": self._read_native_memory_file("USER.md"),
            "current_memory_md": self._read_native_memory_file("MEMORY.md"),
            "today_hourly_digests": today_hourly,
            "today_dialog_excerpts": today_dialog_excerpts,
            "today_dialog_event_count": today_dialog_count,
            "today_screen_event_count": today_screen_count,
            "active_commitments": [
                {
                    "commitment_id": c["commitment_id"],
                    "text": c["text"],
                    "due_at_ms": c.get("due_at"),
                    "status": c["status"],
                }
                for c in active
            ],
        }

    def run(self, day: Optional[datetime] = None) -> Dict[str, Any]:
        d = day or datetime.now()
        payload = self.gather(d)

        if not payload.get("today_hourly_digests"):
            logger.info(
                "daily dream skipped — no hourly digests for %s yet "
                "(hourly hasn't run, or no activity)",
                payload.get("today_date"),
            )
            return {
                "skipped": True, "reason": "no_hourly_digests",
                "today_date": payload["today_date"],
            }

        sp = load_prompt("daily_dream")
        resp = call_dream_llm(
            tier="daily",
            system_prompt=sp,
            user_payload=payload,
            max_tokens=4000,
            temperature=0.3,
            timeout=180.0,
        )

        if resp.parsed is None:
            logger.warning(
                "daily dream LLM unparseable (model=%s err=%s head=%r)",
                resp.model_used, resp.error, resp.raw[:200],
            )
            # Record parse failures so operators can diagnose extraction
            # without relying on transient process logs.
            try:
                self.distilled.audit(
                    actor=f"daily_dream:{resp.model_used}",
                    action="add",
                    target_table="audit_log",
                    target_id=resp.session_id or "no_session",
                    detail=(
                        f"dream_extract_failed: {resp.error or 'unparseable'} "
                        f"raw_head={resp.raw[:160]!r}"
                    ),
                )
            except Exception as e:
                logger.warning("daily dream failure audit_log write failed: %s", e)
            return {
                "skipped": False, "wrote_digest": False,
                "error": resp.error or "unparseable",
                "model": resp.model_used,
                "elapsed_seconds": resp.elapsed_seconds,
                "dream_session_id": resp.session_id,
            }

        out = resp.parsed

        # Side effects
        applied: Dict[str, Any] = {}

        # 1. Durable long-term memory writes go through native memory policy.
        applied.update(self._apply_memory_patches(
            out.get("memory_patches") or [],
            dream_session_id=resp.session_id or "",
            model_used=resp.model_used,
        ))

        # 3. entities upsert
        eids = self.engine.upsert_entities_from_dream(
            out.get("entities_to_upsert") or [], source="dialog",
            importance_delta=2.0,  # daily is more authoritative than hourly
        )
        applied["entities_upserted"] = len(eids)

        # 3b. Persist explicitly extracted entity relations. Empty model
        # output is valid and results in no writes.
        rel_count = self.engine.upsert_relations_from_dream(
            out.get("relations_to_upsert") or [],
        )
        applied["relations_upserted"] = rel_count

        # 4. commitments — create new ones only from explicit model output.
        # No keyword fallback: commitments are user-facing operational facts,
        # so a dream may leave this empty and let heartbeat/chat reason later.
        cids = self.engine.create_commitments_from_dream(
            out.get("commitments_to_create") or [],
        )
        applied["commitments_created"] = len(cids)

        # 4c. Record an extraction summary without requiring cross-table joins.
        try:
            self.distilled.audit(
                actor=f"daily_dream:{resp.model_used}",
                action="add",
                target_table="audit_log",
                target_id=resp.session_id or "no_session",
                detail=(
                    f"dream_extract_ok: commitments={len(cids)} "
                    f"(explicit={len(cids)}) "
                    f"entities={len(eids)} relations={rel_count}"
                ),
            )
        except Exception as e:
            logger.warning("daily dream success audit_log write failed: %s", e)

        # 5. commitments — status transitions
        status_changes = out.get("commitments_status_changes") or []
        applied_status = 0
        for sc in status_changes:
            if not isinstance(sc, dict):
                continue
            cid = sc.get("commitment_id")
            new_status = sc.get("new_status")
            if not cid or new_status not in (
                "open", "in_progress", "completed", "failed", "canceled", "forgotten"
            ):
                continue
            try:
                with self.distilled._conn() as conn:
                    conn.execute(
                        "UPDATE commitments SET status=?, status_changed_at=? "
                        "WHERE commitment_id=?",
                        (new_status, int(time.time() * 1000), cid),
                    )
                    conn.commit()
                self.distilled.audit(
                    actor=f"daily_dream:{resp.model_used}", action="replace",
                    target_table="commitments", target_id=cid,
                    detail=f"status→{new_status} ({sc.get('evidence', '')[:80]})",
                )
                applied_status += 1
            except Exception as e:
                logger.warning("commit status change failed for %s: %s", cid, e)
        applied["commitments_status_changed"] = applied_status

        # 6. write daily digest row
        day_start = d.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        digest_id = self.engine.write_digest(
            tier="daily",
            window_start_ms=int(day_start.timestamp() * 1000),
            window_end_ms=int(day_end.timestamp() * 1000),
            generated_by=f"daily_dream:{resp.model_used}",
            summary=str(out.get("daily_summary") or ""),
            key_events=out.get("key_events") or [],
            top_topics=out.get("top_topics") or [],
            people_interacted=out.get("people_interacted") or [],
            commitments_made=cids,
            source_event_count_dialog=payload.get("today_dialog_event_count", 0),
            source_event_count_screen=payload.get("today_screen_event_count", 0),
        )
        applied["digest_id"] = digest_id
        summary_record_id = self._write_daily_summary_record(
            today_date=payload["today_date"],
            summary=str(out.get("daily_summary") or ""),
            digest_id=digest_id,
            model_used=resp.model_used,
            dream_session_id=resp.session_id or "",
        )
        if summary_record_id:
            applied["daily_summary_record_id"] = summary_record_id

        # Link the dream LLM call's session_id back into the digest row so
        # we can trace "which deepseek-v4-pro call produced this daily
        # digest" later via the native session JSON file.
        if resp.session_id:
            try:
                with self.distilled._conn() as conn:
                    conn.execute(
                        "UPDATE digests SET dream_session_id=? WHERE digest_id=?",
                        (resp.session_id, digest_id),
                    )
                    conn.commit()
            except Exception as e:
                logger.warning("daily post-process digest link failed: %s", e)

        return {
            "skipped": False, "wrote_digest": True,
            "today_date": payload["today_date"],
            "model": resp.model_used,
            "elapsed_seconds": resp.elapsed_seconds,
            **applied,
        }

    def _write_daily_summary_record(
        self,
        *,
        today_date: str,
        summary: str,
        digest_id: str,
        model_used: str,
        dream_session_id: str,
    ) -> Optional[str]:
        body = summary.strip()
        if not body:
            return None
        now_ms = int(time.time() * 1000)
        record_id = f"sem_daily_{today_date.replace('-', '')}"
        try:
            store = L2MemoryStore()
            try:
                store.upsert_semantic_record(SemanticRecord(
                    id=record_id,
                    record_type="daily_summary",
                    title=f"Daily summary {today_date}",
                    body=body,
                    source="dream",
                    writer_type="agent",
                    confidence=0.9,
                    subject_type="day",
                    subject_id=today_date,
                    source_session_id=dream_session_id or None,
                    observed_at=now_ms,
                    created_at=now_ms,
                    updated_at=now_ms,
                    meta={
                        "digest_id": digest_id,
                        "model": model_used,
                        "today_date": today_date,
                    },
                ))
            finally:
                store.close()
        except Exception as e:  # noqa: BLE001
            logger.warning("daily summary semantic record write failed: %s", e)
            return None
        return record_id
