"""Calendar RSVP-change driver — surfaces attendee accept/decline events.

Polls events created by the current user (``lark-cli calendar events
+list-mine --created-by self``) every 5 minutes. For each event, lists
the attendees and diffs each attendee's RSVP status against the last
cycle's snapshot (persisted to ``_extra_state["rsvp_state"]``). When a
status changes, fires
``Event(id=f"{event_id}:{attendee_id}:{new_status}", event_type="calendar.attendee_rsvp")``.

Designed so a brand-new install does NOT fire on the existing RSVP
state — first cycle just snapshots; second cycle onwards is where
diffs fire. This avoids a backlog flood on agent startup.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ..._lark import LarkResult, run_lark
from ..base import Event, PollDriver

logger = logging.getLogger("feishu.host.calendar")


class CalendarRsvpPollDriver(PollDriver):
    """Fires ``calendar.attendee_rsvp`` when any attendee on one of MY
    events changes their RSVP status (accept / decline / tentative).
    """

    id = "calendar.rsvp"
    event_types = ["calendar.attendee_rsvp"]
    #: 5 min cadence — RSVP changes are not realtime-sensitive.
    poll_interval_sec: float = 300.0

    async def poll_once(self) -> List[Event]:
        # lark-cli verb verified against `lark-cli calendar events search_event --help`
        # + `--dry-run` smoke: no `+list-mine`
        # shortcut. Raw `calendar events search_event` requires `calendar_id`
        # in --params; we use "primary".
        _now = datetime.now(timezone.utc)
        events_result = run_lark(
            ["calendar", "events", "search_event"],
            params={
                "calendar_id": "primary",
                "start_time": _now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_time": (_now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            fmt="json",
            as_identity="user",
            timeout_sec=20.0,
        )
        if not events_result.ok:
            self._classify_lark_error(events_result)
            return []

        my_events = _extract_events_list(events_result.data)
        if not my_events:
            return []

        # Existing per-event attendee snapshot, e.g.
        #   {"evt_1": {"ou_a": "accept", "ou_b": "needs_action"}}
        prior: Dict[str, Dict[str, str]] = dict(
            self._extra_state.get("rsvp_state") or {}
        )
        first_run = "rsvp_state" not in self._extra_state

        new_snapshot: Dict[str, Dict[str, str]] = {}
        out: List[Event] = []
        now_ms = int(time.time() * 1000)

        for raw in my_events:
            event_id = _event_id(raw)
            if not event_id:
                continue
            attendees = _list_attendees(raw)
            if not attendees:
                # Try a dedicated attendee-list call for events whose
                # +list-mine output omits the attendee array.
                attendees = _fetch_attendees(event_id)
            cur_status: Dict[str, str] = {}
            for att in attendees:
                aid = att.get("id") or ""
                if not aid:
                    continue
                status = (att.get("rsvp_status") or "").strip()
                if not status:
                    continue
                cur_status[aid] = status
                prev_status = (prior.get(event_id) or {}).get(aid)
                if first_run:
                    continue  # snapshot only — no diffing on first run
                if prev_status is None:
                    # Brand new attendee on this event — fire as RSVP
                    # change so we notice late-added invitees.
                    out.append(_make_event(event_id, raw, att, status, "", now_ms))
                    continue
                if prev_status != status:
                    out.append(_make_event(event_id, raw, att, status, prev_status, now_ms))
            new_snapshot[event_id] = cur_status

        self._extra_state["rsvp_state"] = new_snapshot
        return out


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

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


def _list_attendees(raw: Dict[str, Any]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for a in (raw.get("attendees") or []):
        if not isinstance(a, dict):
            continue
        aid = str(a.get("attendee_id") or a.get("open_id") or a.get("id") or "")
        if not aid:
            continue
        out.append({
            "id": aid,
            "name": str(a.get("display_name") or a.get("name") or ""),
            "rsvp_status": str(a.get("rsvp_status") or a.get("status") or ""),
        })
    return out


def _fetch_attendees(event_id: str) -> List[Dict[str, str]]:
    """Fallback when the +list-mine response omits the attendee array.

    Best-effort; on any error we return an empty list so the driver
    keeps moving instead of crashing the whole cycle.
    """
    try:
        # lark-cli verb verified against `lark-cli calendar event.attendees --help`
        # no `+list-attendees` shortcut; closest is
        # raw `calendar event.attendees list` with --params. calendar_id is
        # also required at the path level.
        r: LarkResult = run_lark(
            ["calendar", "event.attendees", "list"],
            params={"calendar_id": "primary", "event_id": event_id},
            fmt="json", as_identity="user", timeout_sec=10.0,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("calendar.rsvp: list-attendees crashed %s: %s", event_id, exc)
        return []
    if not r.ok:
        return []
    payload = r.data or {}
    if isinstance(payload, dict):
        items = (
            payload.get("attendees")
            or payload.get("items")
            or (payload.get("data") or {}).get("attendees")
            or []
        )
    elif isinstance(payload, list):
        items = payload
    else:
        items = []
    return _list_attendees({"attendees": items})


def _make_event(
    event_id: str,
    event_raw: Dict[str, Any],
    attendee: Dict[str, str],
    new_status: str,
    prev_status: str,
    fired_at_ms: int,
) -> Event:
    return Event(
        id=f"{event_id}:{attendee['id']}:{new_status}",
        event_type="calendar.attendee_rsvp",
        payload={
            "event_id": event_id,
            "event_title": event_raw.get("summary") or event_raw.get("title") or "",
            "attendee_id": attendee["id"],
            "attendee_name": attendee.get("name") or "",
            "status": new_status,
            "prev_status": prev_status,
            "event_type": "calendar.attendee_rsvp",
        },
        fired_at_ms=fired_at_ms,
    )


def register(host: Any) -> None:
    host.register(CalendarRsvpPollDriver())


__all__ = ["CalendarRsvpPollDriver", "register"]
