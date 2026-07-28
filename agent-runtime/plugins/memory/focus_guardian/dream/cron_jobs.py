"""Register hourly + daily Dream as Hermes cron Agent runs.

Dream is a Hermes Agent Worker path. The cron scheduler resolves
``metadata.session_kind`` through the RunProfile resolver, then starts AIAgent
with bounded memory/session tools. The managed prompts describe the dream task
directly; there is no Focus Guardian ``fg_run_dream_*`` Agent tool surface.

Legacy Python pipelines can remain for direct backfill/debug compatibility
while the product path is:

    cron -> RunProfile(hourly_dream/daily_dream) -> Hermes AIAgent
         -> memory_search / session_search / semantic memory write / native memory tool
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from ..heartbeat.runner import (
    _hermes_cron_jobs_path,
    _load_jobs_envelope,
    _save_jobs_envelope,
)

logger = logging.getLogger(__name__)


HOURLY_CRON_JOB_ID = "fg.dream_hourly"
DAILY_CRON_JOB_ID = "fg.dream_daily"


# ============================================================
# Default job specs (FG-specific fields only — see _build_dream_job
# for the full hermes shape)
# ============================================================

DEFAULT_HOURLY_JOB: Dict[str, Any] = {
    "id": HOURLY_CRON_JOB_ID,
    # Run every two hours at :05. The offset avoids overlapping the
    # heartbeat tick at :00/:15/:30/:45.
    "schedule": "5 */2 * * *",
    "enabled": True,
    "name": "FG Dream Hourly",
    "prompt": (
        "你是 Mira hourly_dream worker。请回顾最近 session、memory、connector "
        "delta 和 screen_summary, 产出短周期记忆整理结果。优先写 L2 "
        "hourly_digest / semantic records; L2 写入使用 semantic_memory_write。"
        "不要写 MEMORY.md、USER.md 或 SOUL.md。"
        "如果没有足够新信息, 输出简短 no-op。"
    ),
    "skills": ["focus_guardian/dream-hourly"],
    # Toolsets are resolved by RunProfile(hourly_dream), not hardcoded here.
    # Placeholder only; _build_dream_job() overwrites this with
    # model_config.get_model("dream_hourly").
    "model": "kimi-k2.7-code",
    # The orchestration call summarizes a compact tool result; this cap keeps
    # provider requests bounded while leaving ample response headroom.
    "max_tokens": 8192,
    "metadata": {
        "fg_managed": True,
        "surface_type": "memory_only",
        "session_kind": "hourly_dream",
    },
    # Dream jobs need recent dialog and screen context, so memory loading must
    # remain enabled.
    "skip_memory": False,
}


DEFAULT_DAILY_JOB: Dict[str, Any] = {
    "id": DAILY_CRON_JOB_ID,
    "schedule": "30 2 * * *",   # 02:30 local
    "enabled": True,
    "name": "FG Dream Daily",
    "prompt": (
        "你是 Mira daily_dream worker。请读取 L2 semantic records、graph、"
        "screen_summary、hourly_digest 以及当前 MEMORY.md / USER.md, "
        "把稳定高置信信息编译成长期记忆。L2 更新使用 semantic_memory_write; "
        "L3 更新只能通过 native memory tool + memory_write_policy 写入 "
        "MEMORY.md / USER.md。不要写 SOUL.md。"
    ),
    "skills": ["focus_guardian/dream-daily"],
    # Toolsets are resolved by RunProfile(daily_dream), not hardcoded here.
    "model": "kimi-k2.7-code",
    # Daily summaries remain well below this bounded response ceiling.
    "max_tokens": 8192,
    "metadata": {
        "fg_managed": True,
        "surface_type": "memory_only",
        "session_kind": "daily_dream",
    },
    # Dream jobs need recent dialog and screen context, so memory loading must
    # remain enabled.
    "skip_memory": False,
}


# ============================================================
# Build full hermes-shape job dicts
# ============================================================


def _build_dream_job(default: Dict[str, Any]) -> Dict[str, Any]:
    """Materialize a default-spec dict into the on-disk shape hermes cron
    expects (full field set).

    Why: ``cron.scheduler.run_job`` and ``_get_due_jobs_locked`` access many
    attributes (``name``, ``schedule.kind``, ``repeat``, ``deliver``,
    ``no_agent``, ``script``, ``provider``, ``base_url``, ...). Missing
    any → ``KeyError`` mid-tick. We mirror what ``cron.jobs.create_job``
    fills as defaults so our hand-written rows pass every invariant.

    Mirrors heartbeat/runner.py::_build_heartbeat_job — kept separate so
    each module owns its job spec but shares the field-completion logic.
    """
    from ..model_config import get_model
    job = dict(default)
    # Re-resolve the model from config.json at registration time so user
    # edits reach jobs.json on the next daemon start.
    if default["id"] == HOURLY_CRON_JOB_ID:
        job["model"] = get_model("dream_hourly")
    elif default["id"] == DAILY_CRON_JOB_ID:
        job["model"] = get_model("dream_daily")

    # Schedule string → parsed dict.
    sched = job.get("schedule")
    if isinstance(sched, str):
        try:
            from cron.jobs import parse_schedule
            parsed = parse_schedule(sched)
        except Exception as e:
            logger.warning(
                "parse_schedule failed for %r (%s) — fallback bare-cron dict",
                sched, e,
            )
            parsed = {"kind": "cron", "expr": sched, "display": sched}
        job["schedule"] = parsed
        job.setdefault("schedule_display", parsed.get("display", sched))
    elif isinstance(sched, dict):
        job.setdefault("schedule_display", sched.get("display", ""))

    now_iso = datetime.now(timezone.utc).isoformat()
    # name already set in defaults; keep as fallback.
    job.setdefault("name", default.get("id", "FG Dream"))
    job.setdefault("skill", None)
    job.setdefault("provider", None)
    job.setdefault("base_url", None)
    job.setdefault("script", None)
    job.setdefault("no_agent", False)
    job.setdefault("context_from", None)
    # Managed dream jobs recur until explicitly disabled.
    job.setdefault("repeat", {"kind": "forever"})
    job.setdefault("state", "scheduled")
    job.setdefault("paused_at", None)
    job.setdefault("paused_reason", None)
    job.setdefault("created_at", now_iso)
    job.setdefault("next_run_at", None)
    job.setdefault("last_run_at", None)
    job.setdefault("last_status", None)
    job.setdefault("last_error", None)
    job.setdefault("last_delivery_error", None)
    # "local" → save output to OUTPUT_DIR, don't push to a channel
    # (memory_only behavior). Errors will surface via local file + logs.
    job.setdefault("deliver", "local")
    job.setdefault("origin", None)
    job.setdefault("workdir", None)
    return job


def _migrate_dream_legacy_fields(
    existing: Dict[str, Any],
    defaults: Dict[str, Any],
) -> Dict[str, Any]:
    """Patch managed dream rows without replacing user-facing schedule state.

    Older bootstraps reused heartbeat's migration helper, which could leave
    ``fg.dream_hourly`` / ``fg.dream_daily`` with ``session_kind=heartbeat``
    and stale model snapshots. Dream is a managed RunProfile path, so these
    runtime contract fields are authoritative:

    - ``metadata.fg_managed``
    - ``metadata.surface_type=memory_only``
    - ``metadata.session_kind`` matching the stable dream job id
    - ``model`` from current config
    - ``skip_memory=False`` so memory/search tools load
    - no per-job ``enabled_toolsets``; RunProfile owns the tool contract
    """
    default_metadata = (
        defaults.get("metadata") if isinstance(defaults.get("metadata"), dict) else {}
    )
    existing_metadata = (
        existing.get("metadata") if isinstance(existing.get("metadata"), dict) else {}
    )

    patched_metadata = dict(existing_metadata)
    changed = False
    for key in ("fg_managed", "surface_type", "session_kind"):
        desired = default_metadata.get(key)
        if patched_metadata.get(key) != desired:
            patched_metadata[key] = desired
            changed = True
    if "role" in patched_metadata:
        patched_metadata.pop("role", None)
        changed = True

    patched = dict(existing)
    if patched.get("metadata") != patched_metadata:
        patched["metadata"] = patched_metadata
        changed = True

    for field in ("skip_memory", "model"):
        desired = defaults.get(field)
        if desired is not None and patched.get(field) != desired:
            patched[field] = desired
            changed = True

    desired_deliver = str(defaults.get("deliver") or "local").strip()
    if str(patched.get("deliver") or "").strip() != desired_deliver:
        patched["deliver"] = desired_deliver
        patched["origin"] = defaults.get("origin")
        if str(patched.get("last_delivery_error") or "").startswith(
            "no delivery target resolved"
        ):
            patched["last_delivery_error"] = None
        changed = True

    if "enabled_toolsets" in patched:
        patched.pop("enabled_toolsets", None)
        changed = True

    prompt = str(patched.get("prompt") or "")
    if "fg_run_dream_" in prompt:
        patched["prompt"] = defaults.get("prompt", prompt)
        changed = True

    return patched if changed else existing


# ============================================================
# Public registration API
# ============================================================


def register_dream_cron_jobs(*, replace: bool = False) -> Dict[str, Any]:
    """Idempotent: ensure ``fg.dream_hourly`` + ``fg.dream_daily`` are in
    ``~/.focusguardian/cron/jobs.json`` (or wherever ``HERMES_HOME`` points).

    Args:
        replace: if True, overwrite existing entries (used after spec bumps).

    Returns:
        ``{"hourly": <job_dict>, "daily": <job_dict>}`` — the persisted entries
        (after merge with envelope and field defaults).

    Implementation notes:

    * Same direct-jobs.json edit as heartbeat — we need stable IDs
      (``fg.dream_hourly`` / ``fg.dream_daily``) for idempotent
      re-registration, while ``cron.jobs.create_job`` auto-assigns random
      uuid4()[:12] IDs.
    * Both entries are written atomically (envelope save = temp file +
      replace, see ``_save_jobs_envelope``).
    * Schema migration: even when ``replace=False`` and an existing entry
      is found, managed runtime fields are patched in place. This protects
      against stale jobs.json rows that previously inherited heartbeat
      metadata or old model/provider snapshots.
    """
    path = _hermes_cron_jobs_path()
    jobs, envelope = _load_jobs_envelope(path)

    out: Dict[str, Any] = {}
    changed = False

    for default, key in (
        (DEFAULT_HOURLY_JOB, "hourly"),
        (DEFAULT_DAILY_JOB, "daily"),
    ):
        target_id = default["id"]
        idx = next(
            (
                i for i, j in enumerate(jobs)
                if isinstance(j, dict) and j.get("id") == target_id
            ),
            None,
        )
        new_job = _build_dream_job(default)
        if idx is not None and not replace:
            existing = jobs[idx]
            patched = _migrate_dream_legacy_fields(existing, new_job)
            if patched is not existing:
                jobs[idx] = patched
                changed = True
                out[key] = patched
                logger.info(
                    "%s schema-migrated in place (managed runtime contract)",
                    target_id,
                )
            else:
                out[key] = existing
            continue
        if idx is not None:
            jobs[idx] = new_job
        else:
            jobs.append(new_job)
        out[key] = new_job
        changed = True

    if changed:
        _save_jobs_envelope(path, jobs, envelope)
        logger.info(
            "Dream cron jobs registered (hourly_id=%s daily_id=%s) at %s",
            HOURLY_CRON_JOB_ID, DAILY_CRON_JOB_ID, path,
        )
    else:
        logger.debug(
            "Dream cron jobs already present (hourly + daily) — no-op (replace=False)"
        )
    return out


def unregister_dream_cron_jobs() -> int:
    """Remove fg.dream_hourly + fg.dream_daily from jobs.json.

    Returns the count of removed entries (0-2).
    Tests also use this helper for cleanup between runs.
    """
    path = _hermes_cron_jobs_path()
    if not path.exists():
        return 0
    jobs, envelope = _load_jobs_envelope(path)
    keep = [
        j for j in jobs
        if not (
            isinstance(j, dict)
            and j.get("id") in (HOURLY_CRON_JOB_ID, DAILY_CRON_JOB_ID)
        )
    ]
    removed = len(jobs) - len(keep)
    if removed > 0:
        _save_jobs_envelope(path, keep, envelope)
        logger.info("Dream cron jobs unregistered: removed=%d at %s", removed, path)
    return removed


# ============================================================
# Legacy/debug tool entry points (called from fg_run_dream_* tool handlers)
# ============================================================


def run_hourly_dream() -> Dict[str, Any]:
    """Construct stores + invoke ``HourlyDigest.run()``. Returns status dict.

    Compatibility path only. Managed cron prompts now run the Dream Worker
    directly through the hourly_dream RunProfile and should not call this
    wrapper.

    Returns the same dict shape as v1 ``HourlyDigest.run`` — see
    ``dream/hourly.py`` for fields (skipped/wrote_digest/digest_id/error/...).

    Errors: caught at the tool-handler boundary; we let exceptions bubble
    so the agent can decide how to report.
    """
    from ..screen_adapter import ScreenAdapter
    from ..store import DialogStore, DistilledStore, get_fg_memory_root
    from .hourly import HourlyDigest

    root = get_fg_memory_root()
    distilled = DistilledStore(root)
    dialog = DialogStore(root)
    screen = ScreenAdapter()
    digest = HourlyDigest(distilled, dialog, screen)
    return digest.run(window_minutes=60)


def run_daily_dream(*, day: Optional[datetime] = None) -> Dict[str, Any]:
    """Construct stores + invoke ``DailyDream.run()``. Returns status dict.

    Compatibility path only. Managed cron prompts now run the Dream Worker
    directly through the daily_dream RunProfile and should not call this
    wrapper.

    Args:
        day: optional override for the day to dream on. None = today.
             Useful for backfill via direct call; cron path leaves None.

    Returns same dict shape as v1 ``DailyDream.run``.
    """
    from ..screen_adapter import ScreenAdapter
    from ..store import CoreStore, DialogStore, DistilledStore, get_fg_memory_root
    from .daily import DailyDream

    root = get_fg_memory_root()
    distilled = DistilledStore(root)
    dialog = DialogStore(root)
    screen = ScreenAdapter()
    core = CoreStore(root)
    dream = DailyDream(distilled, dialog, screen, core)
    return dream.run(day=day)
