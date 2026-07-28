"""HTTP query API tests for the trace platform.

Strategy:

* Every test gets a tmp_path data_root with a fresh SQLite DB seeded
  via ``observability.storage`` helpers — same code path the production
  emitter uses. No live daemon required.
* Most tests exercise the dispatcher directly (``dispatch()``) — fast,
  hermetic, no socket bind.
* A small set spins up a real ``ThreadingHTTPServer`` on an
  OS-assigned port to verify the network plumbing end-to-end (curl
  equivalent via ``urllib.request``).

We don't hit the daemon. ``api.py``'s daemon-startup hook is exercised
indirectly: if dispatch + build_server work, the daemon wire path is
just `start_api_server(host=127.0.0.1, port=N, background=True)`.
"""

from __future__ import annotations

import datetime as _dt
import io
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlencode

import pytest

from observability.api import (
    DEFAULT_PORT,
    build_server,
    dispatch,
    shutdown_server,
    start_api_server,
)
from observability.api_routes import (
    ApiContext,
    Response,
    parse_time_filter,
)
from observability.storage import (
    activate_version,
    init_storage,
    insert_version,
    record_event_meta,
    record_trace_session,
    record_trace_session_tool_versions,
    update_trace_session_end,
)


# ─────────────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────────────

@pytest.fixture()
def seeded_db(tmp_path: Path) -> Tuple[Path, Path]:
    """Initialise a trace DB at ``tmp_path/state.db`` and seed test data.

    Returns ``(data_root, db_path)``.

    Seeded:
    * 3 trace_sessions across different sources, outcomes, models
    * 2 events per session in trace_events_meta (with valid JSONL byte
      offsets pointing into per-session JSONL files we materialise)
    * one row per version-table kind, with active pointers
    * one notification_events row
    """
    data_root = tmp_path
    db_path = data_root / "state.db"
    conn = init_storage(data_root)
    try:
        # ── Sessions ──────────────────────────────────────────────────
        sessions = [
            {
                "id": "s-voice-1",
                "source": "chat_voice",
                "model": "seed-2.0-lite",
                "outcome": "success",
                "started": 1_000_000_000_000,
                "ended": 1_000_000_003_000,
                "preview": "hello world",
                "total_elapsed_ms": 3000,
                "total_input_tokens": 200,
                "total_output_tokens": 50,
                "total_cost_usd": 0.001,
                "total_turns": 2,
                "total_tool_calls": 1,
            },
            {
                "id": "s-text-1",
                "source": "chat_text",
                "model": "seed-2.0-lite",
                "outcome": "failed",
                "started": 1_000_000_100_000,
                "ended": 1_000_000_104_000,
                "preview": "oops",
                "total_elapsed_ms": 4000,
                "total_input_tokens": 100,
                "total_output_tokens": 20,
                "total_cost_usd": 0.0005,
                "total_turns": 1,
                "total_tool_calls": 0,
            },
            {
                "id": "s-cron-1",
                "source": "cron_heartbeat",
                "model": "seed-2.0-lite",
                "outcome": "success",
                "started": 1_000_000_200_000,
                "ended": 1_000_000_202_000,
                "preview": "tick",
                "total_elapsed_ms": 2000,
                "total_input_tokens": 50,
                "total_output_tokens": 10,
                "total_cost_usd": 0.0002,
                "total_turns": 1,
                "total_tool_calls": 0,
            },
        ]

        for s in sessions:
            jsonl_path = data_root / "traces" / "live" / s["source"].split("_")[0] / "2001-09" / f"{s['id']}.jsonl"
            jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            # Materialise the JSONL file with two events. Track byte
            # offsets as we go so trace_events_meta.jsonl_byte_offset
            # actually points where the body is.
            offsets: List[int] = []
            with open(jsonl_path, "w", encoding="utf-8") as fh:
                e1 = {"ts_ms": s["started"], "type": "session_start", "session_id": s["id"], "payload": {"source": s["source"]}}
                e2 = {"ts_ms": s["started"] + 100, "type": "llm_request", "session_id": s["id"], "payload": {"model": s["model"]}}
                line1 = json.dumps(e1) + "\n"
                line2 = json.dumps(e2) + "\n"
                offsets.append(0)
                fh.write(line1)
                offsets.append(len(line1.encode("utf-8")))
                fh.write(line2)

            record_trace_session(
                conn,
                session_id=s["id"],
                source=s["source"],
                started_at_ms=s["started"],
                jsonl_path=str(jsonl_path),
                model=s["model"],
            )
            update_trace_session_end(
                conn,
                session_id=s["id"],
                ended_at_ms=s["ended"],
                outcome=s["outcome"],
                final_response_preview=s["preview"],
                total_elapsed_ms=s["total_elapsed_ms"],
                total_input_tokens=s["total_input_tokens"],
                total_output_tokens=s["total_output_tokens"],
                total_cost_usd=s["total_cost_usd"],
                total_turns=s["total_turns"],
                total_tool_calls=s["total_tool_calls"],
            )
            record_event_meta(
                conn,
                session_id=s["id"],
                ts_ms=s["started"],
                type="session_start",
                jsonl_byte_offset=offsets[0],
            )
            record_event_meta(
                conn,
                session_id=s["id"],
                ts_ms=s["started"] + 100,
                type="llm_request",
                jsonl_byte_offset=offsets[1],
                request_count=1,
            )

        # ── Versions ─────────────────────────────────────────────────
        sp_v = insert_version(
            conn, kind="sp", subkey="DEFAULT_AGENT_IDENTITY",
            content="You are an agent.", author="in_tree", status="active",
        )
        sp_draft = insert_version(
            conn, kind="sp", subkey="DEFAULT_AGENT_IDENTITY",
            content="You are an agent v2.", author="user", status="draft",
        )
        tool_v = insert_version(
            conn, kind="tool_sp", subkey="run_python",
            content="Run python code.", schema_json="{}",
            author="in_tree", status="active",
        )
        mem_v = insert_version(
            conn, kind="memory_snapshot", subkey="",
            content="MEMORY", user_md_content="USER", soul_md_content="SOUL",
            author="in_tree", status="active",
        )
        trg_v = insert_version(
            conn, kind="trigger_rule_set", subkey="",
            content="- id: r1\n  source: screen\n",
            author="in_tree", status="active",
        )
        activate_version(conn, kind="sp", subkey="DEFAULT_AGENT_IDENTITY", version_id=sp_v)
        activate_version(conn, kind="tool_sp", subkey="run_python", version_id=tool_v)
        activate_version(conn, kind="memory_snapshot", subkey="", version_id=mem_v)
        activate_version(conn, kind="trigger_rule_set", subkey="", version_id=trg_v)

        # Session→tool versions join.
        record_trace_session_tool_versions(
            conn, session_id="s-voice-1",
            tool_versions={"run_python": tool_v},
        )

        # ── Notifications ─────────────────────────────────────────────
        conn.execute(
            "INSERT INTO notification_events(session_id, ts_ms, surface, body_preview, user_action) "
            "VALUES(?, ?, ?, ?, ?)",
            ("s-voice-1", 1_000_000_002_000, "un_banner", "preview", "delivered"),
        )
    finally:
        conn.close()
    return data_root, db_path


@pytest.fixture()
def ctx(seeded_db: Tuple[Path, Path]) -> ApiContext:
    """ApiContext pointing at the seeded DB."""
    data_root, db_path = seeded_db
    return ApiContext(db_path=db_path, data_root=data_root, started_at=time.time() - 10.0)


# ─────────────────────────────────────────────────────────────────────────
# Time parsing (no DB involved)
# ─────────────────────────────────────────────────────────────────────────

def test_parse_time_filter_none_returns_none():
    assert parse_time_filter(None, param_name="from") is None
    assert parse_time_filter("", param_name="from") is None
    assert parse_time_filter("   ", param_name="from") is None


def test_parse_time_filter_unix_ms_passthrough():
    # 13-digit unix ms
    assert parse_time_filter("1746345600000", param_name="from") == 1_746_345_600_000


def test_parse_time_filter_unix_seconds_converted():
    # 10-digit unix seconds — converted to ms.
    assert parse_time_filter("1746345600", param_name="from") == 1_746_345_600_000


def test_parse_time_filter_iso8601_z_suffix():
    ms = parse_time_filter("2026-05-12T00:00:00Z", param_name="from")
    # 2026-05-12 UTC in unix ms
    expected = int(_dt.datetime(2026, 5, 12, tzinfo=_dt.timezone.utc).timestamp() * 1000)
    assert ms == expected


def test_parse_time_filter_iso_date_only():
    ms = parse_time_filter("2026-05-12", param_name="from")
    expected = int(_dt.datetime(2026, 5, 12, tzinfo=_dt.timezone.utc).timestamp() * 1000)
    assert ms == expected


def test_parse_time_filter_garbage_raises():
    with pytest.raises(ValueError):
        parse_time_filter("not-a-time", param_name="from")


# ─────────────────────────────────────────────────────────────────────────
# /health
# ─────────────────────────────────────────────────────────────────────────

def test_health_basic(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/health", "")
    assert resp.status == 200
    body = json.loads(resp.body)
    assert body["ok"] is True
    assert body["db_exists"] is True
    assert body["uptime_sec"] >= 0
    # db_path is whatever ctx.db_path stringifies to.
    assert body["db_path"] == str(ctx.db_path)


def test_health_when_db_missing(tmp_path: Path):
    # No init_storage — the DB doesn't exist on disk.
    ctx = ApiContext(
        db_path=tmp_path / "missing.db",
        data_root=tmp_path, started_at=time.time(),
    )
    resp = dispatch(ctx, "GET", "/health", "")
    assert resp.status == 200
    body = json.loads(resp.body)
    assert body["ok"] is True  # health endpoint stays up even with no DB
    assert body["db_exists"] is False


# ─────────────────────────────────────────────────────────────────────────
# /api/sessions list + filters + paging
# ─────────────────────────────────────────────────────────────────────────

def test_sessions_list_default(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sessions", "")
    assert resp.status == 200
    rows = json.loads(resp.body)
    # 3 seeded sessions, newest first by started_at_ms.
    assert isinstance(rows, list)
    assert len(rows) == 3
    assert [r["id"] for r in rows] == ["s-cron-1", "s-text-1", "s-voice-1"]


def test_sessions_filter_by_source(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sessions", "source=chat_voice")
    rows = json.loads(resp.body)
    assert len(rows) == 1
    assert rows[0]["id"] == "s-voice-1"


def test_sessions_filter_by_outcome(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sessions", "outcome=failed")
    rows = json.loads(resp.body)
    assert len(rows) == 1
    assert rows[0]["id"] == "s-text-1"


def test_sessions_filter_by_model(ctx: ApiContext):
    # All 3 use seed-2.0-lite — confirm everyone passes.
    resp = dispatch(ctx, "GET", "/api/sessions", "model=seed-2.0-lite")
    rows = json.loads(resp.body)
    assert len(rows) == 3


def test_sessions_filter_no_matches(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sessions", "source=nonexistent")
    assert resp.status == 200
    assert json.loads(resp.body) == []


def test_sessions_paging(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sessions", "limit=2")
    rows = json.loads(resp.body)
    assert len(rows) == 2
    assert [r["id"] for r in rows] == ["s-cron-1", "s-text-1"]

    resp2 = dispatch(ctx, "GET", "/api/sessions", "limit=2&offset=2")
    rows2 = json.loads(resp2.body)
    assert len(rows2) == 1
    assert rows2[0]["id"] == "s-voice-1"


def test_sessions_limit_clamped_to_max(ctx: ApiContext):
    # limit=99999 is clamped to 500, not rejected.
    resp = dispatch(ctx, "GET", "/api/sessions", "limit=99999")
    assert resp.status == 200


def test_sessions_bad_limit_400s(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sessions", "limit=abc")
    assert resp.status == 400
    assert "limit" in json.loads(resp.body)["error"]


def test_sessions_negative_offset_400s(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sessions", "limit=10&offset=-1")
    assert resp.status == 400


def test_sessions_time_range(ctx: ApiContext):
    # Range covers only the middle session.
    qs = urlencode({
        "from": 1_000_000_050_000,
        "to": 1_000_000_150_000,
    })
    resp = dispatch(ctx, "GET", "/api/sessions", qs)
    rows = json.loads(resp.body)
    assert len(rows) == 1
    assert rows[0]["id"] == "s-text-1"


def test_sessions_bad_time_400s(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sessions", "from=not-a-date")
    assert resp.status == 400


def test_sessions_q_search(ctx: ApiContext):
    # Substring match against final_response_preview.
    resp = dispatch(ctx, "GET", "/api/sessions", "q=oops")
    rows = json.loads(resp.body)
    assert len(rows) == 1
    assert rows[0]["id"] == "s-text-1"


def test_sessions_q_search_id(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sessions", "q=cron")
    rows = json.loads(resp.body)
    assert {r["id"] for r in rows} == {"s-cron-1"}


def test_sessions_q_special_chars_escaped(ctx: ApiContext):
    # A literal '%' in q should not act as a LIKE wildcard. No seeded
    # row has '%' in any of its searchable columns so we expect zero
    # matches; without escaping this would match every row.
    resp = dispatch(ctx, "GET", "/api/sessions", "q=%25")  # %25 = '%'
    rows = json.loads(resp.body)
    assert rows == []


# ─────────────────────────────────────────────────────────────────────────
# /api/sessions/<sid>
# ─────────────────────────────────────────────────────────────────────────

def test_session_detail_includes_tools(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sessions/s-voice-1", "")
    assert resp.status == 200
    body = json.loads(resp.body)
    assert body["id"] == "s-voice-1"
    assert body["outcome"] == "success"
    assert "tool_versions" in body
    assert isinstance(body["tool_versions"], list)
    assert any(t["tool_name"] == "run_python" for t in body["tool_versions"])


def test_session_detail_404(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sessions/does-not-exist", "")
    assert resp.status == 404
    assert "error" in json.loads(resp.body)


# ─────────────────────────────────────────────────────────────────────────
# /api/events
# ─────────────────────────────────────────────────────────────────────────

def test_events_list_basic(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/events", "session=s-voice-1")
    assert resp.status == 200
    events = json.loads(resp.body)
    assert len(events) == 2
    # Ordered by id ASC.
    assert events[0]["type"] == "session_start"
    assert events[1]["type"] == "llm_request"
    # jsonl_byte_offset is present.
    assert events[0]["jsonl_byte_offset"] == 0
    assert events[1]["jsonl_byte_offset"] > 0


def test_events_missing_session_param(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/events", "")
    assert resp.status == 400


def test_events_unknown_session_returns_empty(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/events", "session=ghost")
    assert resp.status == 200
    assert json.loads(resp.body) == []


def test_events_since_id_filter(ctx: ApiContext):
    # Pull all events first to learn the ids.
    resp = dispatch(ctx, "GET", "/api/events", "session=s-voice-1")
    all_events = json.loads(resp.body)
    first_id = all_events[0]["id"]
    resp2 = dispatch(ctx, "GET", "/api/events", f"session=s-voice-1&since={first_id}")
    rest = json.loads(resp2.body)
    assert len(rest) == 1
    assert rest[0]["id"] > first_id


def test_events_bad_since_param(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/events", "session=s-voice-1&since=abc")
    assert resp.status == 400


def test_events_body_inline(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/events", "session=s-voice-1&body_inline=1")
    events = json.loads(resp.body)
    assert len(events) == 2
    for ev in events:
        assert "body" in ev
        assert ev["body"] is not None
        # The body matches the events we seeded.
        assert ev["body"]["session_id"] == "s-voice-1"
        assert ev["body"]["type"] == ev["type"]


def test_events_body_inline_off_by_default(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/events", "session=s-voice-1")
    events = json.loads(resp.body)
    for ev in events:
        # 'body' key not added when body_inline is off.
        assert "body" not in ev


# ─────────────────────────────────────────────────────────────────────────
# /api/traces/latest
# ─────────────────────────────────────────────────────────────────────────

def test_latest_trace_endpoint_returns_session_with_inline_events(ctx: ApiContext):
    resp = dispatch(
        ctx,
        "GET",
        "/api/traces/latest",
        urlencode({"source": "chat_voice", "limit": "1", "body_inline": "1"}),
    )

    assert resp.status == 200
    payload = json.loads(resp.body)
    assert payload["sessions"][0]["session"]["id"] == "s-voice-1"
    assert payload["sessions"][0]["events"][0]["body"]["type"] == "session_start"
    assert payload["sessions"][0]["events"][1]["body"]["type"] == "llm_request"


# ─────────────────────────────────────────────────────────────────────────
# Version table endpoints
# ─────────────────────────────────────────────────────────────────────────

def test_sp_versions_list(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sp_versions", "")
    rows = json.loads(resp.body)
    # 2 sp rows seeded (active + draft).
    assert len(rows) == 2
    # Newest first.
    assert rows[0]["id"] > rows[1]["id"]


def test_sp_versions_filter_by_layer(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sp_versions", "layer_name=DEFAULT_AGENT_IDENTITY")
    rows = json.loads(resp.body)
    assert len(rows) == 2
    for r in rows:
        assert r["layer_name"] == "DEFAULT_AGENT_IDENTITY"


def test_sp_versions_filter_by_status(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/sp_versions", "status=draft")
    rows = json.loads(resp.body)
    assert len(rows) == 1
    assert rows[0]["status"] == "draft"


def test_tool_sp_versions_list(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/tool_sp_versions", "")
    rows = json.loads(resp.body)
    assert len(rows) == 1
    assert rows[0]["tool_name"] == "run_python"


def test_memory_snapshots_list(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/memory_snapshots", "")
    rows = json.loads(resp.body)
    assert len(rows) == 1


def test_trigger_rule_sets_list(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/trigger_rule_sets", "")
    rows = json.loads(resp.body)
    assert len(rows) == 1


def test_active_versions_returns_all(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/active_versions", "")
    rows = json.loads(resp.body)
    # 4 active pointers seeded (sp + tool_sp + memory + triggers).
    kinds = {r["kind"] for r in rows}
    assert kinds == {"sp", "tool_sp", "memory_snapshot", "trigger_rule_set"}


# ─────────────────────────────────────────────────────────────────────────
# /api/metrics
# ─────────────────────────────────────────────────────────────────────────

def test_metrics_shape(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/metrics", "")
    assert resp.status == 200
    m = json.loads(resp.body)
    # All required keys present.
    for k in (
        "count_24h", "count_7d",
        "success_rate_24h", "avg_latency_ms_24h",
        "by_source_24h", "now_ms",
    ):
        assert k in m
    # Test data is from 2001 — well outside 24h/7d of now — so counts
    # are zero and rate is None.
    assert m["count_24h"] == 0
    assert m["count_7d"] == 0
    assert m["success_rate_24h"] is None


def test_metrics_within_window(tmp_path: Path):
    """A session in the last 24h shows up in the rolling-window count."""
    data_root = tmp_path
    conn = init_storage(data_root)
    try:
        now_ms = int(time.time() * 1000)
        record_trace_session(
            conn, session_id="recent", source="chat_voice",
            started_at_ms=now_ms - 1000, model="m",
            jsonl_path="x.jsonl",
        )
        update_trace_session_end(
            conn, session_id="recent", ended_at_ms=now_ms,
            outcome="success", total_elapsed_ms=1000,
        )
    finally:
        conn.close()
    ctx = ApiContext(
        db_path=data_root / "state.db", data_root=data_root,
        started_at=time.time(),
    )
    resp = dispatch(ctx, "GET", "/api/metrics", "")
    m = json.loads(resp.body)
    assert m["count_24h"] == 1
    assert m["count_7d"] == 1
    assert m["success_rate_24h"] == 1.0
    assert m["by_source_24h"] == {"chat_voice": 1}


# ─────────────────────────────────────────────────────────────────────────
# Settings/product shell API routes that do not require trace DB access.
# ─────────────────────────────────────────────────────────────────────────

def test_dispatch_connectors_endpoint_without_trace_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    (tmp_path / "capture-buffer").mkdir()
    (tmp_path / "capture-buffer" / "a.png").write_bytes(b"x")

    ctx = ApiContext(
        db_path=tmp_path / "missing.db",
        data_root=tmp_path,
        started_at=time.time(),
    )
    resp = dispatch(ctx, "GET", "/api/connectors", "")

    assert resp.status == 200
    rows = json.loads(resp.body)
    assert [row["name"] for row in rows] == [
        "feishu",
        "screen",
        "calendar",
        "reminders",
        "microphone",
    ]
    screen = next(row for row in rows if row["name"] == "screen")
    assert screen["status"] == "active"


def test_dispatch_today_actions_endpoint_without_trace_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    ctx = ApiContext(
        db_path=tmp_path / "missing.db",
        data_root=tmp_path,
        started_at=time.time(),
    )

    resp = dispatch(ctx, "GET", "/api/today/actions", "")

    assert resp.status == 200
    assert json.loads(resp.body) == []


def test_dispatch_today_coming_up_endpoint_without_trace_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    ctx = ApiContext(
        db_path=tmp_path / "missing.db",
        data_root=tmp_path,
        started_at=time.time(),
    )

    resp = dispatch(ctx, "GET", "/api/today/coming-up", "days=3")

    assert resp.status == 200
    body = json.loads(resp.body)
    assert body["status"] == "needs_sync"
    assert body["days"] == 3


def test_dispatch_today_coming_up_endpoint_defaults_to_three_days(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    ctx = ApiContext(
        db_path=tmp_path / "missing.db",
        data_root=tmp_path,
        started_at=time.time(),
    )

    resp = dispatch(ctx, "GET", "/api/today/coming-up", "")

    assert resp.status == 200
    body = json.loads(resp.body)
    assert body["status"] == "needs_sync"
    assert body["days"] == 3


def test_dispatch_today_coming_up_refresh_allows_post(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    from observability import editor as editor_mod

    calls = []

    def fake_refresh(*, days: int = 7):
        calls.append(days)
        return 200, {"status": "empty", "items": [], "days": days}

    monkeypatch.setattr(editor_mod, "handle_POST_today_coming_up_refresh", fake_refresh)
    ctx = ApiContext(
        db_path=tmp_path / "missing.db",
        data_root=tmp_path,
        started_at=time.time(),
    )

    resp = dispatch(ctx, "POST", "/api/today/coming-up/refresh", "days=2")

    assert resp.status == 200
    assert calls == [2]
    assert json.loads(resp.body)["status"] == "empty"


def test_dispatch_jobs_endpoint_and_actions_without_trace_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    from cron import jobs as cron_jobs

    calls: List[Tuple[str, object]] = []
    sample = {
        "id": "user_news",
        "name": "AI 进展日报",
        "kind": "user_cron",
        "prompt": "每天早上 9 点写 AI 进展日报",
        "schedule_display": "每天 09:00",
        "enabled": True,
        "state": "scheduled",
        "next_run_at": "2026-06-11T09:00:00+08:00",
        "last_run_at": None,
        "last_status": None,
        "last_error": None,
    }

    monkeypatch.setattr(
        cron_jobs,
        "list_jobs",
        lambda include_disabled=False: calls.append(("list", include_disabled)) or [sample],
    )
    monkeypatch.setattr(
        cron_jobs,
        "pause_job",
        lambda job_id: calls.append(("pause", job_id)) or {**sample, "enabled": False, "state": "paused"},
    )
    monkeypatch.setattr(
        cron_jobs,
        "resume_job",
        lambda job_id: calls.append(("resume", job_id)) or sample,
    )
    monkeypatch.setattr(
        cron_jobs,
        "trigger_job",
        lambda job_id: calls.append(("run", job_id)) or {**sample, "next_run_at": "2026-06-10T01:05:00+08:00"},
    )
    monkeypatch.setattr(
        cron_jobs,
        "remove_job",
        lambda job_id: calls.append(("delete", job_id)) or True,
    )

    ctx = ApiContext(
        db_path=tmp_path / "missing.db",
        data_root=tmp_path,
        started_at=time.time(),
    )

    resp = dispatch(ctx, "GET", "/api/jobs", "include_disabled=true")
    assert resp.status == 200
    body = json.loads(resp.body)
    assert body["jobs"][0]["id"] == "user_news"
    assert calls[-1] == ("list", True)

    for action in ("pause", "resume", "run"):
        resp = dispatch(ctx, "POST", f"/api/jobs/user_news/{action}", "")
        assert resp.status == 200
        assert json.loads(resp.body)["job"]["id"] == "user_news"

    resp = dispatch(ctx, "DELETE", "/api/jobs/user_news", "")
    assert resp.status == 200
    assert json.loads(resp.body)["ok"] is True
    assert calls[-4:] == [
        ("pause", "user_news"),
        ("resume", "user_news"),
        ("run", "user_news"),
        ("delete", "user_news"),
    ]


# ─────────────────────────────────────────────────────────────────────────
# /api/<sid>.jsonl raw stream
# ─────────────────────────────────────────────────────────────────────────

def test_session_jsonl_stream(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/s-voice-1.jsonl", "")
    assert resp.status == 200
    assert resp.content_type.startswith("application/x-ndjson")
    # Body decodes as two JSON lines.
    text = resp.body.decode("utf-8")
    lines = [ln for ln in text.split("\n") if ln.strip()]
    assert len(lines) == 2
    for ln in lines:
        json.loads(ln)


def test_session_jsonl_unknown_session(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/ghost.jsonl", "")
    assert resp.status == 404


def test_session_jsonl_missing_file(tmp_path: Path):
    """A session row exists but its jsonl_path file doesn't."""
    data_root = tmp_path
    conn = init_storage(data_root)
    try:
        record_trace_session(
            conn, session_id="orphan", source="chat_voice",
            started_at_ms=1, jsonl_path=str(tmp_path / "absent.jsonl"),
        )
    finally:
        conn.close()
    ctx = ApiContext(
        db_path=data_root / "state.db", data_root=data_root,
        started_at=time.time(),
    )
    resp = dispatch(ctx, "GET", "/api/orphan.jsonl", "")
    assert resp.status == 404


# ─────────────────────────────────────────────────────────────────────────
# Routing + method
# ─────────────────────────────────────────────────────────────────────────

def test_unknown_route_404(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/api/nonexistent", "")
    assert resp.status == 404
    body = json.loads(resp.body)
    assert "error" in body


def test_unknown_root_404(ctx: ApiContext):
    resp = dispatch(ctx, "GET", "/", "")
    assert resp.status == 404


def test_post_rejected(ctx: ApiContext):
    resp = dispatch(ctx, "POST", "/api/sessions", "")
    assert resp.status == 405


def test_session_detail_subpath_404(ctx: ApiContext):
    # /api/sessions/a/b should not silently match.
    resp = dispatch(ctx, "GET", "/api/sessions/a/b", "")
    assert resp.status == 404


# ─────────────────────────────────────────────────────────────────────────
# DB not initialised → 503
# ─────────────────────────────────────────────────────────────────────────

def test_routes_503_when_db_missing(tmp_path: Path):
    """If state.db doesn't exist, data routes return 503 instead of 500."""
    ctx = ApiContext(
        db_path=tmp_path / "missing.db",
        data_root=tmp_path, started_at=time.time(),
    )
    resp = dispatch(ctx, "GET", "/api/sessions", "")
    assert resp.status == 503
    assert "error" in json.loads(resp.body)


# ─────────────────────────────────────────────────────────────────────────
# End-to-end: real HTTP server on a random port
# ─────────────────────────────────────────────────────────────────────────

def _pick_free_port() -> int:
    """Bind a transient socket to grab a free port, then close it.

    There's a tiny TOCTOU window before the server claims the port —
    not a problem in test contention; we'd need to retry only under
    extreme load.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_http_e2e_health(seeded_db: Tuple[Path, Path]):
    """Start a real server, hit /health via urllib, shut down."""
    data_root, db_path = seeded_db
    port = _pick_free_port()
    server, thread = start_api_server(
        host="127.0.0.1", port=port,
        data_root=data_root, db_path=db_path,
        background=True,
    )
    try:
        url = f"http://127.0.0.1:{port}/health"
        with urllib.request.urlopen(url, timeout=2.0) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
        assert body["ok"] is True
    finally:
        shutdown_server(server, thread)


def test_http_e2e_sessions_and_404(seeded_db: Tuple[Path, Path]):
    data_root, db_path = seeded_db
    port = _pick_free_port()
    server, thread = start_api_server(
        host="127.0.0.1", port=port,
        data_root=data_root, db_path=db_path,
        background=True,
    )
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/sessions?limit=5", timeout=2.0,
        ) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
            assert isinstance(body, list)
            assert len(body) >= 1

        # 404 path
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/nonexistent", timeout=2.0,
            )
        assert excinfo.value.code == 404
        body = json.loads(excinfo.value.read().decode("utf-8"))
        assert "error" in body
    finally:
        shutdown_server(server, thread)


def test_http_e2e_method_405(seeded_db: Tuple[Path, Path]):
    """A POST against a read-only endpoint returns 405."""
    data_root, db_path = seeded_db
    port = _pick_free_port()
    server, thread = start_api_server(
        host="127.0.0.1", port=port,
        data_root=data_root, db_path=db_path,
        background=True,
    )
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/sessions",
            method="POST", data=b"{}",
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(req, timeout=2.0)
        assert excinfo.value.code == 405
    finally:
        shutdown_server(server, thread)


def test_http_e2e_jsonl_content_type(seeded_db: Tuple[Path, Path]):
    data_root, db_path = seeded_db
    port = _pick_free_port()
    server, thread = start_api_server(
        host="127.0.0.1", port=port,
        data_root=data_root, db_path=db_path,
        background=True,
    )
    try:
        url = f"http://127.0.0.1:{port}/api/s-voice-1.jsonl"
        with urllib.request.urlopen(url, timeout=2.0) as resp:
            ct = resp.headers.get("Content-Type", "")
            assert ct.startswith("application/x-ndjson")
            body = resp.read().decode("utf-8")
        lines = [ln for ln in body.split("\n") if ln.strip()]
        assert len(lines) == 2
        for ln in lines:
            json.loads(ln)  # each line valid JSON
    finally:
        shutdown_server(server, thread)
