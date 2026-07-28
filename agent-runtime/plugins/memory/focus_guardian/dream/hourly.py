"""T3.1 + T3.3 — Hourly digest pipeline.

Per ARCHITECTURE.md:
  T3.1: hourly digest (cheap LLM call per hour)
  T3.3: digests + entity extraction wired into screen events

Combined here because both are "read last 1h, distill, write digests +
upsert entities" — same gather/LLM/write loop.

Flow:
  1. gather: ScreenAdapter.query_session_summary(60) +
            ScreenAdapter.query_recent(60, max=20) [signal samples] +
            recent dialog turns from L1 jsonl
  2. LLM call (cheap tier) with hourly_digest.md SP
  3. parse JSON; write digest row + upsert extracted entities (source="screen"
     for screen-derived ones, "dialog" for dialog-derived)
  4. write entity_event_refs for traceability
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..prompts import load_prompt
from ..screen_adapter import ScreenAdapter
from ..store import DialogStore, DistilledStore
from .distill_engine import DistillEngine, call_dream_llm

logger = logging.getLogger(__name__)


def _sanitize_screen_sample_for_llm(sample: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "ts": sample.get("ts"),
        "app_name": sample.get("app_name"),
        "screenshot_available": bool(sample.get("screenshot_path")),
    }


class HourlyDigest:
    """Run an hourly digest: gather → LLM → write."""

    SCREEN_SAMPLES_FOR_LLM = 20
    DIALOG_EXCERPTS_FOR_LLM = 10
    MIN_EVENTS_TO_RUN = 5  # below this: skip — not enough signal

    def __init__(
        self,
        distilled: DistilledStore,
        dialog: DialogStore,
        screen: ScreenAdapter,
    ):
        self.distilled = distilled
        self.dialog = dialog
        self.screen = screen
        self.engine = DistillEngine(distilled)

    def gather(self, window_minutes: int = 60) -> Dict[str, Any]:
        """Build the user-payload JSON for the hourly LLM call."""
        end = datetime.now()
        start = end - timedelta(minutes=window_minutes)

        screen_summary: Dict[str, Any] = {}
        screen_samples: List[Dict[str, Any]] = []
        if self.screen and self.screen.is_available():
            screen_summary = self.screen.query_session_summary(window_minutes)
            screen_samples = self.screen.query_recent(
                minutes_back=window_minutes,
                max_results=self.SCREEN_SAMPLES_FOR_LLM,
            )
            # Screen memory stays screenshot-first. Do not pass AX/OCR/web text
            # into the dream prompt; keep only light frame metadata plus a
            # boolean saying a local screenshot exists.
            screen_samples = [
                _sanitize_screen_sample_for_llm(s)
                for s in screen_samples
                if isinstance(s, dict)
            ]

        # Dialog excerpts: gather from all sessions touched in window
        # (dialog jsonl files have session_id name; ts inside each event)
        dialog_excerpts = self._gather_dialog_excerpts(start, end)

        return {
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "screen_summary": screen_summary,
            "screen_event_samples": screen_samples,
            "dialog_excerpts": dialog_excerpts,
        }

    def _gather_dialog_excerpts(
        self, start: datetime, end: datetime,
    ) -> List[Dict[str, Any]]:
        """Read recent dialog events from jsonl files in window."""
        out: List[Dict[str, Any]] = []
        start_ms = int(start.timestamp() * 1000)
        end_ms = int(end.timestamp() * 1000)
        try:
            for sid in self.dialog.list_sessions():
                events = self.dialog.read_session(sid)
                for e in events:
                    ts = e.get("ts", 0)
                    if start_ms <= ts <= end_ms:
                        content = e.get("content") or ""
                        if isinstance(content, list):
                            # multimodal — take only text parts
                            content = " ".join(
                                b.get("text", "") for b in content
                                if isinstance(b, dict) and b.get("type") == "text"
                            )
                        # Cap individual content length; LLM doesn't need full
                        if isinstance(content, str) and len(content) > 600:
                            content = content[:600] + "…"
                        out.append({
                            "role": e.get("role"),
                            "content": content,
                            "importance": e.get("importance", 0),
                            "ts": ts,
                            "event_id": e.get("event_id"),
                        })
        except Exception as e:
            logger.warning("gather dialog excerpts failed: %s", e)
        # Sort newest first; cap
        out.sort(key=lambda x: x.get("ts", 0), reverse=True)
        return out[: self.DIALOG_EXCERPTS_FOR_LLM]

    def run(self, window_minutes: int = 60) -> Dict[str, Any]:
        """Full hourly run. Returns a status dict (for logs / tests).

        Idempotent at the hour level via uniqueness of window_start
        (we don't currently dedupe — operator can run manually for
        backfill; cron is once-per-hour normally).
        """
        end = datetime.now()
        start = end - timedelta(minutes=window_minutes)
        payload = self.gather(window_minutes)

        total_screen = (payload.get("screen_summary") or {}).get("total_events", 0)
        total_dialog = len(payload.get("dialog_excerpts") or [])
        total = total_screen + total_dialog

        if total < self.MIN_EVENTS_TO_RUN:
            logger.info(
                "hourly digest skipped — only %d events in last %dmin "
                "(threshold=%d)", total, window_minutes, self.MIN_EVENTS_TO_RUN,
            )
            return {
                "skipped": True, "reason": "below_min_events_threshold",
                "total_events": total,
            }

        sp = load_prompt("hourly_digest")
        resp = call_dream_llm(
            tier="hourly",
            system_prompt=sp,
            user_payload=payload,
            max_tokens=1500,
            temperature=0.2,
            timeout=90.0,
        )

        if resp.parsed is None:
            logger.warning(
                "hourly LLM returned unparseable response (model=%s, error=%s, raw[:200]=%r)",
                resp.model_used, resp.error, resp.raw[:200],
            )
            return {
                "skipped": False, "wrote_digest": False,
                "error": resp.error or "unparseable",
                "elapsed_seconds": resp.elapsed_seconds,
                "model": resp.model_used,
                "dream_session_id": resp.session_id,
            }

        out = resp.parsed
        digest_id = self.engine.write_digest(
            tier="hourly",
            window_start_ms=int(start.timestamp() * 1000),
            window_end_ms=int(end.timestamp() * 1000),
            generated_by=f"hourly:{resp.model_used}",
            summary=str(out.get("summary") or ""),
            key_events=out.get("key_events") or [],
            top_apps=(payload.get("screen_summary") or {}).get("top_apps") or [],
            top_topics=out.get("top_topics") or [],
            people_interacted=out.get("people_interacted") or [],
            user_state_distribution={
                "session_state": (payload.get("screen_summary") or {}).get("session_state"),
            },
            source_event_count_dialog=total_dialog,
            source_event_count_screen=total_screen,
        )

        # Upsert entities only when dialog is the dominant source. Screen
        # memory stays sparse and source-referenced: screenshots/screen samples
        # can shape a digest, but screen-only inference must not create
        # people/project graph facts.
        entity_source = "screen" if total_screen > total_dialog else "dialog"
        if entity_source == "screen":
            eids: List[str] = []
        else:
            eids = self.engine.upsert_entities_from_dream(
                out.get("extracted_entities") or [], source=entity_source,
            )

        # Link the dream LLM call's session_id back into the digest row so
        # we can trace which model call produced this digest later. The
        # digests.dream_session_id field points at the native
        # session JSON file in ~/.focusguardian/sessions/ if anyone needs it.
        if resp.session_id:
            try:
                with self.engine.distilled._conn() as conn:
                    conn.execute(
                        "UPDATE digests SET dream_session_id=? WHERE digest_id=?",
                        (resp.session_id, digest_id),
                    )
                    conn.commit()
            except Exception as e:
                logger.warning("hourly post-process digest link failed: %s", e)

        return {
            "skipped": False, "wrote_digest": True,
            "digest_id": digest_id,
            "entities_upserted": len(eids),
            "elapsed_seconds": resp.elapsed_seconds,
            "model": resp.model_used,
            "total_events": total,
            "dream_session_id": resp.session_id,
        }
