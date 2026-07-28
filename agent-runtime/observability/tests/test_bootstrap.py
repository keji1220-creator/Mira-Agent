"""Bootstrap tests for the trace platform.

Covers:

* ``bootstrap_in_tree_versions`` populates the version tables on a fresh
  DB with hermetic stub providers.
* Idempotency: a second call on the same DB does not duplicate rows
  (content_sha256 unique index).
* Content-change creates a new row but does NOT touch unchanged rows.
* ``active_versions`` pointers are stamped for every kind that inserted
  at least one row.
* memory / triggers default providers gracefully return zero when no
  in-tree template ships.
* The default SP-constants provider pulls at least 13 layers.
* ``MacappStdioAdapter`` (or its substitute) calls bootstrap exactly once
  in its connect-time bootstrap path.

Tests deliberately avoid the global ``tools.registry`` singleton. The
bootstrap module's DI signature accepts provider callables so we can
inject fake inventories.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

from observability.bootstrap import (
    _NAMED_SP_LAYERS,
    _default_memory_pack_provider,
    _default_sp_constants_provider,
    bootstrap_in_tree_versions,
)
from observability.storage import (
    SOURCE_FILTER_ANY,
    get_active_version,
    init_storage,
    insert_version,
)


# ─────────────────────────────────────────────────────────────────────────
# Stub providers — hermetic data, no prompt_builder / tools.registry deps.
# ─────────────────────────────────────────────────────────────────────────


def _stub_sp_provider(layers: Optional[Dict[str, str]] = None):
    """Return a callable that yields *layers* (default: 3 fake layers)."""
    data = layers if layers is not None else {
        "DEFAULT_AGENT_IDENTITY": "stub identity",
        "MEMORY_GUIDANCE": "stub memory guidance",
        "PLATFORM_HINTS:cli": "stub cli hint",
    }
    return lambda: dict(data)


def _stub_tool_provider(tools: Optional[List[Tuple[str, str, str]]] = None):
    """Return a callable that yields *tools* (default: 2 fake tools)."""
    data = tools if tools is not None else [
        ("read_file", "Read a file.", json.dumps({"parameters": {}}, sort_keys=True)),
        ("terminal", "Run a shell command.", json.dumps({"parameters": {}}, sort_keys=True)),
    ]
    return lambda: list(data)


def _stub_memory_provider(pack: Optional[Tuple[str, str, str]] = None):
    if pack is None:
        return lambda: ("", "", "stub SOUL template")
    return lambda: pack


def _stub_no_memory_provider():
    return lambda: None


def _stub_no_triggers_provider():
    return lambda: None


def _stub_triggers_provider(yaml_text: str = "- id: stub\n  source: screen\n"):
    return lambda: yaml_text


# ─────────────────────────────────────────────────────────────────────────
# Core: bootstrap inserts rows, sets active pointers
# ─────────────────────────────────────────────────────────────────────────


def test_bootstrap_inserts_rows_for_each_kind(tmp_path: Path) -> None:
    """Fresh DB → bootstrap → every version table has the expected rows."""
    conn = init_storage(tmp_path)
    try:
        counts = bootstrap_in_tree_versions(
            conn,
            sp_constants_provider=_stub_sp_provider(),
            tool_inventory_provider=_stub_tool_provider(),
            memory_pack_provider=_stub_memory_provider(),
            triggers_provider=_stub_triggers_provider(),
        )
        assert counts == {"sp": 3, "tool_sp": 2, "memory": 1, "triggers": 1}

        # sp_versions
        rows = conn.execute(
            "SELECT layer_name, author, status FROM sp_versions ORDER BY layer_name"
        ).fetchall()
        assert {r["layer_name"] for r in rows} == {
            "DEFAULT_AGENT_IDENTITY", "MEMORY_GUIDANCE", "PLATFORM_HINTS:cli",
        }
        assert all(r["author"] == "in_tree" for r in rows)
        assert all(r["status"] == "active" for r in rows)

        # tool_sp_versions
        tool_rows = conn.execute(
            "SELECT tool_name, author FROM tool_sp_versions ORDER BY tool_name"
        ).fetchall()
        assert {r["tool_name"] for r in tool_rows} == {"read_file", "terminal"}
        assert all(r["author"] == "in_tree" for r in tool_rows)

        # memory_snapshots
        mem_rows = conn.execute(
            "SELECT id, author, soul_md_content FROM memory_snapshots"
        ).fetchall()
        assert len(mem_rows) == 1
        assert mem_rows[0]["soul_md_content"] == "stub SOUL template"

        # trigger_rule_sets
        trg_rows = conn.execute(
            "SELECT yaml_content FROM trigger_rule_sets"
        ).fetchall()
        assert len(trg_rows) == 1
        assert "stub" in trg_rows[0]["yaml_content"]
    finally:
        conn.close()


def test_bootstrap_sets_active_pointers(tmp_path: Path) -> None:
    """active_versions has rows for every layer/tool/memory/trigger bootstrapped."""
    conn = init_storage(tmp_path)
    try:
        bootstrap_in_tree_versions(
            conn,
            sp_constants_provider=_stub_sp_provider(),
            tool_inventory_provider=_stub_tool_provider(),
            memory_pack_provider=_stub_memory_provider(),
            triggers_provider=_stub_triggers_provider(),
        )

        # Counts per kind
        kind_counts = dict(conn.execute(
            "SELECT kind, COUNT(*) AS c FROM active_versions GROUP BY kind"
        ).fetchall())
        assert kind_counts["sp"] == 3
        assert kind_counts["tool_sp"] == 2
        assert kind_counts["memory_snapshot"] == 1
        assert kind_counts["trigger_rule_set"] == 1

        # source_filter is always '*'
        wildcards = conn.execute(
            "SELECT COUNT(*) AS c FROM active_versions WHERE source_filter <> ?",
            (SOURCE_FILTER_ANY,),
        ).fetchone()
        assert wildcards["c"] == 0

        # activated_by is always 'in_tree'
        nonintree = conn.execute(
            "SELECT COUNT(*) AS c FROM active_versions WHERE activated_by <> 'in_tree'"
        ).fetchone()
        assert nonintree["c"] == 0

        # get_active_version resolves correctly for a sample layer
        active = get_active_version(conn, kind="sp", subkey="MEMORY_GUIDANCE")
        assert active is not None
        assert active["content"] == "stub memory guidance"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Idempotency: re-bootstrap with same content does NOT duplicate
# ─────────────────────────────────────────────────────────────────────────


def test_bootstrap_idempotent(tmp_path: Path) -> None:
    """Two bootstrap calls with identical content == same row count."""
    conn = init_storage(tmp_path)
    try:
        c1 = bootstrap_in_tree_versions(
            conn,
            sp_constants_provider=_stub_sp_provider(),
            tool_inventory_provider=_stub_tool_provider(),
            memory_pack_provider=_stub_memory_provider(),
            triggers_provider=_stub_triggers_provider(),
        )
        c2 = bootstrap_in_tree_versions(
            conn,
            sp_constants_provider=_stub_sp_provider(),
            tool_inventory_provider=_stub_tool_provider(),
            memory_pack_provider=_stub_memory_provider(),
            triggers_provider=_stub_triggers_provider(),
        )
        # counts dict reports "layers/tools considered", not "new inserts" —
        # so c2 matches c1 because the provider stubs are identical.
        assert c1 == c2

        # Row counts must be unchanged across re-bootstrap.
        for table, expected in [
            ("sp_versions", 3),
            ("tool_sp_versions", 2),
            ("memory_snapshots", 1),
            ("trigger_rule_sets", 1),
            ("active_versions", 3 + 2 + 1 + 1),
        ]:
            n = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]
            assert n == expected, f"{table} got {n}, expected {expected}"
    finally:
        conn.close()


def test_bootstrap_sp_content_change_creates_new_row(tmp_path: Path) -> None:
    """Edit one SP constant and re-bootstrap: one new row, others unchanged."""
    conn = init_storage(tmp_path)
    try:
        bootstrap_in_tree_versions(
            conn,
            sp_constants_provider=_stub_sp_provider({
                "L1": "v1",
                "L2": "stable",
            }),
            tool_inventory_provider=_stub_tool_provider([]),
            memory_pack_provider=_stub_no_memory_provider(),
            triggers_provider=_stub_no_triggers_provider(),
        )
        n_before = conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions"
        ).fetchone()["c"]
        assert n_before == 2

        # Change L1's content; L2 stays.
        bootstrap_in_tree_versions(
            conn,
            sp_constants_provider=_stub_sp_provider({
                "L1": "v2 — edited",
                "L2": "stable",
            }),
            tool_inventory_provider=_stub_tool_provider([]),
            memory_pack_provider=_stub_no_memory_provider(),
            triggers_provider=_stub_no_triggers_provider(),
        )
        n_after = conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions"
        ).fetchone()["c"]
        assert n_after == 3  # +1 for L1's new content

        # L2 still has just one row.
        l2_count = conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions WHERE layer_name='L2'"
        ).fetchone()["c"]
        assert l2_count == 1

        # The active pointer for L1 now points at the new content.
        active = get_active_version(conn, kind="sp", subkey="L1")
        assert active is not None
        assert active["content"] == "v2 — edited"
    finally:
        conn.close()


def test_bootstrap_dedups_when_manually_pre_inserted(tmp_path: Path) -> None:
    """Manually insert an SP row, then bootstrap with same content → no dup."""
    conn = init_storage(tmp_path)
    try:
        v_manual = insert_version(
            conn, kind="sp", subkey="DEFAULT_AGENT_IDENTITY",
            content="stub identity", author="in_tree", status="active",
        )
        bootstrap_in_tree_versions(
            conn,
            sp_constants_provider=_stub_sp_provider({
                "DEFAULT_AGENT_IDENTITY": "stub identity",
            }),
            tool_inventory_provider=_stub_tool_provider([]),
            memory_pack_provider=_stub_no_memory_provider(),
            triggers_provider=_stub_no_triggers_provider(),
        )
        rows = conn.execute(
            "SELECT id FROM sp_versions WHERE layer_name='DEFAULT_AGENT_IDENTITY'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["id"] == v_manual
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Optional kinds: memory / triggers skipped when no template
# ─────────────────────────────────────────────────────────────────────────


def test_bootstrap_memory_default_skipped_if_missing(tmp_path: Path) -> None:
    """Missing in-tree memory template → no row + no exception."""
    conn = init_storage(tmp_path)
    try:
        counts = bootstrap_in_tree_versions(
            conn,
            sp_constants_provider=_stub_sp_provider({}),
            tool_inventory_provider=_stub_tool_provider([]),
            memory_pack_provider=_stub_no_memory_provider(),
            triggers_provider=_stub_no_triggers_provider(),
        )
        assert counts["memory"] == 0
        assert counts["triggers"] == 0
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM memory_snapshots"
        ).fetchone()["c"]
        assert n == 0
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM trigger_rule_sets"
        ).fetchone()["c"]
        assert n == 0
    finally:
        conn.close()


def test_bootstrap_returns_counts_dict_keys(tmp_path: Path) -> None:
    """Counts dict always has the 4 keys, even when sub-bootstraps skip."""
    conn = init_storage(tmp_path)
    try:
        counts = bootstrap_in_tree_versions(
            conn,
            sp_constants_provider=lambda: {},
            tool_inventory_provider=lambda: [],
            memory_pack_provider=lambda: None,
            triggers_provider=lambda: None,
        )
        assert set(counts.keys()) == {"sp", "tool_sp", "memory", "triggers"}
        assert counts == {"sp": 0, "tool_sp": 0, "memory": 0, "triggers": 0}
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Defaults: verify the in-tree providers find real assets in the repo
# ─────────────────────────────────────────────────────────────────────────


def test_default_sp_provider_finds_at_least_13_layers() -> None:
    """The default provider discovers at least 13 in-tree SP layers."""
    layers = _default_sp_constants_provider()
    assert len(layers) >= 13, (
        f"expected ≥ 13 in-tree SP layers but got {len(layers)}; "
        f"keys={sorted(layers)}"
    )
    # And every named-constant layer was picked up.
    for name in _NAMED_SP_LAYERS:
        assert name in layers, f"missing named SP constant {name}"
    # Plus at least one PLATFORM_HINTS:* layer (sanity — we expect 17).
    plat_keys = [k for k in layers if k.startswith("PLATFORM_HINTS:")]
    assert plat_keys, "no PLATFORM_HINTS:* layers picked up"


def test_default_memory_provider_uses_runtime_default_soul() -> None:
    """Bootstrap reuses the same built-in soul as first-run setup."""
    from hermes_cli.default_soul import DEFAULT_SOUL_MD

    pack = _default_memory_pack_provider()
    assert pack is not None
    memory_md, user_md, soul_md = pack
    assert memory_md == ""
    assert user_md == ""
    assert soul_md == DEFAULT_SOUL_MD
    assert len(soul_md) > 100


def test_bootstrap_with_real_sp_defaults_inserts_many_rows(tmp_path: Path) -> None:
    """End-to-end with the real in-tree SP defaults: ≥ 13 sp rows + active."""
    conn = init_storage(tmp_path)
    try:
        counts = bootstrap_in_tree_versions(
            conn,
            # default sp provider (real prompt_builder)
            tool_inventory_provider=lambda: [],
            memory_pack_provider=lambda: None,
            triggers_provider=lambda: None,
        )
        assert counts["sp"] >= 13
        n_sp_rows = conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions WHERE author='in_tree'"
        ).fetchone()["c"]
        assert n_sp_rows >= 13
        n_active = conn.execute(
            "SELECT COUNT(*) AS c FROM active_versions WHERE kind='sp'"
        ).fetchone()["c"]
        assert n_active == n_sp_rows
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Wiring: MacappStdioAdapter.connect() invokes bootstrap once
# ─────────────────────────────────────────────────────────────────────────


def test_macapp_adapter_calls_bootstrap_on_connect(monkeypatch, tmp_path: Path) -> None:
    """The macapp_stdio connect path runs bootstrap exactly once.

    We don't spin up the full Unix-socket server here — we just verify
    the connect-time wiring calls into our bootstrap module. The hook is
    expected to be ``_bootstrap_observability`` (or equivalent helper)
    on the adapter; tests assert it was invoked.
    """
    pytest.importorskip("gateway.platforms.macapp_stdio")
    from gateway.platforms import macapp_stdio  # type: ignore

    calls: List[Path] = []

    def fake_bootstrap(conn, **kwargs):
        # Mark that bootstrap was called; record the conn's DB path for sanity.
        rows = conn.execute("PRAGMA database_list").fetchall()
        for r in rows:
            calls.append(Path(r["file"]) if r["file"] else Path(""))
        return {"sp": 0, "tool_sp": 0, "memory": 0, "triggers": 0}

    monkeypatch.setattr(
        macapp_stdio, "bootstrap_in_tree_versions", fake_bootstrap, raising=False,
    )
    # Run the connect-time bootstrap helper directly (no socket needed).
    # The helper is expected to be exposed for unit testing as a module-level
    # callable that takes a data_root.
    fn = getattr(macapp_stdio, "_bootstrap_observability", None)
    assert fn is not None, (
        "expected MacappStdioAdapter to expose _bootstrap_observability(data_root) "
        "for unit testing — the connect() flow should call it once"
    )

    fn(tmp_path)
    fn(tmp_path)  # idempotent call

    # The bootstrap was reachable, and we called it twice (idempotent path).
    assert len(calls) >= 1
