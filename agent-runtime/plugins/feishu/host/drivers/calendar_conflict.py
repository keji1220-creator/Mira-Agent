"""Calendar conflict driver — detects overlapping accepted events.

Polls ``lark-cli calendar +freebusy --user-id self --start today
--end +7d --format json`` every 10 minutes. From the returned busy
intervals, identifies pairs of events whose time ranges overlap and
fires ``calendar.conflict`` for each unique overlapping pair.

Dedup key is ``conflict:{a_id}:{b_id}`` with the two event ids sorted
lexicographically — so the same conflicting pair only surfaces once
across all cycles until the framework's seen-set rotates out.

When freebusy doesn't expose event ids per busy interval, this driver
falls back to a deterministic synthetic id based on the start_time
of each busy block so the dedup invariant still holds.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from ..._lark import run_lark
from ..base import Event, PollDriver

logger = logging.getLogger("feishu.host.calendar")


class CalendarConflictPollDriver(PollDriver):
    """Surface schedule conflicts in my next 7 days."""

    id = "calendar.conflict"
    event_types = ["calendar.conflict"]
    #: 10 min cadence — conflicts only change as events are added/RSVP'd.
    poll_interval_sec: float = 600.0

    async def poll_once(self) -> List[Event]:
        # lark-cli verb verified against `lark-cli calendar +freebusy --help`
        # --user-id wants an open_id (omit for self);
        # --start/--end need ISO 8601 or YYYY-MM-DD, not "today"/"+7d".
        _now = datetime.now(timezone.utc)
        result = run_lark(
            [
                "calendar", "+freebusy",
                "--start", _now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "--end", (_now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ],
            fmt="json",
            as_identity="user",
            timeout_sec=20.0,
        )
        if not result.ok:
            self._classify_lark_error(result)
            return []

        busy_intervals = _extract_busy(result.data)
        if len(busy_intervals) < 2:
            return []

        # Sort by start time so overlap detection is linear in pair count
        # (we still emit every pair, not just consecutive — but the sort
        # bounds the candidate count to "events still active at this t").
        busy_intervals.sort(key=lambda it: it["start_ms"])

        now_ms = int(time.time() * 1000)
        out: List[Event] = []
        n = len(busy_intervals)
        for i in range(n):
            a = busy_intervals[i]
            for j in range(i + 1, n):
                b = busy_intervals[j]
                # Sorted by start_ms; once b starts after a ends, no
                # further b can overlap a.
                if b["start_ms"] >= a["end_ms"]:
                    break
                overlap_start = max(a["start_ms"], b["start_ms"])
                overlap_end = min(a["end_ms"], b["end_ms"])
                if overlap_end <= overlap_start:
                    continue
                a_id, b_id = sorted([a["event_id"], b["event_id"]])
                out.append(Event(
                    id=f"conflict:{a_id}:{b_id}",
                    event_type="calendar.conflict",
                    payload={
                        "event_a": {
                            "event_id": a["event_id"],
                            "title": a.get("title", ""),
                            "start_time": _ms_to_iso(a["start_ms"]),
                            "end_time": _ms_to_iso(a["end_ms"]),
                        },
                        "event_b": {
                            "event_id": b["event_id"],
                            "title": b.get("title", ""),
                            "start_time": _ms_to_iso(b["start_ms"]),
                            "end_time": _ms_to_iso(b["end_ms"]),
                        },
                        "overlap_start": _ms_to_iso(overlap_start),
                        "overlap_end": _ms_to_iso(overlap_end),
                        "event_type": "calendar.conflict",
                    },
                    fired_at_ms=now_ms,
                ))
        return out


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _extract_busy(data: Any) -> List[Dict[str, Any]]:
    """Normalize freebusy output → list of {event_id, title, start_ms, end_ms}.

    Accepts a few common envelope shapes; defensive against partial
    fields. Returns only intervals with valid start_ms < end_ms.
    """
    raw_list: List[Dict[str, Any]] = []
    if isinstance(data, list):
        raw_list = [e for e in data if isinstance(e, dict)]
    elif isinstance(data, dict):
        for key in ("freebusy", "busy", "items", "intervals", "data"):
            v = data.get(key)
            if isinstance(v, list):
                raw_list = [e for e in v if isinstance(e, dict)]
                break
            if isinstance(v, dict):
                inner = v.get("freebusy") or v.get("busy") or v.get("items")
                if isinstance(inner, list):
                    raw_list = [e for e in inner if isinstance(e, dict)]
                    break

    out: List[Dict[str, Any]] = []
    for idx, raw in enumerate(raw_list):
        start_ms = _parse_time_ms(
            raw.get("start_time") or raw.get("start") or raw.get("startTime"),
        )
        end_ms = _parse_time_ms(
            raw.get("end_time") or raw.get("end") or raw.get("endTime"),
        )
        if start_ms is None or end_ms is None or end_ms <= start_ms:
            continue
        event_id = str(
            raw.get("event_id") or raw.get("id") or f"busy_{idx}_{start_ms}"
        )
        out.append({
            "event_id": event_id,
            "title": str(raw.get("summary") or raw.get("title") or ""),
            "start_ms": start_ms,
            "end_ms": end_ms,
        })
    return out


def _parse_time_ms(v: Any) -> Optional[int]:
    if isinstance(v, dict):
        ts = v.get("timestamp")
        if ts is not None:
            try:
                return int(float(str(ts)) * 1000)
            except (TypeError, ValueError):
                return None
        dt = v.get("date_time") or v.get("datetime")
        if isinstance(dt, str):
            return _parse_iso_ms(dt)
        return None
    if isinstance(v, (int, float)):
        return int(v * 1000) if v < 1e12 else int(v)
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        if s.isdigit():
            n = int(s)
            return n * 1000 if n < 1_000_000_000_000 else n
        return _parse_iso_ms(s)
    return None


def _parse_iso_ms(s: str) -> Optional[int]:
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except (TypeError, ValueError):
        return None


def _ms_to_iso(ms: int) -> str:
    dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def register(host: Any) -> None:
    host.register(CalendarConflictPollDriver())


__all__ = ["CalendarConflictPollDriver", "register"]
