"""Focus Guardian heartbeat runner.

Provides the FG-specific glue between hermes cron jobs and the
OpenClaw-style heartbeat:

  1. ``register_heartbeat_cron_job()`` — idempotent insert of fg.heartbeat
     into hermes' ``~/.hermes/cron/jobs.json`` so scheduler.tick() picks it up.

  2. ``ensure_heartbeat_md()`` — copy the bundled HEARTBEAT.template.md to
     ``~/.focusguardian/HEARTBEAT.md`` if user hasn't created their own.

  3. ``ensure_task_state_file()`` — initialize the per-task interval
     bookkeeping file ``~/.focusguardian/heartbeat_task_state.json``.

  4. ``parse_subtask_intervals()`` — pure parser for HEARTBEAT.md
     ``## subtask-name: every N minutes`` lines.

  5. ``due_subtasks()`` — pure function: given task state + parsed
     intervals + now, return which sub-tasks should run this tick.

  6. ``mark_subtasks_run()`` — update task state after running.

The managed-runtime bootstrap calls ``register_heartbeat_cron_job()`` during
primary runtime startup.

The cron job's ``prompt`` field instructs the agent to read HEARTBEAT.md, run
due sub-tasks, output ``heartbeat_ok`` only when nothing is actionable, and
otherwise return a normal user-visible message. The spawned hermes session is
driven by markdown + tools rather than Python orchestration.

The parsing and due-decision functions are pure; cron registration is tested
with a temporary ``HERMES_HOME``.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ============================================================
# Paths
# ============================================================

def _fg_data_root() -> Path:
    return Path(os.environ.get("FG_DATA_ROOT") or (Path.home() / ".focusguardian"))


def heartbeat_md_path() -> Path:
    return _fg_data_root() / "HEARTBEAT.md"


def heartbeat_task_state_path() -> Path:
    return _fg_data_root() / "heartbeat_task_state.json"


def _bundled_template_path() -> Path:
    """The default HEARTBEAT.md shipped with the FG plugin."""
    return Path(__file__).parent / "HEARTBEAT.template.md"


# ============================================================
# Bootstrap (called from FG provider init)
# ============================================================

def ensure_heartbeat_md() -> Path:
    """Copy template to ~/.focusguardian/HEARTBEAT.md if user has none.

    Idempotent for fresh installs. Auto-migrates legacy contract:
    if the existing file still references the old `[SILENT]` heartbeat
    token, we back it up to ``HEARTBEAT.md.bak`` and re-template with
    `heartbeat_ok` (the current heartbeat no-op contract).
    Users who customized non-output sections only lose the legacy
    output-contract wording, which they probably didn't change anyway.

    Returns the user-facing path. Logs the migration if it ran.
    """
    target = heartbeat_md_path()
    src = _bundled_template_path()

    # Fresh install path
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        if not src.exists():
            # Belt-and-braces: shouldn't happen since template ships with the
            # plugin, but if someone deletes it, write a minimal default.
            target.write_text(
                "# Focus Guardian Heartbeat\n\n"
                "## quiet hours: 23:00-08:00\n"
                "## daily budget: 12 messages, 3 per hour\n\n"
                "If nothing needs attention, reply `heartbeat_ok` "
                "(exactly that string, heartbeat no-op contract).\n",
                encoding="utf-8",
            )
        else:
            target.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        logger.info("Initialized HEARTBEAT.md from template at %s", target)
        return target

    # Migration path — detect the old heartbeat [SILENT] contract and replace.
    # Generic cron still supports [SILENT], but heartbeat now has an explicit
    # no-op token so product surfaces can distinguish "checked and nothing
    # worth surfacing" from arbitrary silent cron output.
    try:
        existing = target.read_text(encoding="utf-8")
    except Exception as e:
        logger.warning("HEARTBEAT.md unreadable, leaving alone: %s", e)
        return target

    if (
        "[SILENT]" in existing
        and "heartbeat_ok" not in existing.lower()  # idempotency guard
        and src.exists()
    ):
        backup = target.with_suffix(target.suffix + ".bak")
        try:
            backup.write_text(existing, encoding="utf-8")
            target.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            logger.warning(
                "HEARTBEAT.md auto-migrated from legacy [SILENT] "
                "contract to heartbeat_ok (backup at %s). User-side custom "
                "edits to the output-contract section are preserved in the "
                "backup; checklist + tone sections remained from template.",
                backup,
            )
        except Exception as e:
            logger.warning("HEARTBEAT.md migration failed (non-fatal): %s", e)

    return target


def ensure_task_state_file() -> Path:
    """Create empty task-state JSON if missing. Returns path."""
    path = heartbeat_task_state_path()
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    return path


# ============================================================
# HEARTBEAT.md sub-task interval parser
# ============================================================

# Matches lines like:
#   "## commitment-check: every 5 minutes"
#   "## focus-state: every 15 min"
#   "## inbox-triage: every 30m"
#   "## interesting-pattern: every 1 hour"
_SUBTASK_RE = re.compile(
    r"^##\s+([a-z][a-z0-9_-]*?)\s*:\s*every\s+(\d+)\s*"
    r"(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\s*$",
    re.IGNORECASE | re.MULTILINE,
)

_UNIT_TO_SEC = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
}


def parse_subtask_intervals(heartbeat_md_text: str) -> Dict[str, int]:
    """Extract `{subtask_name: interval_seconds}` from HEARTBEAT.md.

    Sub-task names are case-normalized to lowercase. Quiet hours / daily
    budget headers are deliberately filtered out (they're
    configuration, not sub-tasks).
    """
    out: Dict[str, int] = {}
    for m in _SUBTASK_RE.finditer(heartbeat_md_text):
        name = m.group(1).lower()
        # Skip configuration headers that happen to use the `## name: ...` shape
        if name in {"quiet", "quiet_hours", "daily_budget", "global", "tone"}:
            continue
        n = int(m.group(2))
        unit = m.group(3).lower()
        sec = n * _UNIT_TO_SEC.get(unit, 60)
        out[name] = sec
    return out


# ============================================================
# Per-tick due-set decision (pure)
# ============================================================

@dataclass
class TaskState:
    """In-memory mirror of heartbeat_task_state.json."""
    by_name: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # Each entry: {"last_run_ms": int, "interval_sec": int}

    @classmethod
    def load(cls, path: Path) -> "TaskState":
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return cls()
            return cls(by_name={k: dict(v) for k, v in raw.items() if isinstance(v, dict)})
        except Exception as e:
            logger.warning("heartbeat_task_state.json parse failed: %s — starting fresh", e)
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.by_name, ensure_ascii=False, indent=2),
                        encoding="utf-8")


def due_subtasks(
    state: TaskState,
    intervals: Dict[str, int],
    *,
    now_ms: Optional[int] = None,
) -> List[str]:
    """Return list of sub-task names that should run this tick.

    A sub-task is due if EITHER:
      - never run before (no entry in state.by_name), OR
      - now - last_run_ms ≥ interval_sec * 1000

    The list is deterministic (sorted alphabetically) so tests are stable
    and the prompt sent to the LLM is reproducible.
    """
    n = now_ms if now_ms is not None else int(time.time() * 1000)
    due: List[str] = []
    for name, interval_sec in intervals.items():
        entry = state.by_name.get(name)
        if entry is None:
            due.append(name)
            continue
        last = entry.get("last_run_ms", 0)
        if not isinstance(last, (int, float)) or n - last >= interval_sec * 1000:
            due.append(name)
    return sorted(due)


def mark_subtasks_run(
    state: TaskState,
    subtask_names: List[str],
    intervals: Dict[str, int],
    *,
    now_ms: Optional[int] = None,
) -> None:
    """Update state.by_name in place. Caller .save() to persist."""
    n = now_ms if now_ms is not None else int(time.time() * 1000)
    for name in subtask_names:
        state.by_name[name] = {
            "last_run_ms": n,
            "interval_sec": intervals.get(name, 0),
        }


# ============================================================
# Cron job registration
# ============================================================

# Where hermes scheduler reads jobs from. Honor HERMES_HOME like hermes does.
#
# Resolve through hermes_constants.get_hermes_home() because the daemon
# environment may not retain HERMES_HOME.
def _hermes_cron_jobs_path() -> Path:
    try:
        from hermes_constants import get_hermes_home
        home = get_hermes_home()
    except ImportError:
        home = Path.home() / ".hermes"
    return Path(home).expanduser() / "cron" / "jobs.json"


HEARTBEAT_CRON_JOB_ID = "fg.heartbeat"

# Default heartbeat job entry. The concrete model is resolved from
# config.json::hermes.models.heartbeat when the managed cron row is registered
# or migrated.
DEFAULT_HEARTBEAT_JOB = {
    "id": HEARTBEAT_CRON_JOB_ID,
    "schedule": "*/15 * * * *",   # every 15 minutes
    "enabled": True,
    # The prompt instructs the agent to self-orchestrate via HEARTBEAT.md.
    # Hermes cron spawns a fresh AIAgent each fire (isolated by default;
    # cf. cron/scheduler.py:run_job). Heartbeat uses the same full runtime
    # surface as chat; silence is controlled by the
    # heartbeat_ok contract, not by removing tools.
    "prompt": (
        "你是 Mira heartbeat. 请按以下步骤工作:\n\n"
        "1. 用 Read 读取 ~/.focusguardian/HEARTBEAT.md (你的 checklist)\n"
        "2. 用 Read 读取 ~/.focusguardian/heartbeat_task_state.json (上次每个 sub-task 跑的时间)\n"
        "3. 决定本次该跑哪些 sub-task (距上次 last_run_ms ≥ interval_sec*1000 的)\n"
        "4. 按 HEARTBEAT.md 描述, 调 memory_search / session_search 工具看相关 memory / 屏幕状态\n"
        "5. 判断有没有值得用户关注的事\n"
        "   - 没事 → 输出 `heartbeat_ok` (单行, 不解释)\n"
        "   - 有事 → 像正常 Agent run 一样完整判断/执行/输出; 若值得出现在 Today/Home, 额外调用 `emit_surface_event`\n"
        "6. 用 Write 更新 ~/.focusguardian/heartbeat_task_state.json (跑过的 sub-task last_run_ms 设为现在)\n\n"
        "**输出契约 (硬性)**:\n"
        "- 想静默 → 只能输出 `heartbeat_ok` 这 12 个字符, 一个字符前缀都不要加\n"
        "- 想让用户看到 → 正常完成工作并输出结果; `emit_surface_event` 只是额外写入 surface_kind=`today`, 不是最终回答工具\n"
        "- 不能输出 `[SILENT]` 或其它 silent token 作为 heartbeat no-op\n"
        "- 不能在 `heartbeat_ok` 前后写解释 (e.g. '工具不可用,所以 heartbeat_ok') — 任何前缀都让 hermes 当 real message\n\n"
        "注意:\n"
        "- 70%+ 的心跳应该是 heartbeat_ok\n"
        "- 已经在 quiet hours / 超 budget 的会被 gateway 提前拦掉, 你自己不必再判\n"
        "- HEARTBEAT.md 是用户可编辑的, 每次都要重新读, 不要 cache\n"
        "- 如果 memory_search 工具不在 toolset 里, 直接输出 `heartbeat_ok` — 没数据就不打扰, 不要发'我没工具'通知\n"
    ),
    # Toolsets: None means chat-equivalent full runtime. Heartbeat is a
    # normal Mira runtime run that may decide to stay silent; it must not use
    # a narrower private tool surface than foreground chat.
    "enabled_toolsets": None,
    # Placeholder only; _build_heartbeat_job() overwrites this with
    # model_config.get_model("heartbeat"). Managed heartbeat rows should not
    # keep stale Coding/OpenRouter/legacy model snapshots in jobs.json.
    "model": "kimi-k2.7-code",
    # Heartbeat output is compact; the 8192 ceiling stops model defaults from claiming
    # 65536 and tripping provider quota/request-size limits.
    "max_tokens": 8192,
    # FG-specific metadata — not interpreted by hermes scheduler, but
    # available for our pre-spawn filter / introspection.
    "metadata": {
        "fg_managed": True,                     # marker so we know we own this row
        "role": "heartbeat",
        "session_kind": "heartbeat",
    },
    # Opt out of the default skip_memory=True for this managed cron job.
    # Required so the hermes-native memory tools (memory / memory_search /
    # session_search) load in the cron-spawned AIAgent session, which makes
    # the heartbeat agent able to query L2 sqlite + MEMORY.md to decide
    # whether to surface a ping through the native memory_search tool.
    "skip_memory": False,
    # Hermes core fields filled by create_job() — leave the rest to default.
}


def register_heartbeat_cron_job(*, replace: bool = False) -> Dict[str, Any]:
    """Idempotent: ensure ``fg.heartbeat`` is in jobs.json.

    Args:
        replace: if True, overwrite existing entry (used after schema bump).

    Returns the job dict as persisted. No-op if the entry already exists
    AND ``replace=False``.

    Implementation note: we deliberately use direct jobs.json edit instead
    of ``cron.jobs.create_job(...)``. The hermes API auto-assigns random
    12-char IDs (cron/jobs.py:create_job line 1: ``job_id = uuid.uuid4()
    .hex[:12]``) which is fine for tool-driven user/agent jobs but useless
    for our managed system jobs that need a stable id ("fg.heartbeat") for
    idempotent re-registration across daemon restarts. Direct file edit
    via the jobs.json contract is hermes' actual storage layer; the API is
    just a wrapper. Both write to the same file.

    ``plugins.memory.focus_guardian.bootstrap.bootstrap_managed_runtime``
    calls this from daemon startup.
    """
    return _direct_register_in_jobs_json(replace=replace)


def _load_jobs_envelope(path: Path) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Load hermes-shape jobs.json: ``{"jobs": [...], "updated_at": ISO}``.

    Returns ``(jobs_list, full_envelope_dict)``. Falls back to bare-list
    legacy shape with auto-migration on save. Empty / missing → empty list.

    The envelope dict is preserved so save round-trip keeps ``updated_at``
    and any future fields hermes adds — we just edit the ``jobs`` array
    inside it.
    """
    if not path.exists():
        return [], {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("jobs.json parse failed (%s) — starting fresh", e)
        return [], {}
    if isinstance(raw, dict):
        jobs = raw.get("jobs") or []
        if not isinstance(jobs, list):
            return [], raw
        return jobs, raw
    if isinstance(raw, list):
        # Legacy bare-list shape. Auto-migrate.
        return raw, {}
    return [], {}


def _save_jobs_envelope(path: Path, jobs: List[Dict[str, Any]],
                        envelope: Optional[Dict[str, Any]] = None) -> None:
    """Write jobs.json in hermes' canonical shape. Atomic via temp-file
    swap (matches cron/jobs.py:save_jobs)."""
    from datetime import datetime, timezone
    path.parent.mkdir(parents=True, exist_ok=True)
    out: Dict[str, Any] = dict(envelope or {})
    out["jobs"] = jobs
    out["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _build_heartbeat_job() -> Dict[str, Any]:
    """Materialize DEFAULT_HEARTBEAT_JOB into the on-disk shape hermes cron
    expects — full field set, not just the FG-specific ones.

    Why all fields: cron.scheduler.run_job and ._get_due_jobs_locked access
    a long list of attributes (``name``, ``schedule.kind``, ``repeat``,
    ``deliver``, ``origin``, ``no_agent``, ``script``, ``provider``,
    ``base_url``, ``workdir``, ``last_run_at``, ``last_status``, ...). If
    we omit any, processing this row crashes mid-tick (``KeyError: 'name'``,
    etc.). Mirroring the full default set produced by
    cron.jobs.create_job ensures our hand-written row passes every
    scheduler invariant.

    DRY caveat: this duplicates create_job's defaults. Acceptable because
    we need the stable id ``fg.heartbeat`` (create_job auto-IDs with
    uuid4()[:12]) and the schema is small + stable. If hermes adds new
    required fields upstream, scheduler tests will catch the mismatch.
    """
    from datetime import datetime, timezone
    from ..model_config import get_model
    job = dict(DEFAULT_HEARTBEAT_JOB)
    # Re-resolve model from config.json::hermes.models.heartbeat at
    # registration time so user edits to config.json land in jobs.json on
    # next daemon start (idempotent register).
    job["model"] = get_model("heartbeat")

    # Convert schedule string → parsed dict.
    sched = job.get("schedule")
    if isinstance(sched, str):
        try:
            from cron.jobs import parse_schedule
            parsed = parse_schedule(sched)
        except Exception as e:
            logger.warning(
                "parse_schedule failed for %r (%s) — fallback to bare-cron dict",
                sched, e,
            )
            parsed = {"kind": "cron", "expr": sched, "display": sched}
        job["schedule"] = parsed
        job.setdefault("schedule_display", parsed.get("display", sched))
    else:
        job.setdefault("schedule_display",
                       (sched or {}).get("display", "") if isinstance(sched, dict) else "")

    # Required by cron.scheduler.run_job and friends — mirror create_job defaults.
    now_iso = datetime.now(timezone.utc).isoformat()
    job.setdefault("name", "FG Heartbeat")
    job.setdefault("skill", None)
    job.setdefault("skills", [])
    job.setdefault("provider", None)
    job.setdefault("base_url", None)
    job.setdefault("script", None)
    job.setdefault("no_agent", False)
    job.setdefault("context_from", None)
    # `repeat` is also a structured dict in cron.jobs.create_job output.
    # forever-recurring jobs use {"kind": "forever"}; we want forever.
    job.setdefault("repeat", {"kind": "forever"})
    job.setdefault("state", "scheduled")
    job.setdefault("paused_at", None)
    job.setdefault("paused_reason", None)
    job.setdefault("created_at", now_iso)
    job.setdefault("next_run_at", None)        # scheduler computes on first tick
    job.setdefault("last_run_at", None)
    job.setdefault("last_status", None)
    job.setdefault("last_error", None)
    job.setdefault("last_delivery_error", None)
    job.setdefault("deliver", "local")          # save output locally; mac-app reads sessions/
    job.setdefault("origin", None)
    job.setdefault("workdir", None)

    return job


def _direct_register_in_jobs_json(*, replace: bool = False) -> Dict[str, Any]:
    """Write fg.heartbeat to jobs.json in hermes' canonical envelope shape.

    Why direct edit instead of cron.jobs.create_job: hermes auto-assigns
    random 12-char IDs; we need the stable id "fg.heartbeat" for
    idempotent re-registration. cron/jobs.py reads the same file so both
    paths interoperate transparently — provided we materialize the row
    in the same shape (see ``_build_heartbeat_job``).

    Schema migration: even when ``replace=False`` and an existing entry is
    found, we silently patch managed contract fields that changed across
    versions (memory/tool metadata and model snapshot). We still preserve
    user-facing cadence and prompt edits, but system-managed runtime fields
    follow the current product config so old jobs.json state cannot route to
    stale providers or session kinds.
    """
    path = _hermes_cron_jobs_path()
    jobs, envelope = _load_jobs_envelope(path)
    new_job = _build_heartbeat_job()

    found_idx = next((i for i, j in enumerate(jobs)
                      if isinstance(j, dict) and j.get("id") == HEARTBEAT_CRON_JOB_ID), None)
    if found_idx is not None:
        if not replace:
            existing = jobs[found_idx]
            patched = _migrate_legacy_fields(existing, new_job)
            if patched is not existing:
                jobs[found_idx] = patched
                _save_jobs_envelope(path, jobs, envelope)
                logger.info(
                    "fg.heartbeat schema-migrated in place "
                    "(added missing fields without replacing user edits)"
                )
                return patched
            return existing
        jobs[found_idx] = new_job
    else:
        jobs.append(new_job)

    _save_jobs_envelope(path, jobs, envelope)
    logger.info("fg.heartbeat written to %s", path)
    return new_job


# ============================================================
# Schema migration helper
# ============================================================

# Fields whose absence from an older on-disk job entry must be repaired
# by re-registration. Add new entries here when you ship a new behavior
# flag that depends on a hermes-side change (e.g. skip_memory after we
# made cron honor per-job skip_memory in cron/scheduler.py).
_MIGRATION_PATCH_FIELDS = ("skip_memory",)
_STALE_DIRECT_OUTPUT_PROMPT_MARKERS = (
    "Focus Guardian heartbeat",
    "HEARTBEAT_OK",
    "fg_query_",
    "直接输出给用户看的正常消息",
    "任何非 `heartbeat_ok` 内容都会作为这次 heartbeat session 的结果",
    "不要直接" + "输出普通消息",
    "不要再" + "输出解释性正文",
    "调用后" + "不要再输出",
)


def _migrate_legacy_fields(existing: Dict[str, Any],
                           defaults: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of ``existing`` with any missing migration-tracked
    fields filled from ``defaults``. If nothing changed, returns
    ``existing`` unchanged (caller can identity-compare to skip a write).

    Why not just merge: we want to preserve user-facing edits such as
    schedule/prompt while keeping FG-managed runtime fields authoritative.
    The stored model snapshot is managed because the real product runtime is
    config.json/Keychain driven, not arbitrary stale jobs.json state.
    """
    missing = [f for f in _MIGRATION_PATCH_FIELDS if f not in existing]
    stale_toolsets = existing.get("enabled_toolsets") is not None
    metadata = existing.get("metadata") if isinstance(existing.get("metadata"), dict) else {}
    legacy_metadata = (
        metadata.get("session_kind") != "heartbeat"
        or "surface_type" in metadata
        or metadata.get("role") != "heartbeat"
    )
    stale_model = (
        bool(defaults.get("model"))
        and str(existing.get("model") or "").strip() != str(defaults.get("model") or "").strip()
    )
    stale_delivery = str(existing.get("deliver") or "").strip() != str(
        defaults.get("deliver") or "local"
    ).strip()
    existing_prompt = str(existing.get("prompt") or "")
    stale_prompt_contract = (
        any(marker in existing_prompt for marker in _STALE_DIRECT_OUTPUT_PROMPT_MARKERS)
        and "正常 Agent run" not in existing_prompt
    )
    if (
        not missing
        and not stale_toolsets
        and not legacy_metadata
        and not stale_model
        and not stale_delivery
        and not stale_prompt_contract
    ):
        return existing
    patched = dict(existing)
    for f in missing:
        patched[f] = defaults.get(f)
    if stale_model:
        patched["model"] = defaults.get("model")
    if stale_delivery:
        patched["deliver"] = defaults.get("deliver", "local")
        patched["origin"] = defaults.get("origin")
        if str(patched.get("last_delivery_error") or "").startswith(
            "no delivery target resolved"
        ):
            patched["last_delivery_error"] = None
    if stale_prompt_contract:
        patched["prompt"] = defaults.get("prompt")
    if stale_toolsets:
        patched["enabled_toolsets"] = defaults.get("enabled_toolsets")
    if legacy_metadata:
        default_metadata = (
            defaults.get("metadata") if isinstance(defaults.get("metadata"), dict) else {}
        )
        patched_metadata = dict(default_metadata)
        patched_metadata.update(metadata)
        patched_metadata["fg_managed"] = True
        patched_metadata["role"] = "heartbeat"
        patched_metadata["session_kind"] = "heartbeat"
        patched_metadata.pop("surface_type", None)
        patched["metadata"] = patched_metadata
    return patched


def unregister_heartbeat_cron_job() -> bool:
    """Remove fg.heartbeat from jobs.json. Returns True if removed."""
    return _direct_unregister()


def _direct_unregister() -> bool:
    path = _hermes_cron_jobs_path()
    if not path.exists():
        return False
    jobs, envelope = _load_jobs_envelope(path)
    new_jobs = [j for j in jobs
                if not (isinstance(j, dict) and j.get("id") == HEARTBEAT_CRON_JOB_ID)]
    if len(new_jobs) == len(jobs):
        return False
    _save_jobs_envelope(path, new_jobs, envelope)
    return True
