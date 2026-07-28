from __future__ import annotations

import json
import plistlib
import sqlite3
import time
from pathlib import Path

import pytest
import yaml

from observability.api import dispatch
from observability.api_routes import ApiContext
from observability.viewer_server import ViewerHandler


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _write_yaml(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _write_latest_trace(root: Path) -> None:
    started_at_ms = int(time.time() * 1000)
    jsonl_rel = "traces/live/chat_text/2026-05/sess-doctor.jsonl"
    jsonl_path = root / jsonl_rel
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    jsonl_path.write_text(
        "\n".join([
            json.dumps({
                "type": "llm_request",
                "payload": {
                    "content": [
                        {"type": "image_ref", "image_ref": {"path": "capture.png"}},
                    ],
                },
            }),
            json.dumps({
                "type": "llm_response",
                "payload": {"usage": {"input_tokens": 120, "output_tokens": 30}},
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    conn = sqlite3.connect(root / "state.db")
    try:
        conn.execute(
            """
            CREATE TABLE trace_sessions (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                started_at_ms INTEGER NOT NULL,
                outcome TEXT,
                final_response_preview TEXT,
                model TEXT,
                total_input_tokens INTEGER,
                total_output_tokens INTEGER,
                jsonl_path TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO trace_sessions(
                id, source, started_at_ms, outcome, final_response_preview,
                model, total_input_tokens, total_output_tokens, jsonl_path
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "sess-doctor",
                "chat_text",
                started_at_ms,
                "success",
                "ok",
                "kimi-k2.6",
                120,
                30,
                jsonl_rel,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _write_surface_event_db(root: Path) -> None:
    db_path = root / "memory" / "db" / "memory.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE surface_events (
                id TEXT PRIMARY KEY,
                surface_kind TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO surface_events(id, surface_kind, status, created_at)
            VALUES ('surf-1', 'today', 'active', 1779400000000)
            """
        )
        conn.commit()
    finally:
        conn.close()


def _write_launch_agent(user_home: Path, data_root: Path) -> None:
    plist = {
        "Label": "ai.proactive.focusguardian.gateway",
        "ProgramArguments": ["/usr/bin/python3", "-m", "gateway.run"],
        "EnvironmentVariables": {
            "FG_DATA_ROOT": str(data_root),
            "HERMES_HOME": str(data_root),
            "PYTHONPATH": str(Path.cwd() / "agent-runtime"),
            "FG_LLM_PROVIDER": "moonshot-cn",
            "FG_LLM_MODEL": "kimi-k2.6",
            "FG_LLM_BASE_URL": "https://api.moonshot.cn/v1",
        },
        "RunAtLoad": True,
        "KeepAlive": True,
    }
    path = user_home / "Library" / "LaunchAgents" / "ai.proactive.focusguardian.gateway.plist"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(plist))


def _ready_fixture(tmp_path: Path) -> tuple[Path, Path]:
    data_root = tmp_path / "fg"
    user_home = tmp_path / "home"
    _write_json(
        data_root / "config.json",
        {"hermes": {
            "provider": "moonshot-cn",
            "model": "kimi-k2.6",
            "base_url": "https://api.moonshot.cn/v1",
        }},
    )
    _write_launch_agent(user_home, data_root)
    _write_json(
        data_root / "gateway_state.json",
        {
            "gateway_state": "running",
            "active_agents": 0,
            "updated_at": "2026-05-31T10:00:00+00:00",
            "platforms": {"macapp_stdio": {"state": "ready"}},
        },
    )
    _write_json(
        data_root / "memory" / "screen" / "_sync" / "capture_status.json",
        {"ok": True, "state": "capturing", "captured_at": "2026-05-31T10:00:00Z"},
    )
    _write_json(
        data_root / "memory" / "macos_pim" / "_sync" / "last_run.json",
        {
            "ok": True,
            "captured_at": 1_779_400_000_000,
            "domains": {"calendar": 2, "reminders": 1},
            "permissions": {"calendar": "granted", "reminders": "granted"},
        },
    )
    _write_json(
        data_root / "memory" / "microphone" / "_sync" / "permission_status.json",
        {"permission_status": "granted", "captured_at": "2026-05-31T10:00:00Z"},
    )
    _write_json(
        data_root / "memory" / "feishu" / "_sync" / "last_run.json",
        {"ok": True, "captured_at": 1_779_400_000_000, "domains": {"doc": 2}},
    )
    _write_json(
        user_home / ".lark-cli" / "config.json",
        {
            "apps": [{
                "appId": "cli_test",
                "scopes": ["docs:read", "calendar:read"],
                "users": [{"userName": "BetaUser", "accessToken": "secret-token"}],
            }]
        },
    )
    _write_latest_trace(data_root)
    _write_surface_event_db(data_root)
    _write_yaml(
        data_root / "triggers.yaml",
        [{
            "id": "doctor-trigger",
            "source": "feishu",
            "enabled": True,
            "prompt": "Summarize doc",
            "when": {"event": "doc.updated", "doc_token": "doccn..."},
            "cooldown_seconds": 120,
            "backend": "our_agent",
        }],
    )
    return data_root, user_home


def test_beta_doctor_endpoint_reports_unified_readiness_without_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_root, user_home = _ready_fixture(tmp_path)
    monkeypatch.setenv("FG_DATA_ROOT", str(data_root))
    monkeypatch.setenv("HERMES_HOME", str(data_root))
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-secret-do-not-leak")

    response = dispatch(
        ctx=ApiContext(db_path=data_root / "state.db", data_root=data_root, started_at=0.0),
        method="GET",
        path="/api/beta/doctor",
        query_string="",
    )

    assert response.status == 200
    payload = json.loads(response.body.decode("utf-8"))
    assert payload["status"] == "OK"
    checks = {check["id"]: check for check in payload["checks"]}
    assert set(checks) >= {
        "model",
        "launch_agent",
        "daemon",
        "permission_screen",
        "permission_calendar",
        "permission_reminders",
        "permission_microphone",
        "feishu",
        "latest_trace",
        "surface_events",
        "trigger_runtime",
    }
    assert {check["status"] for check in payload["checks"]} == {"OK"}
    assert checks["model"]["key_present"] is True
    assert checks["launch_agent"]["plist_present"] is True
    assert checks["feishu"]["scope_count"] == 2
    assert checks["feishu"]["user_count"] == 1
    assert checks["latest_trace"]["has_usage"] is True
    assert checks["latest_trace"]["has_image_refs"] is True
    assert checks["surface_events"]["active_count"] == 1
    assert checks["trigger_runtime"]["enabled_rules"] == 1
    assert "sk-secret-do-not-leak" not in response.body.decode("utf-8")
    assert "secret-token" not in response.body.decode("utf-8")


def test_beta_doctor_marks_missing_user_side_state_action_required(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_root = tmp_path / "fg"
    user_home = tmp_path / "home"
    _write_json(data_root / "config.json", {"hermes": {"provider": "moonshot-cn"}})
    monkeypatch.setenv("FG_DATA_ROOT", str(data_root))
    monkeypatch.setenv("HERMES_HOME", str(data_root))
    monkeypatch.setenv("HOME", str(user_home))

    response = dispatch(
        ctx=ApiContext(db_path=data_root / "state.db", data_root=data_root, started_at=0.0),
        method="GET",
        path="/api/beta/doctor",
        query_string="",
    )

    assert response.status == 200
    payload = json.loads(response.body.decode("utf-8"))
    assert payload["status"] == "ACTION_REQUIRED"
    checks = {check["id"]: check for check in payload["checks"]}
    assert checks["model"]["status"] == "ACTION_REQUIRED"
    assert checks["launch_agent"]["status"] == "ACTION_REQUIRED"
    assert checks["daemon"]["status"] == "ACTION_REQUIRED"
    assert checks["permission_microphone"]["status"] == "ACTION_REQUIRED"
    assert checks["feishu"]["status"] == "ACTION_REQUIRED"


def test_viewer_server_treats_beta_doctor_as_read_only_settings_api() -> None:
    assert ViewerHandler._is_settings_api_get("/api/beta/doctor") is True
