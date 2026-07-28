"""Task-reminder driver — polls for task reminders firing right now.

Periodically runs ``lark-cli task +search --query 'reminder_due:[now-1m TO
now]'`` (or the closest equivalent the installed lark-cli supports) and
emits ``Event(event_type="task.reminder_firing")`` for every
(task, reminder) pair we haven't already seen.

The dedup id is ``f"{task_id}:{reminder_id}"`` so a task with multiple
reminders fires once per reminder.

NOTE on the query DSL: lark-cli's ``task +search`` query syntax mirrors
the OpenAPI ``task_search`` body. We pass the conservative
``reminder_due:[now-1m TO now]`` form here; if the runtime CLI rejects
the bracket form we'll need to fall back to two ``--params`` keys
(``reminder_start`` / ``reminder_end``) — TODO once the verb is verified.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

from ..base import Event, PollDriver
from ..._lark import run_lark

logger = logging.getLogger("feishu.host.task")


class TaskReminderPollDriver(PollDriver):
    """Emit ``task.reminder_firing`` events for due reminders."""

    id = "task.reminder"
    event_types = ["task.reminder_firing"]

    #: 60-second cadence — reminders are time-sensitive (the whole point
    #: is to nudge the user when they fire) so we trade more polls for
    #: lower latency. The window query is also 1-minute wide so the
    #: cadence + window line up to avoid gaps.
    poll_interval_sec: float = 60.0

    async def poll_once(self) -> List[Event]:
        # lark-cli verb verified against `lark-cli task +search --help` and
        # smoke-tested via `--dry-run`: --query is
        # keyword, not DSL. --due accepts "start,end" where each is ISO 8601 or
        # YYYY-MM-DD (NOT Unix epoch). lark-cli has no reminder-time filter;
        # closest signal is tasks due in the near future. We use "today,
        # +1 day" to catch upcoming reminders; framework dedup-by-reminder-id
        # suppresses re-emits across overlapping windows.
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        _now = _dt.now(_tz.utc)
        _today = _now.strftime("%Y-%m-%d")
        _tomorrow = (_now + _td(days=1)).strftime("%Y-%m-%d")
        argv: List[str] = [
            "task", "+search",
            "--due", f"{_today},{_tomorrow}",
        ]
        result = run_lark(argv, fmt="json", as_identity="user", timeout_sec=20.0)
        if not result.ok:
            self._classify_lark_error(result)
            return []

        rows = _extract_rows(result.data)
        events: List[Event] = []
        for row in rows:
            task_id = (
                row.get("task_id")
                or row.get("id")
                or row.get("guid")
            )
            if not task_id:
                continue
            # A task can have multiple reminders firing in the same window;
            # each one gets its own dedup id.
            reminders = _extract_reminders(row)
            if not reminders:
                # Defensive: a task surfaced by the query but with no
                # reminder details — fire once keyed off "default".
                events.append(Event(
                    id=f"{task_id}:default",
                    event_type="task.reminder_firing",
                    payload=_normalize_payload(row, str(task_id), reminder_id="default"),
                ))
                continue
            for rem in reminders:
                rem_id = (
                    rem.get("reminder_id")
                    or rem.get("id")
                    or rem.get("reminder_time")
                    or "default"
                )
                events.append(Event(
                    id=f"{task_id}:{rem_id}",
                    event_type="task.reminder_firing",
                    payload=_normalize_payload(row, str(task_id), reminder_id=str(rem_id), reminder=rem),
                ))
        return events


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


def _extract_reminders(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    rs: Any = row.get("reminders") or row.get("reminder_list") or []
    if not isinstance(rs, list):
        return []
    return [r for r in rs if isinstance(r, dict)]


def _normalize_payload(
    row: Dict[str, Any],
    task_id: str,
    *,
    reminder_id: str,
    reminder: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    rem = reminder or {}
    return {
        "task_id": task_id,
        "reminder_id": reminder_id,
        "title": row.get("summary") or row.get("title") or "",
        "due_date": row.get("due_date") or row.get("due") or "",
        "reminder_time": rem.get("reminder_time") or rem.get("time") or "",
        "tasklist_id": row.get("tasklist_id") or row.get("list_id") or "",
        "event_type": "task.reminder_firing",
    }


def register(host: Any) -> None:
    host.register(TaskReminderPollDriver())


__all__ = ["TaskReminderPollDriver", "register"]
