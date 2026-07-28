"""Minutes new driver — polls for newly available feishu meeting minutes.

Periodically runs ``lark-cli minutes +search --since <last_synced>`` and
emits a generic ``Event(event_type="minutes.new")`` for every minute
token (会议纪要 token) we haven't already seen. The framework
(:class:`PollDriver`) handles dedup, state, and dispatch.

WHY POLL (not push): minutes are produced minutes-to-hours after a
meeting ends; the latency budget is generous. Polling every 30min keeps
``lark-cli`` invocations modest and works with user-identity OAuth.

TODO: re-verify ``minutes +search`` is the current lark-cli verb. If the
actual verb is ``minutes search`` (no plus) or ``minute +list``, adjust
the argv. The framework's error
classifier (``_classify_lark_error``) will already surface a service
notice on ``NOT_INSTALLED`` / scope errors, so user-facing breakage is
discoverable while the verb is being firmed up.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

from ..base import Event, PollDriver
from ..._lark import run_lark

logger = logging.getLogger("feishu.host.minutes")


class MinutesNewPollDriver(PollDriver):
    """Emit ``minutes.new`` events for newly available meeting minutes."""

    id = "minutes.new"
    event_types = ["minutes.new"]

    #: 30-minute cadence. Minutes are produced minutes-to-hours after a
    #: meeting ends; a tighter loop wastes lark-cli calls and risks rate
    #: limits with no real latency win.
    poll_interval_sec: float = 30 * 60.0

    async def poll_once(self) -> List[Event]:
        # On cold start (no last_synced yet) omit ``--since`` and let
        # lark-cli pick its default window; the framework dedup will
        # suppress historical noise after the first cycle.
        last_synced = (
            (self._extra_state or {}).get("last_synced_iso")
            if hasattr(self, "_extra_state") else None
        )
        # lark-cli verb verified against `lark-cli minutes +search --help`
        # no --since flag; use --start (lower-bound
        # time window). Also narrow to "I participated" via --participant-ids me.
        argv: List[str] = ["minutes", "+search", "--participant-ids", "me"]
        if last_synced:
            argv += ["--start", str(last_synced)]

        result = run_lark(argv, fmt="json", as_identity="user", timeout_sec=20.0)
        if not result.ok:
            self._classify_lark_error(result)
            return []

        rows = _extract_minute_rows(result.data)
        events: List[Event] = []
        newest_updated: Optional[str] = None
        for row in rows:
            minute_token = (
                row.get("minute_token")
                or row.get("token")
                or row.get("id")
            )
            if not minute_token:
                continue
            updated = (
                row.get("updated_at")
                or row.get("update_time")
                or row.get("created_at")
                or row.get("create_time")
            )
            if isinstance(updated, str) and (
                newest_updated is None or updated > newest_updated
            ):
                newest_updated = updated
            events.append(Event(
                id=str(minute_token),
                event_type="minutes.new",
                payload=_normalize_minute_payload(row, str(minute_token)),
            ))

        # Persist the high-water mark so the next poll can use --since.
        if newest_updated:
            self._extra_state = getattr(self, "_extra_state", {}) or {}
            self._extra_state["last_synced_iso"] = newest_updated
        elif not last_synced:
            # First poll returned no rows → stash wall time so the next
            # cycle has a starting point.
            self._extra_state = getattr(self, "_extra_state", {}) or {}
            self._extra_state["last_synced_iso"] = _now_iso()
        return events


def _extract_minute_rows(data: Any) -> List[Dict[str, Any]]:
    """Pull the minutes array out of whatever shape lark-cli emits.

    Common shapes:
      {"ok": true, "data": {"minutes": [...]}}
      {"data": {"items": [...]}}
      {"minutes": [...]}
      [...]
    """
    if isinstance(data, list):
        return [m for m in data if isinstance(m, dict)]
    if not isinstance(data, dict):
        return []
    body = data
    if isinstance(data.get("data"), dict):
        body = data["data"]
    rows: Any = (
        body.get("minutes")
        or body.get("items")
        or body.get("results")
        or []
    )
    if not isinstance(rows, list):
        return []
    return [r for r in rows if isinstance(r, dict)]


def _normalize_minute_payload(row: Dict[str, Any], minute_token: str) -> Dict[str, Any]:
    """Translate one lark-cli minute row → canonical payload shape that
    matchers + rule prompt templates expect.

    Owner and participants are reduced to compact ``{open_id, name}``
    dicts. Duration is normalized to int minutes (0 when unknown so
    rule templates don't render ``None``).
    """
    owner_raw = row.get("owner") or row.get("creator") or row.get("created_by") or {}
    if isinstance(owner_raw, dict):
        owner = {
            "open_id": (
                owner_raw.get("open_id")
                or owner_raw.get("user_id")
                or owner_raw.get("id")
                or ""
            ),
            "name": owner_raw.get("name") or owner_raw.get("display_name") or "",
        }
    elif isinstance(owner_raw, str):
        owner = {"open_id": owner_raw, "name": ""}
    else:
        owner = {"open_id": "", "name": ""}

    participants_raw = (
        row.get("participants")
        or row.get("attendees")
        or row.get("members")
        or []
    )
    participants: List[Dict[str, str]] = []
    if isinstance(participants_raw, list):
        for p in participants_raw:
            if isinstance(p, dict):
                participants.append({
                    "open_id": (
                        p.get("open_id")
                        or p.get("user_id")
                        or p.get("id")
                        or ""
                    ),
                    "name": p.get("name") or p.get("display_name") or "",
                })
            elif isinstance(p, str):
                participants.append({"open_id": p, "name": ""})

    duration_raw = (
        row.get("duration_min")
        or row.get("duration_minutes")
        or row.get("duration")
        or 0
    )
    try:
        duration_min = int(duration_raw)
    except (TypeError, ValueError):
        duration_min = 0

    meeting_id = (
        row.get("meeting_id")
        or row.get("vc_meeting_id")
        or row.get("source_meeting_id")
        or ""
    )

    return {
        "minute_token": minute_token,
        "title": row.get("title") or row.get("topic") or row.get("summary") or "",
        "meeting_id": str(meeting_id) if meeting_id else "",
        "duration_min": duration_min,
        "owner": owner,
        "participants": participants,
        "event_type": "minutes.new",
    }


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"


def register(host: Any) -> None:
    host.register(MinutesNewPollDriver())


__all__ = ["MinutesNewPollDriver", "register"]
