"""Focus Guardian managed runtime bootstrap.

Managed cron jobs are registered explicitly by the runtime daemon. This
module owns that startup side effect without a separate memory-provider layer.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)


def _is_cron_context(*, agent_context: str | None, platform: str | None) -> bool:
    return (agent_context or "").lower() == "cron" or (platform or "").lower() == "cron"


def bootstrap_managed_runtime(
    *,
    agent_context: str | None = "primary",
    platform: str | None = "gateway",
    include_dream: bool = True,
    strict: bool = True,
) -> Dict[str, Any]:
    """Register FG-managed heartbeat/dream cron jobs for primary runtimes.

    Cron-spawned agent runs must not recursively edit jobs.json while the
    scheduler is running, so cron contexts return a skipped result.
    """
    if _is_cron_context(agent_context=agent_context, platform=platform):
        return {
            "skipped": True,
            "reason": "cron_context",
            "heartbeat": None,
            "dream": None,
            "errors": [],
        }

    errors: list[str] = []
    result: Dict[str, Any] = {
        "skipped": False,
        "heartbeat_md": None,
        "heartbeat_task_state": None,
        "heartbeat": None,
        "dream": None,
        "connector_ingest_hygiene": None,
        "errors": errors,
    }

    try:
        from .heartbeat.runner import (
            ensure_heartbeat_md,
            ensure_task_state_file,
            register_heartbeat_cron_job,
        )

        result["heartbeat_md"] = str(ensure_heartbeat_md())
        result["heartbeat_task_state"] = str(ensure_task_state_file())
        result["heartbeat"] = register_heartbeat_cron_job()
    except Exception as exc:  # noqa: BLE001 - startup must report all failures
        msg = f"heartbeat bootstrap failed: {type(exc).__name__}: {exc}"
        logger.warning(msg, exc_info=True)
        errors.append(msg)

    if include_dream:
        try:
            from .dream.cron_jobs import register_dream_cron_jobs

            result["dream"] = register_dream_cron_jobs()
        except Exception as exc:  # noqa: BLE001
            msg = f"dream bootstrap failed: {type(exc).__name__}: {exc}"
            logger.warning(msg, exc_info=True)
            errors.append(msg)

    try:
        result["connector_ingest_hygiene"] = reconcile_connector_ingest_cron_jobs()
    except Exception as exc:  # noqa: BLE001
        msg = f"connector ingest hygiene failed: {type(exc).__name__}: {exc}"
        logger.warning(msg, exc_info=True)
        errors.append(msg)

    if errors and strict:
        raise RuntimeError("; ".join(errors))

    return result


def reconcile_connector_ingest_cron_jobs(
    *,
    data_root: Path | str | None = None,
    user_home: Path | str | None = None,
) -> Dict[str, Any]:
    """Pause stale memory-ingest cron jobs for connectors that are disabled.

    Connector enablement is business/control-plane state. Old jobs.json rows can
    survive after a connector is hidden or disabled, and they otherwise keep
    waking the scheduler only to skip or fail. Rows paused by this hygiene pass
    may be re-enabled when connector policy later says they should run again;
    user-paused rows are left untouched.
    """
    from .heartbeat.runner import (
        _hermes_cron_jobs_path,
        _load_jobs_envelope,
        _save_jobs_envelope,
    )

    path = _hermes_cron_jobs_path()
    jobs, envelope = _load_jobs_envelope(path)
    if not jobs:
        return {"path": str(path), "disabled": [], "reenabled": [], "job_count": 0}

    root = Path(data_root).expanduser() if data_root is not None else _data_root()
    home = Path(user_home).expanduser() if user_home is not None else Path.home()
    now_iso = datetime.now(timezone.utc).isoformat()
    disabled: list[str] = []
    reenabled: list[str] = []
    changed = False

    for idx, job in enumerate(jobs):
        if not isinstance(job, dict):
            continue
        disabled_domain = _disabled_ingest_domain(job, data_root=root, user_home=home)
        if not disabled_domain and _should_reenable_hygiene_paused_job(
            job,
            data_root=root,
            user_home=home,
        ):
            patched = dict(job)
            patched["enabled"] = True
            patched["state"] = "scheduled"
            patched["paused_at"] = None
            patched["paused_reason"] = None
            if str(patched.get("last_status") or "").strip().lower() == "skipped":
                patched["last_status"] = "pending"
            patched["last_error"] = None
            patched["last_delivery_error"] = None
            metadata = (
                dict(patched.get("metadata"))
                if isinstance(patched.get("metadata"), dict)
                else {}
            )
            metadata.pop("disabled_by", None)
            metadata.pop("disabled_connector", None)
            patched["metadata"] = metadata
            if patched != job:
                jobs[idx] = patched
                reenabled.append(str(job.get("id") or ""))
                changed = True
            continue

        if not disabled_domain:
            continue

        patched = dict(job)
        patched["enabled"] = False
        patched["state"] = "paused"
        patched["paused_at"] = patched.get("paused_at") or now_iso
        patched["paused_reason"] = "connector_disabled"
        patched["last_status"] = "skipped"
        patched["last_error"] = None
        patched["last_delivery_error"] = None
        metadata = patched.get("metadata") if isinstance(patched.get("metadata"), dict) else {}
        patched["metadata"] = {
            **metadata,
            "disabled_by": "mira_connector_ingest_hygiene",
            "disabled_connector": disabled_domain,
        }
        if patched != job:
            jobs[idx] = patched
            disabled.append(str(job.get("id") or ""))
            changed = True

    if changed:
        _save_jobs_envelope(path, jobs, envelope)
        if disabled:
            logger.info(
                "Paused stale connector ingest cron jobs for disabled connectors: %s",
                ", ".join(disabled),
            )
        if reenabled:
            logger.info(
                "Re-enabled connector ingest cron jobs after connector policy recovered: %s",
                ", ".join(reenabled),
            )

    return {
        "path": str(path),
        "disabled": sorted(disabled),
        "reenabled": sorted(reenabled),
        "job_count": len(jobs),
    }


def _should_reenable_hygiene_paused_job(
    job: Dict[str, Any],
    *,
    data_root: Path,
    user_home: Path,
) -> bool:
    metadata = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
    if metadata.get("disabled_by") != "mira_connector_ingest_hygiene":
        return False
    if job.get("enabled") is not False:
        return False
    if str(job.get("paused_reason") or "") != "connector_disabled":
        return False

    probe = dict(job)
    probe["enabled"] = True
    return _disabled_ingest_domain(probe, data_root=data_root, user_home=user_home) is None


def _disabled_ingest_domain(
    job: Dict[str, Any],
    *,
    data_root: Path,
    user_home: Path,
) -> str | None:
    from connectors.runtime_gate import (
        connector_agent_readiness,
        macos_pim_domain_enabled,
    )

    if job.get("enabled") is False:
        return None
    metadata = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
    role = str(metadata.get("role") or "").strip().lower()
    connector_id = str(
        metadata.get("connector") or job.get("connector") or ""
    ).strip().lower()
    if role != "memory_ingest" or not connector_id:
        return None

    job_id = str(job.get("id") or "")
    if connector_id == "macos_pim":
        domain = _system_ingest_domain_from_job_id(job_id, connector_id)
        if domain in {"calendar", "reminders"} and not macos_pim_domain_enabled(
            domain,
            data_root=data_root,
        ):
            return domain
        if domain is None and not connector_agent_readiness(
            "macos_pim",
            data_root=data_root,
            home=user_home,
        ).enabled:
            return "macos_pim"
        return None

    readiness = connector_agent_readiness(
        connector_id,
        data_root=data_root,
        home=user_home,
    )
    return connector_id if not readiness.enabled else None


def _system_ingest_domain_from_job_id(job_id: str, connector_id: str) -> str | None:
    prefix = f"{connector_id}_ingest_"
    if not job_id.startswith(prefix):
        return None
    return job_id[len(prefix):] or None


def _data_root() -> Path:
    try:
        from connectors.runtime_gate import connector_data_root

        return connector_data_root()
    except Exception:
        return Path.home() / ".focusguardian"


__all__ = ["bootstrap_managed_runtime", "reconcile_connector_ingest_cron_jobs"]
