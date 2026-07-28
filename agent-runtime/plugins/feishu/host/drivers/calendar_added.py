"""Calendar event-added driver — surfaces new invitations.

Polls ``lark-cli calendar events +search-event --since <last_synced>
--as-attendee=me --format json`` every 10 minutes. For each event in
the result that we haven't seen before, fires
``calendar.event_added``. The framework's dedup-by-id keeps the same
``event_id`` from re-firing across cycles.

``last_synced`` is persisted in ``_extra_state["last_sync_ms"]`` so a
restart picks up only events added since the previous run (with a
small overlap window for clock-skew tolerance).
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..._lark import run_lark
from ..base import Event, PollDriver

logger = logging.getLogger("feishu.host.calendar")

#: Default overlap on each sync window (ms). 60s of overlap absorbs clock
#: skew + lark-cli rounding without re-firing events thanks to the
#: framework's dedup-by-id.
DEFAULT_OVERLAP_MS = 60_000


class CalendarAddedPollDriver(PollDriver):
    """Fires ``calendar.event_added`` for every event newly added to my
    calendar as an attendee."""

    id = "calendar.added"
    event_types = ["calendar.event_added"]
    #: 10 min cadence — invitations are not realtime-sensitive.
    poll_interval_sec: float = 600.0

    async def poll_once(self) -> List[Event]:
        now_ms = int(time.time() * 1000)
        last_sync_ms = int(self._extra_state.get("last_sync_ms") or 0)
        if last_sync_ms <= 0:
            # Cold start: look back 24h so a freshly-installed agent
            # doesn't fire on a full backlog OR miss too much.
            last_sync_ms = now_ms - 24 * 3600 * 1000

        since_iso = _ms_to_iso(max(0, last_sync_ms - DEFAULT_OVERLAP_MS))
        # lark-cli verb verified against `lark-cli calendar events search_event --help`
        # + `--dry-run` smoke: no `+search-event`
        # shortcut. Raw `calendar events search_event` requires `calendar_id`
        # in --params (smoke: "missing required path parameter: calendar_id").
        # "primary" maps to the user's main calendar.
        result = run_lark(
            ["calendar", "events", "search_event"],
            params={"calendar_id": "primary", "start_time": since_iso},
            fmt="json",
            as_identity="user",
            timeout_sec=20.0,
        )
        if not result.ok:
            self._classify_lark_error(result)
            return []

        events_raw = _extract_events_list(result.data)
        out: List[Event] = []
        for raw in events_raw:
            event_id = _event_id(raw)
            if not event_id:
                continue
            out.append(Event(
                id=event_id,
                event_type="calendar.event_added",
                payload=_build_added_payload(raw),
                fired_at_ms=now_ms,
            ))

        # Persist the sync watermark even when no new events surfaced so
        # the next cycle's window can shrink.
        self._extra_state["last_sync_ms"] = now_ms
        return out


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _ms_to_iso(ms: int) -> str:
    dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    # Use a stable ISO 8601 UTC string with Z suffix; lark-cli accepts
    # this form across calendar subcommands.
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_events_list(data: Any) -> List[Dict[str, Any]]:
    if not data:
        return []
    if isinstance(data, list):
        return [e for e in data if isinstance(e, dict)]
    if isinstance(data, dict):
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


def _build_added_payload(raw: Dict[str, Any]) -> Dict[str, Any]:
    organizer = raw.get("organizer") or raw.get("creator") or {}
    if isinstance(organizer, dict):
        organizer_name = str(organizer.get("display_name") or organizer.get("name") or "")
        organizer_id = str(organizer.get("user_id") or organizer.get("open_id") or organizer.get("id") or "")
    else:
        organizer_name = ""
        organizer_id = ""

    attendees: List[Dict[str, str]] = []
    for a in (raw.get("attendees") or []):
        if not isinstance(a, dict):
            continue
        attendees.append({
            "id": str(a.get("attendee_id") or a.get("open_id") or a.get("id") or ""),
            "name": str(a.get("display_name") or a.get("name") or ""),
            "rsvp_status": str(a.get("rsvp_status") or a.get("status") or ""),
        })

    return {
        "event_id": _event_id(raw),
        "title": raw.get("summary") or raw.get("title") or "",
        "start_time": _normalize_time_field(raw.get("start_time") or raw.get("start")),
        "end_time": _normalize_time_field(raw.get("end_time") or raw.get("end")),
        "organizer_name": organizer_name,
        "organizer_id": organizer_id,
        "attendees": attendees,
        "description": raw.get("description") or "",
        "event_type": "calendar.event_added",
    }


def _normalize_time_field(v: Any) -> str:
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        return str(v.get("date_time") or v.get("datetime") or v.get("timestamp") or "")
    if isinstance(v, (int, float)):
        return str(v)
    return ""


def register(host: Any) -> None:
    host.register(CalendarAddedPollDriver())


__all__ = ["CalendarAddedPollDriver", "register"]
