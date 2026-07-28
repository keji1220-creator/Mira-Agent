"""Unified beta readiness/doctor report.

Read-only, offline probes for the local beta runtime. The report is designed
for the mac-app Settings pane and for curl/debug use. It never performs live
OAuth, TCC, LLM, VLM, or network checks, and it never echoes secret values.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import sqlite3
import time
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence


class DoctorStatus(str, Enum):
    OK = "OK"
    ACTION_REQUIRED = "ACTION_REQUIRED"
    BLOCKED = "BLOCKED"
    WARN = "WARN"


_LABEL = "ai.proactive.focusguardian.gateway"
_CREDIT_RE = re.compile(
    r"(?:\b402\b|insufficient[_ -]?credits?|insufficient[_ -]?quota|"
    r"payment required|billing|quota exceeded|credit balance)",
    re.IGNORECASE,
)

_DEFAULT_BASE_URLS = {
    "kimi-coding-cn": "https://api.moonshot.cn/v1",
    "moonshot-cn": "https://api.moonshot.cn/v1",
    "moonshot": "https://api.moonshot.cn/v1",
    "kimi-open-platform": "https://api.moonshot.cn/v1",
    "kimi-coding": "https://api.moonshot.ai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "zai": "https://api.z.ai/api/paas/v4",
    "minimax": "https://api.minimax.io/v1",
    "nous": "https://inference-api.nousresearch.com/v1",
    "lmstudio": "http://127.0.0.1:1234/v1",
    "ollama": "http://127.0.0.1:11434/v1",
}

_PROVIDER_KEY_ENVS = {
    "kimi-coding-cn": ("MOONSHOT_API_KEY", "KIMI_CN_API_KEY"),
    "moonshot-cn": ("MOONSHOT_API_KEY", "KIMI_CN_API_KEY"),
    "moonshot": ("MOONSHOT_API_KEY", "KIMI_CN_API_KEY"),
    "kimi-open-platform": ("MOONSHOT_API_KEY", "KIMI_CN_API_KEY"),
    "kimi-coding": ("KIMI_API_KEY", "KIMI_CODING_API_KEY"),
    "openrouter": ("OPENROUTER_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY", "ANTHROPIC_TOKEN"),
    "gemini": ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
    "zai": ("GLM_API_KEY", "ZAI_API_KEY", "Z_AI_API_KEY"),
    "minimax": ("MINIMAX_API_KEY",),
    "nous": ("NOUS_API_KEY",),
    "lmstudio": ("LM_API_KEY",),
    "ollama": ("OLLAMA_API_KEY",),
}
_LOCAL_NO_KEY_PROVIDERS = {"lmstudio", "ollama", "local"}
_SECRET_KEY_RE = re.compile(r"(api[_-]?key|token|secret|password|credential)", re.IGNORECASE)


def build_beta_doctor_report(
    *,
    data_root: Optional[Path] = None,
    hermes_home: Optional[Path] = None,
    user_home: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
    now_ms: Optional[int] = None,
) -> Dict[str, Any]:
    env = dict(os.environ if environ is None else environ)
    root = Path(data_root or env.get("FG_DATA_ROOT") or Path.home() / ".focusguardian").expanduser()
    h_home = Path(hermes_home or env.get("HERMES_HOME") or root).expanduser()
    home = Path(user_home or env.get("HOME") or Path.home()).expanduser()
    generated_at = int(now_ms if now_ms is not None else time.time() * 1000)

    checks = [
        _check_model(root, h_home, env=env),
        _check_launch_agent(home),
        _check_daemon(root, h_home),
        _check_screen_permission(root),
        _check_macos_pim_permission(root, "calendar"),
        _check_macos_pim_permission(root, "reminders"),
        _check_microphone_permission(root),
        _check_feishu(root, home),
        _check_latest_trace(root, now_ms=generated_at),
        _check_surface_events(root),
        _check_trigger_runtime(root),
    ]
    return {
        "status": _overall_status(checks).value,
        "generated_at": generated_at,
        "data_root": str(root),
        "hermes_home": str(h_home),
        "checks": checks,
        "summary": _summary_counts(checks),
    }


def _check_model(data_root: Path, hermes_home: Path, *, env: Mapping[str, str]) -> Dict[str, Any]:
    fg_cfg = _read_json_dict(data_root / "config.json")
    hermes_cfg = _read_yaml_dict(hermes_home / "config.yaml")
    dot_env = _parse_dotenv(hermes_home / ".env")
    resolved = _resolve_provider_config(hermes_cfg, fg_cfg, env)
    provider = str(resolved.get("provider") or "").strip()
    model = str(resolved.get("model") or "").strip()
    base_url = str(resolved.get("base_url") or "").strip()
    key_envs = _candidate_key_envs(provider, resolved)
    key_sources = [
        name for name in key_envs
        if _has_value(env.get(name)) or _has_value(dot_env.get(name))
    ]
    direct_key_sources: List[str] = []
    if _has_value(resolved.get("api_key")):
        direct_key_sources.append(str(resolved.get("api_key_source") or "config.api_key"))
    key_present = bool(key_sources or direct_key_sources)
    key_required = _key_required(provider, base_url)
    missing = [
        name for name, value in (
            ("provider", provider),
            ("model", model),
            ("base_url", base_url),
        ) if not value
    ]
    if key_required and not key_present:
        missing.append("key")
    status = DoctorStatus.ACTION_REQUIRED if missing else DoctorStatus.OK
    return _check(
        "model",
        status,
        "provider/model/key metadata inspected",
        provider=provider or None,
        model=model or None,
        base_url=base_url or None,
        base_url_present=bool(base_url),
        key_present=key_present,
        key_required=key_required,
        key_sources=key_sources + direct_key_sources,
        config_sources=resolved.get("sources") or [],
        missing=missing,
    )


def _check_launch_agent(user_home: Path) -> Dict[str, Any]:
    path = user_home / "Library" / "LaunchAgents" / f"{_LABEL}.plist"
    if not path.is_file():
        return _check(
            "launch_agent",
            DoctorStatus.ACTION_REQUIRED,
            "LaunchAgent plist is not installed",
            plist_path=str(path),
            plist_present=False,
            label=_LABEL,
        )
    try:
        payload = plistlib.loads(path.read_bytes())
    except Exception as exc:
        return _check(
            "launch_agent",
            DoctorStatus.BLOCKED,
            "LaunchAgent plist cannot be parsed",
            plist_path=str(path),
            plist_present=True,
            parse_error=type(exc).__name__,
        )
    env = payload.get("EnvironmentVariables") if isinstance(payload, dict) else None
    env = env if isinstance(env, dict) else {}
    env_keys = [str(k) for k in env.keys()]
    secret_keys = [k for k in env_keys if _SECRET_KEY_RE.search(k)]
    args = payload.get("ProgramArguments") if isinstance(payload, dict) else None
    args = args if isinstance(args, list) else []
    missing: List[str] = []
    if payload.get("Label") != _LABEL:
        missing.append("label")
    if not args:
        missing.append("program_arguments")
    for key in ("FG_DATA_ROOT", "HERMES_HOME", "PYTHONPATH", "FG_LLM_PROVIDER", "FG_LLM_MODEL", "FG_LLM_BASE_URL"):
        if not str(env.get(key) or "").strip():
            missing.append(key)
    if secret_keys:
        status = DoctorStatus.BLOCKED
        summary = "LaunchAgent plist contains secret-shaped environment keys"
    elif missing:
        status = DoctorStatus.WARN
        summary = "LaunchAgent plist is installed but incomplete"
    else:
        status = DoctorStatus.OK
        summary = "LaunchAgent plist is installed and secret-free"
    return _check(
        "launch_agent",
        status,
        summary,
        plist_path=str(path),
        plist_present=True,
        label=str(payload.get("Label") or ""),
        run_at_load=bool(payload.get("RunAtLoad")),
        keep_alive=bool(payload.get("KeepAlive")),
        env_keys=sorted(env_keys),
        secret_env_keys=sorted(secret_keys),
        missing=missing,
    )


def _check_daemon(data_root: Path, hermes_home: Path) -> Dict[str, Any]:
    candidates = [data_root / "gateway_state.json"]
    if hermes_home != data_root:
        candidates.append(hermes_home / "gateway_state.json")
    for path in candidates:
        payload = _read_json_dict(path)
        if not payload:
            continue
        state = str(payload.get("gateway_state") or "").strip().lower()
        platforms = payload.get("platforms") if isinstance(payload.get("platforms"), dict) else {}
        platform_states = {
            str(k): str(v.get("state") or "")
            for k, v in platforms.items()
            if isinstance(v, dict)
        }
        if state in {"running", "ready", "healthy"}:
            status = DoctorStatus.OK
        elif state in {"starting", "restarting"}:
            status = DoctorStatus.WARN
        else:
            status = DoctorStatus.ACTION_REQUIRED
        return _check(
            "daemon",
            status,
            "daemon runtime status file inspected",
            status_path=str(path),
            gateway_state=payload.get("gateway_state"),
            updated_at=payload.get("updated_at"),
            active_agents=payload.get("active_agents"),
            platform_states=platform_states,
        )
    return _check(
        "daemon",
        DoctorStatus.ACTION_REQUIRED,
        "daemon runtime status file missing",
        status_paths=[str(p) for p in candidates],
    )


def _check_screen_permission(data_root: Path) -> Dict[str, Any]:
    sync = data_root / "memory" / "screen" / "_sync"
    capture = _read_json_dict(sync / "capture_status.json")
    last_run = _read_json_dict(sync / "last_run.json")
    if capture:
        ok = capture.get("ok") is not False
        return _check(
            "permission_screen",
            DoctorStatus.OK if ok else DoctorStatus.ACTION_REQUIRED,
            "screen capture permission status inspected",
            permission_status=_permission_from_capture(capture),
            capture_state=capture.get("state"),
            capture_ok=capture.get("ok"),
            captured_at=capture.get("captured_at"),
            remediation=capture.get("remediation"),
        )
    if last_run:
        ok = last_run.get("ok") is True
        return _check(
            "permission_screen",
            DoctorStatus.OK if ok else DoctorStatus.ACTION_REQUIRED,
            "screen last_run inspected",
            permission_status="granted" if ok else "unknown",
            last_run_ok=last_run.get("ok"),
            captured_at=last_run.get("captured_at"),
            remediation=_first_error(last_run).get("remediation"),
        )
    return _check(
        "permission_screen",
        DoctorStatus.ACTION_REQUIRED,
        "screen permission status unavailable",
        permission_status="unknown",
    )


def _check_macos_pim_permission(data_root: Path, domain: str) -> Dict[str, Any]:
    last_run = _read_json_dict(data_root / "memory" / "macos_pim" / "_sync" / "last_run.json")
    check_id = f"permission_{domain}"
    if not last_run:
        return _check(
            check_id,
            DoctorStatus.ACTION_REQUIRED,
            f"{domain} permission status unavailable",
            permission_status="unknown",
        )
    permissions = _dict_value(last_run.get("permissions"))
    domains = _dict_value(last_run.get("domains"))
    errors = [e for e in _list_value(last_run.get("errors")) if isinstance(e, dict)]
    domain_errors = [e for e in errors if str(e.get("domain") or "").lower() == domain]
    first_error = domain_errors[0] if domain_errors else {}
    raw_permission = str(permissions.get(domain) or "").strip().lower()
    if raw_permission in {"granted", "authorized", "ok"}:
        status = DoctorStatus.OK
        permission_status = "granted"
    elif first_error.get("error_kind") == "PERMISSION_DENIED":
        status = DoctorStatus.ACTION_REQUIRED
        permission_status = "denied"
    elif int(domains.get(domain) or 0) > 0 and last_run.get("ok") is True:
        status = DoctorStatus.OK
        permission_status = "granted"
    else:
        status = DoctorStatus.ACTION_REQUIRED
        permission_status = raw_permission or "unknown"
    return _check(
        check_id,
        status,
        f"{domain} deterministic ingest status inspected",
        permission_status=permission_status,
        last_run_ok=last_run.get("ok"),
        captured_at=last_run.get("captured_at"),
        domain_count=domains.get(domain),
        last_error_kind=first_error.get("error_kind"),
        remediation=first_error.get("remediation"),
    )


def _check_microphone_permission(data_root: Path) -> Dict[str, Any]:
    path = data_root / "memory" / "microphone" / "_sync" / "permission_status.json"
    payload = _read_json_dict(path)
    if not payload:
        return _check(
            "permission_microphone",
            DoctorStatus.ACTION_REQUIRED,
            "microphone permission status unavailable",
            permission_status="unknown",
        )
    raw = str(payload.get("permission_status") or payload.get("status") or "").strip().lower()
    ok = raw in {"granted", "authorized", "ok"}
    return _check(
        "permission_microphone",
        DoctorStatus.OK if ok else DoctorStatus.ACTION_REQUIRED,
        "microphone permission status inspected",
        permission_status=raw or "unknown",
        captured_at=payload.get("captured_at"),
        remediation=payload.get("remediation"),
    )


def _check_feishu(data_root: Path, user_home: Path) -> Dict[str, Any]:
    last_run = _read_json_dict(data_root / "memory" / "feishu" / "_sync" / "last_run.json")
    lark = _read_lark_cli_config(user_home)
    first_error = _first_error(last_run)
    configured = bool(lark["configured"])
    last_ok = last_run.get("ok") is True if last_run else False
    if configured and last_ok:
        status = DoctorStatus.OK
    else:
        status = DoctorStatus.ACTION_REQUIRED
    return _check(
        "feishu",
        status,
        "Feishu auth and ingest summary inspected",
        auth_configured=configured,
        user_count=len(lark["users"]),
        scope_count=len(lark["scopes"]),
        scopes=lark["scopes"][:12],
        lark_cli_config_path=lark["path"],
        last_run_present=bool(last_run),
        last_run_ok=last_run.get("ok") if last_run else None,
        captured_at=last_run.get("captured_at") if last_run else None,
        domains=_dict_value(last_run.get("domains")) if last_run else {},
        last_error_kind=first_error.get("error_kind"),
        remediation=first_error.get("remediation") or lark.get("remediation"),
    )


def _check_latest_trace(data_root: Path, *, now_ms: int) -> Dict[str, Any]:
    db_path = data_root / "state.db"
    if not db_path.is_file():
        return _check(
            "latest_trace",
            DoctorStatus.WARN,
            "state.db missing; no trace recency available",
            db_path=str(db_path),
        )
    row = _latest_trace_row(db_path)
    if row is None:
        return _check(
            "latest_trace",
            DoctorStatus.WARN,
            "trace_sessions missing or empty",
            db_path=str(db_path),
        )
    jsonl_path = _resolve_trace_jsonl_path(data_root, row.get("jsonl_path"))
    events, jsonl_error = _read_jsonl_events(jsonl_path)
    has_usage = _row_has_usage(row) or any(_contains_usage(ev) for ev in events)
    has_image_refs = any(_contains_key(ev, {"image_ref", "image_refs"}) for ev in events)
    age_ms = None
    try:
        age_ms = max(0, now_ms - int(row.get("started_at_ms")))
    except (TypeError, ValueError):
        pass
    credit_text = " ".join([
        str(row.get("final_response_preview") or ""),
        json.dumps(events, ensure_ascii=False, default=str)[:50_000],
    ])
    if _CREDIT_RE.search(credit_text):
        status = DoctorStatus.BLOCKED
        summary = "latest trace contains a model billing/credit blocker"
    elif not has_usage:
        status = DoctorStatus.ACTION_REQUIRED
        summary = "latest trace has no token usage"
    elif not has_image_refs:
        status = DoctorStatus.WARN
        summary = "latest trace has token usage but no image references"
    elif age_ms is not None and age_ms > 24 * 60 * 60 * 1000:
        status = DoctorStatus.WARN
        summary = "latest trace is older than 24 hours"
    else:
        status = DoctorStatus.OK
        summary = "latest trace has recent token and image-ref evidence"
    return _check(
        "latest_trace",
        status,
        summary,
        session_id=row.get("id"),
        source=row.get("source"),
        started_at_ms=row.get("started_at_ms"),
        age_ms=age_ms,
        outcome=row.get("outcome"),
        model=row.get("model"),
        has_usage=has_usage,
        has_image_refs=has_image_refs,
        total_input_tokens=row.get("total_input_tokens"),
        total_output_tokens=row.get("total_output_tokens"),
        jsonl_path=str(jsonl_path) if jsonl_path else None,
        jsonl_error=jsonl_error,
    )


def _check_surface_events(data_root: Path) -> Dict[str, Any]:
    db_path = data_root / "memory" / "db" / "memory.sqlite"
    if not db_path.is_file():
        return _check(
            "surface_events",
            DoctorStatus.ACTION_REQUIRED,
            "surface_events database missing",
            db_path=str(db_path),
            active_count=0,
        )
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='surface_events'"
            ).fetchone()
            if exists is None:
                return _check(
                    "surface_events",
                    DoctorStatus.ACTION_REQUIRED,
                    "surface_events table missing",
                    db_path=str(db_path),
                    active_count=0,
                )
            row = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active,
                       MAX(created_at) AS latest_created_at
                FROM surface_events
                """
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return _check(
            "surface_events",
            DoctorStatus.WARN,
            "surface_events probe failed",
            db_path=str(db_path),
            error=type(exc).__name__,
            active_count=0,
        )
    total = int(row[0] or 0)
    active = int(row[1] or 0)
    return _check(
        "surface_events",
        DoctorStatus.OK if active > 0 else DoctorStatus.ACTION_REQUIRED,
        "surface_events presence inspected",
        db_path=str(db_path),
        total_count=total,
        active_count=active,
        latest_created_at=row[2],
    )


def _check_trigger_runtime(data_root: Path) -> Dict[str, Any]:
    import_error: Optional[str] = None
    profiles: Dict[str, Any] = {}
    try:
        from agent.run_profiles import run_profile_tool_matrix

        matrix = run_profile_tool_matrix()
        trigger = matrix.get("trigger")
        if trigger is not None:
            profiles["trigger_tools"] = list(trigger.tool_names)
            profiles["trigger_enabled_toolsets"] = (
                list(trigger.enabled_toolsets)
                if trigger.enabled_toolsets is not None
                else None
            )
    except Exception as exc:
        import_error = f"run_profiles:{type(exc).__name__}"

    rule_error: Optional[str] = None
    total_rules = 0
    enabled_rules = 0
    try:
        from triggers.engine.rule_store import all_rules

        rules = [
            r for r in all_rules(data_root / "triggers.yaml")
            if r.deleted_at is None and str(r.prompt or "").strip()
        ]
        total_rules = len(rules)
        enabled_rules = sum(1 for r in rules if r.enabled)
    except Exception as exc:
        rule_error = f"rule_store:{type(exc).__name__}"

    has_surface_tool = "emit_surface_event" in profiles.get("trigger_tools", [])
    if import_error or rule_error or not has_surface_tool:
        status = DoctorStatus.BLOCKED
        summary = "trigger runtime basics failed"
    elif enabled_rules < 1:
        status = DoctorStatus.ACTION_REQUIRED
        summary = "trigger runtime is available but no enabled rules are present"
    else:
        status = DoctorStatus.OK
        summary = "trigger runtime basics inspected"
    return _check(
        "trigger_runtime",
        status,
        summary,
        total_rules=total_rules,
        enabled_rules=enabled_rules,
        has_surface_tool=has_surface_tool,
        trigger_tools=profiles.get("trigger_tools", []),
        errors=[err for err in (import_error, rule_error) if err],
    )


def _read_lark_cli_config(user_home: Path) -> Dict[str, Any]:
    path = user_home / ".lark-cli" / "config.json"
    data = _read_json_dict(path)
    if not data:
        return {
            "configured": False,
            "users": [],
            "scopes": [],
            "path": str(path),
            "remediation": "Run lark-cli auth login.",
        }
    users: List[str] = []
    scopes: List[str] = []
    for app in _list_value(data.get("apps")):
        if not isinstance(app, dict):
            continue
        scopes.extend(str(s) for s in _list_value(app.get("scopes")) if str(s).strip())
        for user in _list_value(app.get("users")):
            if not isinstance(user, dict):
                continue
            name = user.get("userName") or user.get("userOpenId")
            if name:
                users.append(str(name))
    return {
        "configured": bool(users),
        "users": users[:5],
        "scopes": sorted(set(scopes)),
        "path": str(path),
        "remediation": None if users else "lark-cli has no authenticated user.",
    }


def _latest_trace_row(db_path: Path) -> Optional[Dict[str, Any]]:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trace_sessions'"
        ).fetchone()
        if exists is None:
            return None
        row = conn.execute(
            "SELECT * FROM trace_sessions ORDER BY started_at_ms DESC, id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row is not None else None
    except sqlite3.DatabaseError:
        return None
    finally:
        conn.close()


def _resolve_provider_config(
    hermes_cfg: Mapping[str, Any],
    fg_cfg: Mapping[str, Any],
    env: Mapping[str, str],
) -> Dict[str, Any]:
    sources: List[str] = []
    result: Dict[str, Any] = {}
    fg_hermes = _dict_value(fg_cfg.get("hermes"))
    if fg_hermes:
        _merge_nonempty(result, "provider", fg_hermes.get("provider"), sources, "focusguardian.config.json:hermes.provider")
        models = _dict_value(fg_hermes.get("models"))
        model = models.get("chat") or models.get("screen_event") or fg_hermes.get("model")
        _merge_nonempty(result, "model", model, sources, "focusguardian.config.json:hermes.model")
        _merge_nonempty(result, "base_url", fg_hermes.get("base_url"), sources, "focusguardian.config.json:hermes.base_url")
        _merge_key(result, fg_hermes.get("api_key"), sources, "focusguardian.config.json:hermes.api_key")

    model_cfg = hermes_cfg.get("model")
    if isinstance(model_cfg, dict):
        _merge_nonempty(result, "provider", model_cfg.get("provider"), sources, "hermes.config.yaml:model.provider")
        _merge_nonempty(result, "model", model_cfg.get("model") or model_cfg.get("default"), sources, "hermes.config.yaml:model.model")
        _merge_nonempty(result, "base_url", model_cfg.get("base_url"), sources, "hermes.config.yaml:model.base_url")
        _merge_key(result, model_cfg.get("api_key"), sources, "hermes.config.yaml:model.api_key")
        _merge_nonempty(result, "api_key_env", model_cfg.get("api_key_env") or model_cfg.get("key_env"), sources, "hermes.config.yaml:model.api_key_env")
    elif isinstance(model_cfg, str) and model_cfg.strip():
        _merge_nonempty(result, "model", model_cfg, sources, "hermes.config.yaml:model")
    _merge_nonempty(result, "provider", hermes_cfg.get("provider"), sources, "hermes.config.yaml:provider")
    _merge_nonempty(result, "base_url", hermes_cfg.get("base_url"), sources, "hermes.config.yaml:base_url")

    provider = str(result.get("provider") or "").strip()
    providers = _dict_value(hermes_cfg.get("providers"))
    custom_entry = _dict_value(providers.get(provider)) if provider else {}
    if custom_entry:
        _merge_nonempty(result, "base_url", custom_entry.get("base_url") or custom_entry.get("url"), sources, f"hermes.config.yaml:providers.{provider}.base_url")
        _merge_key(result, custom_entry.get("api_key"), sources, f"hermes.config.yaml:providers.{provider}.api_key")
        _merge_nonempty(result, "api_key_env", custom_entry.get("api_key_env") or custom_entry.get("key_env"), sources, f"hermes.config.yaml:providers.{provider}.api_key_env")

    if env.get("FG_LLM_PROVIDER") and env.get("FG_LLM_MODEL"):
        result["provider"] = env["FG_LLM_PROVIDER"].strip()
        result["model"] = env["FG_LLM_MODEL"].strip()
        sources.append("env:FG_LLM_PROVIDER/FG_LLM_MODEL")
    provider = str(result.get("provider") or "").strip()
    if provider and not str(result.get("base_url") or "").strip():
        default_base = _DEFAULT_BASE_URLS.get(provider.lower())
        if default_base:
            result["base_url"] = default_base
            sources.append(f"default_base_url:{provider.lower()}")
    result["sources"] = sources
    return result


def _resolve_trace_jsonl_path(data_root: Path, raw_path: Any) -> Optional[Path]:
    if not raw_path:
        return None
    path = Path(str(raw_path))
    return path if path.is_absolute() else data_root / path


def _read_jsonl_events(path: Optional[Path]) -> tuple[List[Dict[str, Any]], Optional[str]]:
    if path is None:
        return [], "jsonl_path_missing"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return [], f"read_failed:{type(exc).__name__}:{exc}"
    events: List[Dict[str, Any]] = []
    for line in lines[-200:]:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events, None


def _row_has_usage(row: Mapping[str, Any]) -> bool:
    return _positive_int(row.get("total_input_tokens")) or _positive_int(row.get("total_output_tokens"))


def _contains_usage(value: Any) -> bool:
    if isinstance(value, dict):
        usage = value.get("usage")
        if isinstance(usage, dict) and any(
            _positive_int(usage.get(k))
            for k in ("input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens")
        ):
            return True
        return any(_contains_usage(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_usage(v) for v in value)
    return False


def _contains_key(value: Any, keys: set[str]) -> bool:
    if isinstance(value, dict):
        if any(k in value for k in keys):
            return True
        return any(_contains_key(v, keys) for v in value.values())
    if isinstance(value, list):
        return any(_contains_key(v, keys) for v in value)
    return False


def _permission_from_capture(capture: Mapping[str, Any]) -> str:
    if capture.get("ok") is False:
        return "denied" if str(capture.get("state") or "") == "permission_denied" else "unknown"
    return "granted"


def _candidate_key_envs(provider: str, resolved: Mapping[str, Any]) -> List[str]:
    out: List[str] = []
    explicit = resolved.get("api_key_env")
    if isinstance(explicit, str) and explicit.strip():
        out.append(explicit.strip())
    out.extend(_PROVIDER_KEY_ENVS.get(provider.lower(), ()))
    return list(dict.fromkeys(out))


def _key_required(provider: str, base_url: str) -> bool:
    provider_l = provider.lower()
    if provider_l in _LOCAL_NO_KEY_PROVIDERS:
        return False
    value = base_url.lower()
    if value.startswith("http://127.") or value.startswith("http://localhost") or value.startswith("http://[::1]"):
        return False
    return True


def _parse_dotenv(path: Path) -> Dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    out: Dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        if key:
            out[key] = value.strip().strip("'\"")
    return out


def _read_json_dict(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _read_yaml_dict(path: Path) -> Dict[str, Any]:
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _merge_nonempty(target: Dict[str, Any], key: str, value: Any, sources: List[str], source: str) -> None:
    if _has_value(value) and not _has_value(target.get(key)):
        target[key] = str(value).strip()
        sources.append(source)


def _merge_key(target: Dict[str, Any], value: Any, sources: List[str], source: str) -> None:
    if _has_value(value) and not _has_value(target.get("api_key")):
        target["api_key"] = str(value).strip()
        target["api_key_source"] = source
        sources.append(source)


def _first_error(payload: Mapping[str, Any]) -> Dict[str, Any]:
    for item in _list_value(payload.get("errors")):
        if isinstance(item, dict):
            return item
    return {}


def _has_value(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _dict_value(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list_value(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _positive_int(value: Any) -> bool:
    try:
        return int(value) > 0
    except (TypeError, ValueError):
        return False


def _check(check_id: str, status: DoctorStatus, summary: str, **extra: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "id": check_id,
        "status": status.value,
        "summary": summary,
    }
    payload.update(extra)
    return payload


def _overall_status(checks: Sequence[Mapping[str, Any]]) -> DoctorStatus:
    statuses = {str(check.get("status") or "") for check in checks}
    if DoctorStatus.BLOCKED.value in statuses:
        return DoctorStatus.BLOCKED
    if DoctorStatus.ACTION_REQUIRED.value in statuses:
        return DoctorStatus.ACTION_REQUIRED
    if DoctorStatus.WARN.value in statuses:
        return DoctorStatus.WARN
    return DoctorStatus.OK


def _summary_counts(checks: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    counts = {status.value: 0 for status in DoctorStatus}
    for check in checks:
        status = str(check.get("status") or DoctorStatus.WARN.value)
        counts[status] = counts.get(status, 0) + 1
    return counts
