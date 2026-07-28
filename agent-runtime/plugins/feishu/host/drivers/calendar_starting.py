"""Calendar starting-soon driver — fires N minutes before each event.

Polls ``lark-cli calendar +agenda --start today --end tomorrow --format json``
every 60s. For each event whose ``start_time`` falls inside the rolling
``[now, now + minutes_before]`` window, emits one ``calendar.event_starting``
trigger.

Dedupe key is ``evt_starting_{event_id}_{slot}`` where ``slot`` is the
floor of ``minutes_before`` in minutes — this guarantees we fire ONCE per
event per pre-start window even though we poll every 60s. (If the user
configures multiple rules with different ``minutes_before`` values, each
slot fires independently — that's intentional: a "5 min before" rule and
a "15 min before" rule should both surface.)

Rules may override ``minutes_before`` via ``when.minutes_before``; default
is 5.

See ``ARCHITECTURE.md`` for the framework
contract.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..._lark import run_lark
from ..base import Event, PollDriver

logger = logging.getLogger("feishu.host.calendar")

DEFAULT_MINUTES_BEFORE = 5


class CalendarStartingPollDriver(PollDriver):
    """Fires ``calendar.event_starting`` events when a meeting is about
    to start.

    Default poll cadence is 60s; the resolution of the "about to start"
    window is therefore 60s. The default lookahead is 5 minutes; rules
    can override via ``when.minutes_before``.
    """

    id = "calendar.starting"
    event_types = ["calendar.event_starting"]
    poll_interval_sec: float = 60.0

    async def poll_once(self) -> List[Event]:
        # lark-cli verb verified against `lark-cli calendar +agenda --help`
        # --start/--end accept ISO 8601 / YYYY-MM-DD,
        # not relative tokens like "today"/"tomorrow". Compute concrete dates.
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        _now = _dt.now(_tz.utc)
        result = run_lark(
            [
                "calendar", "+agenda",
                "--start", _now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "--end", (_now + _td(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ],
            fmt="json",
            as_identity="user",
            timeout_sec=20.0,
        )
        if not result.ok:
            self._classify_lark_error(result)
            return []

        events_raw = _extract_events_list(result.data)
        if not events_raw:
            return []

        now_ms = int(time.time() * 1000)
        # Compute the max minutes_before across active rules so we look
        # ahead far enough for every rule. If no rule specifies, fall
        # back to the default.
        rules = self._load_rules_for_source()
        windows_min = sorted({_minutes_before_from_rule(r) for r in rules
                              if (getattr(r, "when", None) or {}).get("event")
                              == "calendar.event_starting"})
        if not windows_min:
            windows_min = [DEFAULT_MINUTES_BEFORE]
        max_window_min = max(windows_min)

        out: List[Event] = []
        for raw in events_raw:
            event_id = _event_id(raw)
            if not event_id:
                continue
            start_ms = _parse_start_ms(raw)
            if start_ms is None:
                continue

            delta_ms = start_ms - now_ms
            if delta_ms < 0:
                continue  # already started
            # Only fire when the event is inside the largest configured
            # window; per-window matching happens via the rule's
            # when.minutes_before condition in the matcher.
            if delta_ms > max_window_min * 60 * 1000:
                continue

            # Fire one Event per matching slot so deduplication tracks
            # each window independently. The router will match the rule
            # whose minutes_before matches the slot.
            for slot_min in windows_min:
                if delta_ms <= slot_min * 60 * 1000:
                    out.append(Event(
                        id=f"evt_starting_{event_id}_{slot_min}",
                        event_type="calendar.event_starting",
                        payload={
                            "event_id": event_id,
                            "title": raw.get("summary") or raw.get("title") or "",
                            "start_time": raw.get("start_time") or raw.get("start") or "",
                            "end_time": raw.get("end_time") or raw.get("end") or "",
                            "location": _stringify_location(raw),
                            "attendees": _attendees_summary(raw),
                            "minutes_before": slot_min,
                            "event_type": "calendar.event_starting",
                        },
                        fired_at_ms=now_ms,
                    ))
        return out


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _extract_events_list(data: Any) -> List[Dict[str, Any]]:
    """The lark-cli envelope varies; try common shapes."""
    if not data:
        return []
    if isinstance(data, list):
        return [e for e in data if isinstance(e, dict)]
    if isinstance(data, dict):
        # {"data": {"events": [...]}}, {"events": [...]}, {"data": [...]}
        for key in ("events", "items", "data"):
            v = data.get(key)
            if isinstance(v, list):
                return [e for e in v if isinstance(e, dict)]
            if isinstance(v, dict):
                inner = v.get("events") or v.get("items")
                if isinstance(inner, list):
                    return [e for e in inner if isinstance(e, dict)]
    return []


def _event_id(raw: Dict[str, Any]) -> str:
    return str(raw.get("event_id") or raw.get("id") or "").strip()


def _parse_start_ms(raw: Dict[str, Any]) -> Optional[int]:
    """Return the event start time in epoch milliseconds, or None."""
    start = raw.get("start_time") or raw.get("start") or raw.get("startTime")
    if isinstance(start, dict):
        # {"timestamp": "1715670000"} (seconds) or {"date_time": "..."}
        ts = start.get("timestamp")
        if ts is not None:
            try:
                # epoch seconds → ms
                return int(float(str(ts)) * 1000)
            except (TypeError, ValueError):
                return None
        dt = start.get("date_time") or start.get("datetime")
        if isinstance(dt, str):
            return _parse_iso_ms(dt)
        return None
    if isinstance(start, (int, float)):
        # heuristic: < 10^12 ⇒ seconds; else ms.
        return int(start * 1000) if start < 1e12 else int(start)
    if isinstance(start, str):
        s = start.strip()
        if not s:
            return None
        if s.isdigit():
            n = int(s)
            return n * 1000 if n < 1_000_000_000_000 else n
        return _parse_iso_ms(s)
    return None


def _parse_iso_ms(s: str) -> Optional[int]:
    try:
        # accept 2030-01-15T14:00:00+08:00 and 2030-01-15T14:00:00Z
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except (TypeError, ValueError):
        return None


def _stringify_location(raw: Dict[str, Any]) -> str:
    loc = raw.get("location")
    if isinstance(loc, str):
        return loc
    if isinstance(loc, dict):
        return str(loc.get("name") or loc.get("address") or "")
    return ""


def _attendees_summary(raw: Dict[str, Any]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for a in (raw.get("attendees") or []):
        if not isinstance(a, dict):
            continue
        out.append({
            "id": str(a.get("attendee_id") or a.get("open_id") or a.get("id") or ""),
            "name": str(a.get("display_name") or a.get("name") or ""),
            "rsvp_status": str(a.get("rsvp_status") or a.get("status") or ""),
        })
    return out


def _minutes_before_from_rule(rule: Any) -> int:
    when = getattr(rule, "when", None) or {}
    raw = when.get("minutes_before")
    try:
        if raw is None:
            return DEFAULT_MINUTES_BEFORE
        v = int(raw)
        if v <= 0:
            return DEFAULT_MINUTES_BEFORE
        return v
    except (TypeError, ValueError):
        return DEFAULT_MINUTES_BEFORE


def register(host: Any) -> None:
    host.register(CalendarStartingPollDriver())


__all__ = ["CalendarStartingPollDriver", "register"]
