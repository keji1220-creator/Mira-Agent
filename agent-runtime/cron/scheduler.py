"""
Cron job scheduler - executes due jobs.

Provides tick() which checks for due jobs and runs them. The gateway
calls this every 60 seconds from a background thread.

Uses a file-based lock (~/.hermes/cron/.tick.lock) so only one tick
runs at a time if multiple processes overlap.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import json
import logging
import os
import subprocess
import sys
import time

# fcntl is Unix-only; on Windows use msvcrt for file locking
try:
    import fcntl
except ImportError:
    fcntl = None
    try:
        import msvcrt
    except ImportError:
        msvcrt = None
from pathlib import Path
from typing import Any, Dict, List, Optional

# Add parent directory to path for imports BEFORE repo-level imports.
# Without this, standalone invocations (e.g. after `hermes update` reloads
# the module) fail with ModuleNotFoundError for hermes_time et al.
sys.path.insert(0, str(Path(__file__).parent.parent))

from hermes_constants import get_hermes_home
from hermes_cli.config import load_config, _expand_env_vars
from hermes_time import now as _hermes_now
from connectors.runtime_gate import (
    connector_agent_readiness,
    connector_runtime_enabled,
    macos_pim_domain_enabled,
)

logger = logging.getLogger(__name__)
CHAT_EQUIVALENT_CRON_SESSION_KINDS = frozenset({"heartbeat", "user_cron"})
CRON_EXECUTION_GUIDANCE = (
    "[IMPORTANT: You are running as a scheduled cron job. "
    "DELIVERY: Your final response will be automatically delivered "
    "to the user — do NOT use send_message or try to deliver "
    "the output yourself. Just produce your report/output as your "
    "final response and the system handles the rest. "
    "SILENT: If there is genuinely nothing new to report, respond "
    "with exactly \"[SILENT]\" (nothing else) to suppress delivery. "
    "Never combine [SILENT] with content — either report your "
    "findings normally, or say [SILENT] and nothing more.]"
)


def _resolve_cron_enabled_toolsets(job: dict, cfg: dict) -> list[str] | None:
    """Resolve the toolset list for a cron job.

    Precedence:
    1. Per-job ``enabled_toolsets`` (set via ``cronjob`` tool on create/update).
       Keeps the agent's job-scoped toolset override intact — #6130.
    2. Per-platform ``hermes tools`` config for the ``cron`` platform.
       Mirrors gateway behavior (``_get_platform_tools(cfg, platform_key)``)
       so users can gate cron toolsets globally without recreating every job.
    3. ``None`` on any lookup failure — AIAgent loads the full default set
       (legacy behavior before this change, preserved as the safety net).

    _DEFAULT_OFF_TOOLSETS ({moa, homeassistant, rl}) are removed by
    ``_get_platform_tools`` for unconfigured platforms, so fresh installs
    get cron WITHOUT ``moa`` by default (issue reported by Norbert —
    surprise $4.63 run).
    """
    per_job = job.get("enabled_toolsets")
    if per_job:
        return per_job
    try:
        from hermes_cli.tools_config import _get_platform_tools  # lazy: avoid heavy import at cron module load
        return sorted(_get_platform_tools(cfg or {}, "cron"))
    except Exception as exc:
        logger.warning(
            "Cron toolset resolution failed, falling back to full default toolset: %s",
            exc,
        )
        return None


def _merge_required_toolsets(
    enabled_toolsets: list[str] | None,
    required_toolsets: list[str],
) -> list[str] | None:
    if enabled_toolsets is None:
        return None
    merged = list(enabled_toolsets)
    existing = {str(item).strip().lower() for item in merged}
    for toolset in required_toolsets:
        normalized = str(toolset).strip().lower()
        if normalized and normalized not in existing:
            merged.append(toolset)
            existing.add(normalized)
    return merged


def _resolve_agent_enabled_toolsets(job: dict, cfg: dict, run_profile: Any) -> list[str] | None:
    """Resolve toolsets for cron-backed Agent runs.

    Heartbeat and user-requested cron use chat-equivalent runtime tools by
    default for chat-equivalent behavior. Explicit per-job toolset overrides are still
    honored, with the surface outlet merged so those runs can call
    ``emit_surface_event``.
    """
    session_kind = getattr(run_profile, "session_kind", "")
    if run_profile.enabled_toolsets is not None:
        base = run_profile.enabled_toolsets
        if session_kind in CHAT_EQUIVALENT_CRON_SESSION_KINDS:
            return _merge_required_toolsets(base, ["surface"])
        return base
    if session_kind in CHAT_EQUIVALENT_CRON_SESSION_KINDS:
        return None
    return _resolve_cron_enabled_toolsets(job, cfg)


def _cron_ephemeral_system_prompt(existing: str | None) -> str:
    existing_prompt = str(existing or "").strip()
    if not existing_prompt:
        return CRON_EXECUTION_GUIDANCE
    return f"{CRON_EXECUTION_GUIDANCE}\n\n{existing_prompt}"


def _resolve_agent_disabled_toolsets(run_profile: Any) -> list[str] | None:
    if run_profile.disabled_toolsets is not None:
        return run_profile.disabled_toolsets
    if getattr(run_profile, "session_kind", "") in CHAT_EQUIVALENT_CRON_SESSION_KINDS:
        return None
    return ["cronjob", "messaging", "clarify"]


def _cron_job_session_kind(job: dict) -> str:
    job_id = str(job.get("id") or "")
    metadata = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
    # Managed FG cron rows have stable ids. Treat those ids as authoritative
    # so stale jobs.json metadata from older migrations cannot make dream runs
    # execute as heartbeat sessions.
    if job_id in {"fg.heartbeat", "heartbeat"}:
        return "heartbeat"
    if job_id == "fg.dream_hourly":
        return "hourly_dream"
    if job_id == "fg.dream_daily":
        return "daily_dream"
    explicit = str(metadata.get("session_kind") or "").strip().lower()
    if explicit:
        return explicit
    role = str(metadata.get("role") or "").strip().lower()
    if role in {"heartbeat", "trigger", "hourly_dream", "daily_dream", "user_cron"}:
        return role
    if role in {
        "memory_ingest",
        "system_cron_ingest",
        "proactive_tick",
        "connector_ingest",
    }:
        return "system_cron_ingest"
    if metadata.get("trigger_source"):
        return "trigger"
    if bool(metadata.get("fg_managed")) or job_id.startswith("fg."):
        return "system_cron_ingest"
    return "user_cron"


def _resolve_job_run_profile(job: dict, cfg: dict):
    from agent.run_profiles import resolve_run_profile

    return resolve_run_profile(
        _cron_job_session_kind(job),
        job=job,
        entrypoint="cron",
        config=cfg or {},
    )


def _runtime_provider_kwargs_for_job(job: dict, *, model: str = "") -> dict:
    """Bridge mac-app runtime env into cron provider resolution.

    The embedded gateway receives the active Hermes runtime through
    ``FG_LLM_*`` env vars from the mac app. ``resolve_runtime_provider()``
    intentionally knows only provider-native env/config names, so FG-managed
    cron jobs need this adapter layer to use the same runtime as foreground
    chat without depending on stale ``~/.hermes`` state.
    """
    def _is_stale_kimi_coding_base(url: str) -> bool:
        return url.rstrip("/").lower() in {
            "https://api.kimi.com/coding",
            "https://api.kimi.com/coding/v1",
        }

    def _is_stale_kimi_coding_provider(provider: str) -> bool:
        return provider.lower() in {"kimi", "kimi-coding", "kimi-for-coding", "moonshot"}

    def _normalize_kimi_product_provider(provider: str) -> str:
        return "kimi-coding-cn" if _is_stale_kimi_coding_provider(provider) else provider

    def _normalize_kimi_product_model(value: str) -> str:
        normalized = value.strip().lower()
        if normalized in {"kimi-for-coding", "kimi-k2.6"}:
            return "kimi-k2.7-code"
        return value

    def _normalize_kimi_product_base_url(value: str) -> str:
        return "https://api.moonshot.cn/v1" if _is_stale_kimi_coding_base(value) else value

    def _read_fg_runtime_config() -> dict:
        root = os.getenv("FG_DATA_ROOT") or str(Path.home() / ".focusguardian")
        path = Path(root).expanduser() / "config.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _fg_config_runtime_provider_and_base_url() -> tuple[str, str]:
        cfg = _read_fg_runtime_config()
        hermes = cfg.get("hermes") if isinstance(cfg.get("hermes"), dict) else {}
        llm = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
        provider = str(
            hermes.get("provider")
            or llm.get("provider")
            or ""
        ).strip()
        base_url = str(
            hermes.get("base_url")
            or llm.get("base_url")
            or ""
        ).strip()
        return provider, base_url

    def _read_keychain_password(service: str) -> str:
        try:
            from hermes_cli.auth import _read_macos_keychain_password as _read
        except Exception:
            return ""
        try:
            return (_read(service) or "").strip()
        except Exception:
            return ""

    def _not_stale_kimi_coding_key(value: Any) -> str:
        cleaned = str(value or "").strip()
        lowered = cleaned.lower()
        if not lowered.startswith("sk-"):
            return ""
        if lowered.startswith("sk-kimi-"):
            return ""
        # OpenRouter credentials are valid only for the OpenRouter provider.
        # Passing them to Moonshot/Kimi cron jobs produces 401s.
        if lowered.startswith("sk-or-"):
            return ""
        return cleaned

    def _fg_config_api_key_for_provider(provider_l: str) -> str:
        cfg = _read_fg_runtime_config()
        hermes = cfg.get("hermes") if isinstance(cfg.get("hermes"), dict) else {}
        llm = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
        if provider_l in {
            "kimi-coding-cn",
            "kimi-cn",
            "moonshot-cn",
            "kimi-platform",
            "kimi-open-platform",
        }:
            candidates = (
                hermes.get("moonshot_api_key"),
                hermes.get("kimi_cn_api_key"),
                hermes.get("api_key"),
                # The mac app's foreground chat path resolves product Kimi from
                # llm.api_key. Cron must accept the same source so background
                # Mira jobs do not 401 while chat is healthy.
                llm.get("api_key"),
                _read_keychain_password("MiraKimiAPIKey"),
                # Historical FG settings stored the product Kimi/Moonshot key
                # in this field even when provider != openrouter. Keep this
                # as a last-resort compatibility fallback so a stale legacy
                # value cannot override the current Keychain secret.
                hermes.get("openrouter_api_key"),
            )
            for candidate in candidates:
                key = _not_stale_kimi_coding_key(candidate)
                if key:
                    return key
            return ""
        if provider_l == "openrouter":
            candidates = (
                hermes.get("openrouter_api_key"),
                hermes.get("api_key"),
                _read_keychain_password("MiraOpenRouterAPIKey"),
            )
        else:
            candidates = (
                hermes.get("api_key"),
                hermes.get("openrouter_api_key"),
            )
        for candidate in candidates:
            key = str(candidate or "").strip()
            if key:
                return key
        return ""

    job_provider = _normalize_kimi_product_provider(str(job.get("provider") or "").strip())
    cfg_provider, cfg_base_url = _fg_config_runtime_provider_and_base_url()
    fg_provider = (
        os.getenv("FG_LLM_PROVIDER")
        or os.getenv("HERMES_INFERENCE_PROVIDER")
        or cfg_provider
        or ""
    ).strip()
    fg_provider = _normalize_kimi_product_provider(fg_provider)
    requested = job_provider or fg_provider or None
    using_fg_runtime = not job_provider and bool(fg_provider)

    runtime_kwargs: dict[str, Any] = {"requested": requested}

    job_base_url = str(job.get("base_url") or "").strip()
    if job_base_url:
        runtime_kwargs["explicit_base_url"] = _normalize_kimi_product_base_url(job_base_url)
    elif using_fg_runtime:
        fg_base_url = (
            os.getenv("FG_LLM_BASE_URL")
            or os.getenv("FG_BASE_URL")
            or cfg_base_url
            or ""
        ).strip()
        if fg_base_url:
            runtime_kwargs["explicit_base_url"] = _normalize_kimi_product_base_url(fg_base_url)

    job_api_key = str(job.get("api_key") or "").strip()
    if job_api_key:
        runtime_kwargs["explicit_api_key"] = job_api_key
    elif using_fg_runtime:
        provider_l = (requested or "").lower()
        if provider_l in {"kimi-coding-cn", "kimi-cn", "moonshot-cn", "kimi-platform", "kimi-open-platform"}:
            env_key = (
                os.getenv("MOONSHOT_API_KEY")
                or os.getenv("KIMI_CN_API_KEY")
                or os.getenv("FG_API_KEY")
                or ""
            ).strip()
        elif provider_l in {"kimi", "kimi-coding", "kimi-for-coding", "moonshot"}:
            env_key = (
                os.getenv("MOONSHOT_API_KEY")
                or os.getenv("KIMI_CN_API_KEY")
                or os.getenv("FG_API_KEY")
                or ""
            ).strip()
        elif provider_l == "openrouter":
            env_key = (
                os.getenv("OPENROUTER_API_KEY")
                or os.getenv("FG_API_KEY")
                or ""
            ).strip()
        else:
            env_key = (os.getenv("FG_API_KEY") or "").strip()
        if not env_key:
            env_key = _fg_config_api_key_for_provider(provider_l)
        if env_key:
            runtime_kwargs["explicit_api_key"] = env_key

    target_model = str(
        model
        or os.getenv("FG_LLM_MODEL")
        or os.getenv("HERMES_MODEL")
        or ""
    ).strip()
    if target_model:
        runtime_kwargs["target_model"] = _normalize_kimi_product_model(target_model)

    return runtime_kwargs

# Valid delivery platforms — used to validate user-supplied platform names
# in cron delivery targets, preventing env var enumeration via crafted names.
_KNOWN_DELIVERY_PLATFORMS = frozenset({
    "telegram", "discord", "slack", "whatsapp", "signal",
    "matrix", "mattermost", "homeassistant", "dingtalk", "feishu",
    "wecom", "wecom_callback", "weixin", "sms", "email", "webhook", "bluebubbles",
    "qqbot",
})

# Platforms that support a configured cron/notification home target, mapped to
# the environment variable used by gateway setup/runtime config.
_HOME_TARGET_ENV_VARS = {
    "matrix": "MATRIX_HOME_ROOM",
    "telegram": "TELEGRAM_HOME_CHANNEL",
    "discord": "DISCORD_HOME_CHANNEL",
    "slack": "SLACK_HOME_CHANNEL",
    "signal": "SIGNAL_HOME_CHANNEL",
    "mattermost": "MATTERMOST_HOME_CHANNEL",
    "sms": "SMS_HOME_CHANNEL",
    "email": "EMAIL_HOME_ADDRESS",
    "dingtalk": "DINGTALK_HOME_CHANNEL",
    "feishu": "FEISHU_HOME_CHANNEL",
    "wecom": "WECOM_HOME_CHANNEL",
    "weixin": "WEIXIN_HOME_CHANNEL",
    "bluebubbles": "BLUEBUBBLES_HOME_CHANNEL",
    "qqbot": "QQBOT_HOME_CHANNEL",
}

# Legacy env var names kept for back-compat.  Each entry is the current
# primary env var → the previous name.  _get_home_target_chat_id falls
# back to the legacy name if the primary is unset, so users who set the
# old name before the rename keep working until they migrate.
_LEGACY_HOME_TARGET_ENV_VARS = {
    "QQBOT_HOME_CHANNEL": "QQ_HOME_CHANNEL",
}

from cron.jobs import get_due_jobs, mark_job_run, save_job_output, advance_next_run

# Sentinel: when a cron agent has nothing new to report, it can start its
# response with this marker to suppress delivery.  Output is still saved
# locally for audit.
SILENT_MARKER = "[SILENT]"
HEARTBEAT_OK_MARKER = "heartbeat_ok"
_RUNTIME_MAINTENANCE_INTERVAL_SECONDS = 60 * 60
_runtime_maintenance_last_run_at = time.time()

# Backward-compatible module override used by tests and emergency monkeypatches.
_hermes_home: Path | None = None


def _get_hermes_home() -> Path:
    """Resolve Hermes home dynamically while preserving test monkeypatch hooks."""
    return _hermes_home or get_hermes_home()


def _get_lock_paths() -> tuple[Path, Path]:
    """Resolve cron lock paths at call time so profile/env changes are honored."""
    hermes_home = _get_hermes_home()
    lock_dir = hermes_home / "cron"
    return lock_dir, lock_dir / ".tick.lock"


def _cron_session_visibility(job: dict) -> tuple[str, str]:
    """Return ``(visibility, session_kind)`` for a cron/trigger job."""
    profile = _resolve_job_run_profile(job, cfg={})
    return profile.visibility, profile.session_kind


def _apply_cron_session_visibility(session_db: Any, session_id: str, job: dict) -> None:
    if session_db is None or not session_id:
        return
    visibility, session_kind = _cron_session_visibility(job)
    getter = getattr(session_db, "get_session", None)
    creator = getattr(session_db, "create_session", None)
    if callable(getter) and callable(creator):
        try:
            if getter(session_id) is None:
                metadata = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
                source = "trigger" if metadata.get("trigger_source") else "cron"
                creator(
                    session_id,
                    source,
                    visibility=visibility,
                    session_kind=session_kind,
                )
        except Exception:
            logger.debug(
                "Job '%s': failed to pre-create session row for %s",
                job.get("id"), session_id,
                exc_info=True,
            )
    setter = getattr(session_db, "set_session_visibility", None)
    if not callable(setter):
        return
    try:
        setter(session_id, visibility=visibility, session_kind=session_kind)
    except Exception:
        logger.debug(
            "Job '%s': failed to apply session visibility for %s",
            job.get("id"), session_id,
            exc_info=True,
        )


def _is_silent_cron_response(job: dict, final_response: str) -> bool:
    content = str(final_response or "").strip()
    if not content:
        return False
    profile = _resolve_job_run_profile(job, cfg={})
    if profile.session_kind == "heartbeat":
        return content == HEARTBEAT_OK_MARKER
    if SILENT_MARKER in content.upper():
        return True
    return False


def _surface_title_from_response(job: dict, final_response: str) -> str:
    for line in str(final_response or "").splitlines():
        clean = line.strip(" \t#*-")
        if clean:
            return clean[:80]
    return str(job.get("name") or job.get("id") or "Mira 主动结果")[:80]


def _maybe_emit_cron_today_surface_event(
    job: dict,
    final_response: str,
    output_file: Path | str | None,
) -> Optional[str]:
    """Write a Today row for visible active cron outputs.

    Agents are still encouraged to call ``emit_surface_event`` with richer
    evidence, but beta should not depend on the model remembering that extra
    call. This bridge is deliberately narrower than the tool: only heartbeat
    and user-requested cron runs can reach it, and silent/no-op outputs are
    skipped.
    """
    response = str(final_response or "").strip()
    if not response:
        return None
    session_kind = _cron_job_session_kind(job)
    if session_kind not in CHAT_EQUIVALENT_CRON_SESSION_KINDS:
        return None
    if _is_silent_cron_response(job, response):
        return None
    session_id = str(job.get("_fg_resolved_session_id") or "").strip()
    if not session_id:
        logger.debug(
            "Job '%s': skipping Today surface bridge without resolved session_id",
            job.get("id"),
        )
        return None

    try:
        from plugins.memory.focus_guardian.memory import (
            MemoryStore,
            SurfaceEvent,
            new_surface_event_id,
        )
    except Exception as exc:
        logger.debug("Job '%s': surface bridge unavailable: %s", job.get("id"), exc)
        return None

    now_ms = int(time.time() * 1000)
    job_id = str(job.get("id") or "")
    source_ref = f"cron:{job_id}:{Path(output_file).name if output_file else now_ms}"
    output_path = str(output_file) if output_file else ""
    evidence: list[dict[str, Any]] = [{
        "type": "cron_output",
        "ref": source_ref,
        "path": output_path,
        "session_id": session_id,
    }]
    debug_meta = {
        "job_id": job_id,
        "session_kind": session_kind,
        "source_session_id": session_id,
    }
    if output_path:
        debug_meta["storage_ref"] = output_path

    store = MemoryStore()
    try:
        for existing in store.query_surface_events(surface_kind="today", status="active"):
            if existing.session_id == session_id and existing.source_kind == session_kind:
                return existing.id
        event = SurfaceEvent(
            id=new_surface_event_id(),
            surface_kind="today",
            title=_surface_title_from_response(job, response),
            body=response[:1000],
            source="Mira",
            source_kind=session_kind,
            source_ref=source_ref,
            event_type="attention",
            session_id=session_id,
            status="active",
            priority=None,
            confidence=0.75,
            evidence=evidence,
            created_at=now_ms,
            updated_at=now_ms,
            debug_meta=debug_meta,
        )
        return store.upsert_surface_event(event)
    except Exception as exc:
        logger.debug("Job '%s': failed to write Today surface event: %s", job_id, exc)
        return None
    finally:
        store.close()


def _agent_failure_is_silent_noop(job: dict, result: dict) -> bool:
    """Treat exact silent no-op output as a successful hidden cron run.

    Some agent transports report ``completed=False`` when the assistant
    produces no user-facing content. For dream/heartbeat cron jobs that is
    valid if, and only if, the only surfaced text is the silent marker. Do not
    mask real provider/tool failures that include a separate error string.
    """
    error_text = str(result.get("error") or "").strip()
    final_response = str(result.get("final_response") or "").strip()
    if error_text and error_text != final_response:
        return False
    if not final_response:
        return False
    return _is_silent_cron_response(job, final_response)


def _format_agent_cron_output(
    job: dict,
    *,
    prompt: str,
    final_response: str,
) -> str:
    logged_response = final_response if final_response else "(No response generated)"
    return f"""# Cron Job: {job["name"]}

**Job ID:** {job["id"]}
**Run Time:** {_hermes_now().strftime('%Y-%m-%d %H:%M:%S')}
**Schedule:** {job.get('schedule_display', 'N/A')}

## Prompt

{prompt}

## Response

{logged_response}
"""


def _maybe_run_runtime_maintenance(*, now: float | None = None) -> dict | None:
    """Run best-effort runtime cleanup from the cron ticker, at most hourly."""
    global _runtime_maintenance_last_run_at
    try:
        interval = float(
            os.getenv(
                "FG_RUNTIME_MAINTENANCE_INTERVAL_SECONDS",
                str(_RUNTIME_MAINTENANCE_INTERVAL_SECONDS),
            )
        )
    except (TypeError, ValueError):
        interval = float(_RUNTIME_MAINTENANCE_INTERVAL_SECONDS)
    if interval <= 0:
        return None

    current = time.time() if now is None else now
    if current - _runtime_maintenance_last_run_at < interval:
        return None
    _runtime_maintenance_last_run_at = current

    try:
        from gateway.runtime_maintenance import run_startup_maintenance

        result = run_startup_maintenance()
        if not result.get("ok", False):
            logger.warning("Runtime maintenance completed with warnings: %s", result)
        return result
    except Exception as exc:  # noqa: BLE001 - cron cleanup must never break jobs
        logger.debug("Runtime maintenance failed: %s", exc, exc_info=True)
        return {"ok": False, "errors": [f"{type(exc).__name__}: {exc}"]}


def _system_ingest_connector(job: dict) -> str | None:
    """Return the deterministic connector name for system ingest jobs."""
    if _cron_job_session_kind(job) != "system_cron_ingest":
        return None
    metadata = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
    role = str(metadata.get("role") or "").strip().lower()
    if role not in {"memory_ingest", "system_cron_ingest", "connector_ingest"}:
        return None
    connector = str(metadata.get("connector") or job.get("connector") or "").strip().lower()
    return connector or None


def _connector_data_root() -> Path:
    """Return the FocusGuardian runtime root for connector state."""
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        return Path(explicit).expanduser()
    hermes_home = get_hermes_home()
    default_hermes_home = Path.home() / ".hermes"
    if (
        hermes_home != default_hermes_home
        or (hermes_home / "config.json").exists()
        or hermes_home.name == ".focusguardian"
    ):
        return hermes_home
    return Path.home() / ".focusguardian"


def _connector_config_json() -> dict[str, Any]:
    path = _connector_data_root() / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _connector_is_enabled(connector_id: str) -> bool:
    normalized = str(connector_id or "").strip().lower()
    if normalized == "screen":
        cfg = _connector_config_json()
        connectors = cfg.get("connectors")
        if not isinstance(connectors, dict):
            return True
        value = connectors.get("screen")
        if isinstance(value, dict) and "enabled" in value:
            return bool(value.get("enabled"))
        return True
    return connector_runtime_enabled(normalized, data_root=_connector_data_root())


def _filter_enabled_system_ingest_domains(
    *,
    connector: str,
    domains: list[str] | None,
    supported_domains: set[str],
) -> tuple[list[str] | None, list[str]]:
    """Apply connector enablement gates before deterministic ingest runs."""
    if connector in {"feishu", "screen"}:
        return (domains, []) if _connector_is_enabled(connector) else ([], [connector])

    if connector != "macos_pim":
        return domains, []

    requested = list(domains) if domains is not None else sorted(supported_domains)
    if domains is None and not _connector_is_enabled("macos_pim"):
        return [], ["macos_pim"]

    disabled: list[str] = []
    allowed: list[str] = []
    for domain in requested:
        if domain in {"calendar", "reminders"} and not macos_pim_domain_enabled(
            domain,
            data_root=_connector_data_root(),
        ):
            disabled.append(domain)
        else:
            allowed.append(domain)
    if domains is None and len(allowed) == len(requested):
        return None, disabled
    return allowed, disabled


def _extract_system_ingest_domain(
    job: dict,
    *,
    connector: str,
    supported_domains: set[str],
) -> tuple[list[str] | None, str | None]:
    metadata = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
    explicit = str(metadata.get("domain") or job.get("domain") or "").strip()
    if explicit:
        if explicit in supported_domains:
            return [explicit], None
        return None, explicit

    job_id = str(job.get("id") or "")
    prefix = f"{connector}_ingest_"
    if job_id.startswith(prefix):
        domain = job_id[len(prefix):]
        if domain in supported_domains:
            return [domain], None
        return None, domain
    return None, None


def _format_deterministic_ingest_output(
    job: dict,
    *,
    connector: str,
    payload: dict,
    failed: bool = False,
    skipped: bool = False,
) -> str:
    status = " (FAILED)" if failed else " (SKIPPED)" if skipped else ""
    return (
        f"# Deterministic System Ingest: {job.get('id', '?')}{status}\n\n"
        f"**Connector:** {connector}\n"
        f"**Run Time:** {_hermes_now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"**Schedule:** {job.get('schedule_display', 'N/A')}\n\n"
        "```json\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}\n"
        "```\n"
    )


def _run_deterministic_system_ingest_job(
    job: dict,
) -> tuple[bool, str, str, Optional[str]] | None:
    connector = _system_ingest_connector(job)
    if connector is None:
        return None

    if connector == "feishu":
        from plugins.feishu.ingest_worker import FeishuIngestWorker, run_once

        supported_domains = set(FeishuIngestWorker.DOMAIN_COMMANDS)
    elif connector == "macos_pim":
        from plugins.macos_pim.ingest_worker import MacosPimIngestWorker, run_once

        supported_domains = set(MacosPimIngestWorker.DOMAIN_CALLS)
    elif connector == "screen":
        from plugins.memory.focus_guardian.screen_summary import run_once

        supported_domains = {"summary"}
    else:
        if not _connector_is_enabled(connector):
            payload = {
                "ok": True,
                "status": "SKIPPED",
                "connector": connector,
                "ingest_connector": connector,
                "domains": [],
                "error_kind": "CONNECTOR_DISABLED",
                "error": f"{connector} connector is disabled",
                "remediation": (
                    "This stale system ingest job is ignored while the connector "
                    "is disabled in Mira Connectors."
                ),
            }
            return (
                True,
                _format_deterministic_ingest_output(
                    job,
                    connector=connector,
                    payload=payload,
                    skipped=True,
                ),
                SILENT_MARKER,
                None,
            )

        error = (
            f"UNSUPPORTED_CONNECTOR: deterministic system ingest does not "
            f"support connector {connector!r}"
        )
        payload = {
            "ok": False,
            "status": "ACTION_REQUIRED",
            "connector": connector,
            "ingest_connector": connector,
            "domains": [],
            "error_kind": "UNSUPPORTED_CONNECTOR",
            "error": error,
            "remediation": (
                "Disable this stale system cron entry or install a deterministic "
                "ingest worker for the connector."
            ),
        }
        return (
            False,
            _format_deterministic_ingest_output(
                job,
                connector=connector,
                payload=payload,
                failed=True,
            ),
            "",
            error,
        )

    domains, unsupported_domain = _extract_system_ingest_domain(
        job,
        connector=connector,
        supported_domains=supported_domains,
    )
    if unsupported_domain:
        error = (
            f"UNSUPPORTED_DOMAIN: deterministic {connector} ingest does not "
            f"support domain {unsupported_domain!r}; supported domains: "
            f"{', '.join(sorted(supported_domains))}"
        )
        payload = {
            "ok": False,
            "connector": connector,
            "domain": unsupported_domain,
            "error_kind": "UNSUPPORTED_DOMAIN",
            "error": error,
            "remediation": (
                "Install a deterministic ingest worker for this domain or "
                "disable the stale system cron entry."
            ),
        }
        return (
            False,
            _format_deterministic_ingest_output(
                job,
                connector=connector,
                payload=payload,
                failed=True,
            ),
            "",
            error,
        )

    if connector == "feishu":
        readiness = connector_agent_readiness(
            "feishu",
            data_root=_connector_data_root(),
        )
        if not readiness.ready:
            error_kind = (
                "CONNECTOR_AUTH_REQUIRED"
                if readiness.reason == "auth_required"
                else "CONNECTOR_DISABLED"
            )
            error = f"{error_kind}: feishu"
            payload = {
                "ok": False,
                "status": "ACTION_REQUIRED",
                "connector": "feishu",
                "ingest_connector": connector,
                "domains": [],
                "error_kind": error_kind,
                "error": (
                    "feishu connector requires lark-cli authorization"
                    if error_kind == "CONNECTOR_AUTH_REQUIRED"
                    else "feishu connector is disabled"
                ),
                "remediation": (
                    "Authorize Feishu in Mira Connectors before this system ingest runs."
                    if error_kind == "CONNECTOR_AUTH_REQUIRED"
                    else "Enable the connector in Mira Connectors before this system ingest runs."
                ),
            }
            return (
                False,
                _format_deterministic_ingest_output(
                    job,
                    connector=connector,
                    payload=payload,
                    failed=True,
                ),
                "",
                error,
            )

    domains, disabled_connectors = _filter_enabled_system_ingest_domains(
        connector=connector,
        domains=domains,
        supported_domains=supported_domains,
    )
    if disabled_connectors and not domains:
        disabled_connector = disabled_connectors[0]
        error = f"CONNECTOR_DISABLED: {disabled_connector}"
        payload = {
            "ok": False,
            "status": "ACTION_REQUIRED",
            "connector": disabled_connector,
            "ingest_connector": connector,
            "domains": [],
            "error_kind": "CONNECTOR_DISABLED",
            "error": f"{disabled_connector} connector is disabled",
            "disabled_connectors": disabled_connectors,
            "remediation": "Enable the connector in Mira Connectors before this system ingest runs.",
        }
        return (
            False,
            _format_deterministic_ingest_output(
                job,
                connector=connector,
                payload=payload,
                failed=True,
            ),
            "",
            error,
        )

    try:
        result = run_once() if connector == "screen" else run_once(domains=domains)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        payload = {
            "ok": False,
            "connector": connector,
            "domains": domains,
            "error_kind": "INGEST_WORKER_EXCEPTION",
            "error": error,
            "remediation": "Check the deterministic ingest worker traceback and retry next tick.",
        }
        return (
            False,
            _format_deterministic_ingest_output(
                job,
                connector=connector,
                payload=payload,
                failed=True,
            ),
            "",
            error,
        )

    if connector == "screen":
        reason = getattr(result, "unavailable_reason", None)
        ok = reason is None or reason == "no_recent_frames"
        errors = [] if ok else [{
            "domain": "summary",
            "error_kind": "SCREEN_SUMMARY_UNAVAILABLE",
            "error": reason,
        }]
        payload = {
            "ok": ok,
            "connector": connector,
            "domains": {"summary": getattr(result, "written", 0)},
            "errors": errors,
            "written": getattr(result, "written", 0),
            "skipped": getattr(result, "skipped", 0),
            "record_ids": getattr(result, "record_ids", []),
            "unavailable_reason": reason,
        }
    else:
        payload = {
            "ok": result.ok,
            "connector": connector,
            "domains": result.domains,
            "errors": result.errors,
            "l1_root": result.l1_root,
        }
        ok = bool(result.ok)
    if ok:
        return (
            True,
            _format_deterministic_ingest_output(
                job,
                connector=connector,
                payload=payload,
            ),
            SILENT_MARKER,
            None,
        )

    error = "; ".join(
        f"{err.get('domain')}: {err.get('error_kind')}: {err.get('error')}"
        for err in payload.get("errors", [])
    ) or f"{connector} deterministic ingest failed"
    return (
        False,
        _format_deterministic_ingest_output(
            job,
            connector=connector,
            payload=payload,
            failed=True,
        ),
        "",
        error,
    )


def _resolve_origin(job: dict) -> Optional[dict]:
    """Extract origin info from a job, preserving any extra routing metadata.

    Treats non-dict origins (free-form provenance strings, ints, lists from
    migration scripts or hand-edited jobs.json) as missing instead of
    crashing with ``AttributeError`` on ``origin.get(...)``. Without this
    guard, a job tagged with e.g. ``"combined-digest-replaces-x-and-y"``
    crashed every fire attempt with
    ``'str' object has no attribute 'get'`` — ``mark_job_run`` recorded the
    failure, but the next tick re-loaded the same poisoned origin and
    crashed identically until the field was patched manually (#18722).
    """
    origin = job.get("origin")
    if not isinstance(origin, dict):
        return None
    platform = origin.get("platform")
    chat_id = origin.get("chat_id")
    if platform and chat_id:
        return origin
    return None


def _get_home_target_chat_id(platform_name: str) -> str:
    """Return the configured home target chat/room ID for a delivery platform."""
    env_var = _HOME_TARGET_ENV_VARS.get(platform_name.lower())
    if not env_var:
        return ""
    value = os.getenv(env_var, "")
    if not value:
        legacy = _LEGACY_HOME_TARGET_ENV_VARS.get(env_var)
        if legacy:
            value = os.getenv(legacy, "")
    return value


def _get_home_target_thread_id(platform_name: str) -> Optional[str]:
    """Return the optional thread/topic ID for a platform home target."""
    env_var = _HOME_TARGET_ENV_VARS.get(platform_name.lower())
    if not env_var:
        return None
    value = os.getenv(f"{env_var}_THREAD_ID", "").strip()
    if not value:
        legacy = _LEGACY_HOME_TARGET_ENV_VARS.get(env_var)
        if legacy:
            value = os.getenv(f"{legacy}_THREAD_ID", "").strip()
    return value or None


def _resolve_single_delivery_target(job: dict, deliver_value: str) -> Optional[dict]:
    """Resolve one concrete auto-delivery target for a cron job."""

    origin = _resolve_origin(job)

    if deliver_value == "local":
        return None

    if deliver_value == "origin":
        if origin:
            return {
                "platform": origin["platform"],
                "chat_id": str(origin["chat_id"]),
                "thread_id": origin.get("thread_id"),
            }
        # Origin missing (e.g. job created via API/script) — try each
        # platform's home channel as a fallback instead of silently dropping.
        for platform_name in _HOME_TARGET_ENV_VARS:
            chat_id = _get_home_target_chat_id(platform_name)
            if chat_id:
                logger.info(
                    "Job '%s' has deliver=origin but no origin; falling back to %s home channel",
                    job.get("name", job.get("id", "?")),
                    platform_name,
                )
                return {
                    "platform": platform_name,
                    "chat_id": chat_id,
                    "thread_id": _get_home_target_thread_id(platform_name),
                }
        return None

    if ":" in deliver_value:
        platform_name, rest = deliver_value.split(":", 1)
        platform_key = platform_name.lower()

        from tools.send_message_tool import _parse_target_ref

        parsed_chat_id, parsed_thread_id, is_explicit = _parse_target_ref(platform_key, rest)
        if is_explicit:
            chat_id, thread_id = parsed_chat_id, parsed_thread_id
        else:
            chat_id, thread_id = rest, None

        # Resolve human-friendly labels like "Alice (dm)" to real IDs.
        try:
            from gateway.channel_directory import resolve_channel_name
            resolved = resolve_channel_name(platform_key, chat_id)
            if resolved:
                parsed_chat_id, parsed_thread_id, resolved_is_explicit = _parse_target_ref(platform_key, resolved)
                if resolved_is_explicit:
                    chat_id = parsed_chat_id
                    if parsed_thread_id is not None:
                        thread_id = parsed_thread_id
                else:
                    chat_id = resolved
        except Exception:
            pass

        return {
            "platform": platform_name,
            "chat_id": chat_id,
            "thread_id": thread_id,
        }

    platform_name = deliver_value
    if origin and origin.get("platform") == platform_name:
        return {
            "platform": platform_name,
            "chat_id": str(origin["chat_id"]),
            "thread_id": origin.get("thread_id"),
        }

    if platform_name.lower() not in _KNOWN_DELIVERY_PLATFORMS:
        return None
    chat_id = _get_home_target_chat_id(platform_name)
    if not chat_id:
        return None

    return {
        "platform": platform_name,
        "chat_id": chat_id,
        "thread_id": _get_home_target_thread_id(platform_name),
    }


def _normalize_deliver_value(deliver) -> str:
    """Normalize a stored/submitted ``deliver`` value to its canonical string form.

    The contract is that ``deliver`` is a string (``"local"``, ``"origin"``,
    ``"telegram"``, ``"telegram:-1001:17"``, or comma-separated combinations).
    Historically some callers — MCP clients passing an array, direct edits of
    ``jobs.json``, or stale code paths — have stored a list/tuple like
    ``["telegram"]``.  ``str(["telegram"])`` would serialize to the literal
    string ``"['telegram']"``, which is not a known platform and fails
    resolution silently.  Flatten lists/tuples into a comma-separated string
    so both forms work.  Returns ``"local"`` for anything falsy.
    """
    if deliver is None or deliver == "":
        return "local"
    if isinstance(deliver, (list, tuple)):
        parts = [str(p).strip() for p in deliver if str(p).strip()]
        return ",".join(parts) if parts else "local"
    return str(deliver)


def _resolve_delivery_targets(job: dict) -> List[dict]:
    """Resolve all concrete auto-delivery targets for a cron job (supports comma-separated deliver)."""
    deliver = _normalize_deliver_value(job.get("deliver", "local"))
    if deliver == "local":
        return []
    parts = [p.strip() for p in deliver.split(",") if p.strip()]
    seen = set()
    targets = []
    for part in parts:
        target = _resolve_single_delivery_target(job, part)
        if target:
            key = (target["platform"].lower(), str(target["chat_id"]), target.get("thread_id"))
            if key not in seen:
                seen.add(key)
                targets.append(target)
    return targets


def _resolve_delivery_target(job: dict) -> Optional[dict]:
    """Resolve the concrete auto-delivery target for a cron job, if any."""
    targets = _resolve_delivery_targets(job)
    return targets[0] if targets else None


# Media extension sets — audio routing is centralized in gateway.platforms.base
# via should_send_media_as_audio() so Telegram-specific rules stay in one place.
_VIDEO_EXTS = frozenset({'.mp4', '.mov', '.avi', '.mkv', '.webm', '.3gp'})
_IMAGE_EXTS = frozenset({'.jpg', '.jpeg', '.png', '.webp', '.gif'})


def _send_media_via_adapter(
    adapter,
    chat_id: str,
    media_files: list,
    metadata: dict | None,
    loop,
    job: dict,
    platform=None,
) -> None:
    """Send extracted MEDIA files as native platform attachments via a live adapter.

    Routes each file to the appropriate adapter method (send_voice, send_image_file,
    send_video, send_document) based on file extension — mirroring the routing logic
    in ``BasePlatformAdapter._process_message_background``.
    """
    from pathlib import Path

    from gateway.platforms.base import should_send_media_as_audio

    for media_path, _is_voice in media_files:
        try:
            ext = Path(media_path).suffix.lower()
            route_platform = platform if platform is not None else getattr(adapter, "platform", None)
            if should_send_media_as_audio(route_platform, ext, is_voice=_is_voice):
                coro = adapter.send_voice(chat_id=chat_id, audio_path=media_path, metadata=metadata)
            elif ext in _VIDEO_EXTS:
                coro = adapter.send_video(chat_id=chat_id, video_path=media_path, metadata=metadata)
            elif ext in _IMAGE_EXTS:
                coro = adapter.send_image_file(chat_id=chat_id, image_path=media_path, metadata=metadata)
            else:
                coro = adapter.send_document(chat_id=chat_id, file_path=media_path, metadata=metadata)

            future = asyncio.run_coroutine_threadsafe(coro, loop)
            try:
                result = future.result(timeout=30)
            except TimeoutError:
                future.cancel()
                raise
            if result and not getattr(result, "success", True):
                logger.warning(
                    "Job '%s': media send failed for %s: %s",
                    job.get("id", "?"), media_path, getattr(result, "error", "unknown"),
                )
        except Exception as e:
            logger.warning("Job '%s': failed to send media %s: %s", job.get("id", "?"), media_path, e)


def _deliver_result(job: dict, content: str, adapters=None, loop=None) -> Optional[str]:
    """
    Deliver job output to the configured target(s) (origin chat, specific platform, etc.).

    When ``adapters`` and ``loop`` are provided (gateway is running), tries to
    use the live adapter first — this supports E2EE rooms (e.g. Matrix) where
    the standalone HTTP path cannot encrypt.  Falls back to standalone send if
    the adapter path fails or is unavailable.

    Returns None on success, or an error string on failure.
    """
    targets = _resolve_delivery_targets(job)
    if not targets:
        if job.get("deliver", "local") != "local":
            msg = f"no delivery target resolved for deliver={job.get('deliver', 'local')}"
            logger.warning("Job '%s': %s", job["id"], msg)
            return msg
        return None  # local-only jobs don't deliver — not a failure

    from tools.send_message_tool import _send_to_platform
    from gateway.config import load_gateway_config, Platform

    # Optionally wrap the content with a header/footer so the user knows this
    # is a cron delivery.  Wrapping is on by default; set cron.wrap_response: false
    # in config.yaml for clean output.
    wrap_response = True
    try:
        user_cfg = load_config()
        wrap_response = user_cfg.get("cron", {}).get("wrap_response", True)
    except Exception:
        pass

    if wrap_response:
        task_name = job.get("name", job["id"])
        job_id = job.get("id", "")
        delivery_content = (
            f"Cronjob Response: {task_name}\n"
            f"(job_id: {job_id})\n"
            f"-------------\n\n"
            f"{content}\n\n"
            f"To stop or manage this job, send me a new message (e.g. \"stop reminder {task_name}\")."
        )
    else:
        delivery_content = content

    # Extract MEDIA: tags so attachments are forwarded as files, not raw text
    from gateway.platforms.base import BasePlatformAdapter
    media_files, cleaned_delivery_content = BasePlatformAdapter.extract_media(delivery_content)

    try:
        config = load_gateway_config()
    except Exception as e:
        msg = f"failed to load gateway config: {e}"
        logger.error("Job '%s': %s", job["id"], msg)
        return msg

    delivery_errors = []

    for target in targets:
        platform_name = target["platform"]
        chat_id = target["chat_id"]
        thread_id = target.get("thread_id")

        # Diagnostic: log thread_id for topic-aware delivery debugging
        origin = _resolve_origin(job) or {}
        origin_thread = origin.get("thread_id")
        if origin_thread and not thread_id:
            logger.warning(
                "Job '%s': origin has thread_id=%s but delivery target lost it "
                "(deliver=%s, target=%s)",
                job["id"], origin_thread, job.get("deliver", "local"), target,
            )
        elif thread_id:
            logger.debug(
                "Job '%s': delivering to %s:%s thread_id=%s",
                job["id"], platform_name, chat_id, thread_id,
            )

        # Built-in names resolve to their enum member; plugin platform names
        # create dynamic members via Platform._missing_().
        try:
            platform = Platform(platform_name.lower())
        except (ValueError, KeyError):
            msg = f"unknown platform '{platform_name}'"
            logger.warning("Job '%s': %s", job["id"], msg)
            delivery_errors.append(msg)
            continue

        pconfig = config.platforms.get(platform)
        if not pconfig or not pconfig.enabled:
            msg = f"platform '{platform_name}' not configured/enabled"
            logger.warning("Job '%s': %s", job["id"], msg)
            delivery_errors.append(msg)
            continue

        # Prefer the live adapter when the gateway is running — this supports E2EE
        # rooms (e.g. Matrix) where the standalone HTTP path cannot encrypt.
        runtime_adapter = (adapters or {}).get(platform)
        delivered = False
        if runtime_adapter is not None and loop is not None and getattr(loop, "is_running", lambda: False)():
            # Carry the SessionStore-resolved session_id (set by
            # _resolve_session_for_job → run_job) so adapters that surface
            # cron deliveries as user-facing notifications (mac-app's
            # service_notice → UN banner) can include it as a handle for
            # "continue this session" follow-ups. See
            # ARCHITECTURE.md.
            send_metadata: Dict[str, Any] = {}
            if thread_id:
                send_metadata["thread_id"] = thread_id
            _resolved_sid = job.get("_fg_resolved_session_id")
            if _resolved_sid:
                send_metadata["session_id"] = _resolved_sid
                send_metadata["source"] = "cron"
                send_metadata["job_id"] = job.get("id", "")
            # Pass None when empty so non-FG adapters don't see a noisy {} dict.
            send_metadata = send_metadata or None
            try:
                # Send cleaned text (MEDIA tags stripped) — not the raw content
                text_to_send = cleaned_delivery_content.strip()
                adapter_ok = True
                if text_to_send:
                    future = asyncio.run_coroutine_threadsafe(
                        runtime_adapter.send(chat_id, text_to_send, metadata=send_metadata),
                        loop,
                    )
                    try:
                        send_result = future.result(timeout=60)
                    except TimeoutError:
                        future.cancel()
                        raise
                    if send_result and not getattr(send_result, "success", True):
                        err = getattr(send_result, "error", "unknown")
                        logger.warning(
                            "Job '%s': live adapter send to %s:%s failed (%s), falling back to standalone",
                            job["id"], platform_name, chat_id, err,
                        )
                        adapter_ok = False  # fall through to standalone path

                # Send extracted media files as native attachments via the live adapter
                if adapter_ok and media_files:
                    _send_media_via_adapter(
                        runtime_adapter,
                        chat_id,
                        media_files,
                        send_metadata,
                        loop,
                        job,
                        platform=platform,
                    )

                if adapter_ok:
                    logger.info("Job '%s': delivered to %s:%s via live adapter", job["id"], platform_name, chat_id)
                    delivered = True
            except Exception as e:
                logger.warning(
                    "Job '%s': live adapter delivery to %s:%s failed (%s), falling back to standalone",
                    job["id"], platform_name, chat_id, e,
                )

        if not delivered:
            # Standalone path: run the async send in a fresh event loop (safe from any thread)
            coro = _send_to_platform(platform, pconfig, chat_id, cleaned_delivery_content, thread_id=thread_id, media_files=media_files)
            try:
                result = asyncio.run(coro)
            except RuntimeError:
                # asyncio.run() checks for a running loop before awaiting the coroutine;
                # when it raises, the original coro was never started — close it to
                # prevent "coroutine was never awaited" RuntimeWarning, then retry in a
                # fresh thread that has no running loop.
                coro.close()
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(asyncio.run, _send_to_platform(platform, pconfig, chat_id, cleaned_delivery_content, thread_id=thread_id, media_files=media_files))
                    result = future.result(timeout=30)
            except Exception as e:
                msg = f"delivery to {platform_name}:{chat_id} failed: {e}"
                logger.error("Job '%s': %s", job["id"], msg)
                delivery_errors.append(msg)
                continue

            if result and result.get("error"):
                msg = f"delivery error: {result['error']}"
                logger.error("Job '%s': %s", job["id"], msg)
                delivery_errors.append(msg)
                continue

            logger.info("Job '%s': delivered to %s:%s", job["id"], platform_name, chat_id)

    if delivery_errors:
        return "; ".join(delivery_errors)
    return None


_DEFAULT_SCRIPT_TIMEOUT = 120  # seconds
# Backward-compatible module override used by tests and emergency monkeypatches.
_SCRIPT_TIMEOUT = _DEFAULT_SCRIPT_TIMEOUT


def _get_script_timeout() -> int:
    """Resolve cron pre-run script timeout from module/env/config with a safe default."""
    if _SCRIPT_TIMEOUT != _DEFAULT_SCRIPT_TIMEOUT:
        try:
            timeout = int(float(_SCRIPT_TIMEOUT))
            if timeout > 0:
                return timeout
        except Exception:
            logger.warning("Invalid patched _SCRIPT_TIMEOUT=%r; using env/config/default", _SCRIPT_TIMEOUT)

    env_value = os.getenv("HERMES_CRON_SCRIPT_TIMEOUT", "").strip()
    if env_value:
        try:
            timeout = int(float(env_value))
            if timeout > 0:
                return timeout
        except Exception:
            logger.warning("Invalid HERMES_CRON_SCRIPT_TIMEOUT=%r; using config/default", env_value)

    try:
        cfg = load_config() or {}
        cron_cfg = cfg.get("cron", {}) if isinstance(cfg, dict) else {}
        configured = cron_cfg.get("script_timeout_seconds")
        if configured is not None:
            timeout = int(float(configured))
            if timeout > 0:
                return timeout
    except Exception as exc:
        logger.debug("Failed to load cron script timeout from config: %s", exc)

    return _DEFAULT_SCRIPT_TIMEOUT


def _run_job_script(script_path: str) -> tuple[bool, str]:
    """Execute a cron job's data-collection script and capture its output.

    Scripts must reside within HERMES_HOME/scripts/.  Both relative and
    absolute paths are resolved and validated against this directory to
    prevent arbitrary script execution via path traversal or absolute
    path injection.

    Supported interpreters (chosen by file extension):

    * ``.sh`` / ``.bash`` — run with ``/bin/bash``
    * anything else — run with the current Python interpreter
      (``sys.executable``), preserving the original behaviour for
      Python-based pre-check and data-collection scripts.

    Shell support lets ``no_agent=True`` jobs ship classic bash watchdogs
    (the `memory-watchdog.sh` pattern) without wrapping them in Python.

    Args:
        script_path: Path to the script.  Relative paths are resolved
            against HERMES_HOME/scripts/.  Absolute and ~-prefixed paths
            are also validated to ensure they stay within the scripts dir.

    Returns:
        (success, output) — on failure *output* contains the error message so the
        LLM can report the problem to the user.
    """
    from hermes_constants import get_hermes_home

    scripts_dir = _get_hermes_home() / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    scripts_dir_resolved = scripts_dir.resolve()

    raw = Path(script_path).expanduser()
    if raw.is_absolute():
        path = raw.resolve()
    else:
        path = (scripts_dir / raw).resolve()

    # Guard against path traversal, absolute path injection, and symlink
    # escape — scripts MUST reside within HERMES_HOME/scripts/.
    try:
        path.relative_to(scripts_dir_resolved)
    except ValueError:
        return False, (
            f"Blocked: script path resolves outside the scripts directory "
            f"({scripts_dir_resolved}): {script_path!r}"
        )

    if not path.exists():
        return False, f"Script not found: {path}"
    if not path.is_file():
        return False, f"Script path is not a file: {path}"

    script_timeout = _get_script_timeout()

    # Pick an interpreter by extension.  Bash for .sh/.bash, Python for
    # everything else.  We deliberately do NOT honour the file's own
    # shebang: the scripts dir is trusted, but keeping the interpreter
    # choice explicit here keeps the allowed surface small and auditable.
    suffix = path.suffix.lower()
    if suffix in (".sh", ".bash"):
        argv = ["/bin/bash", str(path)]
    else:
        argv = [sys.executable, str(path)]

    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=script_timeout,
            cwd=str(path.parent),
        )
        stdout = (result.stdout or "").strip()
        stderr = (result.stderr or "").strip()

        # Redact secrets from both stdout and stderr before any return path.
        try:
            from agent.redact import redact_sensitive_text
            stdout = redact_sensitive_text(stdout)
            stderr = redact_sensitive_text(stderr)
        except Exception:
            pass

        if result.returncode != 0:
            parts = [f"Script exited with code {result.returncode}"]
            if stderr:
                parts.append(f"stderr:\n{stderr}")
            if stdout:
                parts.append(f"stdout:\n{stdout}")
            return False, "\n".join(parts)

        return True, stdout

    except subprocess.TimeoutExpired:
        return False, f"Script timed out after {script_timeout}s: {path}"
    except Exception as exc:
        return False, f"Script execution failed: {exc}"


def _parse_wake_gate(script_output: str) -> bool:
    """Parse the last non-empty stdout line of a cron job's pre-check script
    as a wake gate.

    The convention (ported from nanoclaw #1232): if the last stdout line is
    JSON like ``{"wakeAgent": false}``, the agent is skipped entirely — no
    LLM run, no delivery. Any other output (non-JSON, missing flag, gate
    absent, or ``wakeAgent: true``) means wake the agent normally.

    Returns True if the agent should wake, False to skip.
    """
    if not script_output:
        return True
    stripped_lines = [line for line in script_output.splitlines() if line.strip()]
    if not stripped_lines:
        return True
    last_line = stripped_lines[-1].strip()
    try:
        gate = json.loads(last_line)
    except (json.JSONDecodeError, ValueError):
        return True
    if not isinstance(gate, dict):
        return True
    return gate.get("wakeAgent", True) is not False


def _build_job_prompt(
    job: dict,
    prerun_script: Optional[tuple] = None,
    *,
    include_execution_guidance: bool = True,
) -> str:
    """Build the effective prompt for a cron job, optionally loading one or more skills first.

    Args:
        job: The cron job dict.
        prerun_script: Optional ``(success, stdout)`` from a script that has
            already been executed by the caller (e.g. for a wake-gate check).
            When provided, the script is not re-executed and the cached
            result is used for prompt injection. When omitted, the script
            (if any) runs inline as before.
    """
    prompt = job.get("prompt", "")
    skills = job.get("skills")

    # Run data-collection script if configured, inject output as context.
    script_path = job.get("script")
    if script_path:
        if prerun_script is not None:
            success, script_output = prerun_script
        else:
            success, script_output = _run_job_script(script_path)
        if success:
            if script_output:
                prompt = (
                    "## Script Output\n"
                    "The following data was collected by a pre-run script. "
                    "Use it as context for your analysis.\n\n"
                    f"```\n{script_output}\n```\n\n"
                    f"{prompt}"
                )
            else:
                # Script produced no output — nothing to report, skip AI call.
                return None
        else:
            prompt = (
                "## Script Error\n"
                "The data-collection script failed. Report this to the user.\n\n"
                f"```\n{script_output}\n```\n\n"
                f"{prompt}"
            )

    # Inject output from referenced cron jobs as context.
    context_from = job.get("context_from")
    if context_from:
        from cron.jobs import OUTPUT_DIR
        if isinstance(context_from, str):
            context_from = [context_from]
        for source_job_id in context_from:
            # Guard against path traversal — valid job IDs are 12-char hex strings
            if not source_job_id or not all(c in "0123456789abcdef" for c in source_job_id):
                logger.warning("context_from: skipping invalid job_id %r", source_job_id)
                continue
            try:
                job_output_dir = OUTPUT_DIR / source_job_id
                if not job_output_dir.exists():
                    continue  # silent skip — no output yet
                output_files = sorted(
                    job_output_dir.glob("*.md"),
                    key=lambda f: f.stat().st_mtime,
                    reverse=True,
                )
                if not output_files:
                    continue  # silent skip — no output yet
                latest_output = output_files[0].read_text(encoding="utf-8").strip()
                # Truncate to 8K characters to avoid prompt bloat
                _MAX_CONTEXT_CHARS = 8000
                if len(latest_output) > _MAX_CONTEXT_CHARS:
                    latest_output = latest_output[:_MAX_CONTEXT_CHARS] + "\n\n[... output truncated ...]"
                if latest_output:
                    prompt = (
                        f"## Output from job '{source_job_id}'\n"
                        "The following is the most recent output from a preceding "
                        "cron job. Use it as context for your analysis.\n\n"
                        f"```\n{latest_output}\n```\n\n"
                        f"{prompt}"
                    )
                else:
                    continue  # silent skip — empty output
            except (OSError, PermissionError) as e:
                logger.warning("context_from: failed to read output for job %r: %s", source_job_id, e)
                # silent skip — do not pollute the prompt with error messages

    if include_execution_guidance:
        prompt = f"{CRON_EXECUTION_GUIDANCE}\n\n{prompt}"
    if skills is None:
        legacy = job.get("skill")
        skills = [legacy] if legacy else []

    skill_names = [str(name).strip() for name in skills if str(name).strip()]
    if not skill_names:
        return prompt

    from tools.skills_tool import skill_view
    from tools.skill_usage import bump_use

    parts = []
    skipped: list[str] = []
    for skill_name in skill_names:
        loaded = json.loads(skill_view(skill_name))
        if not loaded.get("success"):
            error = loaded.get("error") or f"Failed to load skill '{skill_name}'"
            logger.warning("Cron job '%s': skill not found, skipping — %s", job.get("name", job.get("id")), error)
            skipped.append(skill_name)
            continue

        # Bump usage so the curator sees this skill as actively used.
        try:
            bump_use(skill_name)
        except Exception:
            logger.debug("Cron job: failed to bump skill usage for '%s'", skill_name, exc_info=True)

        content = str(loaded.get("content") or "").strip()
        if parts:
            parts.append("")
        parts.extend(
            [
                f'[IMPORTANT: The user has invoked the "{skill_name}" skill, indicating they want you to follow its instructions. The full skill content is loaded below.]',
                "",
                content,
            ]
        )

    if skipped:
        notice = (
            f"[IMPORTANT: The following skill(s) were listed for this job but could not be found "
            f"and were skipped: {', '.join(skipped)}. "
            f"Start your response with a brief notice so the user is aware, e.g.: "
            f"'⚠️ Skill(s) not found and skipped: {', '.join(skipped)}']"
        )
        parts.insert(0, notice)

    if prompt:
        parts.extend(["", f"The user has provided the following instruction alongside the skill invocation: {prompt}"])
    return "\n".join(parts)


def _resolve_session_for_job(
    job: dict,
    *,
    session_id_override: Optional[str] = None,
    session_db_override: Any = None,
) -> tuple[str, Any]:
    """Resolve (session_id, session_db) for an agent-path cron/trigger run.

    Resolution order:
      1. Explicit overrides — used by callers (e.g. triggers/router.py) that
         pre-allocate a SessionStore entry and need the agent to bind to it.
      2. Gateway runner's shared SessionStore — when a gateway runner is
         booted (in-process), register the session in the shared
         ``SessionStore`` so cron + trigger sessions are discoverable via
         ``list_sessions`` / resumable via ``switch_session``. This is the
         enabler for the "user continues cron-spawned session" capability.
         Job metadata's ``trigger_source`` distinguishes Platform.TRIGGER
         from Platform.CRON.
      3. Legacy fallback — local ``SessionDB`` + synthesized session_id.
         Used in test harnesses or pre-gateway-boot paths where no runner
         exists yet. Preserves backward compatibility for the test suite.

    See ARCHITECTURE.md.
    """
    job_id = job["id"]
    job_name = job.get("name", job_id)

    session_id: Optional[str] = session_id_override
    session_db: Any = session_db_override

    if session_id is None or session_db is None:
        try:
            from gateway.run import _gateway_runner_ref  # type: ignore
            _runner = _gateway_runner_ref()
        except Exception:
            _runner = None

        _session_store = (
            getattr(_runner, "session_store", None) if _runner is not None else None
        )
        if _session_store is not None:
            try:
                from gateway.session import SessionSource  # type: ignore
                from gateway.config import Platform  # type: ignore

                trigger_source = (job.get("metadata") or {}).get("trigger_source")
                if trigger_source:
                    src = SessionSource(
                        platform=Platform.TRIGGER,
                        chat_id=f"{trigger_source}:{job_id}",
                        user_id="system",
                        chat_name=job_name,
                        chat_type="trigger",
                    )
                else:
                    src = SessionSource(
                        platform=Platform.CRON,
                        chat_id=str(job_id),
                        user_id="system",
                        chat_name=job_name,
                        chat_type="cron",
                    )
                entry = _session_store.get_or_create_session(src, force_new=True)
                if session_id is None:
                    session_id = entry.session_id
                if session_db is None:
                    session_db = _session_store._db
            except Exception as e:
                logger.debug(
                    "Job '%s': SessionStore registration failed (%s); falling back to local SessionDB",
                    job_id, e,
                )

    if session_db is None:
        try:
            from hermes_state import SessionDB
            session_db = SessionDB()
        except Exception as e:
            logger.debug(
                "Job '%s': SQLite session store not available: %s",
                job_id, e,
            )
    if session_id is None:
        session_id = f"cron_{job_id}_{_hermes_now().strftime('%Y%m%d_%H%M%S')}"

    # Stash the resolved session_id on the job dict so the downstream
    # cron tick (_process_job → _deliver_result → adapter.send) can
    # surface it in the service_notice metadata. mac-app uses this
    # session_id as ``resume_session_id`` when the user taps the
    # notification to continue the cron/trigger-spawned session.
    # See ARCHITECTURE.md (the
    # heartbeat → tap → continue user story).
    try:
        job["_fg_resolved_session_id"] = session_id
    except TypeError:
        # job dict frozen for some reason — non-fatal
        pass

    _apply_cron_session_visibility(session_db, session_id, job)

    return session_id, session_db


def run_job(
    job: dict,
    *,
    session_id_override: Optional[str] = None,
    session_db_override: Any = None,
) -> tuple[bool, str, str, Optional[str]]:
    """
    Execute a single cron job.

    Args:
        job: Job spec dict (see cron/jobs.py).
        session_id_override: When set, AIAgent binds to this session_id
            instead of allocating one via SessionStore. Used by triggers/
            router._default_spawn so trigger sessions get registered under
            Platform.TRIGGER (not Platform.CRON) and the router controls
            the session_key.
        session_db_override: When set, AIAgent uses this SessionDB instance
            instead of the gateway runner's. Paired with session_id_override
            so the trigger router can keep cron + trigger writing to the
            same SQLite store.

    Returns:
        Tuple of (success, full_output_doc, final_response, error_message)
    """
    job_id = job["id"]
    job_name = job["name"]

    deterministic_ingest = _run_deterministic_system_ingest_job(job)
    if deterministic_ingest is not None:
        return deterministic_ingest

    # ---------------------------------------------------------------
    # skill_invocation short-circuit (memory-ingest skill cron).
    # ---------------------------------------------------------------
    # The job points at a SKILL.md under connectors/<source>/skills/...
    # The skill body becomes the agent's ephemeral system prompt and the
    # agent drives the underlying CLI itself (e.g. lark-cli) via its
    # registered tools.  All session-store behaviour is controlled by
    # ``privacy_mode``, NOT by extra kwargs to AIAgent here — see
    # cron.skill_runner for the privacy semantics.
    #
    # We dispatch BEFORE the no_agent / default-LLM paths so a
    # skill_invocation job never accidentally falls back to building a
    # prompt + skills view from the legacy fields (prompt / skills /
    # script).  Those fields are ignored for this kind.
    if (job.get("kind") or "").strip() == "skill_invocation":
        from cron.skill_runner import run_skill_invocation
        return run_skill_invocation(job)

    # ---------------------------------------------------------------
    # no_agent short-circuit — the script IS the job, no LLM involvement.
    # ---------------------------------------------------------------
    # This mirrors the classic "run a bash script on a timer, send its
    # stdout to telegram" watchdog pattern. The agent path is skipped
    # entirely: no AIAgent, no prompt, no tool loop, no token spend.
    #
    # We check this BEFORE importing run_agent / constructing SessionDB so
    # a pure-script tick never pays for the agent machinery it isn't going
    # to use. Keep this block self-contained.
    #
    # Semantics:
    #   - script stdout (trimmed) → delivered verbatim as the final message
    #   - empty stdout            → silent run (no delivery, success=True)
    #   - non-zero exit / timeout → delivered as an error alert, success=False
    #   - wakeAgent=false gate    → treated like empty stdout (silent), since
    #                               the whole point of no_agent is that there
    #                               is no agent to wake
    if job.get("no_agent"):
        script_path = job.get("script")
        if not script_path:
            err = "no_agent=True but no script is set for this job"
            logger.error("Job '%s': %s", job_id, err)
            return False, "", "", err

        # Apply workdir if configured — lets scripts use predictable relative
        # paths. For no_agent jobs this is just the subprocess cwd (not an
        # agent TERMINAL_CWD bridge).
        _job_workdir = (job.get("workdir") or "").strip() or None
        _prior_cwd = None
        if _job_workdir and Path(_job_workdir).is_dir():
            _prior_cwd = os.getcwd()
            try:
                os.chdir(_job_workdir)
            except OSError:
                _prior_cwd = None

        try:
            ok, output = _run_job_script(script_path)
        finally:
            if _prior_cwd is not None:
                try:
                    os.chdir(_prior_cwd)
                except OSError:
                    pass

        now_iso = _hermes_now().strftime("%Y-%m-%d %H:%M:%S")

        if not ok:
            # Script crashed / timed out / exited non-zero.  Deliver the
            # error so the user knows the watchdog itself broke — silent
            # failure for an alerting job is the worst-case outcome.
            alert = (
                f"⚠ Cron watchdog '{job_name}' script failed\n\n"
                f"{output}\n\n"
                f"Time: {now_iso}"
            )
            doc = (
                f"# Cron Job: {job_name}\n\n"
                f"**Job ID:** {job_id}\n"
                f"**Run Time:** {now_iso}\n"
                f"**Mode:** no_agent (script)\n"
                f"**Status:** script failed\n\n"
                f"{output}\n"
            )
            return False, doc, alert, output

        # Honour the wakeAgent gate as a silent signal — `wakeAgent: false`
        # means "nothing to report this tick", same as empty stdout.
        if not _parse_wake_gate(output):
            logger.info(
                "Job '%s' (no_agent): wakeAgent=false gate — silent run", job_id
            )
            silent_doc = (
                f"# Cron Job: {job_name}\n\n"
                f"**Job ID:** {job_id}\n"
                f"**Run Time:** {now_iso}\n"
                f"**Mode:** no_agent (script)\n"
                f"**Status:** silent (wakeAgent=false)\n"
            )
            return True, silent_doc, SILENT_MARKER, None

        if not output.strip():
            logger.info("Job '%s' (no_agent): empty stdout — silent run", job_id)
            silent_doc = (
                f"# Cron Job: {job_name}\n\n"
                f"**Job ID:** {job_id}\n"
                f"**Run Time:** {now_iso}\n"
                f"**Mode:** no_agent (script)\n"
                f"**Status:** silent (empty output)\n"
            )
            return True, silent_doc, SILENT_MARKER, None

        doc = (
            f"# Cron Job: {job_name}\n\n"
            f"**Job ID:** {job_id}\n"
            f"**Run Time:** {now_iso}\n"
            f"**Mode:** no_agent (script)\n\n"
            f"---\n\n"
            f"{output}\n"
        )
        return True, doc, output, None

    # ---------------------------------------------------------------
    # Default (LLM) path — import and construct the agent machinery now
    # that we know we actually need it. Doing these imports here instead of
    # at module top keeps no_agent ticks from paying for AIAgent / SessionDB
    # construction costs.
    # ---------------------------------------------------------------
    from run_agent import AIAgent

    # Wake-gate: if this job has a pre-check script, run it BEFORE building
    # the prompt so a ``{"wakeAgent": false}`` response can short-circuit
    # the whole agent run. We pass the result into _build_job_prompt so
    # the script is only executed once.
    #
    # IMPORTANT: SessionStore registration happens AFTER this gate — we don't
    # want to register a session entry for ticks that get short-circuited.
    prerun_script = None
    script_path = job.get("script")
    if script_path:
        prerun_script = _run_job_script(script_path)
        _ran_ok, _script_output = prerun_script
        if _ran_ok and not _parse_wake_gate(_script_output):
            logger.info(
                "Job '%s' (ID: %s): wakeAgent=false, skipping agent run",
                job_name, job_id,
            )
            silent_doc = (
                f"# Cron Job: {job_name}\n\n"
                f"**Job ID:** {job_id}\n"
                f"**Run Time:** {_hermes_now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                "Script gate returned `wakeAgent=false` — agent skipped.\n"
            )
            return True, silent_doc, SILENT_MARKER, None

    prompt = _build_job_prompt(
        job,
        prerun_script=prerun_script,
        include_execution_guidance=False,
    )
    if prompt is None:
        logger.info("Job '%s': script produced no output, skipping AI call.", job_name)
        return True, "", SILENT_MARKER, None
    origin = _resolve_origin(job)

    # Resolve session_id + session_db. In the in-gateway path this registers
    # the session in the shared SessionStore (Platform.CRON or Platform.TRIGGER
    # based on job["metadata"]["trigger_source"]), so the user can resume this
    # session later from mac-app chat via SessionStore.switch_session.
    # See ARCHITECTURE.md.
    _cron_session_id, _session_db = _resolve_session_for_job(
        job,
        session_id_override=session_id_override,
        session_db_override=session_db_override,
    )

    logger.info("Running job '%s' (ID: %s)", job_name, job_id)
    logger.info("Prompt: %s", prompt[:100])

    agent = None

    # Mark this as a cron session so the approval system can apply cron_mode.
    # This env var is process-wide and persists for the lifetime of the
    # scheduler process — every job this process runs is a cron job.
    os.environ["HERMES_CRON_SESSION"] = "1"

    # L2 instrumentation: stamp the current job id so run_agent.py's
    # per-attempt failure dump can correlate the LLM call to a specific
    # cron row in jobs.json. Cleared in the ``finally`` so a panic or
    # KeyboardInterrupt during job N can't bleed into job N+1.
    _prior_cron_job_id = os.environ.get("HERMES_CRON_JOB_ID", "_UNSET_")
    os.environ["HERMES_CRON_JOB_ID"] = str(job_id)

    # Use ContextVars for per-job session/delivery state so parallel jobs
    # don't clobber each other's targets (os.environ is process-global).
    from gateway.session_context import set_session_vars, clear_session_vars, _VAR_MAP

    _ctx_tokens = set_session_vars(
        platform=origin["platform"] if origin else "",
        chat_id=str(origin["chat_id"]) if origin else "",
        chat_name=origin.get("chat_name", "") if origin else "",
    )
    _cron_delivery_vars = (
        "HERMES_CRON_AUTO_DELIVER_PLATFORM",
        "HERMES_CRON_AUTO_DELIVER_CHAT_ID",
        "HERMES_CRON_AUTO_DELIVER_THREAD_ID",
    )
    for _var_name in _cron_delivery_vars:
        _VAR_MAP[_var_name].set("")

    # Per-job working directory.  When set (and validated at create/update
    # time), we point TERMINAL_CWD at it so:
    #   - build_context_files_prompt() picks up AGENTS.md / CLAUDE.md /
    #     .cursorrules from the job's project dir, AND
    #   - the terminal, file, and code-exec tools run commands from there.
    #
    # tick() serializes workdir-jobs outside the parallel pool, so mutating
    # os.environ["TERMINAL_CWD"] here is safe for those jobs.  For workdir-less
    # jobs we leave TERMINAL_CWD untouched — preserves the original behaviour
    # (skip_context_files=True, tools use whatever cwd the scheduler has).
    _job_workdir = (job.get("workdir") or "").strip() or None
    if _job_workdir and not Path(_job_workdir).is_dir():
        # Directory was removed between create-time validation and now.  Log
        # and drop back to old behaviour rather than crashing the job.
        logger.warning(
            "Job '%s': configured workdir %r no longer exists — running without it",
            job_id, _job_workdir,
        )
        _job_workdir = None
    _prior_terminal_cwd = os.environ.get("TERMINAL_CWD", "_UNSET_")
    if _job_workdir:
        os.environ["TERMINAL_CWD"] = _job_workdir
        logger.info("Job '%s': using workdir %s", job_id, _job_workdir)

    try:
        # Re-read .env and config.yaml fresh every run so provider/key
        # changes take effect without a gateway restart.
        from dotenv import load_dotenv
        try:
            load_dotenv(str(_get_hermes_home() / ".env"), override=True, encoding="utf-8")
        except UnicodeDecodeError:
            load_dotenv(str(_get_hermes_home() / ".env"), override=True, encoding="latin-1")

        delivery_target = _resolve_delivery_target(job)
        if delivery_target:
            _VAR_MAP["HERMES_CRON_AUTO_DELIVER_PLATFORM"].set(delivery_target["platform"])
            _VAR_MAP["HERMES_CRON_AUTO_DELIVER_CHAT_ID"].set(str(delivery_target["chat_id"]))
            _VAR_MAP["HERMES_CRON_AUTO_DELIVER_THREAD_ID"].set(
                ""
                if delivery_target.get("thread_id") is None
                else str(delivery_target["thread_id"])
            )

        model = job.get("model") or os.getenv("HERMES_MODEL") or ""

        # ── FG runtime model refresh ───────────────────────────────────────
        # FG-managed cron jobs (heartbeat / dream_hourly / dream_daily) re-
        # resolve their model from ~/.focusguardian/config.json::hermes.models.<role>
        # at run-time. This makes the user's config.json the single source of
        # truth: edits propagate immediately without daemon restart or
        # jobs.json hand-editing. The job dict's stored ``model`` field
        # remains a default snapshot for non-FG paths (e.g. inspectors that
        # read jobs.json without consulting the resolver).
        if isinstance(job.get("metadata"), dict) and job["metadata"].get("fg_managed"):
            try:
                from plugins.memory.focus_guardian.model_config import get_model
                _job_id_str = str(job.get("id", ""))
                if _job_id_str.startswith("fg."):
                    _role = _job_id_str[len("fg."):]
                    _resolved = get_model(_role)
                    if _resolved and _resolved != model:
                        logger.info(
                            "FG cron job '%s' model refreshed from config.json: %s -> %s",
                            _job_id_str, model, _resolved,
                        )
                        model = _resolved
            except Exception as e:
                logger.debug(
                    "FG cron model refresh failed for job '%s' (non-fatal): %s",
                    job_id, e,
                )

        # Load config.yaml for model, reasoning, prefill, toolsets, provider routing
        _cfg = {}
        try:
            import yaml
            _cfg_path = str(_get_hermes_home() / "config.yaml")
            if os.path.exists(_cfg_path):
                with open(_cfg_path) as _f:
                    _cfg = yaml.safe_load(_f) or {}
                _cfg = _expand_env_vars(_cfg)
                _model_cfg = _cfg.get("model", {})
                if not job.get("model"):
                    if isinstance(_model_cfg, str):
                        model = _model_cfg
                    elif isinstance(_model_cfg, dict):
                        model = _model_cfg.get("default", model)
        except Exception as e:
            logger.warning("Job '%s': failed to load config.yaml, using defaults: %s", job_id, e)

        # Apply IPv4 preference if configured.
        try:
            from hermes_constants import apply_ipv4_preference
            _net_cfg = _cfg.get("network", {})
            if isinstance(_net_cfg, dict) and _net_cfg.get("force_ipv4"):
                apply_ipv4_preference(force=True)
        except Exception:
            pass

        # Reasoning config from config.yaml
        from hermes_constants import parse_reasoning_effort
        effort = str(_cfg.get("agent", {}).get("reasoning_effort", "")).strip()
        reasoning_config = parse_reasoning_effort(effort)

        # Prefill messages from env or config.yaml
        prefill_messages = None
        prefill_file = os.getenv("HERMES_PREFILL_MESSAGES_FILE", "") or _cfg.get("prefill_messages_file", "")
        if prefill_file:
            pfpath = Path(prefill_file).expanduser()
            if not pfpath.is_absolute():
                pfpath = _get_hermes_home() / pfpath
            if pfpath.exists():
                try:
                    with open(pfpath, "r", encoding="utf-8") as _pf:
                        prefill_messages = json.load(_pf)
                    if not isinstance(prefill_messages, list):
                        prefill_messages = None
                except Exception as e:
                    logger.warning("Job '%s': failed to parse prefill messages file '%s': %s", job_id, pfpath, e)
                    prefill_messages = None

        # Max iterations
        max_iterations = _cfg.get("agent", {}).get("max_turns") or _cfg.get("max_turns") or 90
        _run_profile = _resolve_job_run_profile(job, _cfg)
        _VAR_MAP["HERMES_SESSION_KIND"].set(_run_profile.session_kind)
        if _run_profile.model:
            model = _run_profile.model
        if _run_profile.max_iterations is not None:
            max_iterations = _run_profile.max_iterations

        # Provider routing
        pr = _cfg.get("provider_routing", {})

        from hermes_cli.runtime_provider import (
            resolve_runtime_provider,
            format_runtime_provider_error,
        )
        from hermes_cli.auth import AuthError
        try:
            # Bridge mac-app FG_LLM_* runtime into cron. Plain CLI cron jobs
            # still resolve through the persisted Hermes config when no
            # FocusGuardian launch env is present.
            runtime_kwargs = _runtime_provider_kwargs_for_job(job, model=model)
            runtime = resolve_runtime_provider(**runtime_kwargs)
            if not model:
                model = str(
                    runtime.get("model")
                    or runtime_kwargs.get("target_model")
                    or ""
                ).strip()
        except AuthError as auth_exc:
            # Primary provider auth failed — try fallback chain before giving up.
            logger.warning("Job '%s': primary auth failed (%s), trying fallback", job_id, auth_exc)
            fb = _cfg.get("fallback_providers") or _cfg.get("fallback_model")
            fb_list = (fb if isinstance(fb, list) else [fb]) if fb else []
            runtime = None
            for entry in fb_list:
                if not isinstance(entry, dict):
                    continue
                try:
                    fb_kwargs = {"requested": entry.get("provider")}
                    if entry.get("base_url"):
                        fb_kwargs["explicit_base_url"] = entry["base_url"]
                    if entry.get("api_key"):
                        fb_kwargs["explicit_api_key"] = entry["api_key"]
                    runtime = resolve_runtime_provider(**fb_kwargs)
                    if not model:
                        model = str(runtime.get("model") or "").strip()
                    logger.info("Job '%s': fallback resolved to %s", job_id, runtime.get("provider"))
                    break
                except Exception as fb_exc:
                    logger.debug("Job '%s': fallback %s failed: %s", job_id, entry.get("provider"), fb_exc)
            if runtime is None:
                raise RuntimeError(format_runtime_provider_error(auth_exc)) from auth_exc
        except Exception as exc:
            message = format_runtime_provider_error(exc)
            raise RuntimeError(message) from exc

        fallback_model = _cfg.get("fallback_providers") or _cfg.get("fallback_model") or None
        credential_pool = None
        runtime_provider = str(runtime.get("provider") or "").strip().lower()
        if runtime_provider:
            try:
                from agent.credential_pool import load_pool
                pool = load_pool(runtime_provider)
                if pool.has_credentials():
                    credential_pool = pool
                    logger.info(
                        "Job '%s': loaded credential pool for provider %s with %d entries",
                        job_id,
                        runtime_provider,
                        len(pool.entries()),
                    )
            except Exception as e:
                logger.debug("Job '%s': failed to load credential pool for %s: %s", job_id, runtime_provider, e)

        # Derive the trace source string for this cron job
        # *before* AIAgent construction so the agent's own trace hook
        # (run_conversation start) sees the right source override. Format:
        # ``cron_<job_id>`` (or ``trigger_<rule_id>`` when the cron path
        # is being borrowed by the trigger router via metadata).
        _trace_source = f"cron_{job_id}"
        try:
            _meta = job.get("metadata") or {}
            _trigger_rule = _meta.get("rule_id")
            _trigger_src = _meta.get("trigger_source")
            if _trigger_rule and _trigger_src:
                _trace_source = f"trigger_{_trigger_src}_{_trigger_rule}"
        except Exception:
            pass

        agent = AIAgent(
            model=model,
            api_key=runtime.get("api_key"),
            base_url=runtime.get("base_url"),
            provider=runtime.get("provider"),
            api_mode=runtime.get("api_mode"),
            acp_command=runtime.get("command"),
            acp_args=runtime.get("args"),
            max_iterations=max_iterations,
            reasoning_config=reasoning_config,
            prefill_messages=prefill_messages,
            fallback_model=fallback_model,
            credential_pool=credential_pool,
            providers_allowed=pr.get("only"),
            providers_ignored=pr.get("ignore"),
            providers_order=pr.get("order"),
            provider_sort=pr.get("sort"),
            enabled_toolsets=_resolve_agent_enabled_toolsets(job, _cfg, _run_profile),
            disabled_toolsets=_resolve_agent_disabled_toolsets(_run_profile),
            quiet_mode=True,
            # Cron jobs should always inherit the user's SOUL.md identity from
            # HERMES_HOME. When a workdir is configured, also inject project
            # context files (AGENTS.md / CLAUDE.md / .cursorrules) from there.
            # Without a workdir, keep cwd context discovery disabled.
            skip_context_files=not bool(_job_workdir),
            load_soul_identity=True,
            # Per-job skip_memory override. Default True keeps general cron
            # jobs isolated from memory writes. Managed heartbeat and dream
            # jobs set it to False because their RunProfiles require read
            # access to memory_search, session_search and L2 SQLite state.
            skip_memory=(
                _run_profile.skip_memory
                if _run_profile.skip_memory is not None
                else job.get("skip_memory", True)
            ),
            ephemeral_system_prompt=_cron_ephemeral_system_prompt(
                _run_profile.ephemeral_system_prompt
            ),
            platform="cron",
            session_id=_cron_session_id,
            session_db=_session_db,
        )

        # Stamp the trace source on the agent so its
        # internal run_conversation hook tags this session as
        # ``cron_<job_id>`` / ``trigger_<src>_<rule>`` for the trace UI.
        try:
            agent._trace_source_override = _trace_source
        except Exception:
            pass

        # Run the agent with an *inactivity*-based timeout: the job can run
        # for hours if it's actively calling tools / receiving stream tokens,
        # but a hung API call or stuck tool with no activity for the configured
        # duration is caught and killed.  Default 600s (10 min inactivity);
        # override via HERMES_CRON_TIMEOUT env var.  0 = unlimited.
        #
        # Uses the agent's built-in activity tracker (updated by
        # _touch_activity() on every tool call, API call, and stream delta).
        _raw_cron_timeout = os.getenv("HERMES_CRON_TIMEOUT", "").strip()
        if _raw_cron_timeout:
            try:
                _cron_timeout = float(_raw_cron_timeout)
            except (ValueError, TypeError):
                logger.warning(
                    "Invalid HERMES_CRON_TIMEOUT=%r; using default 600s",
                    _raw_cron_timeout,
                )
                _cron_timeout = 600.0
        else:
            _cron_timeout = 600.0
        _cron_inactivity_limit = _cron_timeout if _cron_timeout > 0 else None
        _POLL_INTERVAL = 5.0
        _cron_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        # Preserve scheduler-scoped ContextVar state (for example skill-declared
        # env passthrough registrations) when the cron run hops into the worker
        # thread used for inactivity timeout monitoring.
        _cron_context = contextvars.copy_context()
        _cron_future = _cron_pool.submit(_cron_context.run, agent.run_conversation, prompt)
        _inactivity_timeout = False
        try:
            if _cron_inactivity_limit is None:
                # Unlimited — just wait for the result.
                result = _cron_future.result()
            else:
                result = None
                while True:
                    done, _ = concurrent.futures.wait(
                        {_cron_future}, timeout=_POLL_INTERVAL,
                    )
                    if done:
                        result = _cron_future.result()
                        break
                    # Agent still running — check inactivity.
                    _idle_secs = 0.0
                    if hasattr(agent, "get_activity_summary"):
                        try:
                            _act = agent.get_activity_summary()
                            _idle_secs = _act.get("seconds_since_activity", 0.0)
                        except Exception:
                            pass
                    if _idle_secs >= _cron_inactivity_limit:
                        _inactivity_timeout = True
                        break
        except Exception:
            _cron_pool.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            _cron_pool.shutdown(wait=False, cancel_futures=True)

        if _inactivity_timeout:
            # Build diagnostic summary from the agent's activity tracker.
            _activity = {}
            if hasattr(agent, "get_activity_summary"):
                try:
                    _activity = agent.get_activity_summary()
                except Exception:
                    pass
            _last_desc = _activity.get("last_activity_desc", "unknown")
            _secs_ago = _activity.get("seconds_since_activity", 0)
            _cur_tool = _activity.get("current_tool")
            _iter_n = _activity.get("api_call_count", 0)
            _iter_max = _activity.get("max_iterations", 0)

            logger.error(
                "Job '%s' idle for %.0fs (inactivity limit %.0fs) "
                "| last_activity=%s | iteration=%s/%s | tool=%s",
                job_name, _secs_ago, _cron_inactivity_limit,
                _last_desc, _iter_n, _iter_max,
                _cur_tool or "none",
            )
            if hasattr(agent, "interrupt"):
                agent.interrupt("Cron job timed out (inactivity)")
            raise TimeoutError(
                f"Cron job '{job_name}' idle for "
                f"{int(_secs_ago)}s (limit {int(_cron_inactivity_limit)}s) "
                f"— last activity: {_last_desc}"
            )

        # Guard against non-dict returns from run_conversation under error conditions
        if not isinstance(result, dict):
            raise RuntimeError(
                f"agent.run_conversation returned {type(result).__name__} instead of dict: {result!r}"
            )

        # If the agent itself reported failure (e.g. all retries exhausted on
        # API errors, model abort, mid-run interrupt), do not silently mark the
        # job as successful. run_agent populates `failed=True`/`completed=False`
        # on these paths and may put the error into `final_response`, which
        # would otherwise be delivered as if it were the agent's reply and the
        # job's `last_status` set to "ok". Raise so the except handler below
        # builds the proper failure tuple. (issue #17855)
        if result.get("failed") is True or result.get("completed") is False:
            if _agent_failure_is_silent_noop(job, result):
                final_response = (result.get("final_response") or "").strip()
                output = _format_agent_cron_output(
                    job,
                    prompt=prompt,
                    final_response=final_response,
                )
                logger.info(
                    "Job '%s' completed as silent no-op despite transport failure flag",
                    job_name,
                )
                return True, output, final_response, None
            _err_text = (
                result.get("error")
                or (result.get("final_response") or "").strip()
                or "agent reported failure"
            )
            raise RuntimeError(_err_text)

        final_response = result.get("final_response", "") or ""
        # Strip leaked placeholder text that upstream may inject on empty completions.
        if final_response.strip() == "(No response generated)":
            final_response = ""
        output = _format_agent_cron_output(
            job,
            prompt=prompt,
            final_response=final_response,
        )
        
        logger.info("Job '%s' completed successfully", job_name)
        return True, output, final_response, None
        
    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.exception("Job '%s' failed: %s", job_name, error_msg)
        
        output = f"""# Cron Job: {job_name} (FAILED)

**Job ID:** {job_id}
**Run Time:** {_hermes_now().strftime('%Y-%m-%d %H:%M:%S')}
**Schedule:** {job.get('schedule_display', 'N/A')}

## Prompt

{prompt}

## Error

```
{error_msg}
```
"""
        return False, output, "", error_msg

    finally:
        # Restore TERMINAL_CWD to whatever it was before this job ran.  We
        # only ever mutate it when the job has a workdir; see the setup block
        # at the top of run_job for the serialization guarantee.
        if _job_workdir:
            if _prior_terminal_cwd == "_UNSET_":
                os.environ.pop("TERMINAL_CWD", None)
            else:
                os.environ["TERMINAL_CWD"] = _prior_terminal_cwd
        # L2 instrumentation: restore HERMES_CRON_JOB_ID. Without this a
        # subsequent agent path that calls _maybe_dump_cron_llm_failure
        # would think it's running under the previous job.
        if _prior_cron_job_id == "_UNSET_":
            os.environ.pop("HERMES_CRON_JOB_ID", None)
        else:
            os.environ["HERMES_CRON_JOB_ID"] = _prior_cron_job_id
        # Clean up ContextVar session/delivery state for this job.
        clear_session_vars(_ctx_tokens)
        for _var_name in _cron_delivery_vars:
            _VAR_MAP[_var_name].set("")
        if _session_db:
            try:
                _session_db.end_session(_cron_session_id, "cron_complete")
            except (Exception, KeyboardInterrupt) as e:
                logger.debug("Job '%s': failed to end session: %s", job_id, e)
            try:
                _session_db.close()
            except (Exception, KeyboardInterrupt) as e:
                logger.debug("Job '%s': failed to close SQLite session store: %s", job_id, e)
        # Release subprocesses, terminal sandboxes, browser daemons, and the
        # main OpenAI/httpx client held by this ephemeral cron agent. Without
        # this, a gateway that ticks cron every N minutes leaks fds per job
        # until it hits EMFILE (#10200 / "too many open files").
        try:
            if agent is not None:
                agent.close()
        except (Exception, KeyboardInterrupt) as e:
            logger.debug("Job '%s': failed to close agent resources: %s", job_id, e)
        # Each cron run spins up a short-lived worker thread whose event loop
        # dies as soon as the ``ThreadPoolExecutor`` shuts down. Any async
        # httpx clients cached under that loop are now unusable — reap them
        # so their transports don't accumulate in the process-global cache.
        try:
            from agent.auxiliary_client import cleanup_stale_async_clients
            cleanup_stale_async_clients()
        except Exception as e:
            logger.debug("Job '%s': failed to reap stale auxiliary clients: %s", job_id, e)


def tick(verbose: bool = True, adapters=None, loop=None) -> int:
    """
    Check and run all due jobs.
    
    Uses a file lock so only one tick runs at a time, even if the gateway's
    in-process ticker and a standalone daemon or manual tick overlap.
    
    Args:
        verbose: Whether to print status messages
        adapters: Optional dict mapping Platform → live adapter (from gateway)
        loop: Optional asyncio event loop (from gateway) for live adapter sends
    
    Returns:
        Number of jobs executed (0 if another tick is already running)
    """
    lock_dir, lock_file = _get_lock_paths()
    lock_dir.mkdir(parents=True, exist_ok=True)

    # Cross-platform file locking: fcntl on Unix, msvcrt on Windows
    lock_fd = None
    try:
        lock_fd = open(lock_file, "w")
        if fcntl:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt:
            msvcrt.locking(lock_fd.fileno(), msvcrt.LK_NBLCK, 1)
    except (OSError, IOError):
        logger.debug("Tick skipped — another instance holds the lock")
        if lock_fd is not None:
            lock_fd.close()
        return 0

    try:
        due_jobs = get_due_jobs()
        _maybe_run_runtime_maintenance()

        if verbose and not due_jobs:
            logger.info("%s - No jobs due", _hermes_now().strftime('%H:%M:%S'))
            return 0

        if verbose:
            logger.info("%s - %s job(s) due", _hermes_now().strftime('%H:%M:%S'), len(due_jobs))

        # Advance next_run_at for all recurring jobs FIRST, under the file lock,
        # before any execution begins.  This preserves at-most-once semantics.
        for job in due_jobs:
            advance_next_run(job["id"])

        # Resolve max parallel workers: env var > config.yaml > unbounded.
        # Set HERMES_CRON_MAX_PARALLEL=1 to restore old serial behaviour.
        _max_workers: Optional[int] = None
        try:
            _env_par = os.getenv("HERMES_CRON_MAX_PARALLEL", "").strip()
            if _env_par:
                _max_workers = int(_env_par) or None
        except (ValueError, TypeError):
            logger.warning("Invalid HERMES_CRON_MAX_PARALLEL value; defaulting to unbounded")
        if _max_workers is None:
            try:
                _ucfg = load_config() or {}
                _cfg_par = (
                    _ucfg.get("cron", {}) if isinstance(_ucfg, dict) else {}
                ).get("max_parallel_jobs")
                if _cfg_par is not None:
                    _max_workers = int(_cfg_par) or None
            except Exception:
                pass

        if verbose:
            logger.info(
                "Running %d job(s) in parallel (max_workers=%s)",
                len(due_jobs),
                _max_workers if _max_workers else "unbounded",
            )

        def _process_job(job: dict) -> bool:
            """Run one due job end-to-end: execute, save, deliver, mark."""
            try:
                success, output, final_response, error = run_job(job)

                output_file = save_job_output(job["id"], output)
                if verbose:
                    logger.info("Output saved to: %s", output_file)

                # Deliver the final response to the origin/target chat.
                # If the agent responded with [SILENT], skip delivery (but
                # output is already saved above).  Failed jobs always deliver.
                deliver_content = final_response if success else f"⚠️ Cron job '{job.get('name', job['id'])}' failed:\n{error}"
                should_deliver = bool(deliver_content)
                if should_deliver and success and _is_silent_cron_response(job, deliver_content):
                    logger.info(
                        "Job '%s': agent returned %s marker — skipping delivery",
                        job["id"],
                        SILENT_MARKER,
                    )
                    should_deliver = False

                if success and should_deliver:
                    surface_id = _maybe_emit_cron_today_surface_event(
                        job,
                        deliver_content,
                        output_file,
                    )
                    if surface_id and verbose:
                        logger.info(
                            "Job '%s': Today surface event ready: %s",
                            job["id"],
                            surface_id,
                        )

                delivery_error = None
                if should_deliver:
                    try:
                        delivery_error = _deliver_result(job, deliver_content, adapters=adapters, loop=loop)
                    except Exception as de:
                        delivery_error = str(de)
                        logger.error("Delivery failed for job %s: %s", job["id"], de)

                # Treat empty final_response as a soft failure so last_status
                # is not "ok" — the agent ran but produced nothing useful.
                # (issue #8585)
                if success and not final_response:
                    success = False
                    error = "Agent completed but produced empty response (model error, timeout, or misconfiguration)"

                mark_job_run(job["id"], success, error, delivery_error=delivery_error)
                return True

            except Exception as e:
                logger.error("Error processing job %s: %s", job['id'], e)
                # L2: classify the top-level exception too so dashboards
                # can distinguish "agent threw before LLM call" from a
                # 5xx burst captured by record_attempt_failure.
                try:
                    from cron.llm_failure_dump import (
                        classify_failure_kind, summarize_failure,
                    )
                    _kind = classify_failure_kind(e)
                    _summary = summarize_failure(e)
                except Exception:
                    _kind, _summary = None, None
                mark_job_run(
                    job["id"], False, str(e),
                    failure_kind=_kind, failure_summary=_summary,
                )
                return False

        # Partition due jobs: those with a per-job workdir mutate
        # os.environ["TERMINAL_CWD"] inside run_job, which is process-global —
        # so they MUST run sequentially to avoid corrupting each other.  Jobs
        # without a workdir leave env untouched and stay parallel-safe.
        workdir_jobs = [j for j in due_jobs if (j.get("workdir") or "").strip()]
        parallel_jobs = [j for j in due_jobs if not (j.get("workdir") or "").strip()]

        _results: list = []

        # Sequential pass for workdir jobs.
        for job in workdir_jobs:
            _ctx = contextvars.copy_context()
            _results.append(_ctx.run(_process_job, job))

        # Parallel pass for the rest — same behaviour as before.
        if parallel_jobs:
            with concurrent.futures.ThreadPoolExecutor(max_workers=_max_workers) as _tick_pool:
                _futures = []
                for job in parallel_jobs:
                    _ctx = contextvars.copy_context()
                    _futures.append(_tick_pool.submit(_ctx.run, _process_job, job))
                _results.extend(f.result() for f in _futures)

        # Best-effort sweep of MCP stdio subprocesses that survived their
        # session teardown during this tick.  Runs AFTER every job has
        # finished so active sessions (including live user chats) are
        # never touched — only PIDs explicitly detected as orphans in
        # tools.mcp_tool._run_stdio's finally block are reaped.
        try:
            from tools.mcp_tool import _kill_orphaned_mcp_children
            _kill_orphaned_mcp_children()
        except Exception as _e:
            logger.debug("Post-tick MCP orphan cleanup failed: %s", _e)

        return sum(_results)
    finally:
        if fcntl:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        elif msvcrt:
            try:
                msvcrt.locking(lock_fd.fileno(), msvcrt.LK_UNLCK, 1)
            except (OSError, IOError):
                pass
        lock_fd.close()


if __name__ == "__main__":
    tick(verbose=True)
