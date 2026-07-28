"""Mail watch driver — long-lived ``lark-cli mail +watch`` subprocess.

Spawns ``lark-cli mail +watch --as user --format json --msg-format metadata``
and emits a generic ``Event(event_type="mail.new")`` for each NDJSON line
the upstream produces. Dedup + state + dispatch are framework jobs (see
:mod:`plugins.feishu.host.base.EventPusher`).

Why this exists alongside :mod:`.mail_poll`:

  - ``+watch`` provides near-realtime push (when supported by lark-cli +
    the user's auth scope). If unavailable, the framework restarts the
    subprocess with exponential backoff; persistent failures surface
    via the framework's error classifier.
  - ``mail_poll`` is the deterministic fallback — periodic
    ``lark-cli mail +triage`` queries that DON'T need ``+watch`` support.

PRECEDENCE: register BOTH drivers. Dedup by message_id is shared via the
per-driver seen-set; if ``+watch`` is healthy it usually wins the race,
and the polling driver suppresses anything ``+watch`` already saw. If
``+watch`` is unhealthy the poll driver continues to deliver events on a
~60s cadence.

TODO: re-verify ``mail +watch`` exists in the current lark-cli build.
If absent, rely on :mod:`mail_poll` only.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from ..base import Event, EventPusher

logger = logging.getLogger("feishu.host.mail")


class MailWatchPusher(EventPusher):
    """Stream ``mail.new`` events from a long-lived lark-cli subprocess."""

    id = "mail.watch"
    event_types = ["mail.new"]

    #: Restart after this many seconds with no new line. Set to None for
    #: no read timeout. 5 min is conservative: real mail can be sparse and
    #: we don't want a healthy idle pipe to look hung.
    read_timeout_sec: Optional[float] = 300.0

    def build_cmd(self) -> List[str]:
        return [
            "lark-cli", "mail", "+watch",
            "--as", "user",
            "--format", "json",
            "--msg-format", "metadata",
        ]

    def parse_line(self, line: str) -> Optional[Event]:
        # lark-cli streams one JSON object per line. The shape isn't yet
        # canonical (verb hasn't been independently confirmed) so we read
        # defensively — if a key is missing, surface what's there in the
        # payload so the matcher / prompt can still operate.
        try:
            obj: Dict[str, Any] = json.loads(line)
        except json.JSONDecodeError as exc:
            logger.warning(
                "feishu mail.watch: bad JSON line=%r: %s", line[:200], exc,
            )
            return None
        if not isinstance(obj, dict):
            logger.debug("feishu mail.watch: line not a JSON object, skipping")
            return None

        # Optional envelope wrapper: some lark-cli verbs wrap the event
        # in {"ok": true, "data": {...}}; unwrap if present.
        if "data" in obj and isinstance(obj.get("data"), dict) and (
            "message_id" in obj["data"] or "id" in obj["data"]
        ):
            obj = obj["data"]

        message_id = (
            obj.get("message_id")
            or obj.get("id")
            or obj.get("mail_id")
        )
        if not message_id:
            logger.debug("feishu mail.watch: line missing message_id, skipping")
            return None

        # Build a payload the matcher + rule prompt can rely on. Keep
        # ALL fields useful for matching (sender_email / labels / folder)
        # — see plugins/memory/focus_guardian/triggers/sources/feishu.py
        # for the matcher contract.
        payload = _normalize_mail_payload(obj, message_id)
        return Event(
            id=str(message_id),
            event_type="mail.new",
            payload=payload,
        )


def _normalize_mail_payload(obj: Dict[str, Any], message_id: str) -> Dict[str, Any]:
    """Translate the lark-cli mail message object into the canonical
    payload shape expected by feishu matchers.

    Source field names vary across lark-cli verbs; we accept a small
    set of common synonyms and always emit the canonical key.
    """
    sender = obj.get("from") or obj.get("sender") or {}
    if isinstance(sender, str):
        sender_email = sender
        sender_name = ""
    elif isinstance(sender, dict):
        sender_email = sender.get("email") or sender.get("mail") or ""
        sender_name = sender.get("name") or sender.get("display_name") or ""
    else:
        sender_email = ""
        sender_name = ""

    labels_raw = obj.get("labels") or obj.get("label") or []
    if isinstance(labels_raw, str):
        labels: List[str] = [labels_raw]
    elif isinstance(labels_raw, list):
        labels = [str(x) for x in labels_raw]
    else:
        labels = []

    snippet = (
        obj.get("snippet")
        or obj.get("preview")
        or obj.get("body_preview")
        or ""
    )
    if isinstance(snippet, str) and len(snippet) > 500:
        snippet = snippet[:500]

    return {
        "message_id": str(message_id),
        "subject": obj.get("subject") or obj.get("title") or "",
        "sender_email": sender_email,
        "sender_name": sender_name,
        "snippet": snippet,
        "folder": obj.get("folder") or obj.get("folder_name") or "",
        "labels": labels,
        # Mirror event_type into payload so the matcher convenience
        # (payload.event_type) keeps working.
        "event_type": "mail.new",
    }


def register(host: Any) -> None:
    host.register(MailWatchPusher())


__all__ = ["MailWatchPusher", "register"]
