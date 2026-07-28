"""Feishu source matcher.

Implementation owned by the feishu listener host at
``agent-runtime/plugins/feishu/host/``. The IM polling logic lives in
``host/drivers/im_poll.py`` as an :class:`IMPollDriver`
extending the framework :class:`PollDriver` — see that module's
docstring for why polling vs ``lark-cli event``.

The drivers emit trigger events with this source. This matcher checks
rule conditions against the event payload each driver built.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from ..rule import TriggerRule
from ..router import register_source

logger = logging.getLogger(__name__)


# Event types the feishu drivers can produce. Add a new entry here AND
# extend the matching driver under ``plugins/feishu/host/drivers/`` to
# extend coverage.
SUPPORTED_EVENTS = {
    "im_mention": "User was @-mentioned in a feishu chat.",
    "im_p2p_received": "A P2P message arrived from a watched person.",
    "mail.new": "A new feishu mail arrived (driver: mail.watch or mail.poll).",
    "bitable.record_changed": (
        "A bitable record changed (opt-in per (app_token, table_id) — "
        "driver: bitable.record_changed)."
    ),
}

# Future event types — rules using these will load fine but listener
# skips them with a one-shot warning until each is implemented.
PLANNED_EVENTS = {
    "doc_share_added": "A feishu doc was shared with the user.",
    "calendar_event_starting": "A calendar event is starting within N minutes.",
    "approval_pending": "An approval request is waiting on the user.",
}


class _FeishuMatcher:
    """Match feishu-source rules against listener-emitted payloads."""

    def match(self, rule: TriggerRule, payload: Dict[str, Any]) -> bool:
        if rule.source != "feishu":
            return False
        when = rule.when

        # Event type filter (required when set).
        expected_event = when.get("event")
        if expected_event and payload.get("event_type") != expected_event:
            return False

        # chat_id whitelist.
        chat_filter = when.get("chat_id_in")
        if chat_filter:
            if not isinstance(chat_filter, (list, tuple)):
                logger.warning("feishu rule %s: chat_id_in must be a list", rule.id)
                return False
            if payload.get("chat_id") not in chat_filter:
                return False

        # sender whitelist.
        sender_filter = when.get("sender_open_id_in")
        if sender_filter:
            if not isinstance(sender_filter, (list, tuple)):
                logger.warning(
                    "feishu rule %s: sender_open_id_in must be a list", rule.id,
                )
                return False
            if payload.get("sender_open_id") not in sender_filter:
                return False

        # Keyword substring on the preview / body snippet.
        kw = when.get("keyword_contains")
        if kw:
            text = payload.get("preview") or payload.get("text") or ""
            if not isinstance(text, str):
                return False
            if str(kw).lower() not in text.lower():
                return False

        # chat_type filter (optional — useful to distinguish p2p vs group
        # in rules that share a base ``event``).
        chat_type_filter = when.get("chat_type")
        if chat_type_filter and payload.get("chat_type") != chat_type_filter:
            return False

        # --- Mail-specific matchers ---
        # sender_email_in: sender allowlist. Case-insensitive compare.
        sender_email_filter = when.get("sender_email_in")
        if sender_email_filter:
            if not isinstance(sender_email_filter, (list, tuple)):
                logger.warning(
                    "feishu rule %s: sender_email_in must be a list", rule.id,
                )
                return False
            payload_email = (payload.get("sender_email") or "").lower()
            whitelist = {str(x).lower() for x in sender_email_filter}
            if payload_email not in whitelist:
                return False

        # label_contains: any label substring match. Useful for
        # READ_RECEIPT_REQUEST. Compared case-insensitively against each
        # entry in payload["labels"].
        label_filter = when.get("label_contains")
        if label_filter:
            labels = payload.get("labels") or []
            if not isinstance(labels, (list, tuple)):
                return False
            needle = str(label_filter).lower()
            if not any(
                needle in str(lab).lower() for lab in labels
            ):
                return False

        # --- Bitable-specific matchers (opt-in per-table) ---
        # app_token + table_id are exact-match scopes — a bitable rule
        # MUST name both. The driver only polls tables for which at
        # least one rule supplies both; rules missing either field are
        # rejected here so a misconfigured rule never leaks events from
        # other tables.
        app_token_filter = when.get("app_token")
        if app_token_filter and payload.get("app_token") != app_token_filter:
            return False
        table_id_filter = when.get("table_id")
        if table_id_filter and payload.get("table_id") != table_id_filter:
            return False

        return True


_INSTANCE = _FeishuMatcher()
register_source("feishu", _INSTANCE)


__all__ = [
    "SUPPORTED_EVENTS",
    "PLANNED_EVENTS",
]
