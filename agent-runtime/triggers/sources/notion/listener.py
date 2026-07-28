"""Notion event-source listener — bridge driver envelope → unified trigger engine。

The listener mirrors ``triggers/sources/feishu/listener.py``: 组合
``NotionListenerHost`` + dispatcher 把每个 observe 到的 event 翻成
engine 的 source-agnostic shape ``{source, type, time, payload}``, 调用
:func:`triggers.engine.handle_event`。

设计点 (跟 feishu listener 一致):

  1. Host 的 ``Driver._dispatch_event`` 会**按 rule 数量 fan-out** (每条 matching
     rule 一份 envelope)。engine 自己做 rule matching, 所以 listener 这层
     dedupe — 同一 ``event_id + source + event_type`` 在 60s 窗口内只调
     handle_event 一次。后续 fan-out 调返 ``decision="deduped"`` 让 host
     的 logging + notify_cb 不出错。

  2. Dispatcher 注入失败 (host 自带 trap) 时 host fails loud — 我们不引入
     legacy fallback。

  3. ``handle_event`` 抛任意 exception 时 listener 不让它穿透 — 翻译为
     ``_DispatchResult(decision="error")`` 由 host 的 logging 路径吃掉。
"""
from __future__ import annotations

import datetime as _dt
import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)


_DEDUP_WINDOW_SEC = 60.0


class NotionListener:
    """Compose :class:`NotionListenerHost` + dispatcher closure。

    Lifecycle::

        listener = NotionListener(
            agent_factory=lambda: my_agent,
            trace_writer=my_trace_writer,
            service_notice_cb=lambda sev, msg: ...,
        )
        await listener.start()
        ...
        await listener.stop()

    ``start()`` idempotent; ``stop()`` 干净 drain。任何 import 失败 (e.g.
    plugins.notion 未 install / httpx 缺失) 走 log + 静默禁用, 不阻挡
    daemon 启动。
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
        self._recent_event_fires: Dict[str, float] = {}

    # ---- lifecycle ----------------------------------------------------

    async def start(self) -> None:
        if self._started:
            logger.debug("NotionListener.start: already started — no-op")
            return

        if self._host_factory is None:
            try:
                from plugins.notion.host import NotionListenerHost  # type: ignore
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "NotionListener: NotionListenerHost import failed: %s — "
                    "listener disabled", exc,
                )
                return
            host_ctor = NotionListenerHost
        else:
            host_ctor = self._host_factory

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
                from plugins.notion.host.drivers import (  # type: ignore
                    register_all as register_drivers,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "NotionListener: drivers.register_all import failed: %s — "
                    "host will start with zero drivers", exc,
                )
                register_drivers = lambda _: 0  # noqa: E731
        else:
            register_drivers = self._drivers_register_all

        try:
            count = register_drivers(self._host)
            await self._host.start()
            self._started = True
            logger.info("NotionListener: started (%d driver module(s))", count)
        except Exception as exc:  # noqa: BLE001
            logger.warning("NotionListener: start failed: %s", exc)
            self._host = None
            self._started = False

    async def stop(self) -> None:
        if not self._started or self._host is None:
            return
        try:
            await self._host.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("NotionListener: stop crashed: %s", exc)
        finally:
            self._host = None
            self._started = False
            self._recent_event_fires.clear()

    def running(self) -> bool:
        return self._started and self._host is not None

    # ---- dispatcher (host -> engine bridge) ---------------------------

    def _make_dispatcher(self) -> Callable[..., Any]:
        async def _dispatch(envelope: Dict[str, Any], *, notify: Any = None) -> Any:
            try:
                event = _envelope_to_engine_event(envelope)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "NotionListener: malformed envelope %r: %s", envelope, exc,
                )
                return _DispatchResult(
                    decision="error",
                    rule_id=str(envelope.get("rule_id") or ""),
                    source=str(envelope.get("source") or "notion"),
                    error=f"malformed envelope: {exc}",
                )

            event_key = _event_dedup_key(envelope)
            now = time.monotonic()
            self._evict_stale_dedup(now)
            if event_key in self._recent_event_fires:
                return _DispatchResult(
                    decision="deduped",
                    rule_id=str(envelope.get("rule_id") or ""),
                    source=event.get("source", "notion"),
                )
            self._recent_event_fires[event_key] = now

            try:
                from triggers.engine import handle_event
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "NotionListener: triggers.engine import failed: %s", exc,
                )
                return _DispatchResult(
                    decision="engine_unavailable",
                    rule_id=str(envelope.get("rule_id") or ""),
                    source=event.get("source", "notion"),
                    error=str(exc),
                )

            try:
                results = await handle_event(
                    event,
                    agent_factory=self._agent_factory,
                    trace_writer=self._trace_writer,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("NotionListener: handle_event crashed: %s", exc)
                return _DispatchResult(
                    decision="error",
                    rule_id=str(envelope.get("rule_id") or ""),
                    source=event.get("source", "notion"),
                    error=f"{type(exc).__name__}: {exc}",
                )

            if not results:
                return _DispatchResult(
                    decision="no_match", rule_id="",
                    source=event.get("source", "notion"),
                )
            first = results[0]
            return _DispatchResult(
                decision="fired" if first.ok else "failed",
                rule_id=first.rule_id,
                source=event.get("source", "notion"),
                session_id=first.session_id,
                final_response=first.final_response,
                error=first.error,
            )

        return _dispatch

    def _evict_stale_dedup(self, now: float) -> None:
        stale = [
            k for k, ts in self._recent_event_fires.items()
            if (now - ts) > _DEDUP_WINDOW_SEC
        ]
        for k in stale:
            self._recent_event_fires.pop(k, None)


# ============================================================
# helpers
# ============================================================


class _DispatchResult:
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
    """host's per-rule envelope → engine event shape。

    Host envelope::

        {"source": "notion", "rule_id": "...", "event_type": "notion.page_mentioned",
         "fired_at_ms": ..., "payload": {...}}

    Engine event shape::

        {"source": "notion", "type": "notion.page_mentioned",
         "time": "<iso8601>", "payload": {...}}
    """
    source = envelope.get("source")
    if not source:
        raise ValueError("envelope missing 'source'")
    event_type = (
        envelope.get("event_type")
        or (envelope.get("payload") or {}).get("event_type")
        or ""
    )
    fired_at_ms = envelope.get("fired_at_ms")
    if fired_at_ms is None:
        fired_at_ms = int(time.time() * 1000)
    try:
        fired_at_ms_int = int(fired_at_ms)
    except (TypeError, ValueError):
        fired_at_ms_int = int(time.time() * 1000)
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
    """从 envelope 提一个 stable identity 给 listener-level dedup 用。"""
    payload = envelope.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {}
    # Notion 域: page_id / comment_id 是稳定 id
    for key in ("comment_id", "page_id", "event_id", "id"):
        val = payload.get(key)
        if val:
            return (
                f"{envelope.get('source','')}::{envelope.get('event_type','')}::{val}"
            )
    return (
        f"{envelope.get('source','')}::{envelope.get('event_type','')}::"
        f"{envelope.get('fired_at_ms','')}"
    )


__all__ = ["NotionListener"]
