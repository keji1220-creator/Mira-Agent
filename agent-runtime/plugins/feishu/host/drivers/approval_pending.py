"""Approval pending driver — poll ``lark-cli approval tasks +query`` for
items awaiting MY approval.

Surfaces ``approval.pending`` events. Dedup by ``approval_instance_id``
so each pending item fires exactly once, even if it lingers on the
queue across multiple poll cycles.

Cadence: 5 min (approval queues are not realtime — most users batch-
process them; sub-minute cadence would burn API budget for no UX
gain).

TODO: confirm the exact lark-cli flag for "as approver self" against
the current build. If the flag is named differently the call below
needs adjustment.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

from ..._lark import LarkResult, run_lark
from ..base import Event, PollDriver

logger = logging.getLogger("feishu.host.approval")


class ApprovalPendingPollDriver(PollDriver):
    """Periodic poll over ``lark-cli approval tasks +query --status pending --as-approver self``."""

    id = "approval.pending"
    event_types = ["approval.pending"]
    poll_interval_sec: float = 5 * 60.0      # 5 min

    async def poll_once(self) -> List[Event]:
        # lark-cli verb verified against `lark-cli approval tasks --help` +
        # `--dry-run` smoke: approval has NO +verb
        # shortcuts. Raw `approval tasks query` requires `topic` in --params
        # (smoke surfaced "missing required query parameter: topic"). topic=1
        # is "pending tasks" per the Lark Open API schema.
        result: LarkResult = await self._run_lark_async(
            ["approval", "tasks", "query"],
            params={"topic": "1", "status": "PENDING"},
            fmt="json", as_identity="user", timeout_sec=20.0,
        )
        if not result.ok:
            self._classify_lark_error(result)
            return []

        items = _extract_instances(result.data)
        events: List[Event] = []
        for item in items:
            instance_id = (
                item.get("instance_id")
                or item.get("instance_code")
                or item.get("id")
            )
            if not instance_id:
                continue
            payload = _normalize_pending_payload(item, str(instance_id))
            events.append(Event(
                id=str(instance_id),
                event_type="approval.pending",
                payload=payload,
            ))
        return events

    async def _run_lark_async(self, args, **kwargs) -> LarkResult:
        """Run lark-cli in a worker thread so the asyncio loop stays
        responsive.  Tests monkeypatch this to return a canned
        ``LarkResult`` synchronously.
        """
        import asyncio
        return await asyncio.to_thread(run_lark, args, **kwargs)


def _extract_instances(data: Any) -> List[Dict[str, Any]]:
    """Pull the list-of-instances array out of whatever shape lark-cli
    emits.  Tolerant of common envelope shapes we've seen across feishu
    surfaces.
    """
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


def _normalize_pending_payload(
    obj: Dict[str, Any], instance_id: str,
) -> Dict[str, Any]:
    """Translate one approval task object → canonical payload shape.

    Source key names vary across lark-cli verbs; we accept a small set
    of common synonyms and always emit the canonical key.
    """
    initiator_field = (
        obj.get("initiator")
        or obj.get("user")
        or obj.get("open_id")
        or obj.get("user_id")
        or {}
    )
    if isinstance(initiator_field, str):
        initiator_name = initiator_field
    elif isinstance(initiator_field, dict):
        initiator_name = (
            initiator_field.get("name")
            or initiator_field.get("display_name")
            or initiator_field.get("user_id")
            or initiator_field.get("open_id")
            or ""
        )
    else:
        initiator_name = ""

    summary = (
        obj.get("summary")
        or obj.get("form_summary")
        or obj.get("preview")
        or ""
    )
    if isinstance(summary, str) and len(summary) > 500:
        summary = summary[:500]

    return {
        "instance_id":  str(instance_id),
        "title":        obj.get("title") or obj.get("approval_name") or "",
        "initiator":    initiator_name,
        "submitted_at": (
            obj.get("submitted_at")
            or obj.get("create_time")
            or obj.get("start_time")
            or ""
        ),
        "urgency":      obj.get("urgency") or obj.get("priority") or "normal",
        "summary":      summary,
        # Mirror event_type into payload so the matcher convenience
        # (payload.event_type) keeps working.
        "event_type":   "approval.pending",
    }


def register(host: Any) -> None:
    host.register(ApprovalPendingPollDriver())


__all__ = ["ApprovalPendingPollDriver", "register"]
