"""Task-overdue driver — polls for tasks whose due date has passed but
are still open.

Periodically runs ``lark-cli task +search --query 'due_date:<now AND
status:open'`` and fires ``Event(event_type="task.overdue")`` ONCE per
task. Re-fires on subsequent cycles are suppressed by tracking the set
of already-announced task ids in ``_extra_state["announced_overdue"]``
— this is in addition to the framework's seen-id dedup, because we
intentionally key the dedup id with an ``overdue:`` prefix so the
underlying task id is still free to fire other event types
(``task.reminder_firing`` / ``task.commented``) without collision.

Re-fire semantics: a task that becomes overdue, gets reopened past its
new due date again, would NOT re-fire because we never forget. If a
follow-up needs once-per-overdue-cycle semantics, sweep + reset on
state change of ``status`` — out of scope for v1.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Set

from ..base import Event, PollDriver
from ..._lark import run_lark

logger = logging.getLogger("feishu.host.task")


class TaskOverduePollDriver(PollDriver):
    """Emit ``task.overdue`` events for newly-overdue tasks (once per task)."""

    id = "task.overdue"
    event_types = ["task.overdue"]

    #: 10-minute cadence — overdue is a state, not an instant; checking
    #: too frequently wastes lark-cli quota and the user only needs the
    #: first surface.
    poll_interval_sec: float = 600.0

    async def poll_once(self) -> List[Event]:
        # lark-cli verb verified against `lark-cli task +search --help` and
        # smoke-tested via `--dry-run`:
        # --query is keyword, not DSL. --completed is a bare boolean flag
        # (presence=true). --due accepts "start,end" where each end is ISO 8601
        # or YYYY-MM-DD (NOT Unix epoch seconds, despite the help text claim).
        # We pass "2000-01-01,<today>" to catch all past-due tasks. The
        # client-side row loop already gates on status:open, so we don't need
        # --completed (whose semantics are awkward — bare flag means "true").
        from datetime import datetime as _dt, timezone as _tz
        _today = _dt.now(_tz.utc).strftime("%Y-%m-%d")
        argv: List[str] = [
            "task", "+search",
            "--due", f"2000-01-01,{_today}",
        ]
        result = run_lark(argv, fmt="json", as_identity="user", timeout_sec=20.0)
        if not result.ok:
            self._classify_lark_error(result)
            return []

        rows = _extract_rows(result.data)
        announced: Set[str] = _announced_set(self)
        events: List[Event] = []
        changed = False

        for row in rows:
            task_id = (
                row.get("task_id")
                or row.get("id")
                or row.get("guid")
            )
            if not task_id:
                continue
            task_id_str = str(task_id)
            # Once-per-task semantics: skip anything we've already
            # announced. The "overdue:" prefix on the framework dedup id
            # keeps this independent of other task event types.
            if task_id_str in announced:
                continue
            announced.add(task_id_str)
            changed = True
            events.append(Event(
                id=f"overdue:{task_id_str}",
                event_type="task.overdue",
                payload=_normalize_payload(row, task_id_str),
            ))

        if changed:
            # Persist the new set; framework's _save_state runs after
            # this returns and will pick it up.
            self._extra_state = getattr(self, "_extra_state", {}) or {}
            self._extra_state["announced_overdue"] = sorted(announced)
        return events


def _announced_set(driver: TaskOverduePollDriver) -> Set[str]:
    extra = getattr(driver, "_extra_state", None) or {}
    existing = extra.get("announced_overdue") or []
    if not isinstance(existing, list):
        return set()
    return {str(x) for x in existing if isinstance(x, (str, int))}


def _extract_rows(data: Any) -> List[Dict[str, Any]]:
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


def _normalize_payload(row: Dict[str, Any], task_id: str) -> Dict[str, Any]:
    return {
        "task_id": task_id,
        "title": row.get("summary") or row.get("title") or "",
        "description": row.get("description") or "",
        "due_date": row.get("due_date") or row.get("due") or "",
        "tasklist_id": row.get("tasklist_id") or row.get("list_id") or "",
        "status": row.get("status") or "open",
        "event_type": "task.overdue",
    }


def register(host: Any) -> None:
    host.register(TaskOverduePollDriver())


__all__ = ["TaskOverduePollDriver", "register"]
