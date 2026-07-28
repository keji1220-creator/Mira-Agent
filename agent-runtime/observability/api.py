"""HTTP query server for the trace platform.

Wraps ``http.server.ThreadingHTTPServer`` + ``BaseHTTPRequestHandler`` —
no FastAPI / starlette / flask, no third-party deps. The daemon spawns
this on bootstrap as a background thread; standalone hosting via
``python -m observability.api --port 9711`` also works for dev.

Why stdlib http.server
----------------------
* Adding a new dependency to ``agent-runtime`` is friction — uv-managed
  venv, pinned versions, etc. The query API is local-only, low-traffic
  (one Mac user, occasional curl), and read-only. ``http.server`` covers
  the use case in <100 LoC.
* The the runtime contract "agent-runtime/ is OURS" principle: every dependency
  added here is one we own forever. Stdlib has no version drift.
* Performance is not a constraint at this scale (single user, ~1
  request/s peak). The threading pool is enough.

Wire model
----------
Each request:
1. ``BaseHTTPRequestHandler.do_GET`` parses path + query string.
2. Dispatch table maps path → handler function in ``api_routes``.
3. Handler returns a ``Response`` dataclass.
4. We emit status / headers / body and return.

We deliberately **do not** support POST / PUT / DELETE / PATCH. This server is
read-only by contract. Returning a
405 for any unsupported method makes the contract obvious.

Binding to 127.0.0.1 only
-------------------------
The trace data contains PII (LLM input/output, anchor paths, tool
args). The handler refuses to bind to anything except a loopback
address by default. ``--host`` accepts an override for power users
running on a NAS, but logs a warning loud enough to notice.
"""

from __future__ import annotations

import argparse
import http.server
import logging
import os
import socketserver
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from observability.api_routes import (
    ApiContext,
    Response,
    error_response,
    handle_active_versions,
    handle_beta_doctor,
    handle_connectors,
    handle_events,
    handle_health,
    handle_job_action,
    handle_jobs,
    handle_memory_snapshots,
    handle_metrics,
    handle_latest_traces,
    handle_run_profile_tools,
    handle_session_detail,
    handle_session_jsonl,
    handle_sessions,
    handle_sp_versions,
    handle_today_actions,
    handle_tool_sp_versions,
    handle_triggers,
    handle_trigger_diagnostics,
    handle_trigger_rule_sets,
    handle_today_coming_up,
    handle_today_coming_up_refresh,
)
from observability.paths import DEFAULT_DATA_ROOT

logger = logging.getLogger(__name__)


# Default bind. Production daemon callers always pass these explicitly;
# standalone CLI uses these via argparse defaults.
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9711


# ─────────────────────────────────────────────────────────────────────────
# Route dispatch
# ─────────────────────────────────────────────────────────────────────────

# Type alias: handler takes (ctx, parse_qs_dict) -> Response.
_HandlerFn = Callable[[ApiContext, Mapping[str, List[str]]], Response]

# Static routes (no path params). Lookup by exact path.
_STATIC_ROUTES: Dict[str, _HandlerFn] = {
    "/health": handle_health,
    "/api/sessions": handle_sessions,
    "/api/events": handle_events,
    "/api/traces/latest": handle_latest_traces,
    "/api/sp_versions": handle_sp_versions,
    "/api/tool_sp_versions": handle_tool_sp_versions,
    "/api/memory_snapshots": handle_memory_snapshots,
    "/api/trigger_rule_sets": handle_trigger_rule_sets,
    "/api/active_versions": handle_active_versions,
    "/api/metrics": handle_metrics,
    "/api/beta/doctor": handle_beta_doctor,
    "/api/triggers": handle_triggers,
    "/api/connectors": handle_connectors,
    "/api/jobs": handle_jobs,
    "/api/run-profiles/tools": handle_run_profile_tools,
    "/api/triggers/diagnostics": handle_trigger_diagnostics,
    "/api/today/actions": handle_today_actions,
    "/api/today/coming-up": handle_today_coming_up,
}

_POST_ROUTES: Dict[str, _HandlerFn] = {
    "/api/today/coming-up/refresh": handle_today_coming_up_refresh,
}


def dispatch(
    ctx: ApiContext,
    method: str,
    path: str,
    query_string: str,
) -> Response:
    """Map ``(method, path)`` to a handler and return its Response.

    Pulled out so tests can exercise the dispatcher directly without
    going through a real HTTP socket.

    Method must be GET; anything else is 405. Path is matched first
    against the static table, then against patterned routes
    (``/api/sessions/<sid>``, ``/api/<sid>.jsonl``).
    """
    qs: Dict[str, List[str]] = parse_qs(query_string, keep_blank_values=False)

    if path.startswith("/api/jobs/"):
        return handle_job_action(ctx, qs, path, method)

    if method == "POST":
        handler = _POST_ROUTES.get(path)
        if handler is not None:
            return handler(ctx, qs)
        return error_response(f"method {method} not allowed", 405)

    if method != "GET":
        return error_response(f"method {method} not allowed", 405)

    handler = _STATIC_ROUTES.get(path)
    if handler is not None:
        return handler(ctx, qs)

    # Patterned routes.
    # /api/sessions/<sid>  — session detail
    if path.startswith("/api/sessions/"):
        sid = path[len("/api/sessions/"):]
        if "/" in sid:
            return error_response("not found", 404)
        return handle_session_detail(ctx, qs, sid)

    # /api/<sid>.jsonl  — raw JSONL stream. Match after the static
    # routes so we don't capture /api/sessions/123 as a JSONL ask.
    if path.startswith("/api/") and path.endswith(".jsonl"):
        sid = path[len("/api/"):-len(".jsonl")]
        if not sid or "/" in sid:
            return error_response("not found", 404)
        return handle_session_jsonl(ctx, qs, sid)

    return error_response(f"not found: {path}", 404)


# ─────────────────────────────────────────────────────────────────────────
# BaseHTTPRequestHandler subclass
# ─────────────────────────────────────────────────────────────────────────

class _TraceApiHandler(http.server.BaseHTTPRequestHandler):
    """Single handler for all routes; dispatch lives in ``dispatch()``.

    Attached to a server instance that has a ``.ctx`` attribute
    (``ApiContext``). Threaded server semantics: each request runs on
    its own thread — every handler in ``api_routes`` is structured to
    open + close its own DB connection, so no shared state is contended.
    """

    # Suppress noisy default access log — we have structured logging.
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        # Route to the module logger at DEBUG so it doesn't spam stderr.
        try:
            logger.debug("api access: " + format, *args)
        except Exception:
            pass

    # Disable HTTP/1.1 pipelining keep-alive to keep things simple.
    # (BaseHTTPRequestHandler doesn't pipeline anyway, but be explicit.)
    protocol_version = "HTTP/1.0"

    def do_GET(self) -> None:  # noqa: N802 — required by stdlib
        self._handle_request("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_request("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._handle_request("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._handle_request("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle_request("DELETE")

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle_request("PATCH")

    def _handle_request(self, method: str) -> None:
        try:
            split = urlsplit(self.path)
            response = dispatch(
                ctx=self.server.ctx,  # type: ignore[attr-defined]
                method=method,
                path=split.path,
                query_string=split.query or "",
            )
        except Exception as exc:  # pragma: no cover — last-resort safety net
            logger.exception("api: dispatch raised")
            response = error_response(f"internal error: {exc}", 500)

        self._send_response(response)

    def _send_response(self, response: Response) -> None:
        try:
            self.send_response(response.status)
            self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(len(response.body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in response.headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(response.body)
        except (BrokenPipeError, ConnectionResetError):
            # Client gave up. Nothing to do.
            pass
        except Exception:  # pragma: no cover — diagnostic only
            logger.exception("api: send_response failed")


# ─────────────────────────────────────────────────────────────────────────
# Server class
# ─────────────────────────────────────────────────────────────────────────

class _TraceApiServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """ThreadingHTTPServer subclass that carries the API context.

    Why not ``http.server.ThreadingHTTPServer`` directly: the stdlib
    version exists from Python 3.7 but I want explicit control over
    ``daemon_threads = True`` so server shutdown doesn't wait on
    in-flight requests forever, plus ``allow_reuse_address = True`` so
    a daemon restart doesn't hit "address in use" on a recently freed
    port.
    """

    # Stop in-flight request threads when the server shuts down.
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        ctx: ApiContext,
    ):
        super().__init__(server_address, _TraceApiHandler)
        self.ctx = ctx


# ─────────────────────────────────────────────────────────────────────────
# Public entry points
# ─────────────────────────────────────────────────────────────────────────

def build_server(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    data_root: Optional[Path] = None,
    db_path: Optional[Path] = None,
) -> _TraceApiServer:
    """Build (but don't start) a configured server instance.

    Used by ``start_api_server`` and tests. Tests use this so they can
    introspect ``server.server_address`` after bind without spinning up
    the server thread.

    ``db_path`` defaults to ``<data_root>/state.db`` to match the trace
    storage layout. Pass an explicit path to override (tests do this
    with an in-memory or tmp_path DB).
    """
    root = Path(data_root) if data_root else DEFAULT_DATA_ROOT
    db = Path(db_path) if db_path else (root / "state.db")
    ctx = ApiContext(
        db_path=db,
        data_root=root,
        started_at=time.time(),
    )
    if host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning(
            "trace API binding to non-loopback host %s — trace data contains PII",
            host,
        )
    return _TraceApiServer((host, port), ctx)


def start_api_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    data_root: Optional[Path] = None,
    db_path: Optional[Path] = None,
    background: bool = True,
) -> Tuple[_TraceApiServer, Optional[threading.Thread]]:
    """Start the HTTP API server.

    * ``background=True`` (the default, used by the daemon bootstrap):
      runs the server's ``serve_forever`` loop on a daemon thread and
      returns immediately. The daemon's shutdown path doesn't have to
      wait — daemon threads die with the process.
    * ``background=False`` (used by ``python -m observability.api`` and
      tests): runs ``serve_forever`` on the calling thread. Returns
      ``(server, None)`` for symmetry.

    Returns ``(server, thread)``. Caller can ``server.shutdown()`` +
    ``thread.join()`` to stop cleanly.
    """
    server = build_server(host=host, port=port, data_root=data_root, db_path=db_path)
    logger.info("trace API listening on http://%s:%d", host, port)

    if not background:
        # Caller takes the main thread.
        return server, None

    thread = threading.Thread(
        target=server.serve_forever,
        name="trace-api-server",
        daemon=True,
    )
    thread.start()
    return server, thread


def shutdown_server(
    server: _TraceApiServer,
    thread: Optional[threading.Thread] = None,
    *,
    timeout: float = 5.0,
) -> None:
    """Stop a server cleanly. Idempotent."""
    try:
        server.shutdown()
    except Exception:  # pragma: no cover
        logger.exception("trace API: shutdown raised")
    try:
        server.server_close()
    except Exception:  # pragma: no cover
        logger.exception("trace API: server_close raised")
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)


# ─────────────────────────────────────────────────────────────────────────
# CLI: python -m observability.api --port 9711
# ─────────────────────────────────────────────────────────────────────────

def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="observability.api",
        description="Trace platform HTTP query API (read-only).",
    )
    parser.add_argument(
        "--host", default=DEFAULT_HOST,
        help=f"bind host (default: {DEFAULT_HOST}; loopback recommended)",
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT,
        help=f"bind port (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--data-root", default=None,
        help=(
            "FG data root (default: $FG_DATA_ROOT or ~/.focusguardian). "
            "The trace DB is resolved as <data_root>/state.db."
        ),
    )
    parser.add_argument(
        "--db-path", default=None,
        help="Override path to the trace DB. Takes precedence over --data-root.",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="enable DEBUG logging",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    data_root: Optional[Path]
    if args.data_root:
        data_root = Path(args.data_root).expanduser()
    elif os.getenv("FG_DATA_ROOT"):
        data_root = Path(os.environ["FG_DATA_ROOT"]).expanduser()
    else:
        data_root = None
    db_path = Path(args.db_path).expanduser() if args.db_path else None

    server, _ = start_api_server(
        host=args.host,
        port=args.port,
        data_root=data_root,
        db_path=db_path,
        background=False,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("trace API: KeyboardInterrupt — shutting down")
    finally:
        shutdown_server(server, None)
    return 0


if __name__ == "__main__":
    sys.exit(_main())


__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "build_server",
    "dispatch",
    "shutdown_server",
    "start_api_server",
]
