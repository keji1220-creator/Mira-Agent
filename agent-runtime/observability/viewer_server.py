"""Web UI viewer server for the trace platform.

Lightweight ``http.server`` handler that:

1. Serves ``viewer.html`` for every page route the SPA owns:
   ``/``, ``/run/<sid>``, ``/metrics``, ``/editor``, ``/editor/<kind>``,
   ``/diff/<...>``. The viewer is a single-page app driven by
   ``location.hash``, so we hand the same HTML back for any of these
   — the client-side router takes over.

2. Handles ``/api/*`` requests in one of two modes:

   * **Inline mode** (default; used when the daemon spawns this server).
     Dispatches directly to :func:`observability.api.dispatch` in-process
     — no HTTP hop, no second port, no socket. The viewer + API live in
     one server. This is what users interact with after merge.

   * **Proxy mode** (opt-in via ``api_base="http://..."``). Reverse-proxies
     ``/api/*`` to a separate API process. Used for dev when iterating
     on the API and the viewer independently, and for the original split
     server design.

3. Returns ``503 + JSON`` if the proxied upstream is unreachable.
   Returns 404 + plain text for unknown paths.

The server is intentionally minimal — no auth, ``127.0.0.1`` bind only,
no TLS. Localhost dev tool, not a production service.

Run standalone for smoke testing (inline mode, default DB)::

    python -m observability.viewer_server --port 9711

Run in proxy mode (separate API process on 9711)::

    python -m observability.viewer_server --port 9712 --api-base http://127.0.0.1:9711

Programmatically::

    from observability.viewer_server import create_server
    # Inline: viewer + API in one process
    httpd = create_server(host="127.0.0.1", port=9711)
    # Proxy: viewer forwards /api/* to an external API
    httpd = create_server(host="127.0.0.1", port=9712, api_base="http://127.0.0.1:9711")
    httpd.serve_forever()
"""

from __future__ import annotations

import argparse
import http.client
import http.server
import json
import logging
import socket
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

_LOG = logging.getLogger("observability.viewer_server")

# Path routes that should serve viewer.html (the SPA owns them on the client).
# Anything starting with one of these is treated as a page route; only
# ``/api/*`` is proxied. Unknown paths get a 404.
_PAGE_ROUTE_PREFIXES = (
    "/run/",
    "/metrics",
    "/editor",
    "/diff/",
)
_PAGE_ROUTE_EXACT = ("/", "/index.html")
# Inline mode only: editor module owns these prefixes with server-
# rendered HTML (textarea / history sidebar / unified-diff). Covers all
# all four kinds: SP, tool descriptions, memory and triggers. In proxy mode
# these fall through to
# viewer.html so the SPA's hash router can render its placeholder. The
# SPA topbar "Editor" tab links to /editor (no hash) so in inline mode
# clicking it leaves the SPA and hits the server-rendered editor.
_EDITOR_GET_PREFIXES = ("/editor", "/diff/")

_VIEWER_HTML_PATH = Path(__file__).resolve().parent / "viewer.html"

# Headers we forward / accept on the proxy hop. Hop-by-hop headers
# (RFC 7230 §6.1) must NOT be forwarded.
_HOP_BY_HOP = frozenset(
    h.lower()
    for h in (
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    )
)


class ViewerHandler(http.server.BaseHTTPRequestHandler):
    """HTTP handler that serves viewer.html and proxies API requests.

    Attaches per-server config via the ``server.viewer_config`` attribute
    (set by :func:`create_server`).
    """

    # ``BaseHTTPRequestHandler`` is chatty; rewire to logger.
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        _LOG.info("%s - %s", self.address_string(), format % args)

    # ─────────────────────────────────────────────────────────────────
    # Method dispatch
    # ─────────────────────────────────────────────────────────────────
    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_OPTIONS(self) -> None:  # noqa: N802
        # CORS preflight — since UI and proxy share an origin, just OK.
        self.send_response(204)
        self.send_header("Allow", "GET, POST, PUT, DELETE, PATCH, OPTIONS")
        self.end_headers()

    def _dispatch(self, method: str) -> None:
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path or "/"
            qs = urllib.parse.parse_qs(parsed.query)
            cfg = self._cfg()
            # Inline-only: editor POST / editor GET get intercepted by
            # server-rendered handlers BEFORE /api/* and /editor SPA fall-
            # through. In proxy mode we skip these — viewer_server is a thin
            # forwarder; editor wiring lives in the upstream server.
            if not cfg.api_base:
                if method == "POST" and self._is_editor_post(path):
                    self._dispatch_editor_post(path)
                    return
                if method == "GET" and self._is_editor_get(path):
                    self._dispatch_editor_get(path)
                    return
                # Settings management API. Lives alongside
                # the editor routes but reads filesystem state directly
                # (no DB conn needed), and the GETs are read-only so no
                # CSRF gate. Must run BEFORE the generic /api/* branch so
                # the inline api dispatcher doesn't claim it.
                if method == "GET" and self._is_settings_api_get(path):
                    self._dispatch_settings_api_get(path, qs)
                    return
                if method == "POST" and self._is_settings_api_post(path):
                    self._dispatch_settings_api_post(path)
                    return
                # Session-type dashboard. GET renders an HTML table for
                # all 6 session types; POST /api/dashboard/invalidate_sp
                # triggers version_change_hook. Both run BEFORE the generic
                # /api/* branch so api.dispatch doesn't 405 us.
                if method == "GET" and path == "/dashboard/sessions":
                    self._dispatch_dashboard_sessions()
                    return
                if method == "POST" and path == "/api/dashboard/invalidate_sp":
                    self._dispatch_dashboard_invalidate_sp()
                    return
            if path.startswith("/api/"):
                if cfg.api_base:
                    self._proxy_api(method, parsed)
                else:
                    self._dispatch_api_inline(method, parsed)
            elif path == "/health":
                if cfg.api_base:
                    self._serve_health()
                else:
                    # Inline mode: api.dispatch owns /health too. Route there.
                    self._dispatch_api_inline(method, parsed)
            elif method == "GET" and self._is_page_route(path):
                self._serve_viewer_html()
            else:
                self._send_404(path)
        except Exception as e:  # pragma: no cover — last-ditch guard
            _LOG.exception("handler crashed: %s", e)
            try:
                self._send_json(500, {"error": "internal handler error", "detail": str(e)})
            except Exception:
                pass

    # ─────────────────────────────────────────────────────────────────
    # Editor route plumbing
    # ─────────────────────────────────────────────────────────────────
    @staticmethod
    def _is_editor_get(path: str) -> bool:
        # _EDITOR_GET_PREFIXES = ("/editor", "/diff/"). For path ==
        # "/editor" or anything under "/editor/..." OR anything under
        # "/diff/..." (sp / tool / memory / trigger), this matches.
        # We accept both `path == prefix` and `path.startswith(prefix)`
        # — the `/diff/` prefix already ends in `/`, so child paths
        # like "/diff/memory/1..2" need the bare startswith check, not
        # `prefix + "/"` (which would search for "/diff//"). Same for
        # "/editor": child path "/editor/sp" matches startswith("/editor")
        # though we also accept the exact "/editor" via the equality.
        for prefix in _EDITOR_GET_PREFIXES:
            if path == prefix:
                return True
            # Ensure we don't accidentally match e.g. "/editorial" against
            # the "/editor" prefix. Require either an exact match (above)
            # or a path continuation: "/editor/" segment break OR the
            # prefix already ends in "/".
            if prefix.endswith("/"):
                if path.startswith(prefix):
                    return True
            else:
                if path.startswith(prefix + "/"):
                    return True
        return False

    @staticmethod
    def _is_editor_post(path: str) -> bool:
        # /api/sp/<name>/{draft,activate,archive} and same for /api/tool/.
        # Plus singleton-kind /api/memory/{draft,activate,archive} and
        # /api/trigger/{draft,activate,archive} (no subkey path segment —
        # the body carries version_id.
        # We don't validate the action verb here — the handler does — but
        # the path SHAPE has to match so we don't intercept other /api/*
        # POSTs that the inline-api dispatcher should handle.
        for prefix in ("/api/sp/", "/api/tool/"):
            if not path.startswith(prefix):
                continue
            rest = path[len(prefix):]
            parts = rest.split("/", 1)
            if len(parts) == 2 and parts[1] in ("draft", "activate", "archive"):
                return True
        for kind in ("memory", "trigger"):
            for verb in ("draft", "activate", "archive"):
                if path == f"/api/{kind}/{verb}":
                    return True
        if path in ("/api/triggers/draft", "/api/triggers/save"):
            return True
        # Settings UI's per-rule management.
        # /api/triggers/<rule_id>/enabled and /delete (note the plural — distinct from
        # the singleton /api/trigger/{draft,activate,archive} above).
        for suffix in ("/enabled", "/delete"):
            if path.startswith("/api/triggers/") and path.endswith(suffix):
                mid = path[len("/api/triggers/"):-len(suffix)]
                if mid and "/" not in mid:
                    return True
        if path.startswith("/api/connectors/") and path.endswith("/enabled"):
            mid = path[len("/api/connectors/"):-len("/enabled")]
            if mid and "/" not in mid:
                return True
        if path.startswith("/api/connectors/") and path.endswith("/permission"):
            mid = path[len("/api/connectors/"):-len("/permission")]
            if mid and "/" not in mid:
                return True
        if path.startswith("/api/today/actions/") and path.endswith("/status"):
            mid = path[len("/api/today/actions/"):-len("/status")]
            if mid and "/" not in mid:
                return True
        return False

    @staticmethod
    def _is_settings_api_get(path: str) -> bool:
        """Management API endpoints for the Settings UI.

        These read live state from disk (triggers.yaml + ringbuffer dirs +
        cron jobs.json) — no DB connection required, no CSRF (read-only).
        Treated separately from the editor router so we don't have to
        plumb a None conn through ``_route_editor_get``.

        """
        return path in (
            "/api/triggers",
            "/api/connectors",
            "/api/run-profiles/tools",
            "/api/today/actions",
            "/api/today/coming-up",
            "/api/beta/doctor",
        )

    @staticmethod
    def _is_settings_api_post(path: str) -> bool:
        return path in (
            "/api/today/coming-up/refresh",
        )

    def _open_db_for_editor(self) -> "Optional[Any]":
        """Open a per-request sqlite3.Connection writable by editor POSTs.

        Each editor request opens + closes its own connection — same pattern
        the rest of the storage layer follows — so threading is safe.
        """
        ctx = self._cfg().inline_ctx()
        if ctx is None:
            return None
        import sqlite3
        # row_factory=Row so dict-like access works (editor handlers do
        # active["content"] etc.). Read-write mode so POSTs can insert.
        conn = sqlite3.connect(str(ctx.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _dispatch_editor_get(self, path: str) -> None:
        from observability import editor as _editor

        conn = self._open_db_for_editor()
        if conn is None:
            self._send_json(500, {"error": "inline_ctx_missing"})
            return
        try:
            html = self._route_editor_get(path, conn, _editor)
            if html is None:
                self._send_404(path)
                return
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
        except Exception as exc:
            _LOG.exception("editor GET handler raised")
            self._send_json(500, {"error": "editor_handler_failed", "detail": str(exc)})
        finally:
            try:
                conn.close()
            except Exception:
                pass

    @staticmethod
    def _route_editor_get(path: str, conn: "Any", _editor: "Any") -> "Optional[str]":
        # /editor → index
        if path == "/editor":
            return _editor.handle_GET_editor_index()
        # /editor/sp → list, /editor/sp/<name> → editor
        if path == "/editor/sp":
            return _editor.handle_GET_sp_list(conn)
        if path.startswith("/editor/sp/"):
            layer = path[len("/editor/sp/"):]
            if not layer or "/" in layer:
                return None
            return _editor.handle_GET_sp_editor(conn, layer_name=layer)
        # /editor/tool
        if path == "/editor/tool":
            return _editor.handle_GET_tool_list(conn)
        if path.startswith("/editor/tool/"):
            tool = path[len("/editor/tool/"):]
            if not tool or "/" in tool:
                return None
            return _editor.handle_GET_tool_editor(conn, tool_name=tool)
        # Memory and trigger use the same live editor routing as SP and tools.
        if path == "/editor/memory":
            return _editor.handle_GET_memory_editor(conn)
        if path == "/editor/trigger":
            return _editor.handle_GET_trigger_editor(conn)
        # /diff/sp/<a_id>..<b_id> and matching shapes for tool / memory /
        # trigger. The singleton kinds (memory + trigger) accept the
        # path-style id pair for parity with sp / tool — see the editor
        # registration in observability.editor.register_editor_routes.
        for prefix, handler in (
            ("/diff/sp/", _editor.handle_GET_diff_sp),
            ("/diff/tool/", _editor.handle_GET_diff_tool),
            ("/diff/memory/", _editor.handle_GET_diff_memory),
            ("/diff/trigger/", _editor.handle_GET_diff_trigger),
        ):
            if not path.startswith(prefix):
                continue
            rest = path[len(prefix):]
            if ".." not in rest:
                return None
            a_str, b_str = rest.split("..", 1)
            try:
                a_id, b_id = int(a_str), int(b_str)
            except ValueError:
                return None
            return handler(conn, a_id=a_id, b_id=b_id)
        return None

    def _dispatch_editor_post(self, path: str) -> None:
        from observability import editor as _editor

        # Read JSON body
        body_obj: Dict[str, Any] = {}
        cl = self.headers.get("Content-Length")
        if cl:
            try:
                raw = self.rfile.read(int(cl))
            except Exception:
                raw = b""
            if raw:
                try:
                    body_obj = json.loads(raw.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"error": "body_not_json"})
                    return
        x_requested_with = self.headers.get(_editor.CSRF_HEADER_NAME)
        conn = self._open_db_for_editor()
        if conn is None:
            self._send_json(500, {"error": "inline_ctx_missing"})
            return
        try:
            status, payload = self._route_editor_post(
                path, conn, _editor,
                body=body_obj, x_requested_with=x_requested_with,
            )
            self._send_json(status, payload)
            # Persist any storage mutations the handler made (insert / update).
            try:
                conn.commit()
            except Exception:
                pass
        except Exception as exc:
            _LOG.exception("editor POST handler raised")
            self._send_json(500, {"error": "editor_handler_failed", "detail": str(exc)})
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _dispatch_settings_api_get(self, path: str, qs: Mapping[str, List[str]]) -> None:
        """Dispatch read-only Settings API requests.

        Doesn't open a DB connection — these endpoints read live filesystem
        state. No CSRF check (GET only).
        """
        from observability import editor as _editor
        try:
            if path == "/api/triggers":
                status, payload = _editor.handle_GET_triggers()
            elif path == "/api/connectors":
                status, payload = _editor.handle_GET_connectors()
            elif path == "/api/run-profiles/tools":
                status, payload = _editor.handle_GET_run_profile_tools()
            elif path == "/api/today/actions":
                status, payload = _editor.handle_GET_today_actions()
            elif path == "/api/today/coming-up":
                status, payload = _editor.handle_GET_today_coming_up()
            elif path == "/api/beta/doctor":
                from observability.beta_doctor import build_beta_doctor_report

                cfg = self._cfg()
                data_root = cfg.inline_ctx().data_root if cfg.inline_ctx() else None
                status, payload = 200, build_beta_doctor_report(data_root=data_root)
            else:
                self._send_404(path)
                return
            self._send_json(status, payload)
        except Exception as exc:
            _LOG.exception("settings api GET handler raised")
            self._send_json(
                500, {"error": "settings_api_handler_failed", "detail": str(exc)},
            )

    def _dispatch_settings_api_post(self, path: str) -> None:
        from observability import editor as _editor
        try:
            if path == "/api/today/coming-up/refresh":
                status, payload = _editor.handle_POST_today_coming_up_refresh()
            else:
                self._send_404(path)
                return
            self._send_json(status, payload)
        except Exception as exc:
            _LOG.exception("settings api POST handler raised")
            self._send_json(
                500, {"error": "settings_api_handler_failed", "detail": str(exc)},
            )

    @staticmethod
    def _route_editor_post(
        path: str, conn: "Any", _editor: "Any",
        *, body: Dict[str, Any], x_requested_with: "Optional[str]",
    ) -> Tuple[int, Dict[str, Any]]:
        # /api/sp/<name>/{draft,activate,archive}
        if path.startswith("/api/sp/"):
            rest = path[len("/api/sp/"):]
            name, action = rest.split("/", 1)
            handler_map = {
                "draft": _editor.handle_POST_sp_draft,
                "activate": _editor.handle_POST_sp_activate,
                "archive": _editor.handle_POST_sp_archive,
            }
            fn = handler_map[action]
            return fn(
                conn, layer_name=name, body=body, x_requested_with=x_requested_with,
            )
        # /api/tool/<name>/{draft,activate,archive}
        if path.startswith("/api/tool/"):
            rest = path[len("/api/tool/"):]
            name, action = rest.split("/", 1)
            handler_map = {
                "draft": _editor.handle_POST_tool_draft,
                "activate": _editor.handle_POST_tool_activate,
                "archive": _editor.handle_POST_tool_archive,
            }
            fn = handler_map[action]
            return fn(
                conn, tool_name=name, body=body, x_requested_with=x_requested_with,
            )
        # Singleton-kind memory + trigger have no subkey
        # path segment — the URL alone addresses them, body carries
        # version_id.
        singleton_map = {
            "/api/memory/draft": _editor.handle_POST_memory_draft,
            "/api/memory/activate": _editor.handle_POST_memory_activate,
            "/api/memory/archive": _editor.handle_POST_memory_archive,
            "/api/trigger/draft": _editor.handle_POST_trigger_draft,
            "/api/trigger/activate": _editor.handle_POST_trigger_activate,
            "/api/trigger/archive": _editor.handle_POST_trigger_archive,
        }
        if path in singleton_map:
            return singleton_map[path](
                conn, body=body, x_requested_with=x_requested_with,
            )
        if path == "/api/triggers/draft":
            return _editor.handle_POST_triggers_draft(
                body=body, x_requested_with=x_requested_with,
            )
        if path == "/api/triggers/save":
            return _editor.handle_POST_triggers_save(
                body=body, x_requested_with=x_requested_with,
            )
        # /api/triggers/<rule_id>/enabled — per-rule toggle.
        # The handler doesn't need a DB conn (reads/writes triggers.yaml
        # via the rule loader), but we keep it on the editor POST path so
        # the CSRF check stays uniform.
        if path.startswith("/api/triggers/") and path.endswith("/enabled"):
            rule_id = path[len("/api/triggers/"):-len("/enabled")]
            return _editor.handle_POST_trigger_enabled(
                rule_id=rule_id, body=body, x_requested_with=x_requested_with,
            )
        if path.startswith("/api/triggers/") and path.endswith("/delete"):
            rule_id = path[len("/api/triggers/"):-len("/delete")]
            return _editor.handle_POST_trigger_delete(
                rule_id=rule_id, body=body, x_requested_with=x_requested_with,
            )
        if path.startswith("/api/connectors/") and path.endswith("/enabled"):
            connector_id = path[len("/api/connectors/"):-len("/enabled")]
            return _editor.handle_POST_connector_enabled(
                connector_id=connector_id,
                body=body,
                x_requested_with=x_requested_with,
            )
        if path.startswith("/api/connectors/") and path.endswith("/permission"):
            connector_id = path[len("/api/connectors/"):-len("/permission")]
            return _editor.handle_POST_connector_permission_status(
                connector_id=connector_id,
                body=body,
                x_requested_with=x_requested_with,
            )
        if path.startswith("/api/today/actions/") and path.endswith("/status"):
            action_id = path[len("/api/today/actions/"):-len("/status")]
            return _editor.handle_POST_today_action_status(
                action_id=action_id,
                body=body,
                x_requested_with=x_requested_with,
            )
        return 404, {"error": "not_found"}

    # ─────────────────────────────────────────────────────────────────
    # Session-type dashboard
    # ─────────────────────────────────────────────────────────────────
    def _dispatch_dashboard_sessions(self) -> None:
        """GET /dashboard/sessions — render the 6-row session-profile table."""
        from observability import dashboard as _dashboard

        cfg = self._cfg()
        ctx = cfg.inline_ctx()
        if ctx is None:
            self._send_json(500, {"error": "inline_ctx_missing"})
            return
        try:
            html = _dashboard.render_sessions_dashboard(ctx.db_path)
        except Exception as exc:
            _LOG.exception("dashboard render failed")
            self._send_json(500, {"error": "dashboard_render_failed", "detail": str(exc)})
            return
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _dispatch_dashboard_invalidate_sp(self) -> None:
        """POST /api/dashboard/invalidate_sp — kick version_change_hook."""
        from observability import dashboard as _dashboard

        body_obj: Dict[str, Any] = {}
        cl = self.headers.get("Content-Length")
        if cl:
            try:
                raw = self.rfile.read(int(cl))
            except Exception:
                raw = b""
            if raw:
                try:
                    body_obj = json.loads(raw.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"error": "body_not_json"})
                    return
        try:
            status, payload = _dashboard.handle_invalidate_sp_post(body_obj)
        except Exception as exc:
            _LOG.exception("invalidate_sp handler crashed")
            self._send_json(500, {"error": "handler_crashed", "detail": str(exc)})
            return
        self._send_json(status, payload)

    def _dispatch_api_inline(self, method: str, parsed: urllib.parse.SplitResult) -> None:
        """Inline mode: call api.dispatch in-process instead of HTTP forwarding.

        No upstream process required; viewer + API share one server thread
        pool. Each request still opens its own DB connection (handlers in
        api_routes are structured that way), so threading is safe.
        """
        from observability import api as _api  # local import: keep cold path off module load

        ctx = self._cfg().inline_ctx()
        if ctx is None:  # pragma: no cover — guarded at config build
            self._send_json(500, {"error": "inline mode active but ApiContext missing"})
            return
        try:
            response = _api.dispatch(
                ctx=ctx,
                method=method,
                path=parsed.path,
                query_string=parsed.query or "",
            )
        except Exception as exc:  # pragma: no cover — last-resort safety net
            _LOG.exception("inline api dispatch raised")
            response = _api.error_response(f"internal error: {exc}", 500)

        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in response.headers.items():
            self.send_header(k, v)
        self.end_headers()
        if response.body:
            self.wfile.write(response.body)

    # ─────────────────────────────────────────────────────────────────
    # Route helpers
    # ─────────────────────────────────────────────────────────────────
    @staticmethod
    def _is_page_route(path: str) -> bool:
        if path in _PAGE_ROUTE_EXACT:
            return True
        for prefix in _PAGE_ROUTE_PREFIXES:
            if path == prefix or path.startswith(prefix):
                return True
        return False

    def _serve_health(self) -> None:
        cfg = self._cfg()
        upstream = self._probe_upstream()
        body = {
            "status": "ok",
            "api_base": cfg.api_base,
            "api_reachable": upstream is None,
            "api_error": upstream,
        }
        self._send_json(200, body)

    def _serve_viewer_html(self) -> None:
        try:
            data = _VIEWER_HTML_PATH.read_bytes()
        except FileNotFoundError:
            self._send_json(500, {"error": "viewer.html missing", "path": str(_VIEWER_HTML_PATH)})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _send_404(self, path: str) -> None:
        msg = f"Not found: {path}\n"
        body = msg.encode("utf-8")
        self.send_response(404)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # ─────────────────────────────────────────────────────────────────
    # Proxy
    # ─────────────────────────────────────────────────────────────────
    def _proxy_api(self, method: str, parsed: urllib.parse.SplitResult) -> None:
        cfg = self._cfg()
        upstream_url = urllib.parse.urlsplit(cfg.api_base)
        host = upstream_url.hostname or "127.0.0.1"
        port = upstream_url.port or (443 if upstream_url.scheme == "https" else 80)
        scheme = upstream_url.scheme or "http"
        # Reconstruct the request path on the upstream. The api_base may carry
        # a path prefix (e.g. http://1.2.3.4/foo) — combine it with the
        # client's path, preserving the query string.
        prefix = (upstream_url.path or "").rstrip("/")
        target_path = prefix + parsed.path
        if parsed.query:
            target_path += "?" + parsed.query

        # Body
        body: Optional[bytes] = None
        cl = self.headers.get("Content-Length")
        if cl is not None:
            try:
                length = int(cl)
            except ValueError:
                length = 0
            if length > 0:
                body = self.rfile.read(length)

        # Headers
        fwd_headers = {}
        for k, v in self.headers.items():
            if k.lower() in _HOP_BY_HOP:
                continue
            fwd_headers[k] = v
        # X-Forwarded-For for upstream visibility.
        client_ip = self.client_address[0] if self.client_address else "?"
        prior = fwd_headers.get("X-Forwarded-For")
        fwd_headers["X-Forwarded-For"] = f"{prior}, {client_ip}" if prior else client_ip
        # Ensure Host is the upstream's.
        fwd_headers["Host"] = f"{host}:{port}" if port not in (80, 443) else host

        conn_cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        try:
            conn = conn_cls(host, port, timeout=cfg.upstream_timeout_sec)
            conn.request(method, target_path, body=body, headers=fwd_headers)
            upstream_resp = conn.getresponse()
            resp_body = upstream_resp.read()
        except (ConnectionRefusedError, socket.gaierror, socket.timeout, TimeoutError, OSError) as e:
            _LOG.warning(
                "proxy upstream unreachable %s://%s:%s%s: %s",
                scheme, host, port, target_path, e,
            )
            self._send_json(
                503,
                {
                    "error": "upstream_unreachable",
                    "detail": f"API at {cfg.api_base} not reachable: {e!s}",
                    "method": method,
                    "path": parsed.path,
                },
            )
            return

        # Relay status + headers (minus hop-by-hop). Always rewrite Content-Length
        # to match the body we actually have in memory.
        self.send_response(upstream_resp.status)
        for k, v in upstream_resp.getheaders():
            if k.lower() in _HOP_BY_HOP:
                continue
            if k.lower() == "content-length":
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(resp_body)))
        self.end_headers()
        if resp_body:
            self.wfile.write(resp_body)
        try:
            conn.close()
        except Exception:  # pragma: no cover
            pass

    def _probe_upstream(self) -> Optional[str]:
        """Cheap reachability check; returns ``None`` if up, else an error str."""
        cfg = self._cfg()
        upstream_url = urllib.parse.urlsplit(cfg.api_base)
        host = upstream_url.hostname or "127.0.0.1"
        port = upstream_url.port or (443 if upstream_url.scheme == "https" else 80)
        try:
            with socket.create_connection((host, port), timeout=0.3) as _s:
                return None
        except OSError as e:
            return f"{type(e).__name__}: {e}"

    def _cfg(self) -> "ViewerConfig":
        return getattr(self.server, "viewer_config")


class ViewerConfig:
    """Per-server config attached at construction time.

    Two operating modes (mutually exclusive):

    * ``api_base`` set → proxy mode. ``/api/*`` requests are HTTP-forwarded
      to that URL. ``data_root`` / ``db_path`` are ignored.
    * ``api_base`` unset → inline mode. ``/api/*`` requests are dispatched
      directly to :func:`observability.api.dispatch` using an
      :class:`ApiContext` built from ``data_root`` / ``db_path``.
    """

    __slots__ = (
        "api_base", "upstream_timeout_sec",
        "data_root", "db_path", "_started_at", "_ctx_cache",
    )

    def __init__(
        self,
        api_base: Optional[str] = None,
        upstream_timeout_sec: float = 10.0,
        data_root: "Optional[Path]" = None,
        db_path: "Optional[Path]" = None,
    ) -> None:
        self.api_base: Optional[str] = api_base.rstrip("/") if api_base else None
        self.upstream_timeout_sec = upstream_timeout_sec
        self.data_root = data_root
        self.db_path = db_path
        # Captured once at construction so /health uptime is stable for the
        # life of the server (matches api.start_api_server behavior).
        import time as _time
        self._started_at = _time.time()
        self._ctx_cache: object = None  # lazy ApiContext

    def inline_ctx(self):
        """Lazily build (and cache) an ApiContext for inline dispatch."""
        if self.api_base is not None:
            return None
        if self._ctx_cache is not None:
            return self._ctx_cache
        # Import here so proxy-only deployments don't pay the cost.
        from observability.api_routes import ApiContext
        from observability.paths import DEFAULT_DATA_ROOT
        root = Path(self.data_root) if self.data_root else DEFAULT_DATA_ROOT
        db = Path(self.db_path) if self.db_path else (root / "state.db")
        self._ctx_cache = ApiContext(
            db_path=db,
            data_root=root,
            started_at=self._started_at,
        )
        return self._ctx_cache


class _ThreadingHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_server(
    host: str = "127.0.0.1",
    port: int = 9711,
    *,
    api_base: Optional[str] = None,
    upstream_timeout_sec: float = 10.0,
    data_root: "Optional[Path]" = None,
    db_path: "Optional[Path]" = None,
) -> _ThreadingHTTPServer:
    """Build (but don't start) a viewer HTTP server.

    Default port 9711 + inline mode = the production daemon shape. Tests
    and the dev "split server" mode pass ``api_base`` to opt into proxy
    behavior and typically bind a different port to avoid a collision
    with the inline server.
    """
    server = _ThreadingHTTPServer((host, port), ViewerHandler)
    server.viewer_config = ViewerConfig(  # type: ignore[attr-defined]
        api_base=api_base,
        upstream_timeout_sec=upstream_timeout_sec,
        data_root=data_root,
        db_path=db_path,
    )
    return server


def run(
    host: str = "127.0.0.1",
    port: int = 9711,
    *,
    api_base: Optional[str] = None,
    data_root: "Optional[Path]" = None,
    db_path: "Optional[Path]" = None,
) -> None:
    """Run the viewer server in the foreground (CLI entrypoint)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server = create_server(
        host=host, port=port, api_base=api_base, data_root=data_root, db_path=db_path,
    )
    if api_base:
        _LOG.info("viewer serving on http://%s:%d (proxying /api/* → %s)", host, port, api_base)
    else:
        ctx = server.viewer_config.inline_ctx()  # type: ignore[attr-defined]
        _LOG.info("viewer serving on http://%s:%d (inline api, db=%s)", host, port, ctx.db_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _LOG.info("shutdown requested")
    finally:
        server.server_close()


def start_viewer_server(
    host: str = "127.0.0.1",
    port: int = 9711,
    *,
    api_base: Optional[str] = None,
    data_root: "Optional[Path]" = None,
    db_path: "Optional[Path]" = None,
    background: bool = True,
) -> Tuple[_ThreadingHTTPServer, Optional[threading.Thread]]:
    """Start the viewer server, optionally on a background daemon thread.

    Mirrors :func:`observability.api.start_api_server` so the daemon
    bootstrap can swap one for the other.
    """
    server = create_server(
        host=host, port=port, api_base=api_base, data_root=data_root, db_path=db_path,
    )
    if not background:
        return server, None
    thread = threading.Thread(
        target=server.serve_forever, name="trace-viewer-server", daemon=True,
    )
    thread.start()
    return server, thread


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="FocusGuardian trace viewer server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9711)
    parser.add_argument(
        "--api-base",
        default=None,
        help=(
            "If set, proxy /api/* to this URL (split-server dev mode). "
            "If omitted, dispatch inline using --data-root / --db-path."
        ),
    )
    parser.add_argument(
        "--data-root", default=None,
        help="Trace data root (default: ~/.focusguardian). Inline mode only.",
    )
    parser.add_argument(
        "--db-path", default=None,
        help="Override SQLite path (default: <data-root>/state.db). Inline mode only.",
    )
    args = parser.parse_args(argv)
    run(
        host=args.host,
        port=args.port,
        api_base=args.api_base,
        data_root=Path(args.data_root) if args.data_root else None,
        db_path=Path(args.db_path) if args.db_path else None,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
