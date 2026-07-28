"""Memory editor handler contract tests.

Mirrors test_editor_sp.py for the 3-blob memory pack editor:

* GET /editor/memory renders three textareas (MEMORY/USER/SOUL) plus
  the standard active blurb + history sidebar.
* POST /api/memory/draft inserts a memory_snapshots row, dedupes on
  composite sha (memory_md + user_md + soul_md).
* POST /api/memory/activate flips the active_versions pointer for
  ``kind='memory_snapshot', subkey=''`` and stamps status='active'.
* POST /api/memory/archive flips status to 'archived'.
* CSRF: POSTs without X-Requested-With → 403.
* GET /diff/memory renders all three blob diffs (MEMORY/USER/SOUL).
* Validation: missing memory_md / user_md / soul_md fields → 400.
* Editor index links to the live memory editor.

All tests use a tmp_path init_storage DB; no real network / filesystem.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict

import pytest

from observability import (
    activate_version,
    get_active_version,
    init_storage,
    insert_version,
)
from observability.editor import (
    CSRF_HEADER_VALUE,
    handle_GET_diff_memory,
    handle_GET_editor_index,
    handle_GET_memory_editor,
    handle_POST_memory_activate,
    handle_POST_memory_archive,
    handle_POST_memory_draft,
)


# ─────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────


def _seed_memory(
    conn: sqlite3.Connection,
    memory_md: str = "default memory",
    user_md: str = "default user",
    soul_md: str = "default soul",
    *,
    status: str = "active",
    author: str = "in_tree",
) -> int:
    """Insert + (if active) activate a memory_snapshots row. Returns id."""
    vid = insert_version(
        conn, kind="memory_snapshot", subkey="",
        content=memory_md, user_md_content=user_md, soul_md_content=soul_md,
        status=status, author=author,
    )
    if status == "active":
        activate_version(
            conn, kind="memory_snapshot", subkey="",
            version_id=vid, activated_by=author,
        )
    return vid


# ─────────────────────────────────────────────────────────────────────────
# Editor index
# ─────────────────────────────────────────────────────────────────────────


def test_editor_index_lists_memory_as_live() -> None:
    """The four-kinds index advertises memory as a live editor."""
    html = handle_GET_editor_index()
    row_start = html.index('/editor/memory')
    memory_row = html[row_start:html.index("</tr>", row_start)]
    assert "<td>live</td>" in memory_row


# ─────────────────────────────────────────────────────────────────────────
# GET /editor/memory
# ─────────────────────────────────────────────────────────────────────────


def test_GET_memory_editor_seeds_three_textareas_from_active(
    tmp_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        _seed_memory(
            conn,
            memory_md="memory body content",
            user_md="user body content",
            soul_md="soul body content",
        )
        html = handle_GET_memory_editor(conn)
        # Each blob lands in its own textarea — assert all three present.
        assert "memory body content" in html
        assert "user body content" in html
        assert "soul body content" in html
        # The textarea ids the JS reads should be present.
        assert 'id="memory_md"' in html
        assert 'id="user_md"' in html
        assert 'id="soul_md"' in html
    finally:
        conn.close()


def test_GET_memory_editor_empty_db_shows_no_active(tmp_path: Path) -> None:
    """No memory_snapshots row → editor renders with empty textareas."""
    conn = init_storage(tmp_path)
    try:
        html = handle_GET_memory_editor(conn)
        # Active-blurb fallback present.
        assert "No active memory snapshot" in html
        # All three textareas still rendered (empty).
        assert 'id="memory_md"' in html
        assert 'id="user_md"' in html
        assert 'id="soul_md"' in html
    finally:
        conn.close()


def test_GET_memory_editor_shows_history(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_memory(conn, memory_md="v1", user_md="u1", soul_md="s1")
        v2_id = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content="v2", user_md_content="u2", soul_md_content="s2",
            status="draft", author="user",
        )
        html = handle_GET_memory_editor(conn)
        assert f"v.{v1}" in html
        assert f"v.{v2_id}" in html
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# POST /api/memory/draft
# ─────────────────────────────────────────────────────────────────────────


def test_POST_memory_draft_inserts_new_row(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        status, body = handle_POST_memory_draft(
            conn,
            body={
                "memory_md": "new memory v1",
                "user_md": "new user v1",
                "soul_md": "new soul v1",
                "note": "first draft",
            },
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        assert body["existing"] is False
        assert isinstance(body["version_id"], int)
        row = conn.execute(
            """SELECT memory_md_content, user_md_content, soul_md_content,
                      status, author, note FROM memory_snapshots WHERE id=?""",
            (body["version_id"],),
        ).fetchone()
        assert row["memory_md_content"] == "new memory v1"
        assert row["user_md_content"] == "new user v1"
        assert row["soul_md_content"] == "new soul v1"
        assert row["status"] == "draft"
        assert row["author"] == "user"
        assert row["note"] == "first draft"
    finally:
        conn.close()


def test_POST_memory_draft_dedupes_on_composite_sha(tmp_path: Path) -> None:
    """Same MEMORY+USER+SOUL → second POST returns existing=true."""
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_memory(conn, "m", "u", "s")
        before = conn.execute(
            "SELECT COUNT(*) AS c FROM memory_snapshots"
        ).fetchone()["c"]
        status, body = handle_POST_memory_draft(
            conn,
            body={"memory_md": "m", "user_md": "u", "soul_md": "s", "note": ""},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        assert body["existing"] is True
        assert body["version_id"] == v1
        after = conn.execute(
            "SELECT COUNT(*) AS c FROM memory_snapshots"
        ).fetchone()["c"]
        assert after == before
    finally:
        conn.close()


def test_POST_memory_draft_one_blob_change_creates_new_row(
    tmp_path: Path,
) -> None:
    """Changing only MEMORY (others same) → distinct composite sha → new row."""
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_memory(conn, "m", "u", "s")
        status, body = handle_POST_memory_draft(
            conn,
            body={"memory_md": "m-changed", "user_md": "u", "soul_md": "s"},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        assert body["existing"] is False
        assert body["version_id"] != v1
    finally:
        conn.close()


def test_POST_memory_draft_csrf_rejected(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        status, body = handle_POST_memory_draft(
            conn,
            body={"memory_md": "m", "user_md": "u", "soul_md": "s"},
            x_requested_with=None,
        )
        assert status == 403
        assert body["error"] == "csrf"
        status2, _ = handle_POST_memory_draft(
            conn,
            body={"memory_md": "m", "user_md": "u", "soul_md": "s"},
            x_requested_with="wrong-value",
        )
        assert status2 == 403
    finally:
        conn.close()


@pytest.mark.parametrize("missing", ["memory_md", "user_md", "soul_md"])
def test_POST_memory_draft_validates_required_fields(
    tmp_path: Path, missing: str,
) -> None:
    conn = init_storage(tmp_path)
    try:
        body: Dict[str, Any] = {
            "memory_md": "m", "user_md": "u", "soul_md": "s",
        }
        body.pop(missing)
        status, resp = handle_POST_memory_draft(
            conn, body=body, x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 400
        assert resp["error"] == f"{missing}_required"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# POST /api/memory/activate
# ─────────────────────────────────────────────────────────────────────────


def test_POST_memory_activate_flips_pointer(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_memory(conn, "m1", "u1", "s1", author="in_tree")
        v2 = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content="m2", user_md_content="u2", soul_md_content="s2",
            status="draft", author="user",
        )
        status, body = handle_POST_memory_activate(
            conn,
            body={"version_id": v2},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        assert body["version_id"] == v2

        active = get_active_version(
            conn, kind="memory_snapshot", subkey="",
        )
        assert active is not None
        assert active["version_id"] == v2
        assert active["content"] == "m2"
        assert active["user_md_content"] == "u2"
        assert active["soul_md_content"] == "s2"

        row = conn.execute(
            "SELECT status FROM memory_snapshots WHERE id=?", (v2,),
        ).fetchone()
        assert row["status"] == "active"
    finally:
        conn.close()


def test_POST_memory_activate_404_for_missing(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        status, body = handle_POST_memory_activate(
            conn,
            body={"version_id": 9999},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 404
        assert body["error"] == "version_not_found"
    finally:
        conn.close()


def test_POST_memory_activate_csrf_rejected(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_memory(conn, "m", "u", "s")
        status, body = handle_POST_memory_activate(
            conn,
            body={"version_id": vid},
            x_requested_with=None,
        )
        assert status == 403
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# POST /api/memory/archive
# ─────────────────────────────────────────────────────────────────────────


def test_POST_memory_archive_flips_status(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content="m", user_md_content="u", soul_md_content="s",
            status="draft", author="user",
        )
        status, body = handle_POST_memory_archive(
            conn,
            body={"version_id": vid},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        row = conn.execute(
            "SELECT status FROM memory_snapshots WHERE id=?", (vid,),
        ).fetchone()
        assert row["status"] == "archived"
    finally:
        conn.close()


def test_POST_memory_archive_missing_version(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        status, body = handle_POST_memory_archive(
            conn, body={"version_id": 999_999},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 404
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# GET /diff/memory
# ─────────────────────────────────────────────────────────────────────────


def test_GET_diff_memory_renders_all_three_blobs(tmp_path: Path) -> None:
    """MEMORY changed, USER unchanged, SOUL changed → diff shows changes per blob."""
    conn = init_storage(tmp_path)
    try:
        v1 = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content="memory v1 line\n",
            user_md_content="user same line\n",
            soul_md_content="soul v1 line\n",
            status="active", author="in_tree",
        )
        v2 = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content="memory v2 new line\n",
            user_md_content="user same line\n",
            soul_md_content="soul v2 changed\n",
            status="draft", author="user",
        )
        html = handle_GET_diff_memory(conn, a_id=v1, b_id=v2)
        # Three section headers, one per blob.
        assert "MEMORY.md" in html
        assert "USER.md" in html
        assert "SOUL.md" in html
        # Changed content present.
        assert "memory v1 line" in html
        assert "memory v2 new line" in html
        assert "soul v1 line" in html
        assert "soul v2 changed" in html
        # Diff hunk markers.
        assert "@@" in html
        # Unchanged USER blob renders the (no changes) marker.
        assert "(no changes)" in html
    finally:
        conn.close()


def test_GET_diff_memory_missing_version_404(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        html = handle_GET_diff_memory(conn, a_id=999, b_id=1000)
        assert "HTTP 404" in html
    finally:
        conn.close()
