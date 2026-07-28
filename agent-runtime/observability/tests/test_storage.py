"""Storage primitive tests for the trace platform.

Covers:

* Version inserts for all 4 kinds (sp / tool_sp / memory_snapshot /
  trigger_rule_set), with the per-kind composite hash semantics.
* Idempotency on identical content (re-import returns same id).
* Active-pointer resolution: exact source match preferred over wildcard.
* Active-pointer resolution: returns None when nothing is wired.
* Reject invalid kinds / statuses / rollout_pct / empty source.
* trace_sessions start + end + tool-versions roundtrip.
* trace_events_meta insert + ordered readback.
* notification_events insert + readback.
* Persistence: close + reopen returns same data.
* Concurrent writes from multiple threads do not corrupt data.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from observability import paths as obs_paths
from observability.storage import (
    SOURCE_FILTER_ANY,
    activate_version,
    get_active_version,
    init_storage,
    insert_version,
    record_event_meta,
    record_trace_session,
    record_trace_session_tool_versions,
    update_trace_session_end,
)


# ─────────────────────────────────────────────────────────────────────────
# version inserts: sp
# ─────────────────────────────────────────────────────────────────────────


def test_insert_sp_version_basic(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        vid = insert_version(
            conn, kind="sp", subkey="DEFAULT_AGENT_IDENTITY",
            content="You are an agent.", author="in_tree", status="active",
        )
        assert vid >= 1
        row = conn.execute(
            "SELECT layer_name, content, content_sha256, author, status "
            "FROM sp_versions WHERE id=?", (vid,)
        ).fetchone()
        assert row["layer_name"] == "DEFAULT_AGENT_IDENTITY"
        assert row["content"] == "You are an agent."
        assert row["author"] == "in_tree"
        assert row["status"] == "active"
        # sha256 hex is 64 chars
        assert len(row["content_sha256"]) == 64
    finally:
        conn.close()


def test_insert_sp_version_idempotent_on_same_content(tmp_path: Path):
    """Re-inserting the same (layer, content) returns the existing id."""
    conn = init_storage(tmp_path)
    try:
        v1 = insert_version(conn, kind="sp", subkey="L1", content="abc")
        v2 = insert_version(conn, kind="sp", subkey="L1", content="abc")
        assert v1 == v2
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM sp_versions WHERE layer_name='L1'"
        ).fetchone()
        assert count["c"] == 1
    finally:
        conn.close()


def test_insert_sp_version_distinct_layers_same_content(tmp_path: Path):
    """Same content under two different layer_names = two rows."""
    conn = init_storage(tmp_path)
    try:
        v1 = insert_version(conn, kind="sp", subkey="L1", content="abc")
        v2 = insert_version(conn, kind="sp", subkey="L2", content="abc")
        assert v1 != v2
    finally:
        conn.close()


def test_insert_sp_version_content_change_creates_new_row(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        v1 = insert_version(conn, kind="sp", subkey="L", content="v1 text")
        v2 = insert_version(conn, kind="sp", subkey="L", content="v2 text",
                            parent_version_id=v1, note="tightened wording")
        assert v1 != v2
        row = conn.execute(
            "SELECT parent_version_id, note FROM sp_versions WHERE id=?", (v2,)
        ).fetchone()
        assert row["parent_version_id"] == v1
        assert row["note"] == "tightened wording"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# version inserts: tool_sp
# ─────────────────────────────────────────────────────────────────────────


def test_insert_tool_sp_requires_schema_json(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        with pytest.raises(ValueError, match="schema_json"):
            insert_version(conn, kind="tool_sp", subkey="mytool", content="desc")
    finally:
        conn.close()


def test_insert_tool_sp_composite_hash(tmp_path: Path):
    """Description-only change AND schema-only change both create new rows."""
    conn = init_storage(tmp_path)
    try:
        v1 = insert_version(
            conn, kind="tool_sp", subkey="t",
            content="desc v1", schema_json='{"a":1}',
        )
        # Same desc, new schema → new row
        v2 = insert_version(
            conn, kind="tool_sp", subkey="t",
            content="desc v1", schema_json='{"a":2}',
        )
        # New desc, original schema → another new row
        v3 = insert_version(
            conn, kind="tool_sp", subkey="t",
            content="desc v2", schema_json='{"a":1}',
        )
        assert len({v1, v2, v3}) == 3
        # Repeating v1's exact params dedups.
        v1b = insert_version(
            conn, kind="tool_sp", subkey="t",
            content="desc v1", schema_json='{"a":1}',
        )
        assert v1 == v1b
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# version inserts: memory_snapshot
# ─────────────────────────────────────────────────────────────────────────


def test_insert_memory_snapshot_three_blobs(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        vid = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content="MEMORY body",
            user_md_content="USER body",
            soul_md_content="SOUL body",
        )
        row = conn.execute(
            "SELECT memory_md_content, user_md_content, soul_md_content "
            "FROM memory_snapshots WHERE id=?", (vid,)
        ).fetchone()
        assert row["memory_md_content"] == "MEMORY body"
        assert row["user_md_content"] == "USER body"
        assert row["soul_md_content"] == "SOUL body"
    finally:
        conn.close()


def test_insert_memory_snapshot_singleton_dedup(tmp_path: Path):
    """memory_snapshot has no subkey; same 3 blobs dedup regardless of subkey."""
    conn = init_storage(tmp_path)
    try:
        v1 = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content="M", user_md_content="U", soul_md_content="S",
        )
        v2 = insert_version(
            conn, kind="memory_snapshot", subkey="ignored-value",
            content="M", user_md_content="U", soul_md_content="S",
        )
        assert v1 == v2
        # Change one blob -> new version
        v3 = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content="M2", user_md_content="U", soul_md_content="S",
        )
        assert v3 != v1
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# version inserts: trigger_rule_set
# ─────────────────────────────────────────────────────────────────────────


def test_insert_trigger_rule_set(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        yaml = "- id: r1\n  source: screen\n"
        v1 = insert_version(conn, kind="trigger_rule_set", subkey="",
                            content=yaml, author="user")
        v2 = insert_version(conn, kind="trigger_rule_set", subkey="",
                            content=yaml)
        assert v1 == v2  # dedup
        v3 = insert_version(conn, kind="trigger_rule_set", subkey="",
                            content=yaml + "- id: r2\n  source: feishu\n")
        assert v3 != v1
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# rejection cases
# ─────────────────────────────────────────────────────────────────────────


def test_insert_version_rejects_unknown_kind(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        with pytest.raises(ValueError, match="unknown kind"):
            insert_version(conn, kind="not_a_kind", subkey="x", content="y")
    finally:
        conn.close()


def test_insert_version_rejects_unknown_status(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        with pytest.raises(ValueError, match="status"):
            insert_version(conn, kind="sp", subkey="X", content="Y", status="wat")
    finally:
        conn.close()


def test_activate_version_rejects_missing_version(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        with pytest.raises(ValueError, match="version_id=999"):
            activate_version(conn, kind="sp", subkey="X", version_id=999)
    finally:
        conn.close()


def test_activate_version_rejects_bad_rollout_pct(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        vid = insert_version(conn, kind="sp", subkey="X", content="Y")
        with pytest.raises(ValueError, match="rollout_pct"):
            activate_version(conn, kind="sp", subkey="X",
                             version_id=vid, rollout_pct=150)
        with pytest.raises(ValueError, match="rollout_pct"):
            activate_version(conn, kind="sp", subkey="X",
                             version_id=vid, rollout_pct=-1)
    finally:
        conn.close()


def test_activate_version_rejects_empty_source_filter(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        vid = insert_version(conn, kind="sp", subkey="X", content="Y")
        with pytest.raises(ValueError, match="source_filter"):
            activate_version(conn, kind="sp", subkey="X",
                             version_id=vid, source_filter="")
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# active pointer resolution
# ─────────────────────────────────────────────────────────────────────────


def test_get_active_version_returns_none_when_unwired(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        # Insert a version but never activate it.
        insert_version(conn, kind="sp", subkey="X", content="Y")
        assert get_active_version(conn, kind="sp", subkey="X", source="*") is None
        assert (
            get_active_version(conn, kind="sp", subkey="X", source="chat_voice")
            is None
        )
    finally:
        conn.close()


def test_get_active_version_wildcard_hit(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        vid = insert_version(conn, kind="sp", subkey="L", content="hi", status="active")
        activate_version(conn, kind="sp", subkey="L", version_id=vid)
        got = get_active_version(conn, kind="sp", subkey="L", source="cron_xyz")
        assert got is not None
        assert got["version_id"] == vid
        assert got["content"] == "hi"
        assert got["source_filter"] == SOURCE_FILTER_ANY
    finally:
        conn.close()


def test_get_active_version_exact_source_preferred_over_wildcard(tmp_path: Path):
    """If both exact and wildcard pointers exist, exact wins."""
    conn = init_storage(tmp_path)
    try:
        v_default = insert_version(conn, kind="sp", subkey="L", content="default")
        v_voice = insert_version(conn, kind="sp", subkey="L", content="for voice")
        activate_version(conn, kind="sp", subkey="L", version_id=v_default,
                         source_filter=SOURCE_FILTER_ANY)
        activate_version(conn, kind="sp", subkey="L", version_id=v_voice,
                         source_filter="chat_voice")

        # exact source → voice variant
        got = get_active_version(conn, kind="sp", subkey="L", source="chat_voice")
        assert got["version_id"] == v_voice
        assert got["content"] == "for voice"
        assert got["source_filter"] == "chat_voice"

        # any other source → falls back to default
        for src in ("chat_text", "cron_x", "*"):
            got = get_active_version(conn, kind="sp", subkey="L", source=src)
            assert got["version_id"] == v_default, src
            assert got["source_filter"] == SOURCE_FILTER_ANY
    finally:
        conn.close()


def test_activate_version_upsert(tmp_path: Path):
    """Re-activating overwrites the pointer."""
    conn = init_storage(tmp_path)
    try:
        v1 = insert_version(conn, kind="sp", subkey="L", content="v1")
        v2 = insert_version(conn, kind="sp", subkey="L", content="v2")
        activate_version(conn, kind="sp", subkey="L", version_id=v1)
        activate_version(conn, kind="sp", subkey="L", version_id=v2,
                         activated_by="agent")
        got = get_active_version(conn, kind="sp", subkey="L", source="*")
        assert got["version_id"] == v2
        assert got["activated_by"] == "agent"
        # Only one pointer row exists for (sp, L, '*').
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM active_versions "
            "WHERE kind='sp' AND subkey='L' AND source_filter='*'"
        ).fetchone()["c"]
        assert n == 1
    finally:
        conn.close()


def test_get_active_version_returns_tool_sp_extras(tmp_path: Path):
    """tool_sp results carry schema_json + tool_name."""
    conn = init_storage(tmp_path)
    try:
        vid = insert_version(
            conn, kind="tool_sp", subkey="search",
            content="searches the web", schema_json='{"type":"object"}',
        )
        activate_version(conn, kind="tool_sp", subkey="search", version_id=vid)
        got = get_active_version(conn, kind="tool_sp", subkey="search", source="*")
        assert got["content"] == "searches the web"
        assert got["schema_json"] == '{"type":"object"}'
        assert got["tool_name"] == "search"
    finally:
        conn.close()


def test_get_active_version_returns_memory_snapshot_extras(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        vid = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content="M", user_md_content="U", soul_md_content="S",
        )
        activate_version(conn, kind="memory_snapshot", subkey="", version_id=vid)
        got = get_active_version(conn, kind="memory_snapshot", subkey="", source="*")
        assert got["content"] == "M"
        assert got["user_md_content"] == "U"
        assert got["soul_md_content"] == "S"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# trace_sessions
# ─────────────────────────────────────────────────────────────────────────


def test_record_trace_session_and_end(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        sid = "chat-voice-abc"
        record_trace_session(
            conn, session_id=sid, source="chat_voice",
            started_at_ms=1_000_000, model="seed-2.0-lite",
            jsonl_path="traces/live/chat_voice/2026-05/chat-voice-abc.jsonl",
        )
        update_trace_session_end(
            conn, session_id=sid, ended_at_ms=1_005_000,
            outcome="success", final_response_preview="hello",
            total_turns=2, total_tool_calls=3,
            total_input_tokens=100, total_output_tokens=50,
            total_cost_usd=0.0012, total_elapsed_ms=5000, jsonl_bytes=4096,
        )
        row = conn.execute(
            "SELECT outcome, total_turns, total_cost_usd, jsonl_bytes "
            "FROM trace_sessions WHERE id=?", (sid,)
        ).fetchone()
        assert row["outcome"] == "success"
        assert row["total_turns"] == 2
        assert abs(row["total_cost_usd"] - 0.0012) < 1e-9
        assert row["jsonl_bytes"] == 4096
    finally:
        conn.close()


def test_update_trace_session_end_missing_session_raises(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        with pytest.raises(KeyError):
            update_trace_session_end(
                conn, session_id="nope", ended_at_ms=1, outcome="success",
            )
    finally:
        conn.close()


def test_record_trace_session_tool_versions(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        sid = "s1"
        record_trace_session(
            conn, session_id=sid, source="chat_text",
            started_at_ms=100, jsonl_path="x.jsonl",
        )
        v_a = insert_version(conn, kind="tool_sp", subkey="a",
                             content="d", schema_json="{}")
        v_b = insert_version(conn, kind="tool_sp", subkey="b",
                             content="d", schema_json="{}")
        record_trace_session_tool_versions(
            conn, session_id=sid, tool_versions={"a": v_a, "b": v_b},
        )
        rows = conn.execute(
            "SELECT tool_name, tool_sp_version_id "
            "FROM trace_session_tool_sp_versions WHERE session_id=? "
            "ORDER BY tool_name", (sid,)
        ).fetchall()
        assert [r["tool_name"] for r in rows] == ["a", "b"]
        assert [r["tool_sp_version_id"] for r in rows] == [v_a, v_b]

        # Re-running the call with new versions for the same tool replaces.
        v_a2 = insert_version(conn, kind="tool_sp", subkey="a",
                              content="d v2", schema_json="{}")
        record_trace_session_tool_versions(
            conn, session_id=sid, tool_versions={"a": v_a2},
        )
        rows = conn.execute(
            "SELECT tool_sp_version_id FROM trace_session_tool_sp_versions "
            "WHERE session_id=? AND tool_name='a'", (sid,)
        ).fetchall()
        assert [r["tool_sp_version_id"] for r in rows] == [v_a2]
    finally:
        conn.close()


def test_record_trace_session_rejects_empty_args(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        with pytest.raises(ValueError):
            record_trace_session(conn, session_id="",
                                 source="chat_voice", started_at_ms=1,
                                 jsonl_path="x.jsonl")
        with pytest.raises(ValueError):
            record_trace_session(conn, session_id="s",
                                 source="", started_at_ms=1, jsonl_path="x.jsonl")
        with pytest.raises(ValueError):
            record_trace_session(conn, session_id="s",
                                 source="chat_voice", started_at_ms=1, jsonl_path="")
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# trace_events_meta
# ─────────────────────────────────────────────────────────────────────────


def test_record_event_meta_basic(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        sid = "sess-events"
        record_trace_session(
            conn, session_id=sid, source="chat_voice",
            started_at_ms=10, jsonl_path="a.jsonl",
        )
        e1 = record_event_meta(
            conn, session_id=sid, ts_ms=11, type="session_start",
            jsonl_byte_offset=0,
        )
        e2 = record_event_meta(
            conn, session_id=sid, ts_ms=12, type="tool_call_start",
            tool_name="get_time", tool_call_id="call_1",
            jsonl_byte_offset=128, turn_id=1,
        )
        e3 = record_event_meta(
            conn, session_id=sid, ts_ms=13, type="tool_call_end",
            tool_name="get_time", tool_call_id="call_1",
            tool_ok=True, elapsed_ms=42, jsonl_byte_offset=256,
        )
        assert e1 < e2 < e3
        rows = conn.execute(
            "SELECT type, tool_name, tool_ok, elapsed_ms, jsonl_byte_offset "
            "FROM trace_events_meta WHERE session_id=? ORDER BY id", (sid,),
        ).fetchall()
        assert [r["type"] for r in rows] == [
            "session_start", "tool_call_start", "tool_call_end",
        ]
        # tool_ok stored as 0/1 (int) not boolean
        assert rows[2]["tool_ok"] == 1
        assert rows[2]["elapsed_ms"] == 42
        assert rows[1]["jsonl_byte_offset"] == 128
    finally:
        conn.close()


def test_record_event_meta_rejects_bad_args(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        sid = "s"
        record_trace_session(conn, session_id=sid, source="chat_voice",
                             started_at_ms=1, jsonl_path="x.jsonl")
        with pytest.raises(ValueError):
            record_event_meta(conn, session_id="", ts_ms=1,
                              type="x", jsonl_byte_offset=0)
        with pytest.raises(ValueError):
            record_event_meta(conn, session_id=sid, ts_ms=1,
                              type="", jsonl_byte_offset=0)
        with pytest.raises(ValueError):
            record_event_meta(conn, session_id=sid, ts_ms=1,
                              type="x", jsonl_byte_offset=-5)
    finally:
        conn.close()


def test_event_meta_tool_index_used(tmp_path: Path):
    """The partial index on tool_name should answer the lookup quickly.

    We don't measure perf; we just confirm the rows come back and the
    partial index doesn't lose rows when tool_name is NULL.
    """
    conn = init_storage(tmp_path)
    try:
        sid = "s"
        record_trace_session(conn, session_id=sid, source="chat_text",
                             started_at_ms=1, jsonl_path="x.jsonl")
        for i in range(10):
            record_event_meta(
                conn, session_id=sid, ts_ms=i, type="llm_request",
                jsonl_byte_offset=i * 100,
            )
        for i in range(5):
            record_event_meta(
                conn, session_id=sid, ts_ms=100 + i, type="tool_call_start",
                tool_name="search", jsonl_byte_offset=1000 + i * 100,
            )
        n_search = conn.execute(
            "SELECT COUNT(*) AS c FROM trace_events_meta WHERE tool_name='search'"
        ).fetchone()["c"]
        n_null = conn.execute(
            "SELECT COUNT(*) AS c FROM trace_events_meta WHERE tool_name IS NULL"
        ).fetchone()["c"]
        assert n_search == 5
        assert n_null == 10
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# notification_events
# ─────────────────────────────────────────────────────────────────────────


def test_notification_event_insert(tmp_path: Path):
    """notification_events accepts a row and reads back. Insert directly
    via SQL because this contract does not require a helper.
    """
    conn = init_storage(tmp_path)
    try:
        sid = "n-sess"
        record_trace_session(conn, session_id=sid, source="trigger_rule_x",
                             started_at_ms=1, jsonl_path="n.jsonl")
        conn.execute(
            "INSERT INTO notification_events("
            "session_id, ts_ms, surface, body_preview, user_action) "
            "VALUES(?, ?, ?, ?, ?)",
            (sid, 12345, "un_banner", "hey check this", "delivered"),
        )
        row = conn.execute(
            "SELECT session_id, surface, body_preview, user_action "
            "FROM notification_events WHERE ts_ms=12345"
        ).fetchone()
        assert row["session_id"] == sid
        assert row["surface"] == "un_banner"
        assert row["body_preview"] == "hey check this"
        assert row["user_action"] == "delivered"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# persistence across close + reopen
# ─────────────────────────────────────────────────────────────────────────


def test_data_persists_across_reopen(tmp_path: Path):
    """Close the connection, reopen, all data is still there."""
    conn = init_storage(tmp_path)
    try:
        vid = insert_version(
            conn, kind="sp", subkey="STILL_HERE", content="persist me",
            author="in_tree",
        )
        activate_version(conn, kind="sp", subkey="STILL_HERE", version_id=vid)
        record_trace_session(conn, session_id="p", source="chat_text",
                             started_at_ms=1, jsonl_path="p.jsonl")
        record_event_meta(conn, session_id="p", ts_ms=2,
                          type="session_start", jsonl_byte_offset=0)
    finally:
        conn.close()

    conn2 = init_storage(tmp_path)
    try:
        got = get_active_version(conn2, kind="sp", subkey="STILL_HERE", source="*")
        assert got is not None
        assert got["content"] == "persist me"
        sess = conn2.execute(
            "SELECT source FROM trace_sessions WHERE id='p'"
        ).fetchone()
        assert sess["source"] == "chat_text"
        events = conn2.execute(
            "SELECT COUNT(*) AS c FROM trace_events_meta WHERE session_id='p'"
        ).fetchone()["c"]
        assert events == 1
    finally:
        conn2.close()


# ─────────────────────────────────────────────────────────────────────────
# concurrency: ≥ 100 events from multiple threads
# ─────────────────────────────────────────────────────────────────────────


def test_concurrent_event_inserts(tmp_path: Path):
    """Spawn N threads, each opening its own connection to the same SQLite
    file, each inserting M events. Confirm every row is durable and no
    rowids are duplicated.

    SQLite handles concurrent writers via its file-lock; the test asserts
    the storage primitives don't break that. Writes normally route through
    a single writer thread, but the helpers must be safe enough
    to share a DB file across processes (the mac-app could in principle
    issue read-only queries while the daemon writes).
    """
    db_path = tmp_path / "state.db"
    main_conn = init_storage(tmp_path, db_path=db_path)
    try:
        record_trace_session(
            main_conn, session_id="c", source="chat_text",
            started_at_ms=0, jsonl_path="c.jsonl",
        )
    finally:
        main_conn.close()

    THREADS = 5
    PER_THREAD = 25  # 5 * 25 = 125 ≥ 100
    errors: list[BaseException] = []

    def worker(idx: int):
        try:
            conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=10.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            for j in range(PER_THREAD):
                record_event_meta(
                    conn, session_id="c", ts_ms=idx * 1000 + j,
                    type="llm_request", request_count=1,
                    jsonl_byte_offset=(idx * 10000) + (j * 100),
                )
            conn.close()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, f"worker errors: {errors!r}"

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM trace_events_meta WHERE session_id='c'"
        ).fetchone()["c"]
        assert total == THREADS * PER_THREAD
        # Confirm unique rowids (PK = autoincrement, no duplicates)
        n_ids = conn.execute(
            "SELECT COUNT(DISTINCT id) AS c FROM trace_events_meta WHERE session_id='c'"
        ).fetchone()["c"]
        assert n_ids == total
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# diff support: parent_version_id lets callers compute a chain
# ─────────────────────────────────────────────────────────────────────────


def test_version_chain_walk(tmp_path: Path):
    """Insert a 3-step chain and walk via parent_version_id."""
    conn = init_storage(tmp_path)
    try:
        v1 = insert_version(conn, kind="sp", subkey="L", content="A",
                            author="in_tree", note="initial")
        v2 = insert_version(conn, kind="sp", subkey="L", content="B",
                            author="user", parent_version_id=v1,
                            note="tweak phrasing")
        v3 = insert_version(conn, kind="sp", subkey="L", content="C",
                            author="agent", parent_version_id=v2,
                            note="agent suggestion")
        # Walk back to root.
        cur = v3
        chain: list[int] = []
        while cur is not None:
            chain.append(cur)
            row = conn.execute(
                "SELECT parent_version_id FROM sp_versions WHERE id=?", (cur,)
            ).fetchone()
            cur = row["parent_version_id"]
        assert chain == [v3, v2, v1]
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# paths helper sanity (covered briefly so paths.py change breaks a test
# rather than silently misrouting trace files)
# ─────────────────────────────────────────────────────────────────────────


def test_paths_source_bucket_known_and_compound():
    assert obs_paths.source_bucket("chat_voice") == "chat_voice"
    assert obs_paths.source_bucket("cron_heartbeat") == "cron"
    assert obs_paths.source_bucket("trigger_feishu_im_abc") == "trigger"
    assert obs_paths.source_bucket("subagent_abc") == "subagent"


def test_paths_jsonl_path_for_uses_bucket(tmp_path: Path):
    p = obs_paths.jsonl_path_for(
        "sess-abc", "cron_heartbeat",
        data_root=tmp_path,
    )
    # ~/.../traces/live/cron/<yyyy-mm>/sess-abc.jsonl
    parts = p.relative_to(tmp_path).parts
    assert parts[0] == "traces"
    assert parts[1] == "live"
    assert parts[2] == "cron"
    assert parts[-1] == "sess-abc.jsonl"


def test_paths_rejects_empty_session_id(tmp_path: Path):
    with pytest.raises(ValueError):
        obs_paths.jsonl_path_for("", "chat_voice", data_root=tmp_path)
    with pytest.raises(ValueError):
        obs_paths.source_bucket("")
