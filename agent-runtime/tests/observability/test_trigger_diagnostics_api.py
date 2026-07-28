from __future__ import annotations

from pathlib import Path

import json

from observability.api import dispatch
from observability.api_routes import ApiContext
from observability.editor import handle_GET_trigger_diagnostics
from observability.storage import (
    init_storage,
    record_trace_session,
    update_trace_session_end,
)


def test_trigger_diagnostics_returns_failed_trigger_sessions(tmp_path: Path) -> None:
    conn = init_storage(tmp_path)
    try:
        record_trace_session(
            conn,
            session_id="failed-trigger",
            source="trigger:feishu",
            started_at_ms=3_000,
            jsonl_path="/dev/null/failed.jsonl",
            rule_id="r1",
            backend="our_agent",
        )
        update_trace_session_end(
            conn,
            session_id="failed-trigger",
            ended_at_ms=3_100,
            outcome="failed",
            final_response_preview="prompt_build: ValueError: template explode",
            total_turns=0,
        )
        record_trace_session(
            conn,
            session_id="successful-trigger",
            source="trigger:feishu",
            started_at_ms=2_000,
            jsonl_path="/dev/null/success.jsonl",
            rule_id="r1",
            backend="our_agent",
        )
        update_trace_session_end(
            conn,
            session_id="successful-trigger",
            ended_at_ms=2_100,
            outcome="success",
            final_response_preview="ok",
            total_turns=1,
        )
        record_trace_session(
            conn,
            session_id="failed-chat",
            source="chat_text",
            started_at_ms=1_000,
            jsonl_path="/dev/null/chat.jsonl",
        )
        update_trace_session_end(
            conn,
            session_id="failed-chat",
            ended_at_ms=1_100,
            outcome="failed",
            final_response_preview="chat failed",
            total_turns=0,
        )

        status, body = handle_GET_trigger_diagnostics(conn, rule_id="r1")

        assert status == 200
        assert body["rule_id"] == "r1"
        assert [row["id"] for row in body["diagnostics"]] == ["failed-trigger"]
        diagnostic = body["diagnostics"][0]
        assert diagnostic["source"] == "trigger:feishu"
        assert diagnostic["outcome"] == "failed"
        assert diagnostic["backend"] == "our_agent"
        assert "template explode" in diagnostic["final_response_preview"]
    finally:
        conn.close()


def test_trigger_diagnostics_api_dispatch_route(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    conn = init_storage(tmp_path, db_path=db_path)
    try:
        record_trace_session(
            conn,
            session_id="failed-trigger",
            source="trigger:memory",
            started_at_ms=4_000,
            jsonl_path="/dev/null/failed.jsonl",
            rule_id="memory-rule",
            backend="our_agent",
        )
        update_trace_session_end(
            conn,
            session_id="failed-trigger",
            ended_at_ms=4_100,
            outcome="failed",
            final_response_preview="validation failed",
            total_turns=0,
        )
        conn.commit()
    finally:
        conn.close()

    response = dispatch(
        ctx=ApiContext(db_path=db_path, data_root=tmp_path, started_at=0.0),
        method="GET",
        path="/api/triggers/diagnostics",
        query_string="rule_id=memory-rule",
    )

    assert response.status == 200
    payload = json.loads(response.body.decode("utf-8"))
    assert payload["rule_id"] == "memory-rule"
    assert [row["id"] for row in payload["diagnostics"]] == ["failed-trigger"]
