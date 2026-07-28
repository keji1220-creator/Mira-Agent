from __future__ import annotations

import json
from pathlib import Path

from connectors.control_plane import (
    ConnectorRuntimeStatus,
    beta_connector_manifests,
    connector_desired_enabled,
    connector_runtime_statuses,
    connector_view_states,
)


def test_beta_manifests_lock_visible_sources_and_static_capabilities() -> None:
    manifests = beta_connector_manifests()

    assert [manifest.connector_id for manifest in manifests] == [
        "feishu",
        "screen",
        "calendar",
        "reminders",
        "microphone",
    ]
    assert [manifest.label for manifest in manifests] == [
        "飞书",
        "屏幕录制",
        "日历",
        "提醒事项",
        "麦克风",
    ]
    assert manifests[0].capabilities == ("read_messages", "read_docs", "write_back")
    assert manifests[1].capabilities == ("observe_screen", "summarize_screen")
    assert manifests[2].capabilities == ("read_events", "sync_events")
    assert manifests[3].capabilities == ("read_tasks", "sync_tasks")
    assert manifests[4].capabilities == ("capture_audio", "transcribe_audio")


def test_view_state_keeps_enabled_auth_and_permission_separate(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"connectors": {"feishu": {"enabled": False}}}),
        encoding="utf-8",
    )
    statuses = {
        "feishu": ConnectorRuntimeStatus(
            connector_id="feishu",
            auth_configured=True,
            auth_required=False,
            auth_method="lark_cli_local_oauth",
            permission_status="granted",
            status="configured",
            summary="authenticated as TestUser",
        ),
        "microphone": ConnectorRuntimeStatus(
            connector_id="microphone",
            auth_configured=False,
            auth_required=False,
            permission_status="denied",
            status="needs_attention",
            summary="Microphone permission denied by TCC",
            remediation="Grant Microphone permission to FocusGuardian.",
        ),
    }

    states = {state.connector_id: state for state in connector_view_states(tmp_path, statuses)}

    feishu = states["feishu"]
    assert feishu.enabled is False
    assert feishu.auth_configured is True
    assert feishu.auth_required is False
    assert feishu.permission_status == "granted"
    assert feishu.status == "disabled"
    assert feishu.summary == "已暂停，授权仍保留"

    microphone = states["microphone"]
    assert microphone.enabled is True
    assert microphone.auth_configured is False
    assert microphone.auth_required is False
    assert microphone.permission_status == "denied"
    assert microphone.status == "needs_attention"
    assert microphone.remediation == "Grant Microphone permission to FocusGuardian."


def test_disabled_connector_is_represented_in_runtime_status(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"connectors": {"feishu": {"enabled": False}}}),
        encoding="utf-8",
    )
    statuses = connector_runtime_statuses(
        tmp_path,
        {
            "feishu": ConnectorRuntimeStatus(
                connector_id="feishu",
                auth_configured=True,
                auth_required=False,
                auth_method="lark_cli_local_oauth",
                permission_status="not_required",
                status="configured",
                summary="authenticated as TestUser",
            ),
        },
    )

    feishu = statuses["feishu"]

    assert feishu.enabled is False
    assert feishu.status == "disabled"
    assert feishu.summary == "已暂停，授权仍保留"
    assert feishu.auth_configured is True
    assert feishu.auth_required is False


def test_view_state_labels_and_legacy_dto_fields_are_user_facing(tmp_path: Path) -> None:
    states = connector_view_states(tmp_path)
    rows = [state.to_legacy_dto() for state in states]

    assert [row["id"] for row in rows] == [
        "feishu",
        "screen",
        "calendar",
        "reminders",
        "microphone",
    ]
    assert [row["name"] for row in rows] == [
        "feishu",
        "screen",
        "calendar",
        "reminders",
        "microphone",
    ]
    assert [row["label"] for row in rows] == [
        "飞书",
        "屏幕录制",
        "日历",
        "提醒事项",
        "麦克风",
    ]
    for row in rows:
        assert set(row) >= {
            "id",
            "name",
            "label",
            "status",
            "summary",
            "enabled",
            "auth_configured",
            "auth_required",
            "permission_status",
            "capabilities",
        }
        assert isinstance(row["summary"], str)


def test_non_ui_runtime_surfaces_do_not_consume_connector_view_state() -> None:
    runtime_root = Path(__file__).parents[2]
    non_ui_roots = [
        runtime_root / "cron",
        runtime_root / "plugins" / "feishu",
        runtime_root / "plugins" / "memory" / "focus_guardian",
    ]
    forbidden = (
        "ConnectorViewState",
        "connector_view_states",
        "connector_legacy_rows",
    )

    offenders: list[str] = []
    for root in non_ui_roots:
        for path in root.rglob("*.py"):
            if "/tests/" in path.as_posix():
                continue
            text = path.read_text(encoding="utf-8")
            if any(token in text for token in forbidden):
                offenders.append(str(path.relative_to(runtime_root)))

    assert offenders == []


def test_desired_enabled_reads_control_plane_without_view_state(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"connectors": {"feishu": {"enabled": False}}}),
        encoding="utf-8",
    )

    assert connector_desired_enabled(tmp_path, "feishu") is False
    assert connector_desired_enabled(tmp_path, "screen") is True
