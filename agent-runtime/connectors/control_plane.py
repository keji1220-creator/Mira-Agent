"""Connector control-plane view models.

This module keeps static connector product facts separate from runtime
status probes. HTTP handlers can merge their best-effort runtime data into
these models while Swift keeps receiving the legacy row fields it already
understands.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class ConnectorManifest:
    connector_id: str
    label: str
    description: str
    capabilities: tuple[str, ...]
    auth_method: str | None = None
    permission_label: str | None = None

    @property
    def requires_auth(self) -> bool:
        return self.auth_method is not None

    @property
    def requires_permission(self) -> bool:
        return self.permission_label is not None


@dataclass(frozen=True)
class ConnectorRuntimeStatus:
    connector_id: str
    enabled: bool = True
    status: str = "idle"
    summary: str = "No runtime activity yet"
    auth_configured: bool = False
    auth_required: bool = False
    auth_method: str | None = None
    permission_status: str = "not_required"
    remediation: str | None = None
    extras: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_legacy_row(
        cls,
        connector_id: str,
        row: Mapping[str, Any] | None,
        *,
        permission_status: str = "unknown",
        auth_required_default: bool = False,
    ) -> "ConnectorRuntimeStatus":
        if row is None:
            return cls(
                connector_id=connector_id,
                auth_required=auth_required_default,
                permission_status=permission_status,
            )
        extras = {
            key: value
            for key, value in row.items()
            if key
            not in {
                "id",
                "name",
                "status",
                "summary",
                "enabled",
                "auth_configured",
                "auth_required",
                "auth_method",
                "permission_status",
                "remediation",
            }
        }
        return cls(
            connector_id=connector_id,
            enabled=bool(row.get("enabled", True)),
            status=str(row.get("status") or "idle"),
            summary=str(row.get("summary") or "No runtime activity yet"),
            auth_configured=bool(row.get("auth_configured", False)),
            auth_required=bool(row.get("auth_required", auth_required_default)),
            auth_method=(
                str(row["auth_method"])
                if row.get("auth_method") is not None
                else None
            ),
            permission_status=str(row.get("permission_status") or permission_status),
            remediation=(
                str(row["remediation"])
                if row.get("remediation") is not None
                else None
            ),
            extras=extras,
        )


@dataclass(frozen=True)
class ConnectorViewState:
    manifest: ConnectorManifest
    enabled: bool
    status: str
    summary: str
    auth_configured: bool
    auth_required: bool
    auth_method: str | None
    permission_status: str
    remediation: str | None = None
    extras: Mapping[str, Any] = field(default_factory=dict)

    @property
    def connector_id(self) -> str:
        return self.manifest.connector_id

    @property
    def label(self) -> str:
        return self.manifest.label

    def to_legacy_dto(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "id": self.connector_id,
            "name": self.connector_id,
            "label": self.label,
            "status": self.status,
            "summary": self.summary,
            "enabled": self.enabled,
            "auth_configured": self.auth_configured,
            "auth_required": self.auth_required,
            "permission_status": self.permission_status,
            "capabilities": list(self.manifest.capabilities),
        }
        if self.auth_method:
            row["auth_method"] = self.auth_method
        if self.manifest.permission_label:
            row["permission_label"] = self.manifest.permission_label
        if self.remediation:
            row["remediation"] = self.remediation
        row.update(self.extras)
        return row


def beta_connector_manifests() -> list[ConnectorManifest]:
    return [
        ConnectorManifest(
            connector_id="feishu",
            label="飞书",
            description="Read Feishu work context and write prepared updates back.",
            capabilities=("read_messages", "read_docs", "write_back"),
            auth_method="lark_cli_local_oauth",
        ),
        ConnectorManifest(
            connector_id="screen",
            label="屏幕录制",
            description="Observe screen context and summarize recent activity.",
            capabilities=("observe_screen", "summarize_screen"),
            permission_label="Screen Recording",
        ),
        ConnectorManifest(
            connector_id="calendar",
            label="日历",
            description="Read and sync calendar events (Developer Preview: read/sync only).",
            capabilities=("read_events", "sync_events"),
            permission_label="Calendar",
        ),
        ConnectorManifest(
            connector_id="reminders",
            label="提醒事项",
            description="Read and sync reminder tasks (Developer Preview: read/sync only).",
            capabilities=("read_tasks", "sync_tasks"),
            permission_label="Reminders",
        ),
        ConnectorManifest(
            connector_id="microphone",
            label="麦克风",
            description="Capture meeting audio and transcribe it locally.",
            capabilities=("capture_audio", "transcribe_audio"),
            permission_label="Microphone",
        ),
    ]


def connector_desired_enabled(data_root: Path | str, connector_id: str) -> bool:
    path = Path(data_root) / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return True
    if not isinstance(data, dict):
        return True
    connectors = data.get("connectors")
    if not isinstance(connectors, dict):
        return True
    value = connectors.get(connector_id)
    if isinstance(value, dict) and "enabled" in value:
        return bool(value["enabled"])
    return True


def connector_enabled(data_root: Path | str, connector_id: str) -> bool:
    return connector_desired_enabled(data_root, connector_id)


def connector_view_states(
    data_root: Path | str,
    runtime_statuses: Mapping[str, ConnectorRuntimeStatus | Mapping[str, Any]] | None = None,
    *,
    manifests: Sequence[ConnectorManifest] | None = None,
) -> list[ConnectorViewState]:
    manifest_list = list(manifests or beta_connector_manifests())
    statuses = connector_runtime_statuses(
        data_root,
        runtime_statuses,
        manifests=manifest_list,
    )
    result: list[ConnectorViewState] = []
    for manifest in manifest_list:
        runtime = statuses[manifest.connector_id]
        result.append(
            ConnectorViewState(
                manifest=manifest,
                enabled=runtime.enabled,
                status=runtime.status,
                summary=runtime.summary,
                auth_configured=runtime.auth_configured,
                auth_required=runtime.auth_required,
                auth_method=runtime.auth_method or manifest.auth_method,
                permission_status=runtime.permission_status,
                remediation=runtime.remediation,
                extras=runtime.extras,
            )
        )
    return result


def connector_runtime_statuses(
    data_root: Path | str,
    runtime_statuses: Mapping[str, ConnectorRuntimeStatus | Mapping[str, Any]] | None = None,
    *,
    manifests: Sequence[ConnectorManifest] | None = None,
) -> dict[str, ConnectorRuntimeStatus]:
    statuses = runtime_statuses or {}
    result: dict[str, ConnectorRuntimeStatus] = {}
    for manifest in manifests or beta_connector_manifests():
        raw_status = statuses.get(manifest.connector_id)
        if isinstance(raw_status, ConnectorRuntimeStatus):
            runtime = raw_status
        else:
            runtime = ConnectorRuntimeStatus.from_legacy_row(
                manifest.connector_id,
                raw_status,
                permission_status="unknown" if manifest.requires_permission else "not_required",
                auth_required_default=manifest.requires_auth,
            )

        enabled = connector_desired_enabled(data_root, manifest.connector_id)
        if enabled:
            result[manifest.connector_id] = replace(runtime, enabled=True)
            continue

        if runtime.auth_configured:
            summary = "已暂停，授权仍保留"
        elif runtime.auth_required:
            summary = "已暂停，仍需授权"
        else:
            summary = "已暂停"
        result[manifest.connector_id] = replace(
            runtime,
            enabled=False,
            status="disabled",
            summary=summary,
        )
    return result


def connector_legacy_rows(
    data_root: Path | str,
    runtime_statuses: Mapping[str, ConnectorRuntimeStatus | Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    return [
        state.to_legacy_dto()
        for state in connector_view_states(data_root, runtime_statuses)
    ]
