"""``rollout_pct`` and ``source_filter`` input contract tests.

Covers:

* Activate handlers accept optional ``rollout_pct`` + ``source_filter``.
* Defaults: rollout_pct=100, source_filter='*'.
* Custom values land in the ``active_versions`` row.
* Validation: rollout_pct ∉ [0, 100] → 400; source_filter empty → 400.
* All four kinds (SP / Tool / Memory / Trigger) honor the contract.
* render_editor surfaces both inputs in the SP + Tool editor HTML.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from observability import (
    activate_version,
    init_storage,
    insert_version,
)
from observability import editor as editor_mod
from observability.editor import (
    CSRF_HEADER_VALUE,
    handle_GET_sp_editor,
    handle_GET_tool_editor,
    handle_POST_memory_activate,
    handle_POST_sp_activate,
    handle_POST_tool_activate,
    handle_POST_trigger_activate,
)


# ─────────────────────────────────────────────────────────────────────────
# Seed helpers
# ─────────────────────────────────────────────────────────────────────────


def _seed_sp(conn: sqlite3.Connection, layer: str, content: str) -> int:
    return insert_version(
        conn, kind="sp", subkey=layer, content=content,
        status="draft", author="user",
    )


def _seed_tool(conn: sqlite3.Connection, name: str) -> int:
    return insert_version(
        conn, kind="tool_sp", subkey=name,
        content="desc", schema_json='{"v":1}',
        status="draft", author="user",
    )


def _seed_memory(conn: sqlite3.Connection) -> int:
    return insert_version(
        conn, kind="memory_snapshot", subkey="",
        content="m", user_md_content="u", soul_md_content="s",
        status="draft", author="user",
    )


def _seed_trigger(conn: sqlite3.Connection) -> int:
    return insert_version(
        conn, kind="trigger_rule_set", subkey="",
        content="- id: x\n  source: screen\n",
        status="draft", author="user",
    )


@pytest.fixture
def yaml_disk_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "triggers.yaml"
    monkeypatch.setattr(
        editor_mod, "trigger_yaml_path_provider",
        lambda: target,
    )
    return target


def _active_versions_row(
    conn: sqlite3.Connection, *, kind: str, subkey: str,
) -> sqlite3.Row:
    """Fetch the one active_versions row for (kind, subkey, '*' source)."""
    return conn.execute(
        "SELECT * FROM active_versions WHERE kind=? AND subkey=?",
        (kind, subkey),
    ).fetchone()


# ─────────────────────────────────────────────────────────────────────────
# Default values: omit fields → rollout_pct=100, source_filter='*'
# ─────────────────────────────────────────────────────────────────────────


def test_sp_activate_defaults(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_sp(conn, "L1", "v1")
        status, body = handle_POST_sp_activate(
            conn, layer_name="L1",
            body={"version_id": vid},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        row = _active_versions_row(conn, kind="sp", subkey="L1")
        assert row is not None
        assert row["source_filter"] == "*"
        assert int(row["rollout_pct"]) == 100
    finally:
        conn.close()


def test_tool_activate_defaults(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_tool(conn, "tool_a")
        status, body = handle_POST_tool_activate(
            conn, tool_name="tool_a",
            body={"version_id": vid},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        row = _active_versions_row(conn, kind="tool_sp", subkey="tool_a")
        assert int(row["rollout_pct"]) == 100
        assert row["source_filter"] == "*"
    finally:
        conn.close()


def test_memory_activate_defaults(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_memory(conn)
        status, body = handle_POST_memory_activate(
            conn,
            body={"version_id": vid},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        row = _active_versions_row(conn, kind="memory_snapshot", subkey="")
        assert row is not None
        assert int(row["rollout_pct"]) == 100
        assert row["source_filter"] == "*"
    finally:
        conn.close()


def test_trigger_activate_defaults(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_trigger(conn)
        status, body = handle_POST_trigger_activate(
            conn,
            body={"version_id": vid},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        row = _active_versions_row(conn, kind="trigger_rule_set", subkey="")
        assert row is not None
        assert int(row["rollout_pct"]) == 100
        assert row["source_filter"] == "*"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Custom values flow through into active_versions
# ─────────────────────────────────────────────────────────────────────────


def test_sp_activate_custom_rollout_pct(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_sp(conn, "L1", "v1")
        status, body = handle_POST_sp_activate(
            conn, layer_name="L1",
            body={"version_id": vid, "rollout_pct": 50},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        assert body["rollout_pct"] == 50
        row = _active_versions_row(conn, kind="sp", subkey="L1")
        assert int(row["rollout_pct"]) == 50
    finally:
        conn.close()


def test_sp_activate_custom_source_filter(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_sp(conn, "L1", "v1")
        status, body = handle_POST_sp_activate(
            conn, layer_name="L1",
            body={"version_id": vid, "source_filter": "chat_voice"},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        assert body["source_filter"] == "chat_voice"
        row = conn.execute(
            "SELECT * FROM active_versions WHERE kind='sp' "
            "AND subkey='L1' AND source_filter=?",
            ("chat_voice",),
        ).fetchone()
        assert row is not None
    finally:
        conn.close()


def test_tool_activate_custom_both(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_tool(conn, "tool_a")
        status, body = handle_POST_tool_activate(
            conn, tool_name="tool_a",
            body={
                "version_id": vid,
                "rollout_pct": 25,
                "source_filter": "cron_dream_hourly",
            },
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        assert body["rollout_pct"] == 25
        assert body["source_filter"] == "cron_dream_hourly"
        row = conn.execute(
            "SELECT * FROM active_versions WHERE kind='tool_sp' "
            "AND subkey='tool_a' AND source_filter=?",
            ("cron_dream_hourly",),
        ).fetchone()
        assert row is not None
        assert int(row["rollout_pct"]) == 25
    finally:
        conn.close()


def test_memory_activate_custom_both(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_memory(conn)
        status, body = handle_POST_memory_activate(
            conn,
            body={
                "version_id": vid,
                "rollout_pct": 75,
                "source_filter": "chat_text",
            },
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        assert body["rollout_pct"] == 75
        assert body["source_filter"] == "chat_text"
    finally:
        conn.close()


def test_trigger_activate_custom_both(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_trigger(conn)
        status, body = handle_POST_trigger_activate(
            conn,
            body={
                "version_id": vid,
                "rollout_pct": 10,
                "source_filter": "trigger_feishu_im",
            },
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        assert body["rollout_pct"] == 10
        assert body["source_filter"] == "trigger_feishu_im"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Validation
# ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad_pct", [-1, 101, 500, "not_int", 12.5])
def test_sp_activate_rejects_invalid_rollout_pct(
    tmp_path: Path, bad_pct,
) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_sp(conn, "L1", "v1")
        status, body = handle_POST_sp_activate(
            conn, layer_name="L1",
            body={"version_id": vid, "rollout_pct": bad_pct},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 400
        assert body["error"] == "rollout_pct_must_be_0_to_100"
    finally:
        conn.close()


def test_sp_activate_rejects_empty_source_filter(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_sp(conn, "L1", "v1")
        status, body = handle_POST_sp_activate(
            conn, layer_name="L1",
            body={"version_id": vid, "source_filter": ""},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 400
        assert body["error"] == "source_filter_must_be_nonempty_string"
    finally:
        conn.close()


def test_memory_activate_rejects_invalid_rollout_pct(
    tmp_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_memory(conn)
        status, body = handle_POST_memory_activate(
            conn,
            body={"version_id": vid, "rollout_pct": 200},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 400
        assert body["error"] == "rollout_pct_must_be_0_to_100"
    finally:
        conn.close()


def test_trigger_activate_rejects_invalid_source_filter_type(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = _seed_trigger(conn)
        status, body = handle_POST_trigger_activate(
            conn,
            body={"version_id": vid, "source_filter": 123},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 400
        assert body["error"] == "source_filter_must_be_nonempty_string"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# render_editor surfaces inputs (regression guard)
# ─────────────────────────────────────────────────────────────────────────


def test_sp_editor_html_surfaces_rollout_inputs(tmp_path: Path) -> None:
    """SP editor page must expose source_filter + rollout_pct inputs."""
    conn = init_storage(tmp_path)
    try:
        activate_version(
            conn, kind="sp", subkey="L1",
            version_id=_seed_sp(conn, "L1", "v1"),
            activated_by="user",
        )
        html = handle_GET_sp_editor(conn, layer_name="L1")
        assert 'id="source_filter"' in html
        assert 'id="rollout_pct"' in html
        # Default values rendered.
        assert 'value="*"' in html
        assert 'value="100"' in html
    finally:
        conn.close()


def test_tool_editor_html_surfaces_rollout_inputs(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        vid = insert_version(
            conn, kind="tool_sp", subkey="tool_x",
            content="desc", schema_json='{"v":1}',
            status="active", author="in_tree",
        )
        activate_version(
            conn, kind="tool_sp", subkey="tool_x",
            version_id=vid, activated_by="user",
        )
        html = handle_GET_tool_editor(conn, tool_name="tool_x")
        assert 'id="source_filter"' in html
        assert 'id="rollout_pct"' in html
    finally:
        conn.close()
