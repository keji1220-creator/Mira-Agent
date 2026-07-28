"""SP editor handler tests.

Covers:

* GET /editor index page renders 4 kinds with sp + tool live, memory +
  trigger marked work-in-progress.
* GET /editor/sp lists SP layers populated by bootstrap (rendered HTML
  has the layer name as a link).
* GET /editor/sp/<name> renders the editor with active content in the
  textarea and history sidebar.
* POST /api/sp/<name>/draft inserts a draft row, dedupes on identical
  content_sha256.
* POST /api/sp/<name>/activate flips the active pointer and a follow-up
  GET shows the new content as active.
* POST /api/sp/<name>/archive flips status to 'archived'.
* CSRF: POST without X-Requested-With → 403.
* Closed loop: edit + promote + ``load_sp_layer`` returns new content;
  the active_versions pointer matches the promoted version id.
* GET /diff/sp/<a>..<b> renders a unified diff with added + removed
  lines visible.
* /editor/memory and /editor/trigger are available.

All tests use an in-memory init_storage tmp_path DB; no real network.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict

import pytest

from observability import (
    insert_version,
    activate_version,
    get_active_version,
    init_storage,
)
from observability.editor import (
    CSRF_HEADER_VALUE,
    handle_GET_diff_sp,
    handle_GET_editor_index,
    handle_GET_sp_editor,
    handle_GET_sp_list,
    handle_POST_sp_activate,
    handle_POST_sp_archive,
    handle_POST_sp_draft,
)


def _seed_sp_layer(conn: sqlite3.Connection, layer: str, content: str,
                   *, status: str = "active", author: str = "in_tree") -> int:
    """Insert and (if active) activate an SP version. Returns the version id."""
    vid = insert_version(
        conn, kind="sp", subkey=layer, content=content,
        status=status, author=author,
    )
    if status == "active":
        activate_version(
            conn, kind="sp", subkey=layer, version_id=vid,
            activated_by=author,
        )
    return vid


# ─────────────────────────────────────────────────────────────────────────
# GET pages
# ─────────────────────────────────────────────────────────────────────────


def test_editor_index_renders_four_kinds() -> None:
    """GET /editor lists live SP, Tool, Memory, and Trigger entries."""
    html = handle_GET_editor_index()
    assert "/editor/sp" in html
    assert "/editor/tool" in html
    assert "/editor/memory" in html
    assert "/editor/trigger" in html
    assert html.count("<td>live</td>") == 4


def test_GET_sp_list_renders_layers(tmp_path: Path) -> None:
    """GET /editor/sp lists every bootstrapped layer with a link."""
    conn = init_storage(tmp_path)
    try:
        _seed_sp_layer(conn, "DEFAULT_AGENT_IDENTITY", "you are an agent")
        _seed_sp_layer(conn, "MEMORY_GUIDANCE", "remember stable facts")
        html = handle_GET_sp_list(conn)
        assert "DEFAULT_AGENT_IDENTITY" in html
        assert "MEMORY_GUIDANCE" in html
        assert "/editor/sp/DEFAULT_AGENT_IDENTITY" in html
        assert "/editor/sp/MEMORY_GUIDANCE" in html
    finally:
        conn.close()


def test_GET_sp_editor_seeds_textarea_with_active(tmp_path: Path) -> None:
    """GET /editor/sp/<name> renders the active content inside <textarea>."""
    conn = init_storage(tmp_path)
    try:
        _seed_sp_layer(conn, "L1", "active content body")
        # also insert a draft so the history list has > 1 row
        insert_version(conn, kind="sp", subkey="L1",
                       content="another draft", status="draft", author="user")
        html = handle_GET_sp_editor(conn, layer_name="L1")
        # textarea seeded with active content
        assert "active content body" in html
        # history shows both versions
        assert "v.1" in html
        assert "v.2" in html
    finally:
        conn.close()


def test_GET_sp_editor_missing_layer_returns_empty_textarea(tmp_path: Path) -> None:
    """Unknown layer name → editor renders with empty textarea + no active."""
    conn = init_storage(tmp_path)
    try:
        html = handle_GET_sp_editor(conn, layer_name="DOES_NOT_EXIST")
        assert "DOES_NOT_EXIST" in html
        assert "No active version" in html
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# POST /api/sp/<name>/draft
# ─────────────────────────────────────────────────────────────────────────


def test_POST_sp_draft_inserts_new_row(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        _seed_sp_layer(conn, "L1", "v1")
        status, body = handle_POST_sp_draft(
            conn, layer_name="L1",
            body={"content": "v2 — improved", "note": "tightened"},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        assert body["existing"] is False
        assert isinstance(body["version_id"], int)
        # Confirm the row landed with status='draft' and author='user'.
        row = conn.execute(
            "SELECT status, author, content FROM sp_versions WHERE id=?",
            (body["version_id"],),
        ).fetchone()
        assert row["status"] == "draft"
        assert row["author"] == "user"
        assert row["content"] == "v2 — improved"
    finally:
        conn.close()


def test_POST_sp_draft_dedupes_on_same_sha(tmp_path: Path) -> None:
    """Same content twice → second POST returns existing=true, no new row."""
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_sp_layer(conn, "L1", "stable content", status="active",
                            author="user")
        before = conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions WHERE layer_name='L1'"
        ).fetchone()["c"]

        status, body = handle_POST_sp_draft(
            conn, layer_name="L1",
            body={"content": "stable content", "note": "no-op edit"},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        assert body["existing"] is True
        assert body["version_id"] == v1

        after = conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions WHERE layer_name='L1'"
        ).fetchone()["c"]
        assert after == before
    finally:
        conn.close()


def test_POST_sp_draft_csrf_rejected(tmp_path: Path) -> None:
    """POST without X-Requested-With → 403."""
    conn = init_storage(tmp_path)
    try:
        status, body = handle_POST_sp_draft(
            conn, layer_name="L1",
            body={"content": "x", "note": ""},
            x_requested_with=None,
        )
        assert status == 403
        assert body["error"] == "csrf"

        status2, _ = handle_POST_sp_draft(
            conn, layer_name="L1",
            body={"content": "x", "note": ""},
            x_requested_with="not-the-right-value",
        )
        assert status2 == 403
    finally:
        conn.close()


def test_POST_sp_draft_validates_content(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        status, body = handle_POST_sp_draft(
            conn, layer_name="L1",
            body={"note": "missing content"},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 400
        assert body["error"] == "content_required"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# POST /api/sp/<name>/activate
# ─────────────────────────────────────────────────────────────────────────


def test_POST_sp_activate_flips_pointer(tmp_path: Path) -> None:
    """Promote v2 → active_versions points to v2."""
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_sp_layer(conn, "L1", "v1 active", author="in_tree")
        v2 = insert_version(
            conn, kind="sp", subkey="L1",
            content="v2 — draft", status="draft", author="user",
        )

        status, body = handle_POST_sp_activate(
            conn, layer_name="L1",
            body={"version_id": v2},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        assert body["version_id"] == v2

        active = get_active_version(conn, kind="sp", subkey="L1")
        assert active is not None
        assert active["version_id"] == v2
        assert active["content"] == "v2 — draft"

        # v2's status should be 'active' now.
        row = conn.execute(
            "SELECT status FROM sp_versions WHERE id=?", (v2,),
        ).fetchone()
        assert row["status"] == "active"
    finally:
        conn.close()


def test_POST_sp_activate_rejects_wrong_layer(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        v_L1 = _seed_sp_layer(conn, "L1", "v1")
        _seed_sp_layer(conn, "L2", "v1")
        status, body = handle_POST_sp_activate(
            conn, layer_name="L2",
            body={"version_id": v_L1},  # belongs to L1
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 400
        assert body["error"] == "layer_name_mismatch"
    finally:
        conn.close()


def test_POST_sp_activate_csrf_rejected(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_sp_layer(conn, "L1", "v1")
        status, body = handle_POST_sp_activate(
            conn, layer_name="L1",
            body={"version_id": v1},
            x_requested_with=None,
        )
        assert status == 403
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# POST /api/sp/<name>/archive
# ─────────────────────────────────────────────────────────────────────────


def test_POST_sp_archive_flips_status(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        v_draft = insert_version(
            conn, kind="sp", subkey="L1",
            content="draft body", status="draft", author="user",
        )
        status, body = handle_POST_sp_archive(
            conn, layer_name="L1",
            body={"version_id": v_draft},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        row = conn.execute(
            "SELECT status FROM sp_versions WHERE id=?", (v_draft,),
        ).fetchone()
        assert row["status"] == "archived"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Closed-loop integration
# ─────────────────────────────────────────────────────────────────────────


def test_full_edit_cycle_round_trips(tmp_path: Path, monkeypatch) -> None:
    """draft → promote → load_sp_layer returns new content.

    Patches prompt_builder's data-root lookup to point at tmp_path so the
    storage-aware resolver picks up our seeded DB instead of
    ~/.focusguardian.
    """
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_sp_layer(conn, "MEMORY_GUIDANCE", "remember v1")

        # Insert + promote v2 through the editor API.
        status, body = handle_POST_sp_draft(
            conn, layer_name="MEMORY_GUIDANCE",
            body={"content": "remember v2 — sharper", "note": "tighten"},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        v2 = body["version_id"]

        status, _ = handle_POST_sp_activate(
            conn, layer_name="MEMORY_GUIDANCE",
            body={"version_id": v2},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200

        # Storage path returns the new content.
        from observability.storage import get_active_version
        active = get_active_version(
            conn, kind="sp", subkey="MEMORY_GUIDANCE",
        )
        assert active is not None
        assert active["version_id"] == v2
        assert active["content"] == "remember v2 — sharper"

        # The prompt_builder.load_sp_layer round-trip — point its DB lookup
        # at our tmp_path.
        import observability.paths as obs_paths
        monkeypatch.setattr(obs_paths, "DEFAULT_DATA_ROOT", tmp_path)

        from agent import prompt_builder
        prompt_builder.invalidate_sp_layer_cache()  # ensure cold read
        resolved = prompt_builder.load_sp_layer("MEMORY_GUIDANCE")
        assert resolved == "remember v2 — sharper"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Diff
# ─────────────────────────────────────────────────────────────────────────


def test_GET_diff_sp_renders_added_removed(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        v1 = insert_version(
            conn, kind="sp", subkey="L1",
            content="line one\nline two\nline three\n",
            status="active", author="in_tree",
        )
        v2 = insert_version(
            conn, kind="sp", subkey="L1",
            content="line one\nline 2 — edited\nline three\n",
            status="draft", author="user",
        )
        html = handle_GET_diff_sp(conn, a_id=v1, b_id=v2)
        # Removed line should be present, as should the new line, AND
        # the +/- markers carried over from unified_diff.
        assert "line two" in html
        assert "line 2 — edited" in html
        assert "@@" in html
    finally:
        conn.close()


def test_GET_diff_sp_missing_version_404(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        html = handle_GET_diff_sp(conn, a_id=999, b_id=1000)
        assert "HTTP 404" in html
    finally:
        conn.close()
