"""Bridge between Focus Guardian tool handlers (sync, threaded) and the
Mac Swift host over stdio JSON-RPC.

The hermes ReAct loop dispatches tools on worker threads (see
``run_agent.AIAgent._execute_tool_calls_concurrent``).  When one of our tools
needs to *call into* the Mac host (e.g. take a screenshot, click an element),
it does so via :func:`call_mac` which:

  1. Allocates a fresh request id.
  2. Registers a ``threading.Event`` + result slot under that id with the
     active :class:`MacDispatcher`.
  3. Asks the dispatcher to write a ``fg_tool`` request to stdout.
  4. Blocks the worker thread on the Event until either:
        * The runtime's stdin reader receives a matching ``fg_tool`` response
          and calls :meth:`MacDispatcher.deliver_response`, or
        * the timeout expires.

The dispatcher is injected at runtime by :mod:`fg_runtime` via
:func:`set_dispatcher`.  Tests can swap it for a fake.

The bridge is intentionally synchronous on the caller side because hermes
tool handlers are sync.  The fact that fg_runtime drives I/O via asyncio is
hidden behind ``MacDispatcher`` — implementations may be asyncio-backed,
threading-backed, or in-memory (for tests).
"""
from __future__ import annotations

import json
import threading
from typing import Any, Dict, Optional, Protocol


class MacDispatcher(Protocol):
    """Protocol the runtime implements; tools call into it via call_mac()."""

    def call_mac_sync(
        self,
        method: str,
        params: Dict[str, Any],
        timeout: float,
    ) -> Dict[str, Any]:
        """Send a request to Mac, block until response or timeout.

        Returns the response payload (a dict).  On timeout / transport error
        returns ``{"error": "...", "ok": False}`` — handlers translate this
        into a JSON tool-result string for the ReAct loop.
        """
        ...


_dispatcher: Optional[MacDispatcher] = None
_dispatcher_lock = threading.Lock()

# Default timeout for fg_tool round-trips.  Mac side may take a couple of
# seconds for AX scans, more for app launches; 60 s leaves headroom while
# still ensuring a hung Mac side doesn't wedge the ReAct loop forever.
DEFAULT_TIMEOUT_SECONDS = 60.0


def set_dispatcher(dispatcher: Optional[MacDispatcher]) -> None:
    """Install (or clear, with None) the active dispatcher.

    Called by :mod:`fg_runtime` once stdio is wired up.  Tests may also call
    this to inject a fake dispatcher.
    """
    global _dispatcher
    with _dispatcher_lock:
        _dispatcher = dispatcher


def get_dispatcher() -> Optional[MacDispatcher]:
    """Return the active dispatcher, or None if not yet installed."""
    with _dispatcher_lock:
        return _dispatcher


def call_mac(
    method: str,
    params: Optional[Dict[str, Any]] = None,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """Send a fg_tool request to Mac and block until response.

    Args:
        method:  Mac-side tool name (matches our hermes tool name 1:1, e.g.
                 ``"take_ui_snapshot"``).
        params:  JSON-serializable dict of parameters.
        timeout: Seconds to wait for response.  Defaults to
                 :data:`DEFAULT_TIMEOUT_SECONDS`.

    Returns:
        Response payload dict.  When the dispatcher is unavailable or the
        round-trip times out, returns ``{"ok": False, "error": "..."}``.
        Handlers should translate this into a JSON tool-result string.
    """
    dispatcher = get_dispatcher()
    if dispatcher is None:
        return {
            "ok": False,
            "error": (
                "stdio_bridge: no MacDispatcher installed. "
                "fg_runtime must call set_dispatcher() before tool dispatch."
            ),
        }
    if params is None:
        params = {}
    try:
        return dispatcher.call_mac_sync(
            method,
            params,
            timeout if timeout is not None else DEFAULT_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        return {
            "ok": False,
            "error": f"stdio_bridge call_mac failed: {type(exc).__name__}: {exc}",
        }


def call_mac_json(
    method: str,
    params: Optional[Dict[str, Any]] = None,
    timeout: Optional[float] = None,
) -> str:
    """Convenience wrapper: call Mac and return a JSON string for the LLM.

    Tool handlers are required by hermes to return JSON strings.  This wraps
    :func:`call_mac` so each handler is a one-liner.
    """
    return json.dumps(call_mac(method, params, timeout), ensure_ascii=False)


__all__ = [
    "MacDispatcher",
    "set_dispatcher",
    "get_dispatcher",
    "call_mac",
    "call_mac_json",
    "DEFAULT_TIMEOUT_SECONDS",
]
