"""IM poll driver — periodic ``lark-cli im +messages-search`` over feishu.

Current behavior:

  - Two event types: ``im_mention`` (``--is-at-me``) and
    ``im_p2p_received`` (``--chat-type p2p``).
  - Cold-start lookback: 5 minutes; subsequent cycles use
    ``last_poll - 60s`` overlap to catch boundary delays.
  - Dedup by ``message_id`` against the framework's bounded LRU
    (``_seen_ids``, cap 500), persisted across daemon restarts via the
    framework's state file at ``runtime/feishu/im_poll.state.json``.
  - Self-echo suppression: messages whose sender open_id matches the
    listener's own user open_id are marked seen + skipped. The user
    open_id is resolved once in :meth:`setup` via ``lark-cli auth status``.
  - Per-rule fan-out: matching rules (where ``source=feishu`` +
    ``when.event=<event_type>``) each receive their own envelope. The
    router's downstream matcher handles the remaining ``when.*`` keys
    (chat_id_in / sender_open_id_in / keyword_contains / chat_type).
  - Service notices for AUTH_EXPIRED / SCOPE_MISSING / NOT_INSTALLED
    fire exactly once per kind per process, via
    :meth:`PollDriver._classify_lark_error`.

Driver id: ``im.poll``. Auto-discovered by
``plugins.feishu.host.drivers.register_all``.

WHY POLLING (and not ``lark-cli event consume``)
================================================

``lark-cli event`` exists but every EventKey it exposes has
``auth_types: [bot]`` and requires the user to register the app's event
subscriptions in the feishu open-platform console — a separate per-tenant
manual setup beyond ``lark-cli auth login``. The user's existing OAuth
identity (user, not bot) already grants:

  - ``im:message.p2p_msg:get_as_user``
  - ``im:message.group_msg:get_as_user``
  - ``im:message:readonly``
  - ``search:message``

…which combine with ``im +messages-search`` to provide the trigger pipeline
without per-tenant event-subscription setup. The default polling interval
trades sub-second delivery for simpler configuration.

ENV OVERRIDES
=============

``FG_FEISHU_POLL_INTERVAL_SEC`` (float, seconds) — override the default
30s poll cadence.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from ..._lark import LarkResult, run_lark
from ..base import (
    DispatcherCallback,
    Driver,
    Event,
    NotifyCallback,
    PollDriver,
    ServiceNoticeCallback,
)

logger = logging.getLogger("feishu.host.im")


# =============================================================================
# Defaults & constants
# =============================================================================

DEFAULT_POLL_INTERVAL_SEC = 30.0
DEFAULT_LOOKBACK_OVERLAP_SEC = 60
COLD_START_LOOKBACK_SEC = 5 * 60

SUPPORTED_EVENT_TYPES: Set[str] = {"im_p2p_received", "im_mention"}


# =============================================================================
# Driver
# =============================================================================

class IMPollDriver(PollDriver):
    """Periodic ``lark-cli im +messages-search`` driver."""

    id = "im.poll"
    event_types = ["im_mention", "im_p2p_received"]

    def __init__(self) -> None:
        # PollDriver doesn't have an __init__ that fans out construction
        # args, so we keep them as instance attributes resolved at
        # setup() time below (env-overridable + injectable for tests).
        self.poll_interval_sec = self._resolve_poll_interval()
        # Test/injection hooks. Default: read real rules + run real
        # lark-cli. Tests overwrite these to inject canned behavior.
        self._run_lark_sync: Callable[..., LarkResult] = run_lark
        self._rules_loader_override: Optional[Callable[[], List[Any]]] = None
        # Resolved by setup() via `lark-cli auth status`.
        self._user_open_id: Optional[str] = None

    # ---- lifecycle -----------------------------------------------------

    async def setup(
        self,
        *,
        data_root: Path,
        service_notice_cb: Optional[ServiceNoticeCallback],
        notify_cb: Optional[NotifyCallback],
        dispatcher: Optional[DispatcherCallback],
    ) -> None:
        """Stash callbacks + resolve user open_id for self-echo filtering."""
        await super().setup(
            data_root=data_root,
            service_notice_cb=service_notice_cb,
            notify_cb=notify_cb,
            dispatcher=dispatcher,
        )
        if not hasattr(self, "_extra_state"):
            self._extra_state = {}
        # Preflight: resolve the user's own open_id so we can suppress
        # self-echo messages (the listener observes its own sends through
        # the search API). Soft failure is OK — we just won't filter.
        await self._refresh_user_open_id()

    # ---- poll_once -----------------------------------------------------

    async def poll_once(self) -> List[Event]:
        """One poll cycle: read rules, query lark-cli per event type the
        rules need, return normalized events.

        Dedup happens in the framework's run loop based on ``Event.id``.
        """
        rules = self._load_rules_for_source()
        if not rules:
            return []

        wanted: Set[str] = set()
        unsupported_seen: Set[str] = set()
        for r in rules:
            when = getattr(r, "when", {}) or {}
            ev = when.get("event")
            if not ev:
                continue
            if ev in SUPPORTED_EVENT_TYPES:
                wanted.add(ev)
            else:
                unsupported_seen.add(ev)

        for ev in unsupported_seen:
            tag = f"unsupported:{ev}"
            if tag not in self._notified_kinds:
                logger.warning(
                    "feishu im.poll: rule uses event %r which is not "
                    "implemented (supported events: %s). Skipping rules "
                    "with this event.",
                    ev, sorted(SUPPORTED_EVENT_TYPES),
                )
                self._notified_kinds.add(tag)

        if not wanted:
            return []

        # Time window: from (last_poll - overlap) up to now. Cold-start
        # lookback so we don't drown the user in old @-mentions
        # accumulated before the listener existed.
        now_ms = int(time.time() * 1000)
        last_poll_ms = int(self._extra_state.get("last_poll_ms", 0) or 0)
        if last_poll_ms == 0:
            start_ms = now_ms - COLD_START_LOOKBACK_SEC * 1000
        else:
            start_ms = last_poll_ms - DEFAULT_LOOKBACK_OVERLAP_SEC * 1000
        start_iso = self._ms_to_iso_local(start_ms)
        end_iso = self._ms_to_iso_local(now_ms)

        # Per event type: search + collect.
        events: List[Event] = []
        if "im_mention" in wanted:
            mentions = await self._search_messages(
                start_iso=start_iso, end_iso=end_iso, is_at_me=True,
            )
            for m in mentions:
                ev = self._message_to_event("im_mention", m)
                if ev is not None:
                    events.append(ev)
        if "im_p2p_received" in wanted:
            p2p = await self._search_messages(
                start_iso=start_iso, end_iso=end_iso, chat_type="p2p",
            )
            for m in p2p:
                ev = self._message_to_event("im_p2p_received", m)
                if ev is not None:
                    events.append(ev)

        self._extra_state["last_poll_ms"] = now_ms
        return events

    # ---- helpers -------------------------------------------------------

    def _message_to_event(
        self, event_type: str, msg: Dict[str, Any],
    ) -> Optional[Event]:
        """Normalize one lark-cli message dict into an Event.

        Returns None when the message is a self-echo (sender_id matches
        the listener's user_open_id) — the framework's dedup needs the
        Event.id to mark-seen, so we ALSO synthesize an id from
        message_id and mark it ourselves before returning None.
        """
        mid = str(msg.get("message_id") or "")
        if not mid:
            return None
        sender_id = (msg.get("sender") or {}).get("id") or ""
        if self._user_open_id and sender_id == self._user_open_id:
            # Self-echo: mark seen so we never re-evaluate this msg, but
            # don't dispatch.
            if mid not in self._seen_ids:
                self._seen_ids.append(mid)
            return None
        return Event(
            id=mid,
            event_type=event_type,
            payload=self._build_payload(event_type, msg),
            fired_at_ms=self._msg_create_time_ms(msg),
        )

    @staticmethod
    def _build_payload(event_type: str, msg: Dict[str, Any]) -> Dict[str, Any]:
        sender = msg.get("sender") or {}
        return {
            "chat_id": msg.get("chat_id", ""),
            "chat_type": "p2p" if event_type == "im_p2p_received" else "group",
            "sender_open_id": sender.get("id", ""),
            "sender_type": sender.get("sender_type", ""),
            "preview": str(msg.get("content") or "")[:500],
            "message_id": msg.get("message_id", ""),
            "message_type": msg.get("msg_type", ""),
            "thread_id": msg.get("thread_id", ""),
            "message_app_link": msg.get("message_app_link", ""),
            "mentions": [
                {"open_id": m.get("id"), "name": m.get("name")}
                for m in (msg.get("mentions") or [])
                if isinstance(m, dict)
            ],
            "event_type": event_type,
        }

    async def _search_messages(
        self,
        *,
        start_iso: str,
        end_iso: str,
        is_at_me: bool = False,
        chat_type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        args: List[str] = [
            "im", "+messages-search",
            "--start", start_iso, "--end", end_iso,
            "--page-size", "50",
        ]
        if is_at_me:
            args.append("--is-at-me")
        if chat_type:
            args.extend(["--chat-type", chat_type])

        try:
            result: LarkResult = await asyncio.to_thread(
                self._run_lark_sync, args,
                fmt="json", as_identity="user", timeout_sec=20.0,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("feishu im.poll: run_lark crashed: %s", exc)
            return []

        if not result.ok:
            self._classify_lark_error(result)
            return []

        body = result.data if isinstance(result.data, dict) else {}
        if not body.get("ok"):
            logger.warning(
                "feishu im.poll: lark-cli reported ok=false: %s",
                str(body)[:300],
            )
            return []
        msgs = (body.get("data") or {}).get("messages") or []
        return [m for m in msgs if isinstance(m, dict)]

    async def _refresh_user_open_id(self) -> None:
        try:
            result: LarkResult = await asyncio.to_thread(
                self._run_lark_sync, ["auth", "status"],
                fmt="json", as_identity="", timeout_sec=10.0,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("feishu im.poll: auth status crashed: %s", exc)
            return
        if not result.ok:
            self._classify_lark_error(result)
            return
        if isinstance(result.data, dict):
            uoid = result.data.get("userOpenId")
            if uoid:
                self._user_open_id = str(uoid)
                logger.info(
                    "feishu im.poll: user open_id resolved (%s…)", uoid[:8],
                )

    def _load_rules_for_source(self) -> List[Any]:
        """Load enabled feishu rules. Overridden by the parent class
        impl by default; we add an injection hook for tests."""
        if self._rules_loader_override is not None:
            try:
                return [
                    r for r in self._rules_loader_override()
                    if getattr(r, "source", None) == "feishu"
                    and getattr(r, "enabled", True)
                ]
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "feishu im.poll: injected rules_loader crashed: %s", exc,
                )
                return []
        return super()._load_rules_for_source()

    @staticmethod
    def _resolve_poll_interval() -> float:
        env = os.environ.get("FG_FEISHU_POLL_INTERVAL_SEC")
        if env:
            try:
                return float(env)
            except ValueError:
                logger.warning(
                    "feishu im.poll: FG_FEISHU_POLL_INTERVAL_SEC=%r unparseable; "
                    "falling back to %.0fs", env, DEFAULT_POLL_INTERVAL_SEC,
                )
        return DEFAULT_POLL_INTERVAL_SEC

    @staticmethod
    def _ms_to_iso_local(ms: int) -> str:
        """Format ms timestamp as ISO 8601 with the local timezone offset
        (lark-cli wants ``YYYY-MM-DDTHH:MM:SS±HH:MM``)."""
        dt = datetime.fromtimestamp(ms / 1000.0).astimezone().replace(microsecond=0)
        return dt.isoformat()

    @staticmethod
    def _msg_create_time_ms(msg: Dict[str, Any]) -> Optional[int]:
        """Parse lark-cli's ``create_time`` (``"YYYY-MM-DD HH:MM"`` local
        time) to a millisecond timestamp. Best-effort; returns None when
        unparseable."""
        ct = msg.get("create_time")
        if not isinstance(ct, str):
            return None
        local_tz = datetime.now().astimezone().tzinfo
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(ct, fmt)
                return int(dt.replace(tzinfo=local_tz).timestamp() * 1000)
            except ValueError:
                continue
        return None


def register(host: Any) -> None:
    host.register(IMPollDriver())


__all__ = [
    "IMPollDriver",
    "SUPPORTED_EVENT_TYPES",
    "register",
]
