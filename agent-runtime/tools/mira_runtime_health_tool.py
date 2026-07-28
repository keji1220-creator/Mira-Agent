"""Agent-facing Mira runtime health diagnostic tool.

This tool is read-only. It exposes the runtime health contract to chat so
Mira can diagnose runtime, tool, connector, screen, cron, memory, model, and
package issues from the same evidence source used by acceptance gates.
"""
from __future__ import annotations

import json
from copy import deepcopy
from typing import Any, Dict

from observability.mira_runtime_health import build_mira_runtime_health_report
from tools.registry import registry


def mira_runtime_health_handler(args: Dict[str, Any] | None = None, **_kwargs: Any) -> str:
    """Return the current Mira runtime health report."""
    params = args or {}
    try:
        report = build_mira_runtime_health_report(
            expected_commit=_clean(params.get("expected_commit")),
        )
        if bool(params.get("compact", True)):
            report = _compact_report(report)
        return json.dumps({"ok": True, "report": report}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps(
            {
                "ok": False,
                "error_kind": "runtime_health_failed",
                "error": str(exc),
            },
            ensure_ascii=False,
        )


def _compact_report(report: dict[str, Any]) -> dict[str, Any]:
    """Remove bulky per-tool lists while keeping status, issues, and evidence."""
    compact = deepcopy(report)
    _drop_keys(compact, {"tool_names"})
    return compact


def _drop_keys(value: Any, keys: set[str]) -> None:
    if isinstance(value, dict):
        for key in list(value.keys()):
            if key in keys:
                value.pop(key, None)
            else:
                _drop_keys(value[key], keys)
    elif isinstance(value, list):
        for item in value:
            _drop_keys(item, keys)


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


SCHEMA = {
    "name": "mira_runtime_health",
    "description": (
        "Read-only Mira runtime health report. Use this before diagnosing "
        "runtime, tool, RunProfile, connector, screen, memory, cron, model, "
        "daemon, packaging, or multi-session issues. It returns structured "
        "status, evidence, issues, and remediation hints from local state."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "compact": {
                "type": "boolean",
                "description": "Default true. Remove bulky per-tool lists from the report.",
                "default": True,
            },
            "expected_commit": {
                "type": "string",
                "description": "Optional app/source commit expected for app build verification.",
            },
        },
    },
}


def check_mira_runtime_health_requirements() -> bool:
    return True


registry.register(
    name="mira_runtime_health",
    toolset="diagnostics",
    schema=SCHEMA,
    handler=mira_runtime_health_handler,
    check_fn=check_mira_runtime_health_requirements,
    emoji="🩺",
    max_result_size_chars=24_000,
)
