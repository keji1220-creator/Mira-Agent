"""Abstract base classes for feishu drivers.

Per-domain drivers (mail / calendar / task / ...) subclass either
``PollDriver`` (periodic ``lark-cli`` query, dedup by id) or ``EventPusher``
(long-lived ``lark-cli`` subprocess that streams events). The base classes
own the heavy lifting:

  - state persistence (per-driver JSON file under
    ``$FG_DATA_ROOT/runtime/feishu/<driver.id>.state.json``)
  - dedup LRU keyed by configurable event id field
  - error classification (``LarkResult.error_kind``) → ``service_notice``
    surfacing (once per kind per run; AUTH_EXPIRED / SCOPE_MISSING /
    NOT_INSTALLED escalated to the user)
  - exponential backoff on transient errors
  - per-rule fan-out via an injected ``dispatcher`` callable
    (``triggers/sources/feishu/listener.py`` provides the unified engine
    bridge)

Per-driver responsibility shrinks to:

  - ``poll_once()`` returning a list of ``Event`` (for ``PollDriver``), OR
  - ``build_cmd() + parse_line(line)`` (for ``EventPusher``)

Rule loading uses ``triggers.engine.rule_store`` so drivers and the trigger
engine share one rule set. Every production caller injects an explicit
dispatcher; ``_default_dispatcher`` raises to make misconfiguration visible.

See ARCHITECTURE.md.
"""
from __future__ import annotations

import abc
import asyncio
import json
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Deque,
    Dict,
    List,
    Optional,
    Set,
)

from .._lark import LarkResult, _clean_env_for_lark_cli

logger = logging.getLogger("feishu.host")


# =============================================================================
# Public Event shape — what drivers emit, what the router consumes
# =============================================================================

@dataclass
class Event:
    """One observed feishu event ready to be dispatched through the
    source-agnostic trigger router.

    Drivers produce ``Event`` instances; the base class wraps each one in
    the router envelope shape ``{source, rule_id, event_type, fired_at_ms,
    payload}`` and calls ``handle_trigger_async``. Drivers don't need to
    know about rule matching — that's the router's job.
    """

    # Unique id used for dedupe. message_id / event_id / record_id /
    # depending on the domain. Drivers MUST set this consistently or
    # dedupe will fail to suppress duplicates across poll cycles.
    id: str

    # Logical event type the router rules match on. E.g. "im_mention",
    # "mail.new", "calendar.event_starting", "task.assigned". This is the
    # value rules use in ``when.event``.
    event_type: str

    # Free-form payload dict; router exposes it to the rule's prompt
    # template via ``{{var}}`` substitution. Convention: include every
    # field that might be useful for rule matching OR prompt rendering.
    payload: Dict[str, Any] = field(default_factory=dict)

    # Optional: when this event happened (ms epoch). When None, dispatch
    # uses ``int(time.time() * 1000)``.
    fired_at_ms: Optional[int] = None


# Type aliases for the callbacks injected at construction time.
ServiceNoticeCallback = Callable[[str, str], None]
"""(severity, message) — fires once per kind per run; mac-app surfaces as
UN banner."""

DispatcherCallback = Callable[..., Awaitable[Any]]
"""Async dispatcher signature: ``await dispatcher(envelope, notify=...)``
returns a TriggerResult-shaped object the host reads ``.decision`` /
``.rule_id`` off. Production callers MUST inject one (the daemon path
binds ``FeishuListener._make_dispatcher`` which bridges into
``triggers.engine.handle_event``); ``_default_dispatcher`` raises and is
kept only as a guard against silent misconfiguration."""

NotifyCallback = Callable[[Any], None]
"""(TriggerResult) — fired when surface_type=user_notify produces a
non-silent response. Caller routes to mac-app via fgTriggerFired."""


# =============================================================================
# Driver protocol (what FeishuListenerHost expects)
# =============================================================================

class Driver(abc.ABC):
    """Common interface every driver implements.

    Subclasses typically extend ``PollDriver`` or ``EventPusher`` — not
    this class directly — so they pick up the framework's state /
    dedupe / dispatch machinery for free.
    """

    #: Unique driver id. Becomes the state file name + dedupe key. MUST
    #: be filesystem-safe; convention is ``<domain>.<mode>`` e.g.
    #: ``"im.poll"`` or ``"mail.watch"``.
    id: str = ""

    #: Logical event types this driver can emit. Used for rule matching and
    #: driver capability discovery.
    event_types: List[str] = []

    async def setup(
        self,
        *,
        data_root: Path,
        service_notice_cb: Optional[ServiceNoticeCallback],
        notify_cb: Optional[NotifyCallback],
        dispatcher: Optional[DispatcherCallback],
    ) -> None:
        """Called once by the host before ``run()``. Stash the callbacks +
        prepare driver-local state. Subclasses should call ``super().setup``
        to keep the framework machinery wired correctly.
        """
        self._data_root = data_root
        self._service_notice_cb = service_notice_cb
        self._notify_cb = notify_cb
        # Production callers MUST inject a dispatcher (see DispatcherCallback
        # docstring). The fallback raises in ``_default_dispatcher`` so
        # misconfiguration is loud.
        self._dispatcher = dispatcher or _default_dispatcher
        self._stopping = asyncio.Event()
        self._notified_kinds: Set[str] = set()
        self._state_path = data_root / "runtime" / "feishu" / f"{self.id}.state.json"
        self._seen_ids: Deque[str] = deque(maxlen=self._dedup_capacity())
        self._load_state()

    @abc.abstractmethod
    async def run(self) -> None:
        """Main driver loop. Runs until ``stop()`` is called or an
        unrecoverable error fires. Implementations should:

          - call ``self._wait_for_stop_or(timeout)`` between cycles so
            ``stop()`` shuts down cleanly
          - catch their own per-cycle exceptions, log, then continue
        """

    async def stop(self) -> None:
        """Signal the run loop to drain + exit. The host calls this on
        adapter disconnect; safe to call multiple times.
        """
        self._stopping.set()

    async def on_rules_changed(self, rules: List[Any]) -> None:
        """Re-read trigger rules. Optional override; default is no-op.
        Triggered when the host receives a SIGHUP-like signal or on a
        deliberate API reload. Drivers that filter what they poll/watch
        based on rule content should react here.
        """
        # Default no-op; subclasses opt in.
        _ = rules

    # ---- framework-provided utilities (subclasses don't override) -------

    def _dedup_capacity(self) -> int:
        """LRU max size for the per-driver seen-id set. Override to tune."""
        return 500

    async def _dispatch_event(self, event: Event, rules: List[Any]) -> None:
        """Build the router envelope + fire ``handle_trigger_async`` for
        every rule whose ``when.event`` matches ``event.event_type``.

        Subclasses normally don't call this directly; the framework's
        per-mode loop (``_poll_loop`` / ``_pusher_loop``) handles it.
        """
        if not self._dispatcher:
            return
        fired_at_ms = event.fired_at_ms or int(time.time() * 1000)
        for rule in rules:
            when = getattr(rule, "when", {}) or {}
            if when.get("event") != event.event_type:
                continue
            envelope = {
                "source": "feishu",
                "rule_id": rule.id,
                "event_type": event.event_type,
                "fired_at_ms": fired_at_ms,
                "payload": event.payload,
            }
            try:
                result = await self._dispatcher(envelope, notify=self._notify_cb)
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "feishu driver=%s: dispatch crashed rule=%s id=%s: %s",
                    self.id, rule.id, event.id, exc,
                )
                continue
            logger.info(
                "feishu driver=%s rule=%s id=%s → %s",
                self.id, rule.id, event.id,
                getattr(result, "decision", "unknown"),
            )

    def _classify_lark_error(self, result: LarkResult) -> None:
        """Surface actionable lark-cli errors via service_notice_cb once
        per kind per run. Other errors → log + continue.
        """
        kind = (result.error_kind or "GENERIC").upper()
        raw = (result.error or "").strip()[:300]
        logger.warning(
            "feishu driver=%s lark-cli err kind=%s msg=%s",
            self.id, kind, raw,
        )
        actionable = {"AUTH_EXPIRED", "SCOPE_MISSING", "NOT_INSTALLED"}
        if kind not in actionable or kind in self._notified_kinds:
            return
        self._notified_kinds.add(kind)
        if self._service_notice_cb is None:
            return
        try:
            self._service_notice_cb("warning", _user_message_for(kind, raw))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "feishu driver=%s service_notice_cb crashed: %s",
                self.id, exc,
            )

    async def _wait_for_stop_or(self, timeout_sec: float) -> bool:
        """Sleep up to ``timeout_sec`` OR return early when ``stop()`` is
        called. Returns True iff stop was signaled (caller should break
        out of its main loop).
        """
        if self._stopping.is_set():
            return True
        try:
            await asyncio.wait_for(self._stopping.wait(), timeout=timeout_sec)
            return True
        except asyncio.TimeoutError:
            return False

    # ---- state persistence (private; framework owns the file) -----------

    def _load_state(self) -> None:
        # Always initialize so cold start (state file missing) + parse failure
        # paths still give subclasses a usable {} they can .get() / [] = into.
        # Initialize before reading the file so every cold-start and
        # parse-failure path leaves subclasses with a usable dictionary.
        self._extra_state: Dict[str, Any] = {}
        path = self._state_path
        if not path.exists():
            return
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "feishu driver=%s: state load failed (%s); starting fresh",
                self.id, exc,
            )
            return
        seen = doc.get("seen_ids") or []
        if isinstance(seen, list):
            self._seen_ids.clear()
            for sid in seen[-self._dedup_capacity():]:
                if isinstance(sid, str):
                    self._seen_ids.append(sid)
        # Subclasses can stash additional fields under self._extra_state.
        extra = doc.get("extra")
        if isinstance(extra, dict):
            self._extra_state = extra

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            doc: Dict[str, Any] = {
                "driver_id": self.id,
                "seen_ids": list(self._seen_ids),
                "extra": getattr(self, "_extra_state", {}),
                "saved_at_ms": int(time.time() * 1000),
            }
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._state_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "feishu driver=%s: state save failed: %s", self.id, exc,
            )


# =============================================================================
# PollDriver — periodic lark-cli query
# =============================================================================

class PollDriver(Driver):
    """Periodic poll driver. Subclass implements :meth:`poll_once` returning
    a list of ``Event``; the base class handles loop, dedup, state, error
    classification, and dispatch.

    Subclass example::

        class MailPollDriver(PollDriver):
            id = "mail.poll"
            event_types = ["mail.new"]
            poll_interval_sec = 60.0

            async def poll_once(self) -> List[Event]:
                # call lark-cli, parse, return list of Event
                ...
    """

    #: Default poll interval. Subclasses can override.
    poll_interval_sec: float = 60.0

    #: How far back overlap the window between cycles, to catch boundary
    #: messages delayed at the last cycle's edge.
    overlap_sec: int = 60

    #: Backoff cap when poll_once consistently raises classifies errors.
    backoff_cap_sec: float = 300.0

    async def run(self) -> None:
        # Load rule list once; subclasses can refresh inside their
        # poll_once via on_rules_changed.
        backoff = 1.0
        while not self._stopping.is_set():
            t0 = time.monotonic()
            try:
                rules = self._load_rules_for_source()
                events = await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "feishu driver=%s: poll_once crashed: %s",
                    self.id, exc,
                )
                # Backoff before retry — same cap regardless of error
                # type. Specific kinds are surfaced inside _classify_lark_error.
                if await self._wait_for_stop_or(backoff):
                    break
                backoff = min(backoff * 2.0, self.backoff_cap_sec)
                continue
            backoff = 1.0

            for event in events:
                if not event.id or event.id in self._seen_ids:
                    continue
                self._seen_ids.append(event.id)
                await self._dispatch_event(event, rules)

            self._save_state()
            elapsed = time.monotonic() - t0
            remaining = max(0.0, self.poll_interval_sec - elapsed)
            if remaining <= 0:
                await asyncio.sleep(0)
                continue
            if await self._wait_for_stop_or(remaining):
                break
        logger.info("feishu driver=%s: poll loop exited", self.id)

    @abc.abstractmethod
    async def poll_once(self) -> List[Event]:
        """Drive-specific: query lark-cli, return new events.

        Should not handle dedup (framework does). Should classify
        lark-cli errors via ``self._classify_lark_error(result)`` to
        surface actionable problems to the user.
        """

    def _load_rules_for_source(self) -> List[Any]:
        """Load the user's enabled feishu rules. Override to inject test
        rules; the default uses ``triggers.engine.rule_store`` so drivers
        and ``triggers.engine.handle_event`` see the same rule set.
        """
        try:
            from triggers.engine.rule_store import load_rules
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "feishu driver=%s: rule_store unavailable: %s",
                self.id, exc,
            )
            return []
        try:
            # ``triggers.engine.rule_store.load_rules`` already filters
            # ``enabled=True`` and ``deleted_at is None``; we only need
            # to slice by source. Attribute access (``r.source``) works
            # for both the new ``Rule`` dataclass and any duck-typed
            # test fake — every caller in the host uses ``getattr(rule,
            # "when", {})`` / ``rule.id`` style access.
            return [r for r in load_rules() if r.source == "feishu"]
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "feishu driver=%s: load_rules crashed: %s", self.id, exc,
            )
            return []


# =============================================================================
# EventPusher — long-lived lark-cli subprocess
# =============================================================================

class EventPusher(Driver):
    """Long-lived subprocess driver. Used for lark-cli commands that emit
    NDJSON / SSE on stdout (``+watch``, ``event consume``, etc.). The
    base class spawns + reads + restarts on exit; the subclass declares
    the command + parses each line.

    Subclass example::

        class MailWatchPusher(EventPusher):
            id = "mail.watch"
            event_types = ["mail.new"]

            def build_cmd(self) -> List[str]:
                return ["lark-cli", "mail", "+watch", "--format", "json"]

            def parse_line(self, line: str) -> Optional[Event]:
                obj = json.loads(line)
                return Event(
                    id=obj["message_id"],
                    event_type="mail.new",
                    payload=obj,
                )
    """

    #: Backoff cap when subprocess keeps exiting non-zero.
    backoff_cap_sec: float = 300.0

    #: Per-line read timeout from the subprocess stdout. None = no timeout
    #: (block forever waiting for the next event). Set to a positive value
    #: when the upstream emits keepalive frames and you want to detect
    #: a hung pipe.
    read_timeout_sec: Optional[float] = None

    @abc.abstractmethod
    def build_cmd(self) -> List[str]:
        """Return the lark-cli argv to spawn. argv[0] = "lark-cli"."""

    @abc.abstractmethod
    def parse_line(self, line: str) -> Optional[Event]:
        """Translate one stdout line → Event (or None to skip)."""

    async def run(self) -> None:
        backoff = 1.0
        while not self._stopping.is_set():
            try:
                exit_code = await self._spawn_and_drain()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "feishu driver=%s: pusher loop crashed: %s",
                    self.id, exc,
                )
                exit_code = -1
            if self._stopping.is_set():
                break
            logger.warning(
                "feishu driver=%s: subprocess exited code=%s; backoff %.0fs",
                self.id, exit_code, backoff,
            )
            if await self._wait_for_stop_or(backoff):
                break
            backoff = min(backoff * 2.0, self.backoff_cap_sec)
        logger.info("feishu driver=%s: pusher loop exited", self.id)

    async def _spawn_and_drain(self) -> int:
        cmd = self.build_cmd()
        if not cmd:
            logger.error("feishu driver=%s: build_cmd returned empty", self.id)
            return -1
        # Keep agent namespace variables out of the long-lived ``lark-cli``
        # process so it does not interpret itself as a nested agent context.
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_clean_env_for_lark_cli(),
        )
        assert proc.stdout is not None
        logger.info(
            "feishu driver=%s: spawned subprocess pid=%s cmd=%s",
            self.id, proc.pid, " ".join(cmd),
        )
        try:
            while not self._stopping.is_set():
                try:
                    if self.read_timeout_sec is not None:
                        raw = await asyncio.wait_for(
                            proc.stdout.readline(), timeout=self.read_timeout_sec,
                        )
                    else:
                        raw = await proc.stdout.readline()
                except asyncio.TimeoutError:
                    logger.warning(
                        "feishu driver=%s: subprocess read timeout (%.0fs); restarting",
                        self.id, self.read_timeout_sec,
                    )
                    break
                if not raw:
                    break  # EOF — subprocess exited
                try:
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "feishu driver=%s: bad utf8: %s", self.id, exc,
                    )
                    continue
                if not line:
                    continue
                try:
                    event = self.parse_line(line)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "feishu driver=%s: parse_line crashed line=%r: %s",
                        self.id, line[:200], exc,
                    )
                    continue
                if event is None:
                    continue
                if not event.id or event.id in self._seen_ids:
                    continue
                self._seen_ids.append(event.id)
                rules = self._load_rules_for_source()
                await self._dispatch_event(event, rules)
                # Save state periodically (every event is fine; bounded
                # to one write per real event).
                self._save_state()
        finally:
            if proc.returncode is None:
                try:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=3.0)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
                except ProcessLookupError:
                    pass
        return proc.returncode if proc.returncode is not None else -1

    def _load_rules_for_source(self) -> List[Any]:
        """Load enabled feishu rules from the unified store.

        ``triggers.engine.rule_store.load_rules`` already filters
        ``enabled=True`` and soft-deleted rules.
        """
        try:
            from triggers.engine.rule_store import load_rules
        except Exception:  # noqa: BLE001
            return []
        try:
            return [r for r in load_rules() if r.source == "feishu"]
        except Exception:  # noqa: BLE001
            return []


# =============================================================================
# Default dispatcher guard
# =============================================================================

async def _default_dispatcher(envelope: Dict[str, Any], *, notify=None) -> Any:
    """Trap for misconfigured hosts.

    Every production caller injects a real dispatcher — the daemon path
    binds :func:`triggers.sources.feishu.listener.FeishuListener._make_dispatcher`
    which bridges into :func:`triggers.engine.handle_event`. If you see
    ``NotImplementedError`` raised here, a caller built a
    :class:`FeishuListenerHost` without passing ``dispatcher=...``: fix the
    caller so all event sources continue to use the unified rule store.
    """
    raise NotImplementedError(
        "feishu host: _default_dispatcher invoked. Every "
        "FeishuListenerHost MUST be constructed with an "
        "explicit `dispatcher=` (production: FeishuListener._make_dispatcher "
        "in triggers/sources/feishu/listener.py; tests: a capture stub). "
        "Failing loud prevents dispatch through an unintended rule source."
    )


# =============================================================================
# User-facing service_notice messages
# =============================================================================

def _user_message_for(kind: str, raw: str) -> str:
    if kind == "AUTH_EXPIRED":
        return (
            "Feishu auth expired. Run `lark-cli auth login --recommend` "
            "in a terminal, then restart Focus Guardian."
        )
    if kind == "SCOPE_MISSING":
        return (
            "Feishu driver is missing scopes. Run "
            '`lark-cli auth login --scope "..."` for the missing scope (check '
            "the log for details) and restart Focus Guardian."
        )
    if kind == "NOT_INSTALLED":
        return (
            "lark-cli is not installed. Run "
            "`npm install -g @larksuite/cli`, then restart Focus Guardian."
        )
    return f"Feishu driver error ({kind}): {raw}"


__all__ = [
    "Driver",
    "PollDriver",
    "EventPusher",
    "Event",
    "ServiceNoticeCallback",
    "NotifyCallback",
    "DispatcherCallback",
]
