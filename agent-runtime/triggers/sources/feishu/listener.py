"""Feishu event-source listener.

The listener dispatches through :func:`triggers.engine.handle_event` without
modifying the existing
multi-driver host or per-domain driver implementations under
``plugins/feishu/host/`` (which keep all of their state persistence,
dedupe, lark-cli error classification, and per-driver polling logic
intact).

The migration is mechanical: the host emits per-rule envelopes of shape
``{source, rule_id, event_type, fired_at_ms, payload}``; we translate
each to the engine's source-agnostic shape ``{source, type, time,
payload}`` and call ``handle_event`` once per observed feishu event.
The engine itself loads matching rules from
``triggers.engine.rule_store`` and handles match / cooldown / prompt /
backend dispatch — there is no per-rule fan-out at this layer anymore.

Public surface
==============

``FeishuListener`` owns one host + dispatcher closure. Lifecycle:

    listener = FeishuListener(
        agent_factory=lambda: my_agent,
        trace_writer=my_trace_writer,
        service_notice_cb=lambda sev, msg: ...,
    )
    await listener.start()
    ...
    await listener.stop()

``start()`` is idempotent; ``stop()`` drains every driver before returning.
Failure to start (e.g. lark-cli not installed) raises but is normally
caught by the gateway adapter spawning the listener so daemon boot
never fails on feishu unavailability.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)


# Suppression de-dup window — see _make_dispatcher() for rationale.
_DEDUP_WINDOW_SEC = 60.0


class FeishuListener:
    """Composes :class:`FeishuListenerHost` + new-engine dispatcher.

    Owns the lifetime of one host instance. The host registers every
    feishu driver via the existing
    ``plugins.feishu.host.drivers.register_all`` auto-discovery (so
    adding a new driver still = drop a file under
    ``plugins/feishu/host/drivers/``).

    The dispatcher we inject:

      1. Receives one per-rule envelope per matching rule from the host
         (the host's :meth:`Driver._dispatch_event` fans out per rule
         based on the OLD ``plugins.memory.focus_guardian.triggers``
         rule store).
      2. Deduplicates the call within a short window keyed by event id
         + envelope source — the host's per-rule fan-out is redundant
         under the new engine (which does its own rule matching), so
         we only fire ``handle_event`` once per observed event.
      3. Translates the per-rule envelope to the engine's
         source-agnostic event shape, then awaits
         :func:`triggers.engine.handle_event`.
      4. Returns a dataclass with the legacy ``decision`` / ``rule_id``
         attributes so the host's logging + ``notify_cb`` paths
         keep working without modification to ``plugins/feishu/host/``.

    Args:
        agent_factory: Forwarded to ``handle_event``. Production passes
            ``lambda: macapp_adapter._agent``; tests pass a Mock.
        trace_writer: Forwarded to ``handle_event``. Same contract as
            the chat-side trigger handler in ``macapp_stdio``.
        service_notice_cb: Forwarded to the host as the service-notice
            sink. The host fires it once per error-kind per process
            (AUTH_EXPIRED / SCOPE_MISSING / NOT_INSTALLED) so the
            mac-app can surface a banner with the exact ``lark-cli
            auth login`` command needed to recover.
        notify_cb: Forwarded to the host for compatible notification handling.
        data_root: Override for tests; the host defaults to
            ``$FG_DATA_ROOT`` or ``~/.focusguardian``.
        host_factory: Test seam — lets a test inject a stub host that
            records ``setup()`` / ``start()`` / ``stop()`` calls without
            actually shelling out to lark-cli.
        drivers_register_all: Test seam — defaults to the production
            ``plugins.feishu.host.drivers.register_all``; tests can
            inject a no-op or a custom driver registration callable.
    """

    def __init__(
        self,
        *,
        agent_factory: Optional[Callable[[], Any]] = None,
        trace_writer: Optional[Any] = None,
        service_notice_cb: Optional[Callable[[str, str], None]] = None,
        notify_cb: Optional[Callable[[Any], None]] = None,
        data_root: Optional[Path] = None,
        host_factory: Optional[Callable[..., Any]] = None,
        drivers_register_all: Optional[Callable[[Any], int]] = None,
    ) -> None:
        self._agent_factory = agent_factory
        self._trace_writer = trace_writer
        self._service_notice_cb = service_notice_cb
        self._notify_cb = notify_cb
        self._data_root = data_root
        self._host_factory = host_factory
        self._drivers_register_all = drivers_register_all

        self._host: Any = None
        self._started = False
        # Dedup: maps event_id -> monotonic ts of the last engine fire.
        # The host fans out per matching legacy-store rule for each event;
        # under the new engine we want exactly one ``handle_event`` per
        # observed event, with the engine deciding which rules match.
        self._recent_event_fires: Dict[str, float] = {}

    # ---- lifecycle ----------------------------------------------------

    async def start(self) -> None:
        """Build the host, register all drivers, dispatch ``start()``.

        Idempotent: a second start() is a no-op (logs at debug).
        Non-fatal: import failures are logged and the listener stays
        inert (``running()`` returns False).
        """
        if self._started:
            logger.debug("FeishuListener.start: already started — no-op")
            return

        if not self._feishu_enabled():
            logger.info("FeishuListener.start: feishu connector disabled — no-op")
            return

        if self._host_factory is None:
            try:
                from plugins.feishu.host import FeishuListenerHost  # type: ignore
            except Exception as exc:
                logger.warning(
                    "FeishuListener: FeishuListenerHost import failed: %s — "
                    "listener disabled",
                    exc,
                )
                return
            host_ctor = FeishuListenerHost
        else:
            host_ctor = self._host_factory

        # Build the host with our engine-bound dispatcher. We intentionally
        # Do not pass a default dispatcher: every event must flow through
        # triggers.engine.handle_event.
        host_kwargs: Dict[str, Any] = {
            "notify_cb": self._notify_cb,
            "service_notice_cb": self._service_notice_cb,
            "dispatcher": self._make_dispatcher(),
        }
        if self._data_root is not None:
            host_kwargs["data_root"] = self._data_root
        self._host = host_ctor(**host_kwargs)

        if self._drivers_register_all is None:
            try:
                from plugins.feishu.host.drivers import (  # type: ignore
                    register_all as register_drivers,
                )
            except Exception as exc:
                logger.warning(
                    "FeishuListener: drivers.register_all import failed: %s — "
                    "host will start with zero drivers",
                    exc,
                )
                register_drivers = lambda _: 0  # noqa: E731
        else:
            register_drivers = self._drivers_register_all

        try:
            count = register_drivers(self._host)
            await self._host.start()
            self._started = True
            logger.info(
                "FeishuListener: started (%d driver module(s))", count,
            )
        except Exception as exc:
            logger.warning("FeishuListener: start failed: %s", exc)
            self._host = None
            self._started = False

    async def stop(self) -> None:
        """Drain every driver cleanly. Safe to call when not started."""
        if not self._started or self._host is None:
            return
        try:
            await self._host.stop()
        except Exception as exc:
            logger.warning("FeishuListener: stop crashed: %s", exc)
        finally:
            self._host = None
            self._started = False
            self._recent_event_fires.clear()

    def running(self) -> bool:
        """True once :meth:`start` has succeeded and stop has not run."""
        return self._started and self._host is not None

    # ---- dispatcher (host -> engine bridge) ---------------------------

    def _feishu_enabled(self) -> bool:
        root = self._data_root or Path.home() / ".focusguardian"
        try:
            from connectors.control_plane import connector_desired_enabled

            return connector_desired_enabled(root, "feishu")
        except Exception as exc:
            logger.warning("FeishuListener: connector gate failed: %s", exc)
            return False

    def _make_dispatcher(self) -> Callable[..., Any]:
        """Build the async dispatcher the host calls per-rule per-event.

        Closure-binds the agent_factory + trace_writer so the engine
        always sees the same long-lived adapter resources. The closure
        also owns ``self._recent_event_fires`` so dedup state is per
        listener instance.
        """

        async def _dispatch(envelope: Dict[str, Any], *, notify: Any = None) -> Any:
            try:
                event = _envelope_to_engine_event(envelope)
            except Exception as exc:
                logger.warning(
                    "FeishuListener: malformed envelope %r: %s",
                    envelope, exc,
                )
                return _DispatchResult(
                    decision="error",
                    rule_id=str(envelope.get("rule_id") or ""),
                    source=str(envelope.get("source") or "feishu"),
                    error=f"malformed envelope: {exc}",
                )

            if not self._feishu_enabled():
                return _DispatchResult(
                    decision="source_disabled",
                    rule_id=str(envelope.get("rule_id") or ""),
                    source=event.get("source", "feishu"),
                )

            event_key = _event_dedup_key(envelope)
            now = time.monotonic()
            # Drop stale dedup entries lazily — bounded memory.
            self._evict_stale_dedup(now)

            if event_key in self._recent_event_fires:
                # The host already called us for this same event for a
                # different legacy-store rule; the engine has already
                # done its own matching + dispatch on the first call.
                # Returning a "deduped" result keeps host-side notify
                # callers happy without re-firing.
                return _DispatchResult(
                    decision="deduped",
                    rule_id=str(envelope.get("rule_id") or ""),
                    source=event.get("source", "feishu"),
                )

            self._recent_event_fires[event_key] = now

            # Mirror Feishu IM events into the active semantic-memory store.
            # The legacy distilled store has no matching table. Best-effort:
            # import / call 都 try/except 内吞,
            # 永不阻断 handle_event 主路径。
            try:
                from plugins.memory.focus_guardian.memory.ingest_bridge import (  # type: ignore
                    mirror_feishu_im_event_to_r5,
                )
            except Exception as e:
                logger.debug(
                    "FeishuListener: ingest_bridge import failed (%s); skip mirror",
                    e,
                )
            else:
                try:
                    mirror_feishu_im_event_to_r5(envelope)
                except Exception as e:  # noqa: BLE001
                    # mirror_feishu_im_event_to_r5 自己就 swallow exception,
                    # 走到这里的 only path 是 module-level bug — log + continue。
                    logger.warning(
                        "FeishuListener: mirror_feishu_im_event_to_r5 crashed: %s",
                        e,
                    )

            try:
                from triggers.engine import handle_event
            except Exception as exc:
                logger.warning(
                    "FeishuListener: triggers.engine import failed: %s",
                    exc,
                )
                return _DispatchResult(
                    decision="engine_unavailable",
                    rule_id=str(envelope.get("rule_id") or ""),
                    source=event.get("source", "feishu"),
                    error=str(exc),
                )

            try:
                results = await handle_event(
                    event,
                    agent_factory=self._agent_factory,
                    trace_writer=self._trace_writer,
                )
            except Exception as exc:
                logger.exception(
                    "FeishuListener: handle_event crashed: %s", exc,
                )
                return _DispatchResult(
                    decision="error",
                    rule_id=str(envelope.get("rule_id") or ""),
                    source=event.get("source", "feishu"),
                    error=f"{type(exc).__name__}: {exc}",
                )

            # Report the first fired rule's outcome so the host's
            # ``logger.info("rule=... -> decision=...")`` still says
            # something useful. The full ``results`` list is dropped
            # because the host expects a single TriggerResult-shaped
            # return — multi-rule fires are visible in the trace UI.
            if not results:
                return _DispatchResult(
                    decision="no_match",
                    rule_id="",
                    source=event.get("source", "feishu"),
                )
            first = results[0]
            return _DispatchResult(
                decision="fired" if first.ok else "failed",
                rule_id=first.rule_id,
                source=event.get("source", "feishu"),
                session_id=first.session_id,
                final_response=first.final_response,
                error=first.error,
            )

        return _dispatch

    def _evict_stale_dedup(self, now: float) -> None:
        """Drop dedup entries older than the window. Cheap because we
        only keep a handful of in-flight events at a time."""
        stale = [
            key for key, ts in self._recent_event_fires.items()
            if (now - ts) > _DEDUP_WINDOW_SEC
        ]
        for key in stale:
            self._recent_event_fires.pop(key, None)


# =============================================================================
# Helpers
# =============================================================================

class _DispatchResult:
    """Duck-typed return value the host expects from its dispatcher.

    The host reads ``.decision``, ``.rule_id``, ``.source`` for logging
    and forwards the whole object to ``notify_cb`` for ``user_notify``
    surfaces. We expose the legacy attribute set so no host-side change
    is needed.
    """

    __slots__ = (
        "decision",
        "rule_id",
        "source",
        "session_id",
        "final_response",
        "surface_type",
        "event_type",
        "error",
    )

    def __init__(
        self,
        *,
        decision: str,
        rule_id: str,
        source: str,
        session_id: str = "",
        final_response: str = "",
        surface_type: str = "",
        event_type: str = "",
        error: Optional[str] = None,
    ) -> None:
        self.decision = decision
        self.rule_id = rule_id
        self.source = source
        self.session_id = session_id
        self.final_response = final_response
        self.surface_type = surface_type
        self.event_type = event_type
        self.error = error


def _envelope_to_engine_event(envelope: Dict[str, Any]) -> Dict[str, Any]:
    """Translate the host's per-rule envelope to the engine's event shape.

    Host envelope (built by :meth:`Driver._dispatch_event` in
    ``plugins/feishu/host/base.py``)::

        {
            "source": "feishu",
            "rule_id": "<rule>",        # per-rule fan-out (dropped here)
            "event_type": "im_mention",
            "fired_at_ms": 1715600000000,
            "payload": {...},
        }

    Engine event shape (consumed by ``triggers.engine.match``)::

        {
            "source": "feishu",
            "type":   "im_mention",
            "time":   "<iso8601>",
            "payload": {...},
        }

    The ``rule_id`` field is intentionally dropped — under the new
    engine, rule selection is the engine's responsibility, not the
    producer's. The ``fired_at_ms`` becomes the ISO ``time`` field.
    """
    source = envelope.get("source")
    if not source:
        raise ValueError("envelope missing 'source'")

    event_type = envelope.get("event_type") or (envelope.get("payload") or {}).get("event_type") or ""

    fired_at_ms = envelope.get("fired_at_ms")
    if fired_at_ms is None:
        fired_at_ms = int(time.time() * 1000)
    try:
        fired_at_ms_int = int(fired_at_ms)
    except (TypeError, ValueError):
        fired_at_ms_int = int(time.time() * 1000)

    import datetime as _dt
    iso = _dt.datetime.fromtimestamp(
        fired_at_ms_int / 1000.0, tz=_dt.timezone.utc,
    ).astimezone().isoformat(timespec="seconds")

    payload = envelope.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {"raw": payload}

    return {
        "source": str(source),
        "type": str(event_type),
        "time": iso,
        "payload": dict(payload),
    }


def _event_dedup_key(envelope: Dict[str, Any]) -> str:
    """Identifier the host's per-rule fan-out should dedup on.

    We can't use ``rule_id`` (it varies per fan-out call). Best signal
    is the observed event identity, which feishu drivers stamp into the
    payload under a few conventional names. We pick the first match and
    fall back to a content fingerprint when nothing usable is in the
    payload (defensive — drivers should always set a unique id).
    """
    payload = envelope.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {}
    for key in ("message_id", "event_id", "record_id", "id"):
        val = payload.get(key)
        if val:
            return f"{envelope.get('source','')}::{envelope.get('event_type','')}::{val}"
    # Fallback: combine event_type + fired_at_ms. Not perfectly unique
    # but bounded retention via _DEDUP_WINDOW_SEC keeps the window short.
    return (
        f"{envelope.get('source','')}::{envelope.get('event_type','')}::"
        f"{envelope.get('fired_at_ms','')}"
    )


__all__ = ["FeishuListener"]
