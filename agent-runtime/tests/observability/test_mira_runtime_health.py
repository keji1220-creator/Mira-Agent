from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import patch


NOW_MS = 1_780_930_000_000


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _write_lark_auth(home: Path) -> None:
    _write_json(
        home / ".lark-cli" / "config.json",
        {
            "apps": [{
                "appId": "cli_test",
                "scopes": ["im:read", "docs:read", "calendar:read", "task:read"],
                "users": [{"userOpenId": "ou_abc", "userName": "Mira Tester"}],
            }]
        },
    )


def _write_jobs(data_root: Path, jobs: list[dict[str, Any]]) -> None:
    _write_json(data_root / "cron" / "jobs.json", {"jobs": jobs})


def _write_screen_index(
    data_root: Path,
    *,
    latest_capture_ms: int,
    latest_timeline_ms: int | None = None,
) -> None:
    db_path = data_root / "memory" / "screen" / "index.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("CREATE TABLE captures (id TEXT PRIMARY KEY, captured_at INTEGER)")
        conn.execute(
            "INSERT INTO captures(id, captured_at) VALUES (?, ?)",
            ("cap-1", latest_capture_ms),
        )
        conn.execute("CREATE TABLE timeline_blocks (id TEXT PRIMARY KEY, window_end INTEGER)")
        if latest_timeline_ms is not None:
            conn.execute(
                "INSERT INTO timeline_blocks(id, window_end) VALUES (?, ?)",
                ("tl-1", latest_timeline_ms),
            )


def _build_report(
    tmp_path: Path,
    *,
    environ: dict[str, str] | None = None,
    expected_commit: str | None = None,
) -> dict[str, Any]:
    try:
        from observability.mira_runtime_health import build_mira_runtime_health_report
    except ModuleNotFoundError as exc:  # pragma: no cover - RED path before A1 exists.
        raise AssertionError("observability.mira_runtime_health is missing") from exc

    return build_mira_runtime_health_report(
        data_root=tmp_path / "fg",
        hermes_home=tmp_path / "hermes",
        user_home=tmp_path / "home",
        environ=environ or {"MOONSHOT_API_KEY": "sk-test"},
        now_ms=NOW_MS,
        expected_commit=expected_commit,
    )


def _checks_by_id(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {check["id"]: check for check in report["checks"]}


def test_runtime_health_reports_app_build_and_active_session_summary(
    tmp_path: Path,
) -> None:
    app_resources = (
        tmp_path
        / "home"
        / "Applications"
        / "FocusGuardian.app"
        / "Contents"
        / "Resources"
    )
    _write_json(
        app_resources / "mira_build_info.json",
        {
            "source_git_commit": "abc123",
            "source_git_dirty": False,
            "built_at": "2026-06-09T00:00:00+08:00",
        },
    )
    _write_json(
        tmp_path / "fg" / "gateway_state.json",
        {
            "gateway_state": "running",
            "active_session_runs": {
                "session-a": {"state": "running", "started_at_ms": NOW_MS - 1_000},
                "session-b": {"state": "running", "started_at_ms": NOW_MS - 2_000},
            },
        },
    )

    report = _build_report(tmp_path, expected_commit="abc123")
    checks = _checks_by_id(report)

    app = checks["app_build"]
    assert app["status"] == "READY"
    assert app["source_git_commit"] == "abc123"
    assert app["expected_commit"] == "abc123"
    assert app["violations"] == []

    sessions = checks["multi_session"]
    assert sessions["status"] == "READY"
    assert sessions["active_run_count"] == 2
    assert sessions["active_session_ids"] == ["session-a", "session-b"]


def test_runtime_health_uses_actual_tool_matrix_not_surface_toolset_fields(
    tmp_path: Path,
) -> None:
    report = _build_report(tmp_path)

    tool_matrix = _checks_by_id(report)["tool_matrix"]
    profiles = tool_matrix["profiles"]

    assert tool_matrix["status"] == "READY"
    for name in ("hourly_dream", "daily_dream"):
        profile = profiles[name]
        assert profile["status"] == "READY"
        assert profile["enabled_toolsets"] == ["memory", "session_search"]
        assert profile["missing_required_tools"] == []
        assert {
            "memory",
            "memory_search",
            "semantic_memory_write",
            "session_search",
        } <= set(profile["required_tools"])
        assert {
            "memory_search",
            "semantic_memory_write",
        } <= set(profile["tool_names"])


def test_runtime_health_reports_screen_partial_when_raw_capture_exists_but_summary_is_stale(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    _write_json(
        data_root / "config.json",
        {"connectors": {"screen": {"enabled": True}}},
    )
    _write_json(
        data_root / "memory" / "screen" / "_sync" / "capture_status.json",
        {
            "ok": False,
            "state": "permission_denied",
            "message": "Screen Recording permission is not granted.",
            "captured_at": "2026-06-09T00:25:55.596+08:00",
        },
    )
    _write_screen_index(
        data_root,
        latest_capture_ms=NOW_MS - 10 * 60 * 1000,
        latest_timeline_ms=NOW_MS - 40 * 24 * 60 * 60 * 1000,
    )

    report = _build_report(tmp_path)
    screen = _checks_by_id(report)["screen_pipeline"]

    assert screen["status"] == "ACTION_REQUIRED"
    assert screen["health_state"] == "partial"
    assert screen["capture_state"] == "permission_denied"
    assert screen["raw_capture_count"] == 1
    assert screen["raw_capture_latest_ms"] == NOW_MS - 10 * 60 * 1000
    assert screen["timeline_latest_ms"] == NOW_MS - 40 * 24 * 60 * 60 * 1000
    assert "screen_capture_permission_denied" in screen["issues"]
    assert "screen_timeline_stale" in screen["issues"]
    assert "Grant Screen Recording permission" in " ".join(screen["remediation"])


def test_runtime_health_counts_capture_buffer_when_screen_index_is_empty(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    _write_json(
        data_root / "config.json",
        {"connectors": {"screen": {"enabled": True}}},
    )
    _write_json(
        data_root / "memory" / "screen" / "_sync" / "capture_status.json",
        {
            "ok": True,
            "state": "capturing",
            "message": "Screen capture is writing fresh screenshots.",
            "captured_at": NOW_MS,
        },
    )
    _write_json(
        data_root / "memory" / "screen" / "_sync" / "last_run.json",
        {
            "ok": True,
            "captured_at": NOW_MS,
            "domains": {"summary": 1},
            "written": 1,
            "errors": [],
        },
    )
    shot = data_root / "capture-buffer" / "shot.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    os.utime(shot, (NOW_MS / 1000, NOW_MS / 1000))

    report = _build_report(tmp_path)
    screen = _checks_by_id(report)["screen_pipeline"]

    assert screen["status"] == "READY"
    assert screen["health_state"] == "ready"
    assert screen["raw_capture_count"] == 1
    assert screen["capture_buffer_count"] == 1
    assert screen["raw_capture_latest_ms"] == NOW_MS
    assert screen["issues"] == []


def test_runtime_health_classifies_recent_model_quota_errors(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    _write_jobs(
        data_root,
        [
            {
                "id": "fg.heartbeat",
                "enabled": True,
                "last_status": "error",
                "last_error": (
                    "RuntimeError: HTTP 429: account is suspended due to "
                    "insufficient balance, please recharge your account"
                ),
                "last_run_at": "2026-06-09T00:25:00+08:00",
                "metadata": {"session_kind": "heartbeat"},
            },
        ],
    )

    report = _build_report(tmp_path, environ={
        "FG_LLM_PROVIDER": "moonshot-cn",
        "FG_LLM_MODEL": "kimi-k2.6",
        "MOONSHOT_API_KEY": "sk-test",
    })
    checks = _checks_by_id(report)
    provider = checks["model_provider"]
    cron = checks["cron_jobs"]

    assert provider["status"] == "BLOCKED"
    assert "model_quota_or_billing" in provider["issues"]
    assert provider["recent_runtime_errors"][0]["job_id"] == "fg.heartbeat"
    assert provider["recent_runtime_errors"][0]["error_kind"] == "model_quota_or_billing"
    assert cron["jobs"][0]["error_kind"] == "model_quota_or_billing"
    assert "Recharge or switch the configured model provider" in " ".join(provider["remediation"])


def test_runtime_health_treats_model_auth_errors_as_provider_blockers(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    _write_jobs(
        data_root,
        [
            {
                "id": "fg.dream_hourly",
                "enabled": True,
                "last_status": "error",
                "last_error": "RuntimeError: HTTP 401: Invalid Authentication",
                "last_run_at": "2026-06-09T00:25:00+08:00",
                "metadata": {"session_kind": "hourly_dream"},
            },
        ],
    )

    report = _build_report(tmp_path, environ={
        "FG_LLM_PROVIDER": "moonshot-cn",
        "FG_LLM_MODEL": "kimi-k2.6",
        "MOONSHOT_API_KEY": "sk-test",
    })
    provider = _checks_by_id(report)["model_provider"]

    assert provider["status"] == "BLOCKED"
    assert "model_auth" in provider["issues"]
    assert provider["recent_runtime_errors"][0]["error_kind"] == "auth_required"


def test_runtime_health_ignores_legacy_fg_managed_jobs_from_hermes_home(
    tmp_path: Path,
) -> None:
    _write_json(
        tmp_path / "hermes" / "cron" / "jobs.json",
        {
            "jobs": [
                {
                    "id": "fg.heartbeat",
                    "enabled": True,
                    "last_status": "error",
                    "last_error": "RuntimeError: HTTP 401: Invalid Authentication",
                    "last_run_at": "2026-06-09T00:25:00+08:00",
                    "metadata": {
                        "fg_managed": True,
                        "session_kind": "heartbeat",
                    },
                },
            ],
        },
    )
    _write_jobs(tmp_path / "fg", [])

    report = _build_report(
        tmp_path,
        environ={
            "FG_LLM_PROVIDER": "moonshot-cn",
            "FG_LLM_MODEL": "kimi-k2.6",
            "MOONSHOT_API_KEY": "sk-test",
        },
    )
    checks = _checks_by_id(report)

    assert checks["model_provider"]["status"] == "READY"
    assert checks["model_provider"]["recent_runtime_errors"] == []
    assert checks["cron_jobs"]["jobs"] == []


def test_runtime_health_keeps_non_fg_hermes_jobs_visible(
    tmp_path: Path,
) -> None:
    _write_json(
        tmp_path / "hermes" / "cron" / "jobs.json",
        {
            "jobs": [
                {
                    "id": "user_research_job",
                    "enabled": True,
                    "last_status": "error",
                    "last_error": "RuntimeError: HTTP 401: Invalid Authentication",
                    "last_run_at": "2026-06-09T00:25:00+08:00",
                    "metadata": {"session_kind": "user_cron"},
                },
            ],
        },
    )
    _write_jobs(tmp_path / "fg", [])

    report = _build_report(
        tmp_path,
        environ={
            "FG_LLM_PROVIDER": "moonshot-cn",
            "FG_LLM_MODEL": "kimi-k2.6",
            "MOONSHOT_API_KEY": "sk-test",
        },
    )
    checks = _checks_by_id(report)

    assert checks["model_provider"]["status"] == "BLOCKED"
    assert checks["model_provider"]["recent_runtime_errors"][0]["job_id"] == "user_research_job"
    assert checks["cron_jobs"]["jobs"][0]["id"] == "user_research_job"


def test_runtime_health_recognizes_mira_kimi_keychain_source(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    _write_json(
        data_root / "config.json",
        {
            "hermes": {
                "provider": "moonshot-cn",
                "model": "kimi-k2.6",
                "base_url": "https://api.moonshot.cn/v1",
            }
        },
    )

    with patch(
        "observability.mira_runtime_health._read_macos_keychain_password",
        return_value="sk-keychain-product",
    ):
        report = _build_report(tmp_path, environ={})
    provider = _checks_by_id(report)["model_provider"]

    assert provider["status"] == "READY"
    assert provider["key_present"] is True
    assert "keychain:MiraKimiAPIKey" in provider["key_sources"]
    assert "key" not in provider["missing"]


def test_runtime_health_recognizes_llm_api_key_for_product_kimi(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    _write_json(
        data_root / "config.json",
        {
            "hermes": {
                "provider": "moonshot-cn",
                "model": "kimi-k2.6",
                "base_url": "https://api.moonshot.cn/v1",
            },
            "llm": {
                "provider": "moonshot",
                "api_key": "sk-llm-open-platform",
            },
        },
    )

    with patch(
        "observability.mira_runtime_health._read_macos_keychain_password",
        return_value="",
    ), patch(
        "tools.external_provider_credentials._read_macos_keychain_password",
        return_value="",
    ):
        report = _build_report(tmp_path, environ={})
    provider = _checks_by_id(report)["model_provider"]

    assert provider["status"] == "READY"
    assert provider["key_present"] is True
    assert "config:llm.api_key" in provider["key_sources"]
    assert "key" not in provider["missing"]


def test_runtime_health_reports_external_tool_provider_key_status(
    tmp_path: Path,
) -> None:
    with patch(
        "observability.mira_runtime_health._read_macos_keychain_password",
        return_value="",
    ), patch(
        "tools.external_provider_credentials._read_macos_keychain_password",
        return_value="",
    ):
        report = _build_report(
            tmp_path,
            environ={
                "MOONSHOT_API_KEY": "sk-test",
                "VOLC_SEARCH_API_KEY": "volc-search-test",
                "FIECRAWL_API_KEY": "fc-test",
                "SEEDREAM_API_KEY": "ark-test",
            },
        )
    external = _checks_by_id(report)["external_tool_providers"]
    providers = external["providers"]

    assert external["status"] == "READY"
    assert providers["volc_search"]["status"] == "READY"
    assert providers["volc_search"]["key_sources"] == ["env:VOLC_SEARCH_API_KEY"]
    assert providers["fiecrawl"]["status"] == "READY"
    assert providers["fiecrawl"]["key_sources"] == ["env:FIECRAWL_API_KEY"]
    assert providers["seedream"]["status"] == "READY"
    assert providers["seedream"]["key_sources"] == ["env:SEEDREAM_API_KEY"]
    assert "volc-search-test" not in json.dumps(external, ensure_ascii=False)
    assert "fc-test" not in json.dumps(external, ensure_ascii=False)
    assert "ark-test" not in json.dumps(external, ensure_ascii=False)


def test_runtime_health_reports_missing_external_tool_provider_keys(
    tmp_path: Path,
) -> None:
    with patch(
        "observability.mira_runtime_health._read_macos_keychain_password",
        return_value="",
    ), patch(
        "tools.external_provider_credentials._read_macos_keychain_password",
        return_value="",
    ):
        report = _build_report(tmp_path)
    external = _checks_by_id(report)["external_tool_providers"]

    assert external["status"] == "ACTION_REQUIRED"
    assert sorted(external["missing"]) == ["fiecrawl", "seedream", "volc_search"]
    assert external["providers"]["volc_search"]["missing"] == ["key"]


def test_runtime_health_reports_feishu_ingest_enabled_while_connector_disabled(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    _write_json(
        data_root / "config.json",
        {"connectors": {"feishu": {"enabled": False}}},
    )
    _write_jobs(
        data_root,
        [
            {
                "id": "feishu_ingest_docs",
                "enabled": True,
                "last_status": "ok",
                "metadata": {"connector": "feishu", "role": "memory_ingest"},
            },
            {
                "id": "feishu_ingest_task",
                "enabled": True,
                "last_status": "ok",
                "metadata": {"connector": "feishu", "role": "memory_ingest"},
            },
        ],
    )

    report = _build_report(tmp_path)
    feishu = _checks_by_id(report)["connectors"]["connectors"]["feishu"]

    assert feishu["status"] == "ACTION_REQUIRED"
    assert "ingest_enabled_while_connector_disabled" in feishu["issues"]
    assert "auth" not in feishu["core_blockers"]
    assert feishu["enabled_ingest_jobs_while_disabled"] == [
        "feishu_ingest_docs",
        "feishu_ingest_task",
    ]


def test_runtime_health_reports_macos_pim_tcc_permission_errors(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    _write_json(
        data_root / "config.json",
        {"connectors": {"macos_pim": {"enabled": True}}},
    )
    _write_jobs(
        data_root,
        [
            {
                "id": "macos_pim_ingest_calendar",
                "enabled": True,
                "last_status": "error",
                "last_error": "calendar: PERMISSION_DENIED: macos_pim: calendar access not granted in TCC",
            },
            {
                "id": "macos_pim_ingest_reminders",
                "enabled": True,
                "last_status": "error",
                "last_error": "reminders: PERMISSION_DENIED: macos_pim: reminders access not granted in TCC",
            },
        ],
    )

    report = _build_report(tmp_path)
    checks = _checks_by_id(report)
    macos_pim = checks["connectors"]["connectors"]["macos_pim"]
    cron = checks["cron_jobs"]

    assert macos_pim["status"] == "ACTION_REQUIRED"
    assert macos_pim["domain_status"]["calendar"]["status"] == "ACTION_REQUIRED"
    assert macos_pim["domain_status"]["reminders"]["status"] == "ACTION_REQUIRED"
    assert "tcc_permission" in macos_pim["issues"]
    assert {job["error_kind"] for job in cron["jobs"]} == {"tcc_permission"}


def test_runtime_health_treats_feishu_mail_and_okr_as_optional_degraded(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "fg"
    user_home = tmp_path / "home"
    _write_json(
        data_root / "config.json",
        {"connectors": {"feishu": {"enabled": True}}},
    )
    _write_lark_auth(user_home)
    _write_jobs(
        data_root,
        [
            {
                "id": "feishu_ingest_docs",
                "enabled": True,
                "last_status": "ok",
                "metadata": {"connector": "feishu", "role": "memory_ingest"},
            },
            {
                "id": "feishu_ingest_drive",
                "enabled": True,
                "last_status": "ok",
                "metadata": {"connector": "feishu", "role": "memory_ingest"},
            },
            {
                "id": "feishu_ingest_wiki",
                "enabled": True,
                "last_status": "ok",
                "metadata": {"connector": "feishu", "role": "memory_ingest"},
            },
            {
                "id": "feishu_ingest_calendar",
                "enabled": True,
                "last_status": "ok",
                "metadata": {"connector": "feishu", "role": "memory_ingest"},
            },
            {
                "id": "feishu_ingest_task",
                "enabled": True,
                "last_status": "ok",
                "metadata": {"connector": "feishu", "role": "memory_ingest"},
            },
            {
                "id": "feishu_ingest_vc",
                "enabled": True,
                "last_status": "ok",
                "metadata": {"connector": "feishu", "role": "memory_ingest"},
            },
            {
                "id": "feishu_ingest_minutes",
                "enabled": True,
                "last_status": "ok",
                "metadata": {"connector": "feishu", "role": "memory_ingest"},
            },
            {
                "id": "feishu_ingest_mail",
                "enabled": True,
                "last_status": "error",
                "last_error": "mail service is not enabled for this user",
                "metadata": {"connector": "feishu", "role": "memory_ingest"},
            },
            {
                "id": "feishu_ingest_okr",
                "enabled": True,
                "last_status": "error",
                "last_error": "required flag user-id is missing",
                "metadata": {"connector": "feishu", "role": "memory_ingest"},
            },
        ],
    )

    report = _build_report(tmp_path)
    feishu = _checks_by_id(report)["connectors"]["connectors"]["feishu"]

    assert feishu["status"] == "DEGRADED"
    assert feishu["core_status"] == "READY"
    assert feishu["core_blockers"] == []
    assert feishu["optional_domains"]["mail"]["status"] == "DEGRADED"
    assert feishu["optional_domains"]["okr"]["status"] == "DEGRADED"
    assert "mail" in feishu["optional_degraded_domains"]
    assert "okr" in feishu["optional_degraded_domains"]


def test_runtime_health_script_outputs_json_report(
    tmp_path: Path,
    capsys: Any,
) -> None:
    try:
        from scripts.mira_runtime_health import main
    except ModuleNotFoundError as exc:  # pragma: no cover - RED path before CLI exists.
        raise AssertionError("scripts.mira_runtime_health is missing") from exc

    code = main([
        "--data-root",
        str(tmp_path / "fg"),
        "--hermes-home",
        str(tmp_path / "hermes"),
        "--user-home",
        str(tmp_path / "home"),
        "--compact",
    ])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] in {"READY", "DEGRADED", "ACTION_REQUIRED", "BLOCKED"}
    assert "summary" in payload
    assert "checks" in payload
