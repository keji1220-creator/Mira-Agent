"""Observer pattern for active-version changes.

Why this exists
---------------
``agent.prompt_builder`` caches the assembled system prompt on
``AIAgent._cached_system_prompt`` to keep the prefix-cache hot. When the
editor UI flips an ``active_versions`` row, the cache becomes stale and
the agent would keep using the old SP for the rest of the session unless
something tells it to clear.

This module is the bus that carries "active version flipped" pings from
``storage.promote_sp`` / ``promote_tool_sp`` to subscribers. Today the
only subscriber is ``prompt_builder.invalidate_sp_cache`` (registered in
``register_default_subscribers()``); other caches use the same subscription
mechanism.

Why pub/sub, not direct import
------------------------------
``observability/storage.py`` is meant to be pure SQL — it must not import
``agent.prompt_builder`` at the top level (circular: agent imports
observability for tracing). The hook module is the indirection. Storage
calls ``notify_active_version_change()``; subscribers register via
``subscribe()``. No imports in either direction at module-load time.

Thread-safety
-------------
Subscribers are stored in a list guarded by a lock. ``notify_*`` takes
a snapshot under the lock then dispatches without holding it so a slow
subscriber doesn't block storage writes. Subscriber callbacks should be
fast and must not raise; exceptions are caught and logged.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Callable, List

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VersionChangeEvent:
    """Payload delivered to every subscriber on active-version change.

    Subscribers receive a frozen dataclass (not a dict) so callbacks
    cannot mutate the broadcast. Fields:

    * ``kind`` — one of ``'sp'`` / ``'tool_sp'`` / ``'memory_snapshot'``
      / ``'trigger_rule_set'``. Matches ``storage.VERSION_KINDS``.
    * ``subkey`` — layer name (for sp), tool name (for tool_sp), or empty
      string for the singleton kinds.
    * ``source_filter`` — the active_versions ``source_filter`` that just
      changed (``'*'`` or a specific source class like ``'chat_voice'``).
    * ``version_id`` — the new active version id (in the kind's table).
    """
    kind: str
    subkey: str
    source_filter: str
    version_id: int


# Subscriber callable signature: ``(event: VersionChangeEvent) -> None``.
Subscriber = Callable[[VersionChangeEvent], None]


_lock = threading.RLock()
_subscribers: List[Subscriber] = []


def subscribe(callback: Subscriber) -> None:
    """Register *callback* to receive every future version-change event.

    Idempotent on the same callable: registering twice = listed once.
    Tests routinely subscribe + unsubscribe the same fn across runs,
    so dedup keeps the list from growing.
    """
    with _lock:
        if callback in _subscribers:
            return
        _subscribers.append(callback)


def unsubscribe(callback: Subscriber) -> None:
    """Remove a previously registered subscriber. No-op if unknown."""
    with _lock:
        try:
            _subscribers.remove(callback)
        except ValueError:
            return


def clear_subscribers() -> None:
    """Drop all subscribers. Used by tests to reset between cases."""
    with _lock:
        _subscribers.clear()


def list_subscribers() -> List[Subscriber]:
    """Return a snapshot of current subscribers (for introspection / tests)."""
    with _lock:
        return list(_subscribers)


def notify_active_version_change(
    *,
    kind: str,
    subkey: str,
    source_filter: str,
    version_id: int,
) -> None:
    """Dispatch a :class:`VersionChangeEvent` to every subscriber.

    Called by ``storage.promote_sp`` / ``promote_tool_sp``. We take a
    snapshot of subscribers under the lock then release it before
    calling each callback, so a slow subscriber doesn't queue further
    storage writes behind itself.

    Subscriber exceptions are caught and logged; one bad callback
    cannot prevent the others from running.
    """
    event = VersionChangeEvent(
        kind=kind, subkey=subkey,
        source_filter=source_filter, version_id=int(version_id),
    )
    with _lock:
        snapshot = list(_subscribers)
    for cb in snapshot:
        try:
            cb(event)
        except Exception as exc:  # pragma: no cover — defensive
            logger.warning(
                "version_change_hook subscriber %r raised: %s", cb, exc,
            )


def register_default_subscribers() -> None:
    """Wire the in-tree subscribers (prompt_builder cache invalidator,
    tool description cache invalidator, memory snapshot live reload).

    Lazy-imports each subscriber module so importing this module by
    itself (e.g. from storage.py's deferred-import path) doesn't drag in
    the agent runtime. Called once at daemon-start by
    ``MacappStdioAdapter.connect()`` after the agent is built; idempotent
    (subscriber-dedup handles re-calls).

    Returns silently when a target module isn't importable — the editor
    still works, the cache just won't auto-invalidate. The daemon will
    log a debug message.
    """
    try:
        from agent.prompt_builder import invalidate_sp_layer_cache_on_event
        subscribe(invalidate_sp_layer_cache_on_event)
    except Exception as exc:
        logger.debug(
            "version_change_hook: prompt_builder hook unavailable: %s", exc,
        )
    try:
        from tools.registry import invalidate_tool_description_cache_on_event
        subscribe(invalidate_tool_description_cache_on_event)
    except Exception as exc:
        logger.debug(
            "version_change_hook: tools.registry hook unavailable: %s", exc,
        )
    # The memory_snapshot subscriber reloads the live
    # MemoryStore so trace-editor "Save & Promote" actually ships to the
    # running agent. On-disk write of the three blobs happens
    # synchronously in the editor handler (so HTTP 5xx surfaces disk
    # failures); this subscriber only refreshes the in-process
    # MemoryStore._system_prompt_snapshot. See
    # observability/memory_snapshot_writer.py for the full contract.
    try:
        from observability.memory_snapshot_writer import (
            sync_memory_snapshot_on_event,
        )
        subscribe(sync_memory_snapshot_on_event)
    except Exception as exc:
        logger.debug(
            "version_change_hook: memory_snapshot writer unavailable: %s", exc,
        )
