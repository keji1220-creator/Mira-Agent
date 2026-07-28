"""Smoke tests for the trace viewer server.

Covers:

* GET ``/`` returns HTML 200 + the SPA shell (contains ``<table`` /
  ``Trace Viewer`` markers from viewer.html).
* GET ``/run/<sid>`` and ``/metrics`` and ``/editor`` and ``/editor/sp``
  all return the same SPA shell (client-rendered routes).
* GET ``/api/<path>`` proxies to a stub upstream server and relays
  status / body / headers, including non-200 responses.
* GET ``/api/<path>`` returns ``503 + JSON`` when upstream is down
  (refused-port). Never 500.
* GET on an unknown path returns 404 + plain text.
* GET ``/health`` returns JSON with ``api_reachable`` flag.
* POST to ``/api/...`` forwards the body bytes upstream verbatim.

Each test spins up the viewer server (and an in-process stub upstream
where needed) on ephemeral ports, so the suite is hermetic.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Iterator, Tuple

import http.server
import pytest

from observability.viewer_server import create_server


# ─────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────
def _free_port() -> int:
    import socket as _s

    with _s.socket(_s.AF_INET, _s.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _StubHandler(http.server.BaseHTTPRequestHandler):
    """Stub upstream that echoes the request as a JSON envelope."""

    def log_message(self, format, *args):  # noqa: A002
        return  # quiet in tests

    def _echo(self):
        cl = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(cl) if cl else b""
        # The path the stub returns helps us assert the proxy forwarded
        # the URL correctly.
        payload = {
            "method": self.command,
            "path": self.path,
            "body": body.decode("utf-8", errors="replace"),
            "got_xff": self.headers.get("X-Forwarded-For"),
            "got_host": self.headers.get("Host"),
        }
        data = json.dumps(payload).encode("utf-8")
        # Special path triggers a non-200 to test status pass-through.
        if self.path.startswith("/api/teapot"):
            self.send_response(418)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Stub", "yes")  # used to assert header pass-through
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        self._echo()

    def do_POST(self):  # noqa: N802
        self._echo()


class _ServerCtx:
    def __init__(self, server):
        self.server = server
        self.port = server.server_address[1]
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        # No need to sleep: serve_forever starts accepting before this returns
        # from the thread; in practice urlopen will retry connect briefly. To
        # be safe, wait until the port is listening.
        _wait_listening("127.0.0.1", self.port)
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def _wait_listening(host: str, port: int, timeout: float = 2.0) -> None:
    import socket as _s

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with _s.create_connection((host, port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.02)
    raise RuntimeError(f"server {host}:{port} did not start in {timeout}s")


@contextlib.contextmanager
def _viewer(api_base: str) -> Iterator[Tuple[_ServerCtx, str]]:
    port = _free_port()
    server = create_server(host="127.0.0.1", port=port, api_base=api_base)
    with _ServerCtx(server) as ctx:
        yield ctx, f"http://127.0.0.1:{port}"


@contextlib.contextmanager
def _stub_upstream() -> Iterator[Tuple[_ServerCtx, str]]:
    port = _free_port()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), _StubHandler)
    with _ServerCtx(server) as ctx:
        yield ctx, f"http://127.0.0.1:{port}"


def _http_get(url: str, *, timeout: float = 5.0):
    req = urllib.request.Request(url, method="GET")
    return urllib.request.urlopen(req, timeout=timeout)


def _http_post(url: str, body: bytes, *, content_type: str = "application/json", timeout: float = 5.0):
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": content_type},
    )
    return urllib.request.urlopen(req, timeout=timeout)


# ─────────────────────────────────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────────────────────────────────
def test_get_root_returns_html_200():
    with _viewer("http://127.0.0.1:1") as (_ctx, base):
        resp = _http_get(base + "/")
        assert resp.status == 200
        ctype = resp.headers.get("Content-Type", "")
        assert "text/html" in ctype
        body = resp.read().decode("utf-8")
        # Core SPA markers from viewer.html — both the topbar title and
        # the sessions table shell must be present.
        assert "Trace Viewer" in body
        assert "<table" in body, "sessions table CSS hook must be in the page"


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/run/test_sid",
        "/run/sid_with_slash%2Fcheck",
        "/metrics",
        "/editor",
        "/editor/sp",
        "/editor/tool",
        "/editor/memory",
        "/editor/trigger",
        "/diff/sp/1..2",
    ],
)
def test_page_routes_all_serve_spa_shell(path):
    with _viewer("http://127.0.0.1:1") as (_ctx, base):
        resp = _http_get(base + path)
        assert resp.status == 200, f"path {path!r} should serve the SPA"
        assert "text/html" in resp.headers.get("Content-Type", "")
        body = resp.read().decode("utf-8")
        assert "Trace Viewer" in body


def test_unknown_path_returns_404():
    with _viewer("http://127.0.0.1:1") as (_ctx, base):
        with pytest.raises(urllib.error.HTTPError) as ei:
            _http_get(base + "/totally-unknown-route")
        assert ei.value.code == 404
        body = ei.value.read().decode("utf-8")
        assert "Not found" in body


def test_api_proxy_forwards_path_and_body():
    with _stub_upstream() as (_up_ctx, up_base):
        with _viewer(up_base) as (_v_ctx, base):
            # GET with query string
            resp = _http_get(base + "/api/sessions?limit=5&source=chat_voice")
            assert resp.status == 200
            assert resp.headers.get("X-Stub") == "yes", "upstream headers should pass through"
            data = json.loads(resp.read().decode("utf-8"))
            assert data["method"] == "GET"
            assert data["path"] == "/api/sessions?limit=5&source=chat_voice"
            # The upstream sees the forwarded request — Host should point to the
            # upstream (not the viewer port).
            assert "127.0.0.1" in (data["got_host"] or "")

            # POST forwards body verbatim
            payload = b'{"hello":"world","val":42}'
            resp2 = _http_post(base + "/api/sp/foo/draft", payload)
            assert resp2.status == 200
            data2 = json.loads(resp2.read().decode("utf-8"))
            assert data2["method"] == "POST"
            assert data2["path"] == "/api/sp/foo/draft"
            assert data2["body"] == payload.decode("utf-8")


def test_api_proxy_preserves_upstream_status_code():
    """Non-200 upstream responses must propagate, not be swallowed."""
    with _stub_upstream() as (_up_ctx, up_base):
        with _viewer(up_base) as (_v_ctx, base):
            with pytest.raises(urllib.error.HTTPError) as ei:
                _http_get(base + "/api/teapot")
            assert ei.value.code == 418
            body = json.loads(ei.value.read().decode("utf-8"))
            assert body["path"] == "/api/teapot"


def test_api_proxy_503_when_upstream_down():
    """If the API isn't running, return 503 + JSON, never 500."""
    # Allocate a port and then DON'T start anything on it.
    dead_port = _free_port()
    with _viewer(f"http://127.0.0.1:{dead_port}") as (_ctx, base):
        with pytest.raises(urllib.error.HTTPError) as ei:
            _http_get(base + "/api/sessions")
        assert ei.value.code == 503, "must be 503, not 500"
        body = json.loads(ei.value.read().decode("utf-8"))
        assert body["error"] == "upstream_unreachable"
        assert body["path"] == "/api/sessions"
        assert str(dead_port) in body["detail"]


def test_health_endpoint_returns_json():
    dead_port = _free_port()
    with _viewer(f"http://127.0.0.1:{dead_port}") as (_ctx, base):
        resp = _http_get(base + "/health")
        assert resp.status == 200
        body = json.loads(resp.read().decode("utf-8"))
        assert body["status"] == "ok"
        assert body["api_reachable"] is False  # nothing running on dead_port

    # Now with a stub upstream alive, api_reachable flips True.
    with _stub_upstream() as (_up_ctx, up_base):
        with _viewer(up_base) as (_v_ctx, base):
            resp = _http_get(base + "/health")
            body = json.loads(resp.read().decode("utf-8"))
            assert body["api_reachable"] is True
            assert body["api_base"] == up_base


# ─────────────────────────────────────────────────────────────────────────
# Inline-mode tests (combined viewer + API server, the daemon's shape)
# ─────────────────────────────────────────────────────────────────────────

@contextlib.contextmanager
def _viewer_inline(data_root: Path) -> Iterator[Tuple[_ServerCtx, str]]:
    """Spin up a viewer in inline mode (no api_base, dispatches in-process)."""
    port = _free_port()
    server = create_server(
        host="127.0.0.1", port=port, api_base=None, data_root=data_root,
    )
    with _ServerCtx(server) as ctx:
        yield ctx, f"http://127.0.0.1:{port}"


def test_inline_root_serves_html(tmp_path: Path):
    """Inline mode serves the same viewer.html for / as proxy mode does."""
    from observability.storage import init_storage
    init_storage(tmp_path)
    with _viewer_inline(tmp_path) as (_ctx, base):
        resp = _http_get(base + "/")
        assert resp.status == 200
        ctype = resp.headers.get("Content-Type", "")
        assert "text/html" in ctype
        assert "Trace Viewer" in resp.read().decode("utf-8")


def test_inline_health_uses_api_health(tmp_path: Path):
    """Inline /health hits api.dispatch — payload matches the api shape
    (ok / uptime_sec / db_path / db_exists) not the proxy shape
    (status / api_base / api_reachable)."""
    from observability.storage import init_storage
    init_storage(tmp_path)
    with _viewer_inline(tmp_path) as (_ctx, base):
        resp = _http_get(base + "/health")
        body = json.loads(resp.read().decode("utf-8"))
        # api.handle_health keys
        assert body["ok"] is True
        assert body["db_exists"] is True
        assert "uptime_sec" in body


def test_inline_unknown_api_returns_404(tmp_path: Path):
    """Inline mode passes unknown /api/* paths through dispatch → JSON 404."""
    from observability.storage import init_storage
    init_storage(tmp_path)
    with _viewer_inline(tmp_path) as (_ctx, base):
        try:
            _http_get(base + "/api/nope")
            assert False, "expected 404"
        except urllib.error.HTTPError as e:
            assert e.code == 404
            body = json.loads(e.read().decode("utf-8"))
            assert "error" in body


def test_inline_editor_index_serves_editor_html(tmp_path: Path):
    """Inline mode GET /editor must return the server-rendered editor
    index page, NOT viewer.html. Proves /editor/* is wired to editor.py
    instead of falling through to the SPA shell."""
    from observability.storage import init_storage
    init_storage(tmp_path)
    with _viewer_inline(tmp_path) as (_ctx, base):
        resp = _http_get(base + "/editor")
        assert resp.status == 200
        body = resp.read().decode("utf-8")
        # render_editor_index emits this title — distinct from the SPA's
        # "Trace Viewer" topbar. If we accidentally serve viewer.html the
        # assertion catches it.
        assert "Trace editor" in body
        # Should NOT be the SPA shell.
        assert "Mira · Trace Viewer" not in body


def test_inline_editor_sp_list_serves_editor_html(tmp_path: Path):
    """Inline GET /editor/sp returns the SP-list page even when no
    SP layers exist yet (cold start)."""
    from observability.storage import init_storage
    init_storage(tmp_path)
    with _viewer_inline(tmp_path) as (_ctx, base):
        resp = _http_get(base + "/editor/sp")
        assert resp.status == 200
        body = resp.read().decode("utf-8")
        # render_sp_list contains the heading and a structure marker; we
        # check a stable substring of the editor template.
        assert ("SP layer" in body) or ("sp_versions" in body) or ("layer_name" in body)


def test_inline_editor_post_rejects_without_csrf(tmp_path: Path):
    """Inline POST /api/sp/<name>/draft without X-Requested-With → 403."""
    from observability.storage import init_storage
    init_storage(tmp_path)
    with _viewer_inline(tmp_path) as (_ctx, base):
        try:
            _http_post(
                base + "/api/sp/SOME_LAYER/draft",
                b'{"content": "hello"}',
            )
            assert False, "expected 403"
        except urllib.error.HTTPError as e:
            assert e.code == 403
            body = json.loads(e.read().decode("utf-8"))
            assert body.get("error") == "csrf"


def test_inline_editor_post_accepts_with_csrf(tmp_path: Path):
    """Inline POST with CSRF header inserts a new sp_versions row and
    returns its id. Then a follow-up POST with the SAME content returns
    {existing: true} (content_sha256 dedup)."""
    from observability.storage import init_storage
    init_storage(tmp_path)
    with _viewer_inline(tmp_path) as (_ctx, base):
        req = urllib.request.Request(
            base + "/api/sp/MY_TEST_LAYER/draft",
            data=b'{"content": "hello world", "note": "smoke"}',
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Requested-With": "trace-platform",
            },
        )
        resp = urllib.request.urlopen(req, timeout=5.0)
        assert resp.status == 200
        body = json.loads(resp.read().decode("utf-8"))
        assert isinstance(body["version_id"], int)
        assert body["existing"] is False
        first_id = body["version_id"]

        # Same content again → dedup, existing=True, same id.
        req2 = urllib.request.Request(
            base + "/api/sp/MY_TEST_LAYER/draft",
            data=b'{"content": "hello world", "note": "smoke"}',
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Requested-With": "trace-platform",
            },
        )
        resp2 = urllib.request.urlopen(req2, timeout=5.0)
        body2 = json.loads(resp2.read().decode("utf-8"))
        assert body2["version_id"] == first_id
        assert body2["existing"] is True
