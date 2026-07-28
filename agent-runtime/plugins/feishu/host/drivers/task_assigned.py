"""Task-assigned driver — polls for tasks newly assigned to the user.

Periodically runs ``lark-cli task +get-my-tasks --filter assigned_to_me
--since <last_synced>`` and emits a generic
``Event(event_type="task.assigned")`` for every task id we haven't
already seen. The framework (:class:`PollDriver`) handles dedup, state,
and dispatch.

NOTE: this is a poll-only first pass. lark-cli MAY in the future expose
``task +subscribe-event`` (push delivery) — when verified, an
``EventPusher``-based ``task_assigned_push.py`` can be added alongside
this one with shared dedup on the framework's seen-set. For now polling
is the deterministic path.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

from ..base import Event, PollDriver
from ..._lark import run_lark

logger = logging.getLogger("feishu.host.task")


class TaskAssignedPollDriver(PollDriver):
    """Emit ``task.assigned`` events for newly-assigned tasks."""

    id = "task.assigned"
    event_types = ["task.assigned"]

    #: 2-minute cadence — assignments are not real-time critical and a
    #: tighter loop risks rate-limiting against lark-cli.
    poll_interval_sec: float = 120.0

    async def poll_once(self) -> List[Event]:
        # ``--since`` uses the framework-managed last_synced timestamp.
        # On cold start we have no value → omit and let lark-cli return
        # its default window; framework dedup will suppress historical
        # spam after the first cycle.
        last_synced = (self._extra_state or {}).get("last_synced_iso") if hasattr(self, "_extra_state") else None
        # lark-cli verb verified against `lark-cli task +get-my-tasks --help`
        # no --filter / --since flags. +get-my-tasks
        # already means "tasks assigned to me" by definition. Use --created_at
        # for the time-window watermark.
        argv: List[str] = ["task", "+get-my-tasks"]
        if last_synced:
            argv += ["--created_at", str(last_synced)]
        result = run_lark(argv, fmt="json", as_identity="user", timeout_sec=20.0)
        if not result.ok:
            self._classify_lark_error(result)
            return []

        rows = _extract_task_rows(result.data)
        events: List[Event] = []
        newest_updated: Optional[str] = None
        for row in rows:
            task_id = (
                row.get("task_id")
                or row.get("id")
                or row.get("guid")
            )
            if not task_id:
                continue
            updated = row.get("updated_at") or row.get("update_time") or row.get("created_at")
            if isinstance(updated, str) and (newest_updated is None or updated > newest_updated):
                newest_updated = updated
            events.append(Event(
                id=str(task_id),
                event_type="task.assigned",
                payload=_normalize_task_payload(row, str(task_id)),
            ))

        # Track the high-water mark so the next poll can use --since.
        if newest_updated:
            self._extra_state = getattr(self, "_extra_state", {}) or {}
            self._extra_state["last_synced_iso"] = newest_updated
        elif not last_synced:
            # First poll returned no rows → record current wall time so
            # next cycle has a starting point.
            self._extra_state = getattr(self, "_extra_state", {}) or {}
            self._extra_state["last_synced_iso"] = _now_iso()
        return events


def _extract_task_rows(data: Any) -> List[Dict[str, Any]]:
    """lark-cli wraps responses in ``{ok, data: {...}}``; the
    actual task list may live under several keys. Read defensively.
    """
    if not isinstance(data, dict):
        return []
    body = data
    if "data" in data and isinstance(data["data"], dict):
        body = data["data"]
    rows: Any = (
        body.get("tasks")
        or body.get("items")
        or body.get("results")
        or []
    )
    if not isinstance(rows, list):
        return []
    return [r for r in rows if isinstance(r, dict)]


def _normalize_task_payload(row: Dict[str, Any], task_id: str) -> Dict[str, Any]:
    """Translate one lark-cli task row → canonical payload shape that
    matchers + rule prompt templates expect."""
    creator = row.get("creator") or row.get("created_by") or {}
    if isinstance(creator, dict):
        creator_id = (
            creator.get("open_id")
            or creator.get("user_id")
            or creator.get("id")
            or ""
        )
        creator_name = creator.get("name") or creator.get("display_name") or ""
    elif isinstance(creator, str):
        creator_id = creator
        creator_name = ""
    else:
        creator_id = ""
        creator_name = ""

    return {
        "task_id": task_id,
        "title": row.get("summary") or row.get("title") or "",
        "description": row.get("description") or "",
        "due_date": row.get("due_date") or row.get("due") or "",
        "tasklist_id": row.get("tasklist_id") or row.get("list_id") or "",
        "creator_open_id": creator_id,
        "creator_name": creator_name,
        "status": row.get("status") or "",
        "event_type": "task.assigned",
    }


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"


def register(host: Any) -> None:
    host.register(TaskAssignedPollDriver())


__all__ = ["TaskAssignedPollDriver", "register"]
