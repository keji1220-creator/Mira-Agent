"""Tool editor handler tests.

Mirrors test_editor_sp.py for the tool description editor:

* GET /editor/tool lists all tools with active version metadata.
* GET /editor/tool/<name> renders editor with description + readonly
  schema_json area.
* POST /api/tool/<name>/draft inserts a draft row, dedupes on identical
  composite sha (description + schema_json).
* POST /api/tool/<name>/activate flips the active pointer.
* POST /api/tool/<name>/archive flips status.
* CSRF: POST without X-Requested-With → 403.
* Schema inheritance: when no schema_json in POST body and an active row
  exists, the new draft reuses the active version's schema.
* Schema-required guard: when no active version AND no schema_json in
  body → 400.
* Diff: /diff/tool/<a>..<b> renders unified diff of descriptions.
* Closed loop: edit + promote + ``load_tool_description`` returns new
  description.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from observability import (
    activate_version,
    get_active_version,
    init_storage,
    insert_version,
)
from observability.editor import (
    CSRF_HEADER_VALUE,
    handle_GET_diff_tool,
    handle_GET_tool_editor,
    handle_GET_tool_list,
    handle_POST_tool_activate,
    handle_POST_tool_archive,
    handle_POST_tool_draft,
)


def _seed_tool(
    conn: sqlite3.Connection,
    tool: str,
    description: str,
    schema_json: str = '{"parameters": {}}',
    *,
    status: str = "active",
    author: str = "in_tree",
) -> int:
    vid = insert_version(
        conn, kind="tool_sp", subkey=tool,
        content=description, schema_json=schema_json,
        status=status, author=author,
    )
    if status == "active":
        activate_version(
            conn, kind="tool_sp", subkey=tool, version_id=vid,
            activated_by=author,
        )
    return vid


# ─────────────────────────────────────────────────────────────────────────
# GET pages
# ─────────────────────────────────────────────────────────────────────────


def test_GET_tool_list_renders_tools(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        _seed_tool(conn, "read_file", "Read a file.")
        _seed_tool(conn, "terminal", "Run a shell command.")
        html = handle_GET_tool_list(conn)
        assert "read_file" in html
        assert "terminal" in html
        assert "/editor/tool/read_file" in html
    finally:
        conn.close()


def test_GET_tool_editor_seeds_description(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        _seed_tool(
            conn, "read_file",
            "Read a file from disk and return its content.",
            '{"name": "read_file", "parameters": {"path": "string"}}',
        )
        html = handle_GET_tool_editor(conn, tool_name="read_file")
        assert "Read a file from disk" in html
        # readonly schema area
        assert "read_file" in html
        # textarea includes the description
        assert "Description" in html
    finally:
        conn.close()


def test_GET_tool_editor_missing_tool(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        html = handle_GET_tool_editor(conn, tool_name="missing")
        assert "No active version" in html
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# POST /api/tool/<name>/draft
# ─────────────────────────────────────────────────────────────────────────


def test_POST_tool_draft_inherits_active_schema(tmp_path: Path) -> None:
    """No schema_json in body + active version exists → inherits its schema."""
    conn = init_storage(tmp_path)
    try:
        active_schema = '{"name": "read_file", "parameters": {"path": "string"}}'
        v1 = _seed_tool(conn, "read_file", "v1 desc", active_schema)
        status, body = handle_POST_tool_draft(
            conn, tool_name="read_file",
            body={"content": "v2 desc — clarified",
                  "note": "explain when to use"},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        v2 = body["version_id"]
        row = conn.execute(
            "SELECT description, schema_json, status FROM tool_sp_versions WHERE id=?",
            (v2,),
        ).fetchone()
        assert row["description"] == "v2 desc — clarified"
        assert row["schema_json"] == active_schema
        assert row["status"] == "draft"
    finally:
        conn.close()


def test_POST_tool_draft_requires_schema_when_no_active(tmp_path: Path) -> None:
    """No active version + no schema_json in body → 400."""
    conn = init_storage(tmp_path)
    try:
        status, body = handle_POST_tool_draft(
            conn, tool_name="brand_new",
            body={"content": "first description", "note": ""},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 400
        assert body["error"] == "schema_json_required"
    finally:
        conn.close()


def test_POST_tool_draft_explicit_schema_creates_new_row(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_tool(conn, "tool_x", "v1 desc")
        new_schema = '{"name": "tool_x", "parameters": {"new_arg": "string"}}'
        status, body = handle_POST_tool_draft(
            conn, tool_name="tool_x",
            body={
                "content": "v1 desc",   # same desc
                "schema_json": new_schema,
                "note": "added new_arg",
            },
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        v2 = body["version_id"]
        assert v2 != v1
        row = conn.execute(
            "SELECT schema_json FROM tool_sp_versions WHERE id=?", (v2,),
        ).fetchone()
        assert row["schema_json"] == new_schema
    finally:
        conn.close()


def test_POST_tool_draft_dedup_on_composite_sha(tmp_path: Path) -> None:
    """Same desc AND same schema → existing=True, no new row."""
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_tool(conn, "tool_y", "desc1", '{"v": 1}')
        status, body = handle_POST_tool_draft(
            conn, tool_name="tool_y",
            body={"content": "desc1", "schema_json": '{"v": 1}', "note": "no-op"},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        assert body["existing"] is True
        assert body["version_id"] == v1
    finally:
        conn.close()


def test_POST_tool_draft_csrf_rejected(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        _seed_tool(conn, "tool_z", "desc")
        status, body = handle_POST_tool_draft(
            conn, tool_name="tool_z",
            body={"content": "new"},
            x_requested_with=None,
        )
        assert status == 403
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# POST /api/tool/<name>/activate
# ─────────────────────────────────────────────────────────────────────────


def test_POST_tool_activate_flips_pointer(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_tool(conn, "tool_a", "v1 desc")
        v2 = insert_version(
            conn, kind="tool_sp", subkey="tool_a",
            content="v2 desc", schema_json='{"parameters":{}}',
            status="draft", author="user",
        )
        status, body = handle_POST_tool_activate(
            conn, tool_name="tool_a",
            body={"version_id": v2},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        active = get_active_version(conn, kind="tool_sp", subkey="tool_a")
        assert active is not None
        assert active["version_id"] == v2
        assert active["content"] == "v2 desc"

        row = conn.execute(
            "SELECT status FROM tool_sp_versions WHERE id=?", (v2,),
        ).fetchone()
        assert row["status"] == "active"
    finally:
        conn.close()


def test_POST_tool_activate_rejects_wrong_tool(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        v_a = _seed_tool(conn, "tool_a", "x")
        v_b = _seed_tool(conn, "tool_b", "y")
        status, body = handle_POST_tool_activate(
            conn, tool_name="tool_b",
            body={"version_id": v_a},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 400
        assert body["error"] == "tool_name_mismatch"
    finally:
        conn.close()


def test_POST_tool_archive(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = insert_version(
            conn, kind="tool_sp", subkey="tool_q",
            content="desc", schema_json='{"a":1}',
            status="draft", author="user",
        )
        status, body = handle_POST_tool_archive(
            conn, tool_name="tool_q",
            body={"version_id": vid},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        row = conn.execute(
            "SELECT status FROM tool_sp_versions WHERE id=?", (vid,),
        ).fetchone()
        assert row["status"] == "archived"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Closed-loop integration
# ─────────────────────────────────────────────────────────────────────────


def test_full_edit_cycle_round_trips(tmp_path: Path, monkeypatch) -> None:
    """draft → promote → load_tool_description returns new desc."""
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_tool(conn, "my_tool", "v1 desc", '{"v":1}')

        status, body = handle_POST_tool_draft(
            conn, tool_name="my_tool",
            body={"content": "v2 desc improved",
                  "schema_json": '{"v":1}',
                  "note": "clarify usage"},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        v2 = body["version_id"]

        status, _ = handle_POST_tool_activate(
            conn, tool_name="my_tool",
            body={"version_id": v2},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200

        # storage path
        active = get_active_version(conn, kind="tool_sp", subkey="my_tool")
        assert active is not None
        assert active["content"] == "v2 desc improved"

        # registry.load_tool_description round-trip — point at tmp_path.
        import observability.paths as obs_paths
        monkeypatch.setattr(obs_paths, "DEFAULT_DATA_ROOT", tmp_path)
        from tools import registry as tool_registry
        tool_registry.invalidate_tool_description_cache()
        resolved = tool_registry.load_tool_description("my_tool")
        assert resolved == "v2 desc improved"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Diff
# ─────────────────────────────────────────────────────────────────────────


def test_GET_diff_tool_renders(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        v1 = insert_version(
            conn, kind="tool_sp", subkey="t",
            content="Original description.\nLine 2.\n",
            schema_json='{"v":1}',
            status="active", author="in_tree",
        )
        v2 = insert_version(
            conn, kind="tool_sp", subkey="t",
            content="Original description.\nUpdated line 2.\n",
            schema_json='{"v":1}',
            status="draft", author="user",
        )
        html = handle_GET_diff_tool(conn, a_id=v1, b_id=v2)
        assert "Line 2." in html
        assert "Updated line 2." in html
        assert "@@" in html
    finally:
        conn.close()
