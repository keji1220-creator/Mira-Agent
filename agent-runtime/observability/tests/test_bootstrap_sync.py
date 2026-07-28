"""Tests for the editor-facing bootstrap_sync wrappers.

Covers:

* sync_in_tree_constants_to_sp_versions inserts rows on first call.
* Same call is idempotent on second invocation (sha-dedup) — no new
  rows, same count returned.
* Changing one constant produces +1 sp_versions row, leaves others
  alone, flips active pointer to new id.
* sync_in_tree_tool_descriptions_to_tool_sp_versions inserts tool rows.
* Empty providers return 0 without errors.
* active_versions stamp uses 'in_tree' for activated_by and '*' for
  source_filter — establishing the cluster-wide default.
* Version_change_hook subscribers are NOT fired by the sync path —
  only by promote_sp / promote_tool_sp from the editor.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from observability import (
    SOURCE_FILTER_ANY,
    activate_version,
    get_active_version,
    init_storage,
    sync_in_tree_constants_to_sp_versions,
    sync_in_tree_tool_descriptions_to_tool_sp_versions,
)
from observability import version_change_hook


# ─────────────────────────────────────────────────────────────────────────
# Stub providers
# ─────────────────────────────────────────────────────────────────────────


def _stub_sp_provider(layers: Dict[str, str]):
    return lambda: dict(layers)


def _stub_tool_provider(tools: List[Tuple[str, str, str]]):
    return lambda: list(tools)


# ─────────────────────────────────────────────────────────────────────────
# SP sync
# ─────────────────────────────────────────────────────────────────────────


def test_sync_sp_inserts_rows(tmp_path: Path) -> None:
    """First call inserts a row + active pointer per layer."""
    conn = init_storage(tmp_path)
    try:
        layers = {
            "DEFAULT_AGENT_IDENTITY": "you are an agent",
            "MEMORY_GUIDANCE": "remember stable facts",
            "PLATFORM_HINTS:cli": "you are in a terminal",
        }
        count = sync_in_tree_constants_to_sp_versions(
            conn, sp_constants_provider=_stub_sp_provider(layers),
        )
        assert count == 3
        rows = conn.execute(
            "SELECT layer_name, author, status FROM sp_versions"
        ).fetchall()
        assert len(rows) == 3
        assert all(r["author"] == "in_tree" for r in rows)
        assert all(r["status"] == "active" for r in rows)

        # active_versions populated
        ptrs = conn.execute(
            "SELECT kind, subkey, source_filter, activated_by "
            "FROM active_versions WHERE kind='sp'"
        ).fetchall()
        assert len(ptrs) == 3
        assert all(p["source_filter"] == SOURCE_FILTER_ANY for p in ptrs)
        assert all(p["activated_by"] == "in_tree" for p in ptrs)
    finally:
        conn.close()


def test_sync_sp_idempotent_on_second_call(tmp_path: Path) -> None:
    """Same layers → no new rows on re-sync."""
    conn = init_storage(tmp_path)
    try:
        layers = {"L1": "v1", "L2": "stable"}
        c1 = sync_in_tree_constants_to_sp_versions(
            conn, sp_constants_provider=_stub_sp_provider(layers),
        )
        n_before = conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions"
        ).fetchone()["c"]

        c2 = sync_in_tree_constants_to_sp_versions(
            conn, sp_constants_provider=_stub_sp_provider(layers),
        )
        n_after = conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions"
        ).fetchone()["c"]

        assert c1 == c2 == 2
        assert n_before == n_after == 2
    finally:
        conn.close()


def test_sync_sp_content_change_creates_new_row(tmp_path: Path) -> None:
    """Edited constant → +1 row, active pointer follows."""
    conn = init_storage(tmp_path)
    try:
        sync_in_tree_constants_to_sp_versions(
            conn, sp_constants_provider=_stub_sp_provider({
                "L1": "v1",
                "L2": "stable",
            }),
        )
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions"
        ).fetchone()["c"] == 2

        sync_in_tree_constants_to_sp_versions(
            conn, sp_constants_provider=_stub_sp_provider({
                "L1": "v2 — edited",
                "L2": "stable",
            }),
        )
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions"
        ).fetchone()["c"] == 3
        # L2 untouched
        l2 = conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions WHERE layer_name='L2'"
        ).fetchone()["c"]
        assert l2 == 1
        # L1 active pointer now points to new content
        active = get_active_version(conn, kind="sp", subkey="L1")
        assert active is not None
        assert active["content"] == "v2 — edited"
    finally:
        conn.close()


def test_sync_sp_empty_provider_returns_zero(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        count = sync_in_tree_constants_to_sp_versions(
            conn, sp_constants_provider=lambda: {},
        )
        assert count == 0
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions"
        ).fetchone()["c"] == 0
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Tool SP sync
# ─────────────────────────────────────────────────────────────────────────


def test_sync_tool_inserts_rows(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        tools = [
            ("read_file", "Read a file.", json.dumps({"v": 1}, sort_keys=True)),
            ("terminal", "Run a shell command.", json.dumps({"v": 1}, sort_keys=True)),
        ]
        count = sync_in_tree_tool_descriptions_to_tool_sp_versions(
            conn, tool_inventory_provider=_stub_tool_provider(tools),
        )
        assert count == 2

        rows = conn.execute(
            "SELECT tool_name, status, author FROM tool_sp_versions"
        ).fetchall()
        assert len(rows) == 2
        assert all(r["author"] == "in_tree" for r in rows)
        assert all(r["status"] == "active" for r in rows)

        ptrs = conn.execute(
            "SELECT kind, subkey, source_filter, activated_by "
            "FROM active_versions WHERE kind='tool_sp'"
        ).fetchall()
        assert len(ptrs) == 2
        assert all(p["source_filter"] == SOURCE_FILTER_ANY for p in ptrs)
    finally:
        conn.close()


def test_sync_tool_idempotent(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        tools = [
            ("read_file", "Read a file.", json.dumps({"v": 1}, sort_keys=True)),
        ]
        c1 = sync_in_tree_tool_descriptions_to_tool_sp_versions(
            conn, tool_inventory_provider=_stub_tool_provider(tools),
        )
        n_before = conn.execute(
            "SELECT COUNT(*) AS c FROM tool_sp_versions"
        ).fetchone()["c"]
        c2 = sync_in_tree_tool_descriptions_to_tool_sp_versions(
            conn, tool_inventory_provider=_stub_tool_provider(tools),
        )
        n_after = conn.execute(
            "SELECT COUNT(*) AS c FROM tool_sp_versions"
        ).fetchone()["c"]
        assert c1 == c2 == 1
        assert n_before == n_after == 1
    finally:
        conn.close()


def test_sync_tool_description_change_creates_new_row(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        schema = json.dumps({"v": 1}, sort_keys=True)
        sync_in_tree_tool_descriptions_to_tool_sp_versions(
            conn, tool_inventory_provider=_stub_tool_provider([
                ("read_file", "Read a file.", schema),
            ]),
        )
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM tool_sp_versions"
        ).fetchone()["c"] == 1

        # Edit description, keep schema
        sync_in_tree_tool_descriptions_to_tool_sp_versions(
            conn, tool_inventory_provider=_stub_tool_provider([
                ("read_file", "Read a file from disk and return content.", schema),
            ]),
        )
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM tool_sp_versions"
        ).fetchone()["c"] == 2
        active = get_active_version(conn, kind="tool_sp", subkey="read_file")
        assert active is not None
        assert "from disk" in active["content"]
    finally:
        conn.close()


def test_sync_tool_empty_provider_returns_zero(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        count = sync_in_tree_tool_descriptions_to_tool_sp_versions(
            conn, tool_inventory_provider=lambda: [],
        )
        assert count == 0
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Version change hook NOT fired by sync (only by user-driven promote)
# ─────────────────────────────────────────────────────────────────────────


def test_sync_does_not_fire_version_change_hook(tmp_path: Path) -> None:
    """Bootstrap sync must not invoke subscribers — they only care about
    user-initiated edits via the editor, not in-tree imports."""
    conn = init_storage(tmp_path)
    fired: List = []

    def _capture(event):
        fired.append(event)

    version_change_hook.clear_subscribers()
    version_change_hook.subscribe(_capture)
    try:
        sync_in_tree_constants_to_sp_versions(
            conn, sp_constants_provider=_stub_sp_provider({"L1": "v1"}),
        )
        sync_in_tree_tool_descriptions_to_tool_sp_versions(
            conn, tool_inventory_provider=_stub_tool_provider([
                ("t", "desc", '{"v":1}'),
            ]),
        )
        assert fired == [], (
            "sync should NOT fire version_change_hook (subscribers only "
            "care about live edits)"
        )
    finally:
        version_change_hook.unsubscribe(_capture)
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Sanity: real in-tree providers also work (production smoke)
# ─────────────────────────────────────────────────────────────────────────


def test_sync_sp_uses_real_provider_when_unset(tmp_path: Path) -> None:
    """Default provider walks agent.prompt_builder; must find at least
    the named SP layers + PLATFORM_HINTS entries.

    The provider must return at least 13 rows from in-tree."""
    conn = init_storage(tmp_path)
    try:
        # Use the production default provider (no override).
        count = sync_in_tree_constants_to_sp_versions(conn)
        # The named SP layers and platform hints yield at least 13 rows.
        assert count >= 13, f"expected ≥13 SP layers, got {count}"
        # Real in-tree rows present
        rows = conn.execute(
            "SELECT layer_name FROM sp_versions WHERE author='in_tree'"
        ).fetchall()
        names = {r["layer_name"] for r in rows}
        assert "DEFAULT_AGENT_IDENTITY" in names
        assert "MEMORY_GUIDANCE" in names
        # At least one platform hint
        assert any(n.startswith("PLATFORM_HINTS:") for n in names)
    finally:
        conn.close()
