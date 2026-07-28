"""Trigger editor handler contract tests.

Covers:

* GET /editor/trigger renders the yaml textarea + active blurb + history.
* POST /api/trigger/draft inserts a trigger_rule_sets row, dedupes on sha.
* POST /api/trigger/activate flips the active pointer AND writes the
  yaml content to disk atomically.
* POST /api/trigger/archive flips status.
* GET /diff/trigger renders unified yaml diff.
* CSRF: POSTs without X-Requested-With → 403.
* Atomicity: trigger activate uses tmp + os.replace (no half-written
  file visible during write).
* Editor index advertises trigger as 'live'.
* Test injection: ``trigger_yaml_path_provider`` is monkeypatched to a
  tmp_path file so we don't touch ~/.focusguardian/triggers.yaml.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from observability import (
    activate_version,
    get_active_version,
    init_storage,
    insert_version,
)
from observability import editor as editor_mod
from observability.editor import (
    CSRF_HEADER_VALUE,
    handle_GET_diff_trigger,
    handle_GET_editor_index,
    handle_GET_trigger_editor,
    handle_POST_trigger_activate,
    handle_POST_trigger_archive,
    handle_POST_trigger_draft,
)


# ─────────────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────────────


@pytest.fixture
def yaml_disk_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect the editor's trigger_yaml_path_provider to a tmp file.

    Returns the Path that activate-handlers will write to. The file
    doesn't exist on entry; tests assert it exists post-activate.
    """
    target = tmp_path / "triggers.yaml"
    monkeypatch.setattr(
        editor_mod, "trigger_yaml_path_provider",
        lambda: target,
    )
    return target


def _seed_trigger(
    conn: sqlite3.Connection,
    yaml_text: str = "- id: rule_a\n  source: screen\n",
    *,
    status: str = "active",
    author: str = "in_tree",
) -> int:
    vid = insert_version(
        conn, kind="trigger_rule_set", subkey="",
        content=yaml_text, status=status, author=author,
    )
    if status == "active":
        activate_version(
            conn, kind="trigger_rule_set", subkey="",
            version_id=vid, activated_by=author,
        )
    return vid


# ─────────────────────────────────────────────────────────────────────────
# Editor index
# ─────────────────────────────────────────────────────────────────────────


def test_editor_index_lists_trigger_as_live() -> None:
    html = handle_GET_editor_index()
    row_start = html.index('/editor/trigger')
    trigger_row = html[row_start:html.index("</tr>", row_start)]
    assert "<td>live</td>" in trigger_row


# ─────────────────────────────────────────────────────────────────────────
# GET /editor/trigger
# ─────────────────────────────────────────────────────────────────────────


def test_GET_trigger_editor_seeds_from_active(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        _seed_trigger(
            conn,
            "- id: my_rule\n"
            "  source: screen\n"
            "  surface_type: user_notify\n",
        )
        html = handle_GET_trigger_editor(conn)
        assert "my_rule" in html
        assert "user_notify" in html
        assert 'id="yaml_content"' in html
    finally:
        conn.close()


def test_GET_trigger_editor_empty_db_seeds_from_disk_if_present(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    """No DB row but on-disk triggers.yaml exists → textarea seeded from disk."""
    conn = init_storage(tmp_path)
    try:
        yaml_disk_path.write_text(
            "- id: disk_only\n  source: screen\n", encoding="utf-8",
        )
        html = handle_GET_trigger_editor(conn)
        assert "disk_only" in html
        assert "No active trigger rule set" in html
    finally:
        conn.close()


def test_GET_trigger_editor_empty_everywhere_renders_blank(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    """No DB row AND no disk file → empty textarea, no crash."""
    conn = init_storage(tmp_path)
    try:
        html = handle_GET_trigger_editor(conn)
        assert "No active trigger rule set" in html
        assert 'id="yaml_content"' in html
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# POST /api/trigger/draft
# ─────────────────────────────────────────────────────────────────────────


def test_POST_trigger_draft_inserts_new_row(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        status, body = handle_POST_trigger_draft(
            conn,
            body={
                "yaml_content": "- id: new_rule\n  source: screen\n",
                "note": "first draft",
            },
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        assert body["existing"] is False
        row = conn.execute(
            "SELECT yaml_content, status, author, note "
            "FROM trigger_rule_sets WHERE id=?",
            (body["version_id"],),
        ).fetchone()
        assert "new_rule" in row["yaml_content"]
        assert row["status"] == "draft"
        assert row["author"] == "user"
        assert row["note"] == "first draft"
    finally:
        conn.close()


def test_POST_trigger_draft_dedupes_on_sha(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_trigger(conn, "- id: x\n  source: screen\n")
        status, body = handle_POST_trigger_draft(
            conn,
            body={"yaml_content": "- id: x\n  source: screen\n"},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        assert body["existing"] is True
        assert body["version_id"] == v1
    finally:
        conn.close()


def test_POST_trigger_draft_csrf_rejected(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        status, body = handle_POST_trigger_draft(
            conn,
            body={"yaml_content": "- id: x\n  source: screen\n"},
            x_requested_with=None,
        )
        assert status == 403
        assert body["error"] == "csrf"
    finally:
        conn.close()


def test_POST_trigger_draft_validates_yaml_content_required(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        status, body = handle_POST_trigger_draft(
            conn, body={"note": "missing yaml"},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 400
        assert body["error"] == "yaml_content_required"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# POST /api/trigger/activate — DB pointer + disk write
# ─────────────────────────────────────────────────────────────────────────


def test_POST_trigger_activate_flips_pointer_and_writes_disk(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        v1 = _seed_trigger(conn, "- id: v1_only\n  source: screen\n",
                           author="in_tree")
        # Disk should still be missing pre-activate (yaml_disk_path fixture
        # never created it).
        assert not yaml_disk_path.exists()

        new_yaml = "- id: v2_promoted\n  source: screen\n"
        v2 = insert_version(
            conn, kind="trigger_rule_set", subkey="",
            content=new_yaml, status="draft", author="user",
        )
        status, body = handle_POST_trigger_activate(
            conn,
            body={"version_id": v2},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        assert body["version_id"] == v2
        assert body["yaml_written"] is True
        assert body["yaml_path"] == str(yaml_disk_path)

        # DB pointer flipped.
        active = get_active_version(
            conn, kind="trigger_rule_set", subkey="",
        )
        assert active is not None
        assert active["version_id"] == v2
        assert "v2_promoted" in active["content"]

        # Disk reflects the new yaml verbatim.
        assert yaml_disk_path.read_text(encoding="utf-8") == new_yaml

        # Status flipped to active.
        row = conn.execute(
            "SELECT status FROM trigger_rule_sets WHERE id=?", (v2,),
        ).fetchone()
        assert row["status"] == "active"
    finally:
        conn.close()


def test_POST_trigger_activate_atomic_overwrite_existing_file(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    """Pre-existing file is replaced atomically (no .tmp residue)."""
    conn = init_storage(tmp_path)
    try:
        yaml_disk_path.write_text("- id: old\n  source: screen\n",
                                  encoding="utf-8")
        v = insert_version(
            conn, kind="trigger_rule_set", subkey="",
            content="- id: brand_new\n  source: screen\n",
            status="draft", author="user",
        )
        status, body = handle_POST_trigger_activate(
            conn,
            body={"version_id": v},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200
        assert yaml_disk_path.read_text(encoding="utf-8") == (
            "- id: brand_new\n  source: screen\n"
        )
        # No leftover .tmp files in the parent dir.
        tmp_files = [
            p for p in yaml_disk_path.parent.iterdir()
            if p.suffix == ".tmp"
        ]
        assert tmp_files == []
    finally:
        conn.close()


def test_POST_trigger_activate_404_for_missing(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        status, body = handle_POST_trigger_activate(
            conn, body={"version_id": 99_999},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 404
    finally:
        conn.close()


def test_POST_trigger_activate_csrf_rejected(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        v = _seed_trigger(conn)
        status, body = handle_POST_trigger_activate(
            conn, body={"version_id": v},
            x_requested_with=None,
        )
        assert status == 403
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# POST /api/trigger/archive
# ─────────────────────────────────────────────────────────────────────────


def test_POST_trigger_archive_flips_status(
    tmp_path: Path, yaml_disk_path: Path,
) -> None:
    conn = init_storage(tmp_path)
    try:
        v = insert_version(
            conn, kind="trigger_rule_set", subkey="",
            content="- id: y\n", status="draft", author="user",
        )
        status, body = handle_POST_trigger_archive(
            conn, body={"version_id": v},
            x_requested_with=CSRF_HEADER_VALUE,
        )
        assert status == 200, body
        row = conn.execute(
            "SELECT status FROM trigger_rule_sets WHERE id=?", (v,),
        ).fetchone()
        assert row["status"] == "archived"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# GET /diff/trigger
# ─────────────────────────────────────────────────────────────────────────


def test_GET_diff_trigger_renders_yaml_diff(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        v1 = insert_version(
            conn, kind="trigger_rule_set", subkey="",
            content="- id: rule1\n  cooldown_seconds: 60\n",
            status="active", author="in_tree",
        )
        v2 = insert_version(
            conn, kind="trigger_rule_set", subkey="",
            content="- id: rule1\n  cooldown_seconds: 120\n",
            status="draft", author="user",
        )
        html = handle_GET_diff_trigger(conn, a_id=v1, b_id=v2)
        assert "cooldown_seconds: 60" in html
        assert "cooldown_seconds: 120" in html
        assert "@@" in html
    finally:
        conn.close()


def test_GET_diff_trigger_missing_version_404(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        html = handle_GET_diff_trigger(conn, a_id=999, b_id=1000)
        assert "HTTP 404" in html
    finally:
        conn.close()
