"""Mail poll driver — periodic ``lark-cli mail +triage`` fallback.

Runs alongside :mod:`.mail_watch`. Same ``mail.new`` event_type, same
canonical payload shape — the framework dedupes by message_id so one
message at the seam between the two drivers fires exactly once.

When ``+watch`` (the event-pusher driver) is unavailable in the user's
lark-cli build, this driver is the entire feishu mail pipeline. Cadence:
60s by default; the framework handles backoff on persistent failures.

TODO: re-verify ``mail +triage`` accepts ``--since <iso>`` against the
current lark-cli build. If the flag is named differently the call below
needs adjustment.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ..._lark import LarkResult, run_lark
from ..base import Event, PollDriver
from .mail_watch import _normalize_mail_payload

logger = logging.getLogger("feishu.host.mail")


class MailPollDriver(PollDriver):
    """Periodic poll over ``lark-cli mail +triage --since <iso>``."""

    id = "mail.poll"
    event_types = ["mail.new"]
    poll_interval_sec: float = 60.0

    #: How far back to look on cold start (no state file yet).
    cold_start_lookback_sec: int = 5 * 60

    async def poll_once(self) -> List[Event]:
        # Framework initializes _extra_state only if a state file
        # exists; on cold start ensure the dict is there before we
        # write to it.
        if not hasattr(self, "_extra_state"):
            self._extra_state = {}

        since_iso = self._compute_since_iso()
        # lark-cli verb verified against `lark-cli mail +triage --help`
        # no --since flag; date conditions go into
        # --filter JSON. Pass `{"after": "<iso>"}` (Gmail-style operator); if
        # the user's lark-cli build rejects this key the framework's
        # error-classifier surfaces a SCOPE_MISSING / GENERIC notice.
        # Framework dedup-by-message-id suppresses re-emits.
        import json as _json
        result: LarkResult = await self._run_lark_async(
            ["mail", "+triage", "--filter", _json.dumps({"after": since_iso})],
            fmt="json", as_identity="user", timeout_sec=20.0,
        )
        if not result.ok:
            self._classify_lark_error(result)
            return []

        messages = _extract_messages(result.data)
        events: List[Event] = []
        for msg in messages:
            message_id = (
                msg.get("message_id")
                or msg.get("id")
                or msg.get("mail_id")
            )
            if not message_id:
                continue
            payload = _normalize_mail_payload(msg, str(message_id))
            events.append(Event(
                id=str(message_id),
                event_type="mail.new",
                payload=payload,
            ))

        # Persist the high-water-mark for the next cycle. Framework
        # writes the seen-id set automatically; we stash since_iso under
        # extra_state for cycle-to-cycle continuity.
        self._extra_state["last_synced_iso"] = _now_iso()
        return events

    async def _run_lark_async(self, args, **kwargs) -> LarkResult:
        """Run lark-cli in a worker thread to keep the asyncio loop alive.

        Tests override this by monkeypatching to return a canned
        ``LarkResult`` synchronously.
        """
        import asyncio
        return await asyncio.to_thread(run_lark, args, **kwargs)

    def _compute_since_iso(self) -> str:
        prev = self._extra_state.get("last_synced_iso") if hasattr(self, "_extra_state") else None
        if isinstance(prev, str) and prev:
            # Overlap a minute back to catch boundary messages delayed at
            # the prior cycle's edge.
            try:
                dt = datetime.fromisoformat(prev.replace("Z", "+00:00"))
                dt -= timedelta(seconds=self.overlap_sec)
                return _to_iso(dt)
            except ValueError:
                pass
        # Cold start: lookback window.
        return _to_iso(datetime.now(timezone.utc) - timedelta(seconds=self.cold_start_lookback_sec))


def _extract_messages(data: Any) -> List[Dict[str, Any]]:
    """Pull the list-of-messages array out of whatever shape lark-cli emits.

    Common shapes we've seen across feishu surfaces:
      {"ok": true, "data": {"messages": [...]}}
      {"data": {"messages": [...]}}
      {"messages": [...]}
      [...]
    """
    if isinstance(data, list):
        return [m for m in data if isinstance(m, dict)]
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("messages"), list):
        return [m for m in data["messages"] if isinstance(m, dict)]
    inner = data.get("data")
    if isinstance(inner, dict):
        if isinstance(inner.get("messages"), list):
            return [m for m in inner["messages"] if isinstance(m, dict)]
        if isinstance(inner.get("items"), list):
            return [m for m in inner["items"] if isinstance(m, dict)]
    if isinstance(data.get("items"), list):
        return [m for m in data["items"] if isinstance(m, dict)]
    return []


def _now_iso() -> str:
    return _to_iso(datetime.now(timezone.utc))


def _to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def register(host: Any) -> None:
    host.register(MailPollDriver())


__all__ = ["MailPollDriver", "register"]
