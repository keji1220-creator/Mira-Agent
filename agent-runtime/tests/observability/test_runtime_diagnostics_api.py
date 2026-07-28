from __future__ import annotations

import json
from pathlib import Path

from observability.api import dispatch
from observability.api_routes import ApiContext
from observability.editor import handle_GET_run_profile_tools
from observability.viewer_server import ViewerHandler


def test_run_profile_tools_handler_exposes_beta_session_matrix() -> None:
    status, body = handle_GET_run_profile_tools()

    assert status == 200
    assert body["diagnostics"]["ok"] is True
    assert body["diagnostics"]["violations"] == []
    assert set(body["profiles"]) == {
        "chat",
        "hotkey_voice",
        "user_cron",
        "heartbeat",
        "trigger",
        "hourly_dream",
        "daily_dream",
        "system_cron_ingest",
    }
    for profile_name in ("chat", "heartbeat", "user_cron"):
        profile = body["profiles"][profile_name]
        assert profile["visibility"] == "normal"
        assert profile["enabled_toolsets"] is None
        assert "cronjob" in profile["tool_names"]
        assert "delegate_task" in profile["tool_names"]
        assert "emit_surface_event" in profile["tool_names"]
        assert "memory_search" in profile["tool_names"]
        assert "semantic_memory_write" in profile["tool_names"]
        assert profile["diagnostics"]["missing_required_tools"] == []
        assert profile["diagnostics"]["leaked_disallowed_tools"] == []

    for profile_name in ("hourly_dream", "daily_dream"):
        profile = body["profiles"][profile_name]
        assert profile["visibility"] == "hidden"
        assert "memory_search" in profile["tool_names"]
        assert "session_search" in profile["tool_names"]
        assert "semantic_memory_write" in profile["tool_names"]
        assert "emit_surface_event" not in profile["tool_names"]
        assert "cronjob" not in profile["tool_names"]
        assert profile["diagnostics"]["missing_required_tools"] == []
        assert profile["diagnostics"]["leaked_disallowed_tools"] == []

    trigger = body["profiles"]["trigger"]
    assert trigger["visibility"] == "normal"
    assert trigger["enabled_toolsets"] == ["memory", "session_search", "surface"]
    assert "emit_surface_event" in trigger["tool_names"]
    assert "cronjob" not in trigger["tool_names"]
    assert trigger["diagnostics"]["missing_required_tools"] == []
    assert trigger["diagnostics"]["leaked_disallowed_tools"] == []
    assert body["profiles"]["system_cron_ingest"]["tool_names"] == []


def test_run_profile_tools_api_dispatch_route(tmp_path: Path) -> None:
    ctx = ApiContext(
        db_path=tmp_path / "state.db",
        data_root=tmp_path,
        started_at=0.0,
    )

    response = dispatch(
        ctx=ctx,
        method="GET",
        path="/api/run-profiles/tools",
        query_string="",
    )

    assert response.status == 200
    payload = json.loads(response.body.decode("utf-8"))
    assert "trigger" in payload["profiles"]
    assert "emit_surface_event" in payload["profiles"]["heartbeat"]["tool_names"]


def test_viewer_server_treats_run_profile_tools_as_read_only_settings_api() -> None:
    assert ViewerHandler._is_settings_api_get("/api/run-profiles/tools") is True
