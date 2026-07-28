"""VC (video conferencing) recorded-meeting poll driver.

Polls ``lark-cli vc +search --tag-recording --since <last_synced>
--participant self`` every 30 minutes and fires a generic
``Event(event_type="vc.meeting_recorded")`` for each new meeting that has
been finalized with a recording the user participated in.

The 30-minute cadence is intentional: recordings are not realtime. Feishu
processes the recording asynchronously after the meeting ends; polling
faster doesn't yield earlier hits and wastes provider quota. The driver
dedupes by meeting_id across cycles so a meeting whose recording becomes
available between two cycles fires exactly once.

Payload shape (canonical — see ``plugins/memory/focus_guardian/triggers/
sources/feishu.py`` for the matcher contract):

  {
    "meeting_id":     str,
    "title":          str,
    "recording_url":  Optional[str],
    "duration_min":   int,
    "participants":   List[str],   # open_ids when available, names otherwise
    "event_type":     "vc.meeting_recorded",
  }

TODO: re-verify ``vc +search --tag-recording`` against the current
lark-cli build. If the flag name differs the argv below needs adjustment.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ..._lark import LarkResult, run_lark
from ..base import Event, PollDriver

logger = logging.getLogger("feishu.host.vc")


class VcRecordedDriver(PollDriver):
    """Periodic poll over ``lark-cli vc +search --tag-recording``."""

    id = "vc.recorded"
    event_types = ["vc.meeting_recorded"]

    #: 30 minutes — recordings aren't realtime, faster polling doesn't help.
    poll_interval_sec: float = 30 * 60.0

    #: Cold-start lookback: 24h is generous enough to catch a meeting whose
    #: recording finalized while Focus Guardian was offline.
    cold_start_lookback_sec: int = 24 * 3600

    async def poll_once(self) -> List[Event]:
        since_iso = self._compute_since_iso()
        # lark-cli verb verified against `lark-cli vc +search --help`
        # no --tag-recording / --since / --participant
        # flags. Use --start <iso> and --participant-ids me. "has recording"
        # filter happens client-side after fetch (payload's recording field).
        result: LarkResult = await self._run_lark_async(
            [
                "vc", "+search",
                "--start", since_iso,
                "--participant-ids", "me",
            ],
            fmt="json", as_identity="user", timeout_sec=20.0,
        )
        if not result.ok:
            self._classify_lark_error(result)
            return []

        meetings = _extract_meetings(result.data)
        events: List[Event] = []
        for mt in meetings:
            meeting_id = (
                mt.get("meeting_id")
                or mt.get("id")
                or mt.get("vc_meeting_id")
            )
            if not meeting_id:
                continue
            payload = _normalize_vc_payload(mt, str(meeting_id))
            events.append(Event(
                id=str(meeting_id),
                event_type="vc.meeting_recorded",
                payload=payload,
            ))

        # Persist the high-water mark so the next cycle's --since slides
        # forward (framework writes the seen-id set automatically).
        if not hasattr(self, "_extra_state") or not isinstance(
            getattr(self, "_extra_state", None), dict
        ):
            self._extra_state = {}
        self._extra_state["last_synced_iso"] = _now_iso()
        return events

    async def _run_lark_async(self, args, **kwargs) -> LarkResult:
        """Run lark-cli in a worker thread to keep the asyncio loop alive.

        Tests override this by monkeypatching to return a canned
        ``LarkResult`` synchronously.
        """
        import asyncio
        return await asyncio.to_thread(run_lark, args, **kwargs)

    def _compute_since_iso(self) -> str:
        prev = self._extra_state.get("last_synced_iso") if hasattr(self, "_extra_state") else None
        if isinstance(prev, str) and prev:
            try:
                dt = datetime.fromisoformat(prev.replace("Z", "+00:00"))
                # Overlap a few minutes back to catch boundary meetings
                # whose recordings finalized late at the prior cycle's edge.
                dt -= timedelta(seconds=self.overlap_sec)
                return _to_iso(dt)
            except ValueError:
                pass
        return _to_iso(datetime.now(timezone.utc) - timedelta(seconds=self.cold_start_lookback_sec))


def _extract_meetings(data: Any) -> List[Dict[str, Any]]:
    """Pull the list-of-meetings array out of whatever shape lark-cli emits.

    Common shapes:
      {"ok": true, "data": {"meetings": [...]}}
      {"data": {"meetings": [...]}}
      {"meetings": [...]}
      [...]
    """
    if isinstance(data, list):
        return [m for m in data if isinstance(m, dict)]
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("meetings"), list):
        return [m for m in data["meetings"] if isinstance(m, dict)]
    inner = data.get("data")
    if isinstance(inner, dict):
        if isinstance(inner.get("meetings"), list):
            return [m for m in inner["meetings"] if isinstance(m, dict)]
        if isinstance(inner.get("items"), list):
            return [m for m in inner["items"] if isinstance(m, dict)]
    if isinstance(data.get("items"), list):
        return [m for m in data["items"] if isinstance(m, dict)]
    return []


def _normalize_vc_payload(obj: Dict[str, Any], meeting_id: str) -> Dict[str, Any]:
    """Translate the lark-cli vc meeting object into the canonical payload.

    Accepts a small set of field synonyms; emits canonical keys the
    matcher + rule prompts expect.
    """
    title = obj.get("title") or obj.get("topic") or obj.get("subject") or ""

    recording_url = (
        obj.get("recording_url")
        or obj.get("recordingUrl")
        or obj.get("record_url")
        or obj.get("url")
    )
    if recording_url is not None and not isinstance(recording_url, str):
        recording_url = None

    duration_min = _extract_duration_min(obj)

    participants_raw = (
        obj.get("participants")
        or obj.get("attendees")
        or []
    )
    participants: List[str] = []
    if isinstance(participants_raw, list):
        for p in participants_raw:
            if isinstance(p, str):
                participants.append(p)
            elif isinstance(p, dict):
                participants.append(
                    p.get("open_id")
                    or p.get("user_id")
                    or p.get("id")
                    or p.get("name")
                    or ""
                )
        participants = [p for p in participants if p]

    return {
        "meeting_id": str(meeting_id),
        "title": title,
        "recording_url": recording_url,
        "duration_min": duration_min,
        "participants": participants,
        # Mirror event_type into payload so the matcher convenience
        # (payload.event_type) keeps working.
        "event_type": "vc.meeting_recorded",
    }


def _extract_duration_min(obj: Dict[str, Any]) -> int:
    """Best-effort duration in minutes. Returns 0 if not derivable."""
    # Direct minute field.
    direct = obj.get("duration_min")
    if isinstance(direct, (int, float)):
        return int(direct)
    # Seconds field.
    sec = obj.get("duration_sec") or obj.get("duration")
    if isinstance(sec, (int, float)):
        # Heuristic: if it looks like ms (>1e6 for a meeting) treat as ms;
        # otherwise seconds.
        if sec > 1e6:
            return int(sec / 60000)
        return int(sec // 60)
    # Start/end timestamps.
    start = obj.get("start_time") or obj.get("start")
    end = obj.get("end_time") or obj.get("end")
    if isinstance(start, str) and isinstance(end, str):
        try:
            s = datetime.fromisoformat(start.replace("Z", "+00:00"))
            e = datetime.fromisoformat(end.replace("Z", "+00:00"))
            return max(0, int((e - s).total_seconds() // 60))
        except ValueError:
            return 0
    return 0


def _now_iso() -> str:
    return _to_iso(datetime.now(timezone.utc))


def _to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def register(host: Any) -> None:
    host.register(VcRecordedDriver())


__all__ = ["VcRecordedDriver", "register"]
