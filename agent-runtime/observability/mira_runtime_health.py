"""Mira runtime health contract and aggregator.

This module is intentionally read-only. It gives the app, Agent diagnostic
policy, and beta gates one shared source of truth for whether the runtime is
healthy, externally blocked, or degraded by optional dependencies.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence


READY = "READY"
DEGRADED = "DEGRADED"
ACTION_REQUIRED = "ACTION_REQUIRED"
BLOCKED = "BLOCKED"

_STATUS_RANK = {
    READY: 0,
    DEGRADED: 1,
    ACTION_REQUIRED: 2,
    BLOCKED: 3,
}

FEISHU_CORE_DOMAINS = frozenset({
    "calendar",
    "docs",
    "drive",
    "im",
    "message",
    "messages",
    "minutes",
    "task",
    "tasks",
    "vc",
    "wiki",
})
FEISHU_OPTIONAL_DOMAINS = frozenset({
    "approval",
    "bitable",
    "contact",
    "mail",
    "okr",
})
KIMI_PRODUCT_PROVIDERS = frozenset({
    "kimi-coding-cn",
    "kimi-cn",
    "moonshot-cn",
    "kimi-platform",
    "kimi-open-platform",
})


def _is_kimi_open_platform_key(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip().lower()
    if not cleaned.startswith("sk-"):
        return False
    return not (cleaned.startswith("sk-kimi-") or cleaned.startswith("sk-or-"))


def build_mira_runtime_health_report(
    *,
    data_root: Path | str | None = None,
    hermes_home: Path | str | None = None,
    user_home: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    now_ms: int | None = None,
    expected_commit: str | None = None,
) -> dict[str, Any]:
    """Return the runtime health contract.

    The report is JSON-serializable, secret-free, and offline. It should not
    call LLMs, connector CLIs, TCC APIs, or the network.
    """

    env = dict(os.environ if environ is None else environ)
    root = Path(
        data_root
        or env.get("FG_DATA_ROOT")
        or Path.home() / ".focusguardian"
    ).expanduser()
    h_home = Path(
        hermes_home
        or env.get("HERMES_HOME")
        or Path.home() / ".hermes"
    ).expanduser()
    home = Path(user_home or env.get("HOME") or Path.home()).expanduser()
    generated_at = int(now_ms if now_ms is not None else time.time() * 1000)
    config = _read_json_mapping(root / "config.json") or {}
    jobs_by_path = _read_cron_jobs_by_path(data_root=root, hermes_home=h_home)

    checks = [
        _check_app_build(home, expected_commit=expected_commit),
        _check_model_provider(root, h_home, env, jobs_by_path, generated_at),
        _check_multi_session(root, generated_at),
        _check_tool_matrix(),
        _check_external_tool_providers(root, env),
        _check_cron_jobs(jobs_by_path),
        _check_connectors(root, home, config, jobs_by_path),
        _check_screen_pipeline(root, config, generated_at),
        _check_memory_freshness(root, jobs_by_path),
    ]
    return {
        "status": _overall_status(checks),
        "generated_at": generated_at,
        "data_root": str(root),
        "hermes_home": str(h_home),
        "user_home": str(home),
        "expected_commit": expected_commit,
        "checks": checks,
        "summary": _summary(checks),
    }


def _check_app_build(user_home: Path, *, expected_commit: str | None) -> dict[str, Any]:
    app_path = user_home / "Applications" / "FocusGuardian.app"
    manifest = app_path / "Contents" / "Resources" / "mira_build_info.json"
    info = _read_json_mapping(manifest) or {}
    source_commit = str(info.get("source_git_commit") or "").strip() or None
    violations: list[str] = []
    if not app_path.exists():
        violations.append("stable_app_missing")
    elif not manifest.exists():
        violations.append("build_manifest_missing")
    if expected_commit and source_commit and source_commit != expected_commit:
        violations.append("commit_mismatch")
    if expected_commit and app_path.exists() and not source_commit:
        violations.append("source_commit_missing")
    return _check(
        "app_build",
        READY if not violations else ACTION_REQUIRED,
        "stable installed app build manifest inspected",
        app_path=str(app_path),
        manifest_path=str(manifest),
        app_exists=app_path.exists(),
        manifest_exists=manifest.exists(),
        expected_commit=expected_commit,
        source_git_commit=source_commit,
        source_git_dirty=info.get("source_git_dirty"),
        built_at=info.get("built_at"),
        violations=violations,
    )


def _check_model_provider(
    data_root: Path,
    hermes_home: Path,
    env: Mapping[str, str],
    jobs_by_path: Sequence[tuple[Path, Mapping[str, Any]]],
    now_ms: int,
) -> dict[str, Any]:
    cfg = _read_json_mapping(data_root / "config.json") or {}
    hermes = cfg.get("hermes") if isinstance(cfg.get("hermes"), Mapping) else {}
    llm = cfg.get("llm") if isinstance(cfg.get("llm"), Mapping) else {}
    provider = str(
        env.get("FG_LLM_PROVIDER")
        or hermes.get("provider")
        or env.get("HERMES_INFERENCE_PROVIDER")
        or ""
    ).strip()
    models = hermes.get("models") if isinstance(hermes.get("models"), Mapping) else {}
    model = str(
        env.get("FG_LLM_MODEL")
        or models.get("chat")
        or hermes.get("model")
        or env.get("HERMES_INFERENCE_MODEL")
        or ""
    ).strip()
    base_url = str(
        env.get("FG_LLM_BASE_URL")
        or hermes.get("base_url")
        or ""
    ).strip()
    provider_l = provider.lower()
    if provider_l in KIMI_PRODUCT_PROVIDERS:
        key_sources = [
            name for name in (
                "MOONSHOT_API_KEY",
                "KIMI_CN_API_KEY",
                "KIMI_API_KEY",
                "FG_API_KEY",
            )
            if _is_kimi_open_platform_key(env.get(name))
        ]
    elif provider_l == "openrouter":
        key_sources = [
            name for name in ("OPENROUTER_API_KEY", "FG_API_KEY")
            if str(env.get(name) or "").strip()
        ]
    else:
        key_sources = [
            name for name in (
                "MOONSHOT_API_KEY",
                "KIMI_CN_API_KEY",
                "KIMI_API_KEY",
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
                "OPENROUTER_API_KEY",
                "FG_API_KEY",
            )
            if str(env.get(name) or "").strip()
        ]
    for source_name, value in _config_key_sources_for_provider(hermes, llm, provider_l):
        if provider_l in KIMI_PRODUCT_PROVIDERS:
            if _is_kimi_open_platform_key(value):
                key_sources.append(source_name)
        elif str(value or "").strip():
            key_sources.append(source_name)
    if (
        provider_l in KIMI_PRODUCT_PROVIDERS
        and _is_kimi_open_platform_key(_read_macos_keychain_password("MiraKimiAPIKey"))
    ):
        key_sources.append("keychain:MiraKimiAPIKey")
    if provider_l == "openrouter" and _read_macos_keychain_password("MiraOpenRouterAPIKey"):
        key_sources.append("keychain:MiraOpenRouterAPIKey")
    missing = []
    if not provider:
        missing.append("provider")
    if not model:
        missing.append("model")
    if not key_sources:
        missing.append("key")
    recent_runtime_errors = []
    for path, job in jobs_by_path:
        if not _is_recent_job_error(job, now_ms):
            continue
        kind = _classify_error_kind(_job_last_error(job))
        if kind in {"model_quota_or_billing", "auth_required"}:
            recent_runtime_errors.append(_job_error_event(path, job))
    issues = []
    remediation = []
    if any(item.get("error_kind") == "model_quota_or_billing" for item in recent_runtime_errors):
        issues.append("model_quota_or_billing")
        remediation.append(
            "Recharge or switch the configured model provider, then rerun the affected cron/dream jobs."
        )
    if any(item.get("error_kind") == "auth_required" for item in recent_runtime_errors):
        issues.append("model_auth")
        remediation.append(
            "Refresh the configured model API key, then rerun the affected cron/dream jobs."
        )
    if missing:
        remediation.append("Configure provider, model, and API key before beta validation.")
    status = READY
    if missing:
        status = ACTION_REQUIRED
    if recent_runtime_errors:
        status = BLOCKED
    return _check(
        "model_provider",
        status,
        "model provider metadata inspected without printing secrets",
        provider=provider or None,
        model=model or None,
        base_url=base_url or None,
        key_present=bool(key_sources),
        key_sources=key_sources,
        config_paths=[
            str(data_root / "config.json"),
            str(hermes_home / "config.yaml"),
        ],
        missing=missing,
        issues=issues,
        remediation=remediation,
        recent_runtime_errors=recent_runtime_errors,
    )


def _config_key_sources_for_provider(
    hermes: Mapping[str, Any],
    llm: Mapping[str, Any],
    provider_l: str,
) -> list[tuple[str, Any]]:
    if provider_l in KIMI_PRODUCT_PROVIDERS:
        sources: list[tuple[str, Any]] = [
            ("config:hermes.moonshot_api_key", hermes.get("moonshot_api_key")),
            ("config:hermes.kimi_cn_api_key", hermes.get("kimi_cn_api_key")),
            ("config:hermes.kimi_api_key", hermes.get("kimi_api_key")),
            ("config:hermes.api_key", hermes.get("api_key")),
            ("config:llm.api_key", llm.get("api_key")),
        ]
        # Historical FG settings stored the product Kimi/Moonshot key in this
        # field. Report it as legacy so diagnostics can distinguish it from
        # the preferred provider-specific config or Keychain source.
        sources.append(("config:hermes.openrouter_api_key:legacy", hermes.get("openrouter_api_key")))
        return sources
    if provider_l == "openrouter":
        return [
            ("config:hermes.openrouter_api_key", hermes.get("openrouter_api_key")),
            ("config:hermes.api_key", hermes.get("api_key")),
        ]
    return [("config:hermes.api_key", hermes.get("api_key"))]


def _read_macos_keychain_password(service: str) -> str:
    try:
        from hermes_cli.auth import _read_macos_keychain_password as _read
    except Exception:
        return ""
    try:
        return str(_read(service) or "").strip()
    except Exception:
        return ""


def _check_multi_session(data_root: Path, now_ms: int) -> dict[str, Any]:
    state = _read_json_mapping(data_root / "gateway_state.json") or {}
    runs = state.get("active_session_runs")
    if isinstance(runs, Mapping):
        active_runs = {
            str(session_id): payload
            for session_id, payload in runs.items()
            if isinstance(payload, Mapping)
        }
    elif isinstance(runs, list):
        active_runs = {
            str(item.get("session_id") or item.get("id") or index): item
            for index, item in enumerate(runs)
            if isinstance(item, Mapping)
        }
    else:
        active_runs = {}

    stuck: list[str] = []
    for session_id, payload in active_runs.items():
        started_ms = _value_to_ms(payload.get("started_at_ms") or payload.get("started_at"))
        if started_ms is None:
            continue
        if now_ms - started_ms > 30 * 60 * 1000:
            stuck.append(session_id)

    if stuck:
        status = ACTION_REQUIRED
        health_state = "stuck"
    elif active_runs:
        status = READY
        health_state = "active"
    else:
        status = DEGRADED
        health_state = "telemetry_unavailable"

    return _check(
        "multi_session",
        status,
        "active per-session run telemetry inspected when available",
        health_state=health_state,
        active_run_count=len(active_runs),
        active_session_ids=sorted(active_runs),
        stuck_session_ids=sorted(stuck),
        telemetry_present=bool(runs),
    )


def _check_tool_matrix() -> dict[str, Any]:
    _register_health_runtime_tools()
    from agent.run_profiles import (
        run_profile_tool_matrix,
        run_profile_tool_matrix_diagnostics,
    )

    matrix = run_profile_tool_matrix()
    diagnostics = run_profile_tool_matrix_diagnostics()
    profiles: dict[str, Any] = {}
    issues: list[str] = []
    for name, inventory in matrix.items():
        diagnostic = diagnostics.get(name)
        missing = list(diagnostic.missing_required_tools if diagnostic else ())
        leaked = list(diagnostic.leaked_disallowed_tools if diagnostic else ())
        if missing:
            issues.append(f"{name}:missing:{','.join(missing)}")
        if leaked:
            issues.append(f"{name}:leaked:{','.join(leaked)}")
        profiles[name] = {
            "status": READY if not missing and not leaked else ACTION_REQUIRED,
            "visibility": inventory.visibility,
            "enabled_toolsets": (
                list(inventory.enabled_toolsets)
                if inventory.enabled_toolsets is not None
                else None
            ),
            "disabled_toolsets": list(inventory.disabled_toolsets),
            "required_tools": list(diagnostic.required_tools if diagnostic else ()),
            "missing_required_tools": missing,
            "leaked_disallowed_tools": leaked,
            "tool_names": list(inventory.tool_names),
        }
    return _check(
        "tool_matrix",
        READY if not issues else ACTION_REQUIRED,
        "run profiles are evaluated from actual resolved tool names",
        profiles=profiles,
        issues=issues,
    )


def _register_health_runtime_tools() -> None:
    try:
        import tools.emit_surface_event_tool  # noqa: F401
        import tools.memory_search_tool  # noqa: F401
        import tools.semantic_memory_write_tool  # noqa: F401
    except Exception:
        pass


def _check_external_tool_providers(
    data_root: Path,
    env: Mapping[str, str],
) -> dict[str, Any]:
    from tools.external_provider_credentials import resolve_external_provider_secret

    specs = {
        "volc_search": {
            "tool": "web_search",
            "provider": "Volcengine Web Search",
        },
        "fiecrawl": {
            "tool": "web_extract",
            "provider": "Fiecrawl",
        },
        "seedream": {
            "tool": "image_generate",
            "provider": "Volcengine Seedream",
        },
    }
    providers: dict[str, Any] = {}
    missing: list[str] = []
    for provider_id, spec in specs.items():
        resolved = resolve_external_provider_secret(
            provider_id,
            environ=env,
            data_root=data_root,
        )
        status = READY if resolved.key_present else ACTION_REQUIRED
        if not resolved.key_present:
            missing.append(provider_id)
        providers[provider_id] = {
            "status": status,
            "tool": spec["tool"],
            "provider": spec["provider"],
            "key_present": resolved.key_present,
            "key_sources": list(resolved.key_sources),
            "selected_source": resolved.selected_source,
            "missing": list(resolved.missing),
        }

    remediation = []
    if missing:
        remediation.append(
            "Configure external tool provider keys in macOS Keychain, FocusGuardian config, or env fallback."
        )
    return _check(
        "external_tool_providers",
        READY if not missing else ACTION_REQUIRED,
        "external search, fetch, and image provider key status inspected without printing secrets",
        providers=providers,
        missing=sorted(missing),
        remediation=remediation,
    )


def _check_cron_jobs(jobs_by_path: Sequence[tuple[Path, Mapping[str, Any]]]) -> dict[str, Any]:
    jobs: list[dict[str, Any]] = []
    issues: list[str] = []
    optional_issues: list[str] = []
    for path, job in jobs_by_path:
        job_id = str(job.get("id") or "")
        last_status = str(job.get("last_status") or job.get("status") or "").strip().lower()
        last_error = _job_last_error(job)
        optional = _is_optional_job_domain(job_id)
        if job.get("enabled") is not False and last_status == "error":
            if optional:
                optional_issues.append(f"{job_id}:last_status_error")
            else:
                issues.append(f"{job_id}:last_status_error")
        if str(job.get("deliver") or "").strip().lower() == "origin":
            issues.append(f"{job_id}:deliver_origin_unresolved_risk")
        jobs.append({
            "id": job_id,
            "path": str(path),
            "enabled": job.get("enabled") is not False,
            "session_kind": _job_session_kind(job),
            "domain": _job_domain(job_id),
            "last_status": last_status or None,
            "last_error": last_error,
            "last_run_at": job.get("last_run_at"),
            "error_kind": _classify_error_kind(last_error),
            "optional": optional,
        })
    status = READY
    if issues:
        status = ACTION_REQUIRED
    elif optional_issues:
        status = DEGRADED
    return _check(
        "cron_jobs",
        status,
        "managed cron jobs inspected from local jobs.json files",
        jobs_paths=sorted({str(path) for path, _job in jobs_by_path}),
        job_count=len(jobs),
        jobs=jobs,
        issues=sorted(issues),
        optional_issues=sorted(optional_issues),
    )


def _check_connectors(
    data_root: Path,
    user_home: Path,
    config: Mapping[str, Any],
    jobs_by_path: Sequence[tuple[Path, Mapping[str, Any]]],
) -> dict[str, Any]:
    from connectors.runtime_gate import connector_agent_readiness

    connectors: dict[str, Any] = {}
    for connector_id in ("feishu", "macos_pim", "notion", "obsidian"):
        readiness = connector_agent_readiness(
            connector_id,
            config=config,
            data_root=data_root,
            home=user_home,
        )
        if connector_id == "feishu":
            connectors[connector_id] = _feishu_health(readiness, jobs_by_path)
        else:
            job_health = _connector_job_health(connector_id, jobs_by_path)
            issues = list(job_health["issues"])
            remediation = list(job_health["remediation"])
            if readiness.enabled and not readiness.ready:
                issues.append(f"{connector_id}_{readiness.reason}")
            if connector_id == "macos_pim" and "tcc_permission" in issues:
                remediation.append(
                    "Grant Calendar/Reminders permissions to FocusGuardian.app in macOS Privacy settings."
                )
            if issues:
                status = ACTION_REQUIRED
            elif readiness.ready:
                status = READY
            elif readiness.enabled:
                status = ACTION_REQUIRED
            else:
                status = READY
            connectors[connector_id] = {
                "status": status,
                "enabled": readiness.enabled,
                "authorized": readiness.authorized,
                "ready": readiness.ready,
                "reason": readiness.reason,
                "domain_status": job_health["domain_status"],
                "issues": sorted(set(issues)),
                "remediation": sorted(set(remediation)),
            }
    return _check(
        "connectors",
        _overall_status(connectors.values()),
        "connector authorization and ingest domains inspected",
        connectors=connectors,
    )


def _feishu_health(
    readiness: Any,
    jobs_by_path: Sequence[tuple[Path, Mapping[str, Any]]],
) -> dict[str, Any]:
    domain_jobs: dict[str, list[Mapping[str, Any]]] = {}
    for _path, job in jobs_by_path:
        job_id = str(job.get("id") or "")
        if not job_id.startswith("feishu_ingest_"):
            continue
        domain = _normalize_feishu_domain(_job_domain(job_id) or "")
        if not domain:
            continue
        domain_jobs.setdefault(domain, []).append(job)

    core_domains: dict[str, Any] = {}
    optional_domains: dict[str, Any] = {}
    core_blockers: list[str] = []
    optional_degraded: list[str] = []
    issues: list[str] = []
    remediation: list[str] = []
    enabled_jobs = sorted(
        str(job.get("id") or "")
        for jobs in domain_jobs.values()
        for job in jobs
        if job.get("enabled") is not False
    )
    all_domains = sorted(set(domain_jobs) | {"mail", "okr"})
    for domain in all_domains:
        jobs = domain_jobs.get(domain, [])
        optional = domain in FEISHU_OPTIONAL_DOMAINS
        status = _domain_status(jobs, optional=optional)
        payload = {
            "status": status,
            "job_count": len(jobs),
            "jobs": [_job_summary(job) for job in jobs],
        }
        if domain in FEISHU_OPTIONAL_DOMAINS:
            optional_domains[domain] = payload
            if status in {DEGRADED, ACTION_REQUIRED, BLOCKED}:
                optional_degraded.append(domain)
        elif domain in FEISHU_CORE_DOMAINS:
            core_domains[domain] = payload
            if status != READY:
                core_blockers.append(domain)
                issues.append(f"core_domain_{domain}_{status.lower()}")
        else:
            optional_domains[domain] = payload
            if status in {DEGRADED, ACTION_REQUIRED, BLOCKED}:
                optional_degraded.append(domain)

    if not readiness.enabled:
        if enabled_jobs:
            issues.append("ingest_enabled_while_connector_disabled")
            remediation.append(
                "Either enable the Feishu connector in settings or disable its ingest cron jobs."
            )
            status = ACTION_REQUIRED
            core_status = ACTION_REQUIRED
        else:
            status = READY
            core_status = READY
    elif not readiness.ready:
        status = ACTION_REQUIRED
        core_status = ACTION_REQUIRED
        if not readiness.authorized:
            core_blockers.append("auth")
            issues.append("auth_required")
            remediation.append("Reconnect Feishu so Agent tools and ingest jobs share a valid auth state.")
        else:
            issues.append(f"not_ready:{readiness.reason}")
            remediation.append("Refresh Feishu connector readiness and restart the daemon if the auth state just changed.")
    elif core_blockers:
        status = ACTION_REQUIRED
        core_status = ACTION_REQUIRED
    elif optional_degraded:
        status = DEGRADED
        core_status = READY
        remediation.append("Mail/OKR errors are optional for beta; core Feishu domains remain usable.")
    else:
        status = READY
        core_status = READY

    return {
        "status": status,
        "enabled": readiness.enabled,
        "authorized": readiness.authorized,
        "ready": readiness.ready,
        "reason": readiness.reason,
        "core_status": core_status,
        "core_domains": core_domains,
        "core_blockers": sorted(set(core_blockers)),
        "optional_domains": optional_domains,
        "optional_degraded_domains": sorted(set(optional_degraded)),
        "enabled_ingest_jobs_while_disabled": enabled_jobs if not readiness.enabled else [],
        "issues": sorted(set(issues)),
        "remediation": sorted(set(remediation)),
    }


def _check_screen_pipeline(
    data_root: Path,
    config: Mapping[str, Any],
    now_ms: int,
) -> dict[str, Any]:
    enabled, explicit_enabled = _screen_enabled(config)
    sync = data_root / "memory" / "screen" / "_sync"
    capture_status = _read_json_mapping(sync / "capture_status.json")
    last_run = _read_json_mapping(sync / "last_run.json")
    index = _screen_index_stats(data_root / "memory" / "screen" / "index.db")
    buffer = _screen_capture_buffer_stats(data_root)
    raw_capture_count = index["raw_capture_count"] or buffer["raw_capture_count"]
    raw_capture_latest_ms = (
        index["raw_capture_latest_ms"]
        if index["raw_capture_latest_ms"] is not None
        else buffer["raw_capture_latest_ms"]
    )
    issues: list[str] = []

    if not enabled:
        return _check(
            "screen_pipeline",
            READY,
            "screen connector is disabled by configuration",
            enabled=False,
            explicit_enabled=explicit_enabled,
            issues=[],
            health_state="disabled",
        )

    capture_ok = None
    capture_state = None
    capture_message = None
    if capture_status is None:
        if explicit_enabled or raw_capture_count > 0:
            issues.append("screen_capture_status_missing")
    else:
        capture_ok = capture_status.get("ok")
        capture_state = str(capture_status.get("state") or "").strip() or None
        capture_message = str(capture_status.get("message") or "").strip() or None
        if capture_ok is not True:
            if capture_state == "permission_denied":
                issues.append("screen_capture_permission_denied")
            else:
                issues.append(f"screen_capture_{capture_state or 'unhealthy'}")

    summary_ok = last_run.get("ok") if isinstance(last_run, Mapping) else None
    if capture_ok is True and last_run is None:
        issues.append("screen_summary_missing")
    elif isinstance(last_run, Mapping) and summary_ok is not True:
        issues.append("screen_summary_failed")

    timeline_latest_ms = index.get("timeline_latest_ms")
    if summary_ok is not True:
        if isinstance(timeline_latest_ms, int):
            age_ms = max(0, now_ms - timeline_latest_ms)
            if age_ms > 24 * 60 * 60 * 1000:
                issues.append("screen_timeline_stale")
        elif raw_capture_count > 0:
            issues.append("screen_timeline_missing")

    if issues and raw_capture_count > 0:
        health_state = "partial"
    elif issues:
        health_state = "unhealthy"
    else:
        health_state = "ready"
    remediation = _screen_remediation(issues)

    return _check(
        "screen_pipeline",
        READY if not issues else ACTION_REQUIRED,
        "screen raw capture, permission, and summary pipeline inspected",
        enabled=True,
        explicit_enabled=explicit_enabled,
        health_state=health_state,
        capture_ok=capture_ok,
        capture_state=capture_state,
        capture_message=capture_message,
        raw_capture_count=raw_capture_count,
        raw_capture_latest_ms=raw_capture_latest_ms,
        capture_buffer_count=buffer["raw_capture_count"],
        capture_buffer_latest_ms=buffer["raw_capture_latest_ms"],
        timeline_latest_ms=timeline_latest_ms,
        summary_ok=summary_ok,
        issues=sorted(set(issues)),
        remediation=remediation,
    )


def _check_memory_freshness(
    data_root: Path,
    jobs_by_path: Sequence[tuple[Path, Mapping[str, Any]]],
) -> dict[str, Any]:
    latest_semantic = _latest_semantic_record_ms(data_root)
    dream_jobs = [
        _job_summary(job)
        for _path, job in jobs_by_path
        if str(job.get("id") or "") in {"fg.dream_hourly", "fg.dream_daily"}
    ]
    dream_errors = [
        str(job["id"])
        for job in dream_jobs
        if str(job.get("last_status") or "").lower() == "error"
    ]
    return _check(
        "memory_freshness",
        READY if not dream_errors else ACTION_REQUIRED,
        "semantic memory freshness and dream jobs inspected",
        latest_semantic_record_ms=latest_semantic,
        dream_jobs=dream_jobs,
        issues=[f"{job_id}:last_status_error" for job_id in dream_errors],
        error_kinds=sorted({
            str(job.get("error_kind"))
            for job in dream_jobs
            if job.get("error_kind")
        }),
    )


def _screen_index_stats(db_path: Path) -> dict[str, Any]:
    if not db_path.exists():
        return {
            "raw_capture_count": 0,
            "raw_capture_latest_ms": None,
            "timeline_latest_ms": None,
        }
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0) as conn:
            raw_count, raw_latest = _count_and_latest(conn, "captures")
            _timeline_count, timeline_latest = _count_and_latest(conn, "timeline_blocks")
    except sqlite3.DatabaseError:
        return {
            "raw_capture_count": 0,
            "raw_capture_latest_ms": None,
            "timeline_latest_ms": None,
        }
    return {
        "raw_capture_count": raw_count,
        "raw_capture_latest_ms": raw_latest,
        "timeline_latest_ms": timeline_latest,
    }


def _screen_capture_buffer_stats(data_root: Path) -> dict[str, Any]:
    """Inspect the app-managed screenshot ring buffer as a raw-capture source.

    Recent app builds write screenshots to ``~/.focusguardian/capture-buffer``
    while the older health contract read only ``memory/screen/index.db``. When
    the buffer is fresh but the index path is empty, reporting zero raw captures
    makes a healthy TCC grant look broken.
    """
    latest_ms: int | None = None
    count = 0
    for dirname in ("capture-buffer", "capture_buffer"):
        root = data_root / dirname
        if not root.exists():
            continue
        try:
            iterator = root.rglob("*")
            for path in iterator:
                if not path.is_file():
                    continue
                count += 1
                try:
                    mtime_ms = int(path.stat().st_mtime * 1000)
                except OSError:
                    continue
                latest_ms = mtime_ms if latest_ms is None else max(latest_ms, mtime_ms)
        except OSError:
            continue
    return {
        "raw_capture_count": count,
        "raw_capture_latest_ms": latest_ms,
    }


def _count_and_latest(conn: sqlite3.Connection, table: str) -> tuple[int, int | None]:
    if not _table_exists(conn, table):
        return 0, None
    try:
        count = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] or 0)
    except sqlite3.DatabaseError:
        count = 0
    columns = _table_columns(conn, table)
    for column in (
        "captured_at",
        "captured_at_ms",
        "timestamp_ms",
        "ts_ms",
        "window_end",
        "window_end_ms",
        "ended_at",
        "created_at",
        "updated_at",
    ):
        if column not in columns:
            continue
        try:
            value = conn.execute(f"SELECT MAX({column}) FROM {table}").fetchone()[0]
        except sqlite3.DatabaseError:
            continue
        parsed = _value_to_ms(value)
        if parsed is not None:
            return count, parsed
    return count, None


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
    except sqlite3.DatabaseError:
        return False
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.DatabaseError:
        return set()
    return {str(row[1]) for row in rows}


def _latest_semantic_record_ms(data_root: Path) -> int | None:
    db_path = data_root / "memory" / "db" / "memory.sqlite"
    if not db_path.exists():
        return None
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0) as conn:
            if not _table_exists(conn, "semantic_records"):
                return None
            row = conn.execute(
                "SELECT MAX(COALESCE(updated_at, created_at, observed_at)) FROM semantic_records"
            ).fetchone()
    except sqlite3.DatabaseError:
        return None
    if not row:
        return None
    return _value_to_ms(row[0])


def _connector_job_health(
    connector_id: str,
    jobs_by_path: Sequence[tuple[Path, Mapping[str, Any]]],
) -> dict[str, Any]:
    domain_status: dict[str, Any] = {}
    issues: list[str] = []
    remediation: list[str] = []
    for _path, job in jobs_by_path:
        job_id = str(job.get("id") or "")
        if not job_id.startswith(f"{connector_id}_ingest_"):
            continue
        domain = _job_domain(job_id) or "unknown"
        domain_jobs = domain_status.setdefault(
            domain,
            {"status": READY, "job_count": 0, "jobs": []},
        )
        summary = _job_summary(job)
        domain_jobs["jobs"].append(summary)
        domain_jobs["job_count"] += 1
        if job.get("enabled") is not False and summary.get("last_status") == "error":
            error_kind = summary.get("error_kind") or "unknown_error"
            domain_jobs["status"] = ACTION_REQUIRED
            issues.append(str(error_kind))
            if error_kind == "tcc_permission":
                remediation.append(
                    "Grant Calendar/Reminders permissions to FocusGuardian.app in macOS Privacy settings."
                )
    return {
        "domain_status": domain_status,
        "issues": sorted(set(issues)),
        "remediation": sorted(set(remediation)),
    }


def _domain_status(jobs: Sequence[Mapping[str, Any]], *, optional: bool = False) -> str:
    if not jobs:
        return READY
    statuses = {
        str(job.get("last_status") or job.get("status") or "").strip().lower()
        for job in jobs
        if job.get("enabled") is not False
    }
    if "error" in statuses or "failed" in statuses:
        return DEGRADED if optional else ACTION_REQUIRED
    return READY


def _job_summary(job: Mapping[str, Any]) -> dict[str, Any]:
    last_error = _job_last_error(job)
    return {
        "id": str(job.get("id") or ""),
        "enabled": job.get("enabled") is not False,
        "session_kind": _job_session_kind(job),
        "domain": _job_domain(str(job.get("id") or "")),
        "last_status": str(job.get("last_status") or job.get("status") or "").strip() or None,
        "last_error": last_error,
        "last_run_at": job.get("last_run_at"),
        "error_kind": _classify_error_kind(last_error),
    }


def _job_error_event(path: Path, job: Mapping[str, Any]) -> dict[str, Any]:
    last_error = _job_last_error(job)
    return {
        "job_id": str(job.get("id") or ""),
        "path": str(path),
        "last_run_at": job.get("last_run_at"),
        "last_status": str(job.get("last_status") or job.get("status") or "").strip() or None,
        "error_kind": _classify_error_kind(last_error),
    }


def _is_recent_job_error(job: Mapping[str, Any], now_ms: int) -> bool:
    if job.get("enabled") is False:
        return False
    status = str(job.get("last_status") or job.get("status") or "").strip().lower()
    if status != "error":
        return False
    last_error = _job_last_error(job)
    if not last_error:
        return False
    last_run_ms = _value_to_ms(job.get("last_run_at"))
    if last_run_ms is None:
        return True
    return abs(now_ms - last_run_ms) <= 12 * 60 * 60 * 1000


def _classify_error_kind(error: str | None) -> str | None:
    if not error:
        return None
    text = str(error).lower()
    if (
        "http 429" in text
        or "insufficient balance" in text
        or "quota" in text
        or "billing" in text
        or "suspended due to" in text
    ):
        return "model_quota_or_billing"
    if "permission_denied" in text or "not granted in tcc" in text or " tcc" in text:
        return "tcc_permission"
    if "user not found" in text and "mail" in text:
        return "feishu_mail_unavailable"
    if "required flag" in text:
        return "tool_argument_missing"
    if "auth" in text or "unauthorized" in text or "token" in text:
        return "auth_required"
    if "timeout" in text or "timed out" in text:
        return "timeout"
    return "unknown_error"


def _screen_remediation(issues: Sequence[str]) -> list[str]:
    out: list[str] = []
    if "screen_capture_permission_denied" in issues:
        out.append(
            "Grant Screen Recording permission to FocusGuardian.app, then restart the daemon."
        )
    if "screen_timeline_stale" in issues or "screen_timeline_missing" in issues:
        out.append("Rerun screen summarization after capture permission is healthy.")
    if "screen_summary_missing" in issues or "screen_summary_failed" in issues:
        out.append("Rerun the screen summary ingest job and inspect its last_run.json.")
    if "screen_capture_status_missing" in issues:
        out.append("Restart the screen capture pipeline so capture_status.json is refreshed.")
    return out


def _job_session_kind(job: Mapping[str, Any]) -> str | None:
    metadata = job.get("metadata") if isinstance(job.get("metadata"), Mapping) else {}
    value = metadata.get("session_kind") or job.get("session_kind")
    return str(value).strip() if value else None


def _job_last_error(job: Mapping[str, Any]) -> str | None:
    for key in ("last_error", "error", "last_delivery_error"):
        value = job.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    last_result = job.get("last_result")
    if isinstance(last_result, Mapping):
        error = last_result.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()
    return None


def _job_domain(job_id: str) -> str | None:
    text = str(job_id or "")
    for prefix in ("feishu_ingest_", "macos_pim_ingest_", "notion_ingest_", "obsidian_ingest_"):
        if text.startswith(prefix):
            return text[len(prefix):]
    return None


def _normalize_feishu_domain(domain: str) -> str:
    normalized = str(domain or "").strip().lower()
    aliases = {
        "calendar_events": "calendar",
        "docs_pages": "docs",
        "document": "docs",
        "documents": "docs",
        "meeting": "vc",
        "meetings": "vc",
        "messages": "im",
        "message": "im",
        "tasks": "task",
    }
    return aliases.get(normalized, normalized)


def _is_optional_job_domain(job_id: str) -> bool:
    domain = _job_domain(job_id)
    if not domain:
        return False
    return _normalize_feishu_domain(domain) in FEISHU_OPTIONAL_DOMAINS


def _screen_enabled(config: Mapping[str, Any]) -> tuple[bool, bool]:
    connectors = config.get("connectors") if isinstance(config, Mapping) else None
    if not isinstance(connectors, Mapping):
        return True, False
    screen = connectors.get("screen")
    if isinstance(screen, Mapping) and "enabled" in screen:
        return bool(screen.get("enabled")), True
    return True, False


def _read_cron_jobs_by_path(
    *,
    data_root: Path,
    hermes_home: Path,
) -> list[tuple[Path, Mapping[str, Any]]]:
    paths = [hermes_home / "cron" / "jobs.json"]
    data_root_path = data_root / "cron" / "jobs.json"
    if data_root_path != paths[0]:
        paths.append(data_root_path)
    out: list[tuple[Path, Mapping[str, Any]]] = []
    for path in paths:
        for job in _read_cron_jobs(path):
            if isinstance(job, Mapping):
                if _is_legacy_fg_managed_cron_job(
                    path=path,
                    job=job,
                    data_root=data_root,
                    hermes_home=hermes_home,
                ):
                    continue
                out.append((path, job))
    return out


def _is_legacy_fg_managed_cron_job(
    *,
    path: Path,
    job: Mapping[str, Any],
    data_root: Path,
    hermes_home: Path,
) -> bool:
    """Return true for old FocusGuardian-managed cron rows left in Hermes home."""
    if (data_root / "cron" / "jobs.json") == (hermes_home / "cron" / "jobs.json"):
        return False
    if path != hermes_home / "cron" / "jobs.json":
        return False
    job_id = str(job.get("id") or "")
    metadata = job.get("metadata") if isinstance(job.get("metadata"), Mapping) else {}
    return job_id.startswith("fg.") or metadata.get("fg_managed") is True


def _read_cron_jobs(path: Path) -> list[Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, Mapping) and isinstance(data.get("jobs"), list):
        return data["jobs"]
    return []


def _read_json_mapping(path: Path) -> Mapping[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, Mapping) else None


def _value_to_ms(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return int(number if number > 10_000_000_000 else number * 1000)
    dt = _parse_datetime(str(value))
    if dt is None:
        return None
    return int(dt.timestamp() * 1000)


def _parse_datetime(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _check(check_id: str, status: str, message: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": check_id,
        "status": status,
        "message": message,
        **extra,
    }


def _overall_status(checks: Sequence[Mapping[str, Any]]) -> str:
    worst = READY
    for check in checks:
        status = str(check.get("status") or ACTION_REQUIRED)
        if _STATUS_RANK.get(status, _STATUS_RANK[ACTION_REQUIRED]) > _STATUS_RANK[worst]:
            worst = status
    return worst


def _summary(checks: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts = {
        "ready": 0,
        "degraded": 0,
        "action_required": 0,
        "blocked": 0,
        "total": len(checks),
    }
    for check in checks:
        status = str(check.get("status") or ACTION_REQUIRED)
        if status == READY:
            counts["ready"] += 1
        elif status == DEGRADED:
            counts["degraded"] += 1
        elif status == BLOCKED:
            counts["blocked"] += 1
        else:
            counts["action_required"] += 1
    return counts
