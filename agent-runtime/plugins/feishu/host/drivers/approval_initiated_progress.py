"""Approval initiated-progress driver — poll ``lark-cli approval
instances +initiated`` for state changes on approvals I initiated.

Emits ``approval.initiated_progress`` events. The dedup key encodes
``"{instance_id}:{new_state}"`` so the SAME state for the same
instance fires once, but a true state transition (PENDING → APPROVED
etc.) fires fresh.

State-change detection runs against ``self._extra_state["seen_states"]``
— a small dict mapping ``instance_id → last_observed_state`` that
the framework persists for us through ``_extra_state``. First time
we see an instance, we record its state but DO NOT emit (otherwise
every initiated approval would fire on cold-start with state =
PENDING, even if the user has known about it for a week).

Cadence: 15 min — initiated approvals don't change minute-to-minute,
and most users only need to know about state transitions, not the
moment-they-happen.

Payload contract::

    {
        "instance_id":   "PA-...",
        "title":         "出差申请",
        "prev_state":    "PENDING",
        "new_state":     "APPROVED" | "REJECTED" | "TRANSFERRED" | ...
    }

TODO: confirm the ``--since`` flag against the current lark-cli build.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ..._lark import LarkResult, run_lark
from ..base import Event, PollDriver

logger = logging.getLogger("feishu.host.approval")


class ApprovalInitiatedProgressPollDriver(PollDriver):
    """Periodic poll over ``lark-cli approval instances +initiated``.

    Tracks state changes between cycles using ``_extra_state[
    "seen_states"]``; only transitions fire events.
    """

    id = "approval.initiated_progress"
    event_types = ["approval.initiated_progress"]
    poll_interval_sec: float = 15 * 60.0     # 15 min

    #: Cold-start lookback when no state file exists.
    cold_start_lookback_sec: int = 24 * 60 * 60       # 24h

    async def poll_once(self) -> List[Event]:
        # ``_extra_state`` is only populated by the framework's
        # ``_load_state`` when a state file already exists. On cold
        # start the attribute is absent — initialize defensively.
        if not hasattr(self, "_extra_state"):
            self._extra_state = {}

        since_iso = self._compute_since_iso()
        # lark-cli verb verified against `lark-cli approval instances --help`
        # approval has NO +verb shortcuts. Use raw
        # `approval instances initiated` with --params for time-window filter.
        result: LarkResult = await self._run_lark_async(
            ["approval", "instances", "initiated"],
            params={"start_time": since_iso},
            fmt="json", as_identity="user", timeout_sec=20.0,
        )
        if not result.ok:
            self._classify_lark_error(result)
            return []

        items = _extract_instances(result.data)
        raw_seen = self._extra_state.get("seen_states")
        seen_states: Dict[str, str] = raw_seen if isinstance(raw_seen, dict) else {}
        # Defensive copy so we can write back at the end without
        # accidental partial-update state if a later instance crashes
        # parsing.
        new_seen_states: Dict[str, str] = dict(seen_states)
        events: List[Event] = []

        for item in items:
            instance_id = (
                item.get("instance_id")
                or item.get("instance_code")
                or item.get("id")
            )
            if not instance_id:
                continue
            instance_id = str(instance_id)
            new_state = _extract_state(item)
            if not new_state:
                continue
            prev_state = seen_states.get(instance_id)
            new_seen_states[instance_id] = new_state
            if prev_state is None:
                # First time we observe this instance — record but don't
                # emit (no transition to surface yet).
                continue
            if prev_state == new_state:
                continue
            payload = _normalize_progress_payload(
                item, instance_id, prev_state, new_state,
            )
            events.append(Event(
                # Composite id so a true state TRANSITION (PENDING →
                # APPROVED) fires once even though instance_id repeats
                # across cycles.
                id=f"{instance_id}:{new_state}",
                event_type="approval.initiated_progress",
                payload=payload,
            ))

        self._extra_state["seen_states"] = new_seen_states
        self._extra_state["last_synced_iso"] = _now_iso()
        return events

    async def _run_lark_async(self, args, **kwargs) -> LarkResult:
        import asyncio
        return await asyncio.to_thread(run_lark, args, **kwargs)

    def _compute_since_iso(self) -> str:
        prev = (
            self._extra_state.get("last_synced_iso")
            if hasattr(self, "_extra_state") else None
        )
        if isinstance(prev, str) and prev:
            try:
                dt = datetime.fromisoformat(prev.replace("Z", "+00:00"))
                dt -= timedelta(seconds=self.overlap_sec)
                return _to_iso(dt)
            except ValueError:
                pass
        return _to_iso(
            datetime.now(timezone.utc)
            - timedelta(seconds=self.cold_start_lookback_sec)
        )


def _extract_instances(data: Any) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return [m for m in data if isinstance(m, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("instances", "tasks", "items"):
        v = data.get(key)
        if isinstance(v, list):
            return [m for m in v if isinstance(m, dict)]
    inner = data.get("data")
    if isinstance(inner, dict):
        for key in ("instances", "tasks", "items"):
            v = inner.get(key)
            if isinstance(v, list):
                return [m for m in v if isinstance(m, dict)]
    return []


def _extract_state(item: Dict[str, Any]) -> Optional[str]:
    """Pick the state field — names vary across lark-cli verbs."""
    state = (
        item.get("state")
        or item.get("status")
        or item.get("instance_state")
    )
    if isinstance(state, str) and state:
        return state.upper()
    return None


def _normalize_progress_payload(
    item: Dict[str, Any],
    instance_id: str,
    prev_state: str,
    new_state: str,
) -> Dict[str, Any]:
    approver_field = (
        item.get("approver")
        or item.get("current_approver")
        or item.get("last_approver")
        or {}
    )
    if isinstance(approver_field, str):
        approver_name = approver_field
    elif isinstance(approver_field, dict):
        approver_name = (
            approver_field.get("name")
            or approver_field.get("display_name")
            or ""
        )
    else:
        approver_name = ""

    return {
        "instance_id":   str(instance_id),
        "title":         item.get("title") or item.get("approval_name") or "",
        "prev_state":    prev_state,
        "new_state":     new_state,
        "approver_name": approver_name,
        "event_type":    "approval.initiated_progress",
    }


def _now_iso() -> str:
    return _to_iso(datetime.now(timezone.utc))


def _to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def register(host: Any) -> None:
    host.register(ApprovalInitiatedProgressPollDriver())


__all__ = ["ApprovalInitiatedProgressPollDriver", "register"]
