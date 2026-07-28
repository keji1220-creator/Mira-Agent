"""Read-side JOIN contract tests for ``observability.api_storage``.

Session detail responses must include the content referenced by
``sp_version_id``, ``memory_snapshot_id``, and ``tool_sp_version_id``.
These tests require ``get_session`` and ``get_session_tool_versions`` to
LEFT-JOIN the version tables rather than returning ID pointers alone.

Covered:

* ``get_session`` returns ``sp_content`` (full text), ``memory_md`` /
  ``user_md`` / ``soul_md`` (three blobs) when the FKs resolve.
* All original ``trace_sessions`` columns are still present (backwards
  compatibility — api_routes.handle_session_detail merges
  ``tool_versions`` onto the same dict).
* When ``sp_version_id`` / ``memory_snapshot_id`` are NULL, content fields
  come back
  as ``None`` rather than missing entirely or raising.
* ``get_session_tool_versions`` returns ``description`` + ``schema_json``
  for each tool, and original ``tool_name`` / ``tool_sp_version_id``
  are preserved.
* No N+1: the join happens in a single SQL statement.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from observability.api_storage import (
    get_session,
    get_session_tool_versions,
)
from observability.storage import (
    init_storage,
    insert_version,
    record_trace_session,
    record_trace_session_tool_versions,
    update_trace_session_end,
)


# ─────────────────────────────────────────────────────────────────────────
# get_session JOIN sp_versions + memory_snapshots
# ─────────────────────────────────────────────────────────────────────────


def test_get_session_returns_full_sp_content(tmp_path: Path):
    """``get_session`` must inline the full SP text, not just the id."""
    conn = init_storage(tmp_path)
    try:
        sp_text = "You are a careful agent.\nNever guess.\n" * 50  # > 500 chars
        sp_vid = insert_version(
            conn, kind="sp", subkey="DEFAULT_AGENT_IDENTITY",
            content=sp_text, author="in_tree", status="active",
        )
        record_trace_session(
            conn, session_id="s1", source="chat_voice",
            started_at_ms=1_000_000,
            jsonl_path="traces/live/chat/s1.jsonl",
            sp_version_id=sp_vid,
        )
        result = get_session(conn, "s1")
        assert result is not None
        assert "sp_content" in result
        assert result["sp_content"] == sp_text
        # ID pointer must still be present (back-compat for callers that
        # only knew the old shape).
        assert result["sp_version_id"] == sp_vid
    finally:
        conn.close()


def test_get_session_returns_full_memory_blobs(tmp_path: Path):
    """``get_session`` must inline MEMORY.md / USER.md / SOUL.md."""
    conn = init_storage(tmp_path)
    try:
        memory_md = "# MEMORY\n- fact 1\n- fact 2\n"
        user_md = "# USER\nname: alice\n"
        soul_md = "# SOUL\ndefault tone: terse\n"
        mem_vid = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content=memory_md,
            user_md_content=user_md,
            soul_md_content=soul_md,
            author="in_tree", status="active",
        )
        record_trace_session(
            conn, session_id="s2", source="chat_text",
            started_at_ms=2_000_000,
            jsonl_path="traces/live/chat/s2.jsonl",
            memory_snapshot_id=mem_vid,
        )
        result = get_session(conn, "s2")
        assert result is not None
        assert result["memory_md"] == memory_md
        assert result["user_md"] == user_md
        assert result["soul_md"] == soul_md
        # ID pointer still present.
        assert result["memory_snapshot_id"] == mem_vid
    finally:
        conn.close()


def test_get_session_combined_sp_and_memory(tmp_path: Path):
    """A typical voice session: both SP and memory FKs set."""
    conn = init_storage(tmp_path)
    try:
        sp_vid = insert_version(
            conn, kind="sp", subkey="L1", content="SP layer text",
            author="in_tree", status="active",
        )
        mem_vid = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content="memory pack",
            user_md_content="user pack",
            soul_md_content="soul pack",
            author="in_tree", status="active",
        )
        record_trace_session(
            conn, session_id="s3", source="chat_voice",
            started_at_ms=3_000_000,
            jsonl_path="traces/live/chat/s3.jsonl",
            sp_version_id=sp_vid,
            memory_snapshot_id=mem_vid,
        )
        result = get_session(conn, "s3")
        assert result is not None
        assert result["sp_content"] == "SP layer text"
        assert result["memory_md"] == "memory pack"
        assert result["user_md"] == "user pack"
        assert result["soul_md"] == "soul pack"
    finally:
        conn.close()


def test_get_session_null_fks_return_none_fields(tmp_path: Path):
    """Older sessions without FK references — fields come back as None."""
    conn = init_storage(tmp_path)
    try:
        record_trace_session(
            conn, session_id="s4", source="chat_voice",
            started_at_ms=4_000_000,
            jsonl_path="traces/live/chat/s4.jsonl",
            # sp_version_id / memory_snapshot_id intentionally omitted.
        )
        result = get_session(conn, "s4")
        assert result is not None
        # Original ID columns are NULL.
        assert result["sp_version_id"] is None
        assert result["memory_snapshot_id"] is None
        # New content fields exist on the dict but are None (not missing
        # — the editor UI must be able to read them unconditionally).
        assert "sp_content" in result
        assert "memory_md" in result
        assert "user_md" in result
        assert "soul_md" in result
        assert result["sp_content"] is None
        assert result["memory_md"] is None
        assert result["user_md"] is None
        assert result["soul_md"] is None
    finally:
        conn.close()


def test_get_session_returns_all_trace_sessions_columns(tmp_path: Path):
    """Every baseline trace_sessions column remains in the result dict."""
    conn = init_storage(tmp_path)
    try:
        record_trace_session(
            conn, session_id="s5", source="chat_text",
            started_at_ms=5_000_000,
            jsonl_path="traces/live/chat/s5.jsonl",
            model="seed-2.0-lite",
        )
        update_trace_session_end(
            conn, session_id="s5", ended_at_ms=5_001_000,
            outcome="success", final_response_preview="hi",
            total_turns=1, total_tool_calls=0,
            total_input_tokens=10, total_output_tokens=2,
            total_cost_usd=0.0001, total_elapsed_ms=1000, jsonl_bytes=512,
        )
        result = get_session(conn, "s5")
        assert result is not None
        # Spot-check a representative sample of original columns.
        expected_keys = {
            "id", "source", "started_at_ms", "ended_at_ms", "outcome",
            "final_response_preview", "model", "total_turns",
            "total_tool_calls", "total_input_tokens", "total_output_tokens",
            "total_cost_usd", "total_elapsed_ms", "sp_version_id",
            "memory_snapshot_id", "trigger_rule_set_id", "jsonl_path",
            "jsonl_bytes", "parent_session_id",
        }
        missing = expected_keys - set(result.keys())
        assert missing == set(), f"missing legacy columns: {missing}"
        assert result["id"] == "s5"
        assert result["outcome"] == "success"
        assert result["model"] == "seed-2.0-lite"
    finally:
        conn.close()


def test_get_session_missing_returns_none(tmp_path: Path):
    """Non-existent session_id — None, not a partial row."""
    conn = init_storage(tmp_path)
    try:
        assert get_session(conn, "nope") is None
        # Empty session_id is also None (legacy contract preserved).
        assert get_session(conn, "") is None
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# get_session_tool_versions JOIN tool_sp_versions
# ─────────────────────────────────────────────────────────────────────────


def test_get_session_tool_versions_returns_full_description_and_schema(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        tool_desc = (
            "Run a Python expression in a sandboxed environment.\n"
            "Returns the repr() of the result.\n"
        ) * 20  # ensure not artificially short
        tool_schema = (
            '{"type":"object","properties":{"expr":{"type":"string"}},'
            '"required":["expr"]}'
        )
        tool_vid = insert_version(
            conn, kind="tool_sp", subkey="run_python",
            content=tool_desc, schema_json=tool_schema,
            author="in_tree", status="active",
        )
        record_trace_session(
            conn, session_id="s6", source="chat_voice",
            started_at_ms=6_000_000,
            jsonl_path="traces/live/chat/s6.jsonl",
        )
        record_trace_session_tool_versions(
            conn, session_id="s6",
            tool_versions={"run_python": tool_vid},
        )
        tools = get_session_tool_versions(conn, "s6")
        assert len(tools) == 1
        t = tools[0]
        # Original fields preserved.
        assert t["tool_name"] == "run_python"
        assert t["tool_sp_version_id"] == tool_vid
        # New fields present and full.
        assert t["description"] == tool_desc
        assert t["schema_json"] == tool_schema
    finally:
        conn.close()


def test_get_session_tool_versions_multiple_tools_ordered(tmp_path: Path):
    """Multiple advertised tools come back deterministically ordered by name."""
    conn = init_storage(tmp_path)
    try:
        v_b = insert_version(
            conn, kind="tool_sp", subkey="bar",
            content="bar tool", schema_json="{}",
            author="in_tree", status="active",
        )
        v_a = insert_version(
            conn, kind="tool_sp", subkey="alpha",
            content="alpha tool", schema_json='{"x":1}',
            author="in_tree", status="active",
        )
        record_trace_session(
            conn, session_id="s7", source="chat_voice",
            started_at_ms=7_000_000,
            jsonl_path="traces/live/chat/s7.jsonl",
        )
        record_trace_session_tool_versions(
            conn, session_id="s7",
            tool_versions={"bar": v_b, "alpha": v_a},
        )
        tools = get_session_tool_versions(conn, "s7")
        assert [t["tool_name"] for t in tools] == ["alpha", "bar"]
        assert tools[0]["description"] == "alpha tool"
        assert tools[0]["schema_json"] == '{"x":1}'
        assert tools[1]["description"] == "bar tool"
        assert tools[1]["schema_json"] == "{}"
    finally:
        conn.close()


def test_get_session_tool_versions_empty_for_session_with_no_tools(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        record_trace_session(
            conn, session_id="s8", source="chat_text",
            started_at_ms=8_000_000,
            jsonl_path="traces/live/chat/s8.jsonl",
        )
        assert get_session_tool_versions(conn, "s8") == []
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# No N+1 — the join is a single query
# ─────────────────────────────────────────────────────────────────────────


def test_get_session_uses_single_query(tmp_path: Path):
    """Guard against a future refactor reintroducing per-FK fetches."""
    conn = init_storage(tmp_path)
    try:
        sp_vid = insert_version(
            conn, kind="sp", subkey="L", content="x",
            author="in_tree", status="active",
        )
        mem_vid = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content="m", user_md_content="u", soul_md_content="s",
            author="in_tree", status="active",
        )
        record_trace_session(
            conn, session_id="s9", source="chat_voice",
            started_at_ms=9_000_000,
            jsonl_path="traces/live/chat/s9.jsonl",
            sp_version_id=sp_vid, memory_snapshot_id=mem_vid,
        )
        query_count = 0

        def _tracer(_cursor, _statement):  # pragma: no cover — tracer signature
            nonlocal query_count
            query_count += 1

        conn.set_trace_callback(lambda _stmt: _tracer(None, _stmt))
        try:
            result = get_session(conn, "s9")
        finally:
            conn.set_trace_callback(None)
        assert result is not None
        assert result["sp_content"] == "x"
        # Exactly one SELECT — proves the JOIN, not an N+1.
        assert query_count == 1, f"expected 1 query, got {query_count}"
    finally:
        conn.close()


def test_get_session_tool_versions_single_query(tmp_path: Path):
    conn = init_storage(tmp_path)
    try:
        v1 = insert_version(
            conn, kind="tool_sp", subkey="t1",
            content="d1", schema_json="{}",
            author="in_tree", status="active",
        )
        v2 = insert_version(
            conn, kind="tool_sp", subkey="t2",
            content="d2", schema_json="{}",
            author="in_tree", status="active",
        )
        record_trace_session(
            conn, session_id="s10", source="chat_voice",
            started_at_ms=10_000_000,
            jsonl_path="traces/live/chat/s10.jsonl",
        )
        record_trace_session_tool_versions(
            conn, session_id="s10",
            tool_versions={"t1": v1, "t2": v2},
        )
        query_count = 0
        conn.set_trace_callback(lambda _stmt: globals().__setitem__(
            "_q", globals().get("_q", 0) + 1
        ))
        # Reset external counter rather than use closure trickery.
        globals()["_q"] = 0
        try:
            tools = get_session_tool_versions(conn, "s10")
        finally:
            conn.set_trace_callback(None)
        assert len(tools) == 2
        assert globals()["_q"] == 1
        globals().pop("_q", None)
    finally:
        conn.close()
