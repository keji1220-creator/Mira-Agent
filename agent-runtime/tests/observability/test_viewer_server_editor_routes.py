"""Live memory and trigger editor route contract tests.

The combined viewer-server router must dispatch memory and trigger URLs
to ``handle_GET_memory_editor`` / ``handle_GET_trigger_editor`` and the
singleton-kind diff handlers.

This test boots ``create_server`` in inline mode against a tmp_path
SQLite DB and hits the routes via urllib. Inline-mode tests intentionally
keep on real ``http.server.ThreadingHTTPServer`` rather than mocking
the handler — the wiring lives in ``_dispatch`` / ``_route_editor_get``,
not in some isolatable function, so the cheapest way to pin behavior is
end-to-end through the socket.
"""

from __future__ import annotations

import sqlite3
import threading
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Tuple

import pytest

from observability import (
    activate_version,
    init_storage,
    insert_version,
)
from observability.viewer_server import create_server


# ─────────────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────────────


@contextmanager
def _running_server(tmp_path: Path) -> Iterator[Tuple[str, sqlite3.Connection]]:
    """Yield (base_url, conn) for an inline-mode viewer server.

    Uses port=0 so multiple tests can run in parallel without port
    collisions. The connection is the test's writer — viewer_server
    opens its own per-request handle, but pre-seeding through this
    handle lands rows the server sees on the next request.
    """
    # init_storage writes the schema; viewer_server reopens read-write
    # against the same path.
    seed_conn = init_storage(tmp_path, db_path=tmp_path / "state.db")
    server = create_server(
        host="127.0.0.1",
        port=0,
        data_root=tmp_path,
        db_path=tmp_path / "state.db",
    )
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{port}", seed_conn
    finally:
        try:
            server.shutdown()
        finally:
            server.server_close()
            thread.join(timeout=2)
            seed_conn.close()


def _http_get(url: str) -> Tuple[int, str]:
    """GET ``url`` and return (status, body_text). Decodes utf-8."""
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")


def _seed_memory_pair(
    conn: sqlite3.Connection,
    a_memory: str = "memory v1",
    a_user: str = "user v1",
    a_soul: str = "soul v1",
    b_memory: str = "memory v2",
    b_user: str = "user v2",
    b_soul: str = "soul v2",
) -> Tuple[int, int]:
    """Insert two memory_snapshots rows and activate the second. Returns (a, b)."""
    a_id = insert_version(
        conn, kind="memory_snapshot", subkey="",
        content=a_memory, user_md_content=a_user, soul_md_content=a_soul,
        status="archived", author="test",
    )
    b_id = insert_version(
        conn, kind="memory_snapshot", subkey="",
        content=b_memory, user_md_content=b_user, soul_md_content=b_soul,
        status="active", author="test",
    )
    activate_version(
        conn, kind="memory_snapshot", subkey="",
        version_id=b_id, activated_by="test",
    )
    return a_id, b_id


def _seed_trigger_pair(
    conn: sqlite3.Connection,
    a_yaml: str = "- id: r1\n  source: screen\n",
    b_yaml: str = "- id: r2\n  source: feishu\n",
) -> Tuple[int, int]:
    """Insert two trigger_rule_sets rows and activate the second. Returns (a, b)."""
    a_id = insert_version(
        conn, kind="trigger_rule_set", subkey="",
        content=a_yaml, status="archived", author="test",
    )
    b_id = insert_version(
        conn, kind="trigger_rule_set", subkey="",
        content=b_yaml, status="active", author="test",
    )
    # Note: activate_version writes active_versions only — the on-disk
    # trigger yaml write happens inside handle_POST_trigger_activate,
    # which is NOT exercised here (we test GET routes only so we don't
    # touch ~/.focusguardian/triggers.yaml).
    activate_version(
        conn, kind="trigger_rule_set", subkey="",
        version_id=b_id, activated_by="test",
    )
    return a_id, b_id


# ─────────────────────────────────────────────────────────────────────────
# /editor/memory — live editor
# ─────────────────────────────────────────────────────────────────────────


def test_editor_memory_route_returns_live_editor(tmp_path: Path) -> None:
    """GET /editor/memory → 200 + the live 3-textarea editor markup.

    Asserting the three textareas are present is the simplest way to
    distinguish 'live editor' from the legacy placeholder (which had
    none).
    """
    with _running_server(tmp_path) as (base, conn):
        _seed_memory_pair(conn)
        status, body = _http_get(base + "/editor/memory")
    assert status == 200
    # Three textareas — MEMORY.md / USER.md / SOUL.md
    assert 'id="memory_md"' in body
    assert 'id="user_md"' in body
    assert 'id="soul_md"' in body
    assert "Save Draft" in body
    # The active seed row's content should show through (textarea seeded)
    assert "memory v2" in body
    assert "user v2" in body
    assert "soul v2" in body


def test_editor_memory_route_works_without_any_active_version(tmp_path: Path) -> None:
    """No active memory_snapshot → editor still renders 200 + empty textareas."""
    with _running_server(tmp_path) as (base, _conn):
        status, body = _http_get(base + "/editor/memory")
    assert status == 200
    # All three textareas should still be present (just empty)
    assert 'id="memory_md"' in body
    assert 'id="user_md"' in body
    assert 'id="soul_md"' in body


# ─────────────────────────────────────────────────────────────────────────
# /editor/trigger — live editor
# ─────────────────────────────────────────────────────────────────────────


def test_editor_trigger_route_returns_live_editor(tmp_path: Path) -> None:
    """GET /editor/trigger → 200 + the yaml textarea editor markup."""
    with _running_server(tmp_path) as (base, conn):
        _seed_trigger_pair(conn)
        status, body = _http_get(base + "/editor/trigger")
    assert status == 200
    # Yaml textarea exists
    assert 'id="yaml_content"' in body
    assert "Save Draft" in body
    # Active seed row content shows through
    assert "r2" in body
    assert "feishu" in body


def test_editor_trigger_route_works_without_any_active_version(tmp_path: Path) -> None:
    """No active trigger row → editor still renders 200 + empty textarea."""
    with _running_server(tmp_path) as (base, _conn):
        status, body = _http_get(base + "/editor/trigger")
    assert status == 200
    assert 'id="yaml_content"' in body


# ─────────────────────────────────────────────────────────────────────────
# /diff/memory/<a>..<b>
# ─────────────────────────────────────────────────────────────────────────


def test_diff_memory_route_renders_unified_diff(tmp_path: Path) -> None:
    """GET /diff/memory/<a>..<b> → 200 + diff page for all three blobs."""
    with _running_server(tmp_path) as (base, conn):
        a_id, b_id = _seed_memory_pair(conn)
        status, body = _http_get(f"{base}/diff/memory/{a_id}..{b_id}")
    assert status == 200
    # Both versions should appear in the unified diff markup
    assert "memory v1" in body
    assert "memory v2" in body
    # Title carries the version pair, matches the editor's render_*
    # naming convention.
    assert f"v.{a_id}" in body
    assert f"v.{b_id}" in body


def test_diff_memory_route_404s_on_missing_version(tmp_path: Path) -> None:
    """Diff with a version id that doesn't exist → 200 + error page (not crash)."""
    with _running_server(tmp_path) as (base, conn):
        a_id, _b_id = _seed_memory_pair(conn)
        # 9999 is unseeded; handler returns a render_error_page (still 200,
        # error rendered as HTML — matches the SP / Tool diff contract).
        status, body = _http_get(f"{base}/diff/memory/{a_id}..9999")
    assert status == 200
    assert "Diff not found" in body or "missing" in body.lower()


# ─────────────────────────────────────────────────────────────────────────
# /diff/trigger/<a>..<b>
# ─────────────────────────────────────────────────────────────────────────


def test_diff_trigger_route_renders_unified_diff(tmp_path: Path) -> None:
    """GET /diff/trigger/<a>..<b> → 200 + diff page for yaml blobs."""
    with _running_server(tmp_path) as (base, conn):
        a_id, b_id = _seed_trigger_pair(conn)
        status, body = _http_get(f"{base}/diff/trigger/{a_id}..{b_id}")
    assert status == 200
    # Both yaml blobs should appear somewhere in the diff
    assert "screen" in body
    assert "feishu" in body
    assert f"v.{a_id}" in body
    assert f"v.{b_id}" in body


# ─────────────────────────────────────────────────────────────────────────
# /editor index advertises memory + trigger as live
# ─────────────────────────────────────────────────────────────────────────


def test_editor_index_lists_memory_and_trigger_as_live(tmp_path: Path) -> None:
    """The four-kinds index marks memory and trigger editors as live."""
    with _running_server(tmp_path) as (base, _conn):
        status, body = _http_get(base + "/editor")
    assert status == 200
    memory_start = body.index('/editor/memory')
    memory_row = body[memory_start:body.index("</tr>", memory_start)]
    trigger_start = body.index('/editor/trigger')
    trigger_row = body[trigger_start:body.index("</tr>", trigger_start)]
    assert "<td>live</td>" in memory_row
    assert "<td>live</td>" in trigger_row


# ─────────────────────────────────────────────────────────────────────────
# Existing SP and Tool editor routes remain available.
# ─────────────────────────────────────────────────────────────────────────


def test_editor_sp_index_still_works(tmp_path: Path) -> None:
    """The combined router serves the SP listing."""
    with _running_server(tmp_path) as (base, _conn):
        status, body = _http_get(base + "/editor/sp")
    assert status == 200
    assert "<table" in body or "SP" in body


def test_editor_tool_index_still_works(tmp_path: Path) -> None:
    """The combined router serves the Tool listing."""
    with _running_server(tmp_path) as (base, _conn):
        status, body = _http_get(base + "/editor/tool")
    assert status == 200
