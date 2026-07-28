"""Tests for dream cron registration and compatibility.

Covers:
  - register_dream_cron_jobs idempotent / replace / coexistence with heartbeat
  - _build_dream_job mirrors hermes invariants (kind/expr/repeat/state)
  - runtime bootstrap registers fg.dream_hourly + fg.dream_daily
  - Legacy Python backfill helpers return sensible status when memory is
    empty, while fg_run_dream_* is no longer exposed as an Agent tool surface.

These tests are pure / file-based; no LLM calls required. The LLM-call
paths inside HourlyDigest/DailyDream are exercised by their dedicated tests.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest


# ============================================================
# _build_dream_job invariants
# ============================================================

class TestBuildDreamJob:
    """Verify the hermes-shape envelope each dream job needs to be
    accepted by cron.scheduler.run_job + _get_due_jobs_locked.

    Same invariants as fg.heartbeat (see test_heartbeat.py
    TestRegisterCronJobDirectFile.test_creates_jobs_json_with_entry).
    Failure of any of these crashes the cron tick mid-fire — these tests
    are the canary if hermes adds new required fields upstream.
    """

    def test_hourly_has_full_field_set(self):
        from plugins.memory.focus_guardian.dream.cron_jobs import (
            DEFAULT_HOURLY_JOB, _build_dream_job, HOURLY_CRON_JOB_ID,
        )
        job = _build_dream_job(DEFAULT_HOURLY_JOB)
        # Identity
        assert job["id"] == HOURLY_CRON_JOB_ID
        assert job["name"] == "FG Dream Hourly"
        # Schedule is converted to a parsed dict. The :05 offset avoids
        # overlapping the heartbeat tick at :00.
        assert isinstance(job["schedule"], dict)
        assert job["schedule"]["kind"] == "cron"
        assert job["schedule"]["expr"] == "5 */2 * * *"
        # Hermes invariants
        assert job["state"] == "scheduled"
        assert job["paused_at"] is None
        assert job["repeat"] == {"kind": "forever"}
        assert job["no_agent"] is False
        assert job["script"] is None
        # FG-specific
        assert job["metadata"]["fg_managed"] is True
        assert job["metadata"]["surface_type"] == "memory_only"
        assert job["metadata"]["session_kind"] == "hourly_dream"
        assert "fg_run_dream_hourly" not in job["prompt"]
        assert "fg_run_dream_daily" not in job["prompt"]
        assert "semantic_memory_write" in job["prompt"]
        assert job.get("enabled_toolsets") is None
        # These unsupported metadata fields must remain absent.
        assert "isolated_session" not in job["metadata"]
        assert "light_context" not in job["metadata"]
        # Skills field set so cron prompt loader reads SKILL.md
        assert job["skills"] == ["focus_guardian/dream-hourly"]
        # local delivery to keep cron output out of channels
        assert job["deliver"] == "local"

    def test_daily_has_full_field_set(self):
        from plugins.memory.focus_guardian.dream.cron_jobs import (
            DEFAULT_DAILY_JOB, _build_dream_job, DAILY_CRON_JOB_ID,
        )
        job = _build_dream_job(DEFAULT_DAILY_JOB)
        assert job["id"] == DAILY_CRON_JOB_ID
        assert job["name"] == "FG Dream Daily"
        assert isinstance(job["schedule"], dict)
        assert job["schedule"]["kind"] == "cron"
        assert job["schedule"]["expr"] == "30 2 * * *"
        assert job["repeat"] == {"kind": "forever"}
        assert job["metadata"]["surface_type"] == "memory_only"
        assert job["metadata"]["session_kind"] == "daily_dream"
        assert "fg_run_dream_hourly" not in job["prompt"]
        assert "fg_run_dream_daily" not in job["prompt"]
        assert "semantic_memory_write" in job["prompt"]
        assert "native memory tool" in job["prompt"]
        assert "memory_tool" not in job["prompt"]
        assert job.get("enabled_toolsets") is None
        assert job["skills"] == ["focus_guardian/dream-daily"]

    def test_hourly_contract_is_l2_only(self):
        from plugins.memory.focus_guardian.dream.cron_jobs import (
            DEFAULT_HOURLY_JOB,
            _build_dream_job,
        )

        job = _build_dream_job(DEFAULT_HOURLY_JOB)

        assert "semantic_memory_write" in job["prompt"]
        assert "hourly_digest" in job["prompt"]
        assert "不要写 MEMORY.md、USER.md 或 SOUL.md" in job["prompt"]
        assert job["metadata"]["session_kind"] == "hourly_dream"

    def test_daily_contract_requires_policy_for_l3_and_blocks_soul(self):
        from plugins.memory.focus_guardian.dream.cron_jobs import (
            DEFAULT_DAILY_JOB,
            _build_dream_job,
        )

        job = _build_dream_job(DEFAULT_DAILY_JOB)

        assert "native memory tool + memory_write_policy" in job["prompt"]
        assert "MEMORY.md / USER.md" in job["prompt"]
        assert "不要写 SOUL.md" in job["prompt"]
        assert job["metadata"]["session_kind"] == "daily_dream"


# ============================================================
# Dream write policy contracts
# ============================================================

class TestDreamWritePolicyContracts:
    def test_daily_memory_patches_write_only_memory_user_and_skip_soul(
        self, tmp_path, monkeypatch
    ):
        hermes_home = tmp_path / "hermes"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        try:
            import hermes_constants as _hc
            monkeypatch.setattr(_hc, "_CACHED_HERMES_HOME", None, raising=False)
            monkeypatch.setattr(_hc, "_CACHED_OPENCLAW_HOME", None, raising=False)
        except Exception:
            pass

        from plugins.memory.focus_guardian.dream.daily import DailyDream

        class FakeDistilled:
            def __init__(self):
                self.audit_rows = []

            def audit(self, **kwargs):
                self.audit_rows.append(kwargs)

        fake_distilled = FakeDistilled()
        dream = DailyDream.__new__(DailyDream)
        dream.distilled = fake_distilled

        result = dream._apply_memory_patches(
            [
                {
                    "action": "add",
                    "target": "memory",
                    "content": "Daily stable project fact.",
                    "confidence": 0.95,
                },
                {
                    "action": "add",
                    "target": "user",
                    "content": "User prefers concise daily summaries.",
                    "confidence": 0.95,
                },
                {
                    "action": "add",
                    "target": "soul",
                    "content": "Do not ever write this.",
                    "confidence": 0.99,
                },
            ],
            dream_session_id="dream_daily_test",
            model_used="mock-model",
        )

        memories = hermes_home / "memories"
        assert result == {
            "memory_patches_applied": 2,
            "memory_patches_skipped": 1,
        }
        assert "Daily stable project fact." in (
            memories / "MEMORY.md"
        ).read_text(encoding="utf-8")
        assert "User prefers concise daily summaries." in (
            memories / "USER.md"
        ).read_text(encoding="utf-8")
        assert not (memories / "SOUL.md").exists()
        assert any(
            "invalid_target=soul" in row.get("detail", "")
            for row in fake_distilled.audit_rows
        )

    def test_hourly_digest_mock_run_writes_l2_digest_without_final_memory(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path / "fg"))
        hermes_home = tmp_path / "hermes"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        try:
            import hermes_constants as _hc
            monkeypatch.setattr(_hc, "_CACHED_HERMES_HOME", None, raising=False)
            monkeypatch.setattr(_hc, "_CACHED_OPENCLAW_HOME", None, raising=False)
        except Exception:
            pass

        from plugins.memory.focus_guardian.dream import hourly as hourly_mod
        from plugins.memory.focus_guardian.dream.distill_engine import LLMResponse
        from plugins.memory.focus_guardian.store import DialogStore, DistilledStore

        class FakeScreen:
            def is_available(self):
                return True

            def query_session_summary(self, window_minutes):
                return {
                    "available": True,
                    "total_events": 5,
                    "top_apps": ["Cursor"],
                    "session_state": "focused",
                }

            def query_recent(self, *, minutes_back, max_results):
                return [
                    {
                        "ts": "2030-01-29T10:00:00",
                        "app_name": "Cursor",
                        "screenshot_path": "/tmp/frame.png",
                        "ocr_text": "raw text must not leak",
                    }
                ]

        def fake_call_dream_llm(**kwargs):
            payload = kwargs["user_payload"]
            assert "ocr_text" not in json.dumps(payload, ensure_ascii=False)
            return LLMResponse(
                raw=json.dumps({"summary": "Focused work in Cursor."}),
                parsed={
                    "summary": "Focused work in Cursor.",
                    "key_events": [{"label": "Cursor focus"}],
                    "top_topics": ["runtime contracts"],
                    "people_interacted": [],
                    "extracted_entities": [
                        {"type": "person", "canonical_name": "Should Not Upsert"}
                    ],
                },
                elapsed_seconds=0.01,
                model_used="mock-hourly",
                session_id="hourly_mock_session",
            )

        monkeypatch.setattr(hourly_mod, "call_dream_llm", fake_call_dream_llm)

        root = tmp_path / "fg" / "memory"
        distilled = DistilledStore(root)
        dialog = DialogStore(root)
        digest = hourly_mod.HourlyDigest(
            distilled=distilled,
            dialog=dialog,
            screen=FakeScreen(),
        )

        result = digest.run(window_minutes=60)

        assert result["wrote_digest"] is True
        with sqlite3.connect(str(distilled.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            digests = conn.execute("SELECT * FROM digests WHERE tier='hourly'").fetchall()
            entities = conn.execute("SELECT * FROM entities").fetchall()
        assert len(digests) == 1
        assert digests[0]["summary"] == "Focused work in Cursor."
        assert entities == []
        assert not (hermes_home / "memories" / "MEMORY.md").exists()
        assert not (hermes_home / "memories" / "USER.md").exists()
        assert not (hermes_home / "memories" / "SOUL.md").exists()


# ============================================================
# Registration round-trip
# ============================================================

class TestRegisterDreamCronJobs:
    """Tests the public register_dream_cron_jobs / unregister API.

    Mirrors TestRegisterCronJobDirectFile (heartbeat) but for both
    hourly + daily jobs at once.
    """

    def test_creates_both_jobs_in_jobs_json(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.dream.cron_jobs import (
            HOURLY_CRON_JOB_ID, DAILY_CRON_JOB_ID,
            register_dream_cron_jobs,
        )
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _hermes_cron_jobs_path,
        )
        result = register_dream_cron_jobs()
        assert result["hourly"]["id"] == HOURLY_CRON_JOB_ID
        assert result["daily"]["id"] == DAILY_CRON_JOB_ID

        path = _hermes_cron_jobs_path()
        assert path.exists()
        envelope = json.loads(path.read_text(encoding="utf-8"))
        # Canonical envelope shape, not bare list
        assert isinstance(envelope, dict) and "jobs" in envelope
        ids = {j["id"] for j in envelope["jobs"]}
        assert ids == {HOURLY_CRON_JOB_ID, DAILY_CRON_JOB_ID}

    def test_idempotent_no_duplication(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.dream.cron_jobs import (
            register_dream_cron_jobs,
        )
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _hermes_cron_jobs_path,
        )
        register_dream_cron_jobs()
        register_dream_cron_jobs()
        register_dream_cron_jobs()
        envelope = json.loads(_hermes_cron_jobs_path().read_text())
        assert len(envelope["jobs"]) == 2   # not 6

    def test_replace_overrides_existing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.dream.cron_jobs import (
            register_dream_cron_jobs, HOURLY_CRON_JOB_ID,
        )
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _hermes_cron_jobs_path,
        )
        register_dream_cron_jobs()
        path = _hermes_cron_jobs_path()
        envelope = json.loads(path.read_text())
        # Mutate the hourly entry's enabled flag
        for j in envelope["jobs"]:
            if j["id"] == HOURLY_CRON_JOB_ID:
                j["enabled"] = False
        path.write_text(json.dumps(envelope), encoding="utf-8")

        # replace=False keeps user mutation
        result = register_dream_cron_jobs(replace=False)
        assert result["hourly"]["enabled"] is False

        # replace=True restores defaults
        result = register_dream_cron_jobs(replace=True)
        assert result["hourly"]["enabled"] is True

    def test_unregister_returns_count(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.dream.cron_jobs import (
            register_dream_cron_jobs, unregister_dream_cron_jobs,
        )
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _hermes_cron_jobs_path,
        )
        register_dream_cron_jobs()
        # Both removed → 2
        assert unregister_dream_cron_jobs() == 2
        # Nothing to remove → 0
        assert unregister_dream_cron_jobs() == 0
        # File still present, jobs array empty
        envelope = json.loads(_hermes_cron_jobs_path().read_text())
        assert envelope.get("jobs") == []

    def test_doesnt_clobber_other_jobs(self, tmp_path, monkeypatch):
        """User cron jobs (created via CronCreate) survive dream registration."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.dream.cron_jobs import (
            register_dream_cron_jobs,
        )
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _hermes_cron_jobs_path,
        )
        path = _hermes_cron_jobs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        user_job = {"id": "user.daily_review", "schedule": "0 18 * * *",
                    "prompt": "..."}
        path.write_text(
            json.dumps({"jobs": [user_job]}, indent=2), encoding="utf-8",
        )

        register_dream_cron_jobs()
        envelope = json.loads(path.read_text(encoding="utf-8"))
        ids = {j["id"] for j in envelope["jobs"]}
        assert ids == {"user.daily_review", "fg.dream_hourly", "fg.dream_daily"}

    def test_coexists_with_heartbeat(self, tmp_path, monkeypatch):
        """fg.heartbeat + fg.dream_hourly + fg.dream_daily all in jobs.json."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.dream.cron_jobs import (
            register_dream_cron_jobs,
        )
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json, _hermes_cron_jobs_path,
        )
        # Register heartbeat first
        _direct_register_in_jobs_json()
        # Then dream jobs
        register_dream_cron_jobs()

        envelope = json.loads(_hermes_cron_jobs_path().read_text(encoding="utf-8"))
        ids = {j["id"] for j in envelope["jobs"]}
        assert ids == {"fg.heartbeat", "fg.dream_hourly", "fg.dream_daily"}
        assert len(envelope["jobs"]) == 3

    def test_legacy_bare_list_auto_migrates(self, tmp_path, monkeypatch):
        """A bare-list jobs.json is migrated to the canonical envelope
        shape so cron.jobs.load_jobs can read it."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.dream.cron_jobs import (
            register_dream_cron_jobs,
        )
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _hermes_cron_jobs_path,
        )
        path = _hermes_cron_jobs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        legacy_user_job = {"id": "user.legacy", "schedule": "0 9 * * *",
                           "prompt": "..."}
        path.write_text(
            json.dumps([legacy_user_job], indent=2), encoding="utf-8",
        )

        register_dream_cron_jobs()
        envelope = json.loads(path.read_text(encoding="utf-8"))
        # File now in canonical envelope shape
        assert isinstance(envelope, dict) and "jobs" in envelope
        ids = {j["id"] for j in envelope["jobs"]}
        assert ids == {"user.legacy", "fg.dream_hourly", "fg.dream_daily"}

    def test_legacy_dream_entries_patch_managed_runtime_contract(
        self, tmp_path, monkeypatch
    ):
        """Regression: old dream rows accidentally inherited heartbeat
        metadata/model/tool fields. Registration must repair those fields in
        place without requiring a user to delete jobs.json manually."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path / "fg"))
        from plugins.memory.focus_guardian.dream.cron_jobs import (
            DAILY_CRON_JOB_ID,
            HOURLY_CRON_JOB_ID,
            register_dream_cron_jobs,
        )
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _hermes_cron_jobs_path,
        )
        from plugins.memory.focus_guardian.model_config import reset_cache

        reset_cache()
        path = _hermes_cron_jobs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        hourly = {
            "id": HOURLY_CRON_JOB_ID,
            "schedule": {"kind": "cron", "expr": "5 */2 * * *"},
            "enabled": False,
            "prompt": "call fg_run_dream_hourly now",
            "model": "deepseek/deepseek-v4-pro",
            "skip_memory": True,
            "deliver": "origin",
            "last_delivery_error": "no delivery target resolved for deliver=origin",
            "enabled_toolsets": ["focus_guardian", "file"],
            "metadata": {
                "fg_managed": True,
                "role": "heartbeat",
                "session_kind": "heartbeat",
            },
        }
        daily = {
            "id": DAILY_CRON_JOB_ID,
            "schedule": {"kind": "cron", "expr": "30 2 * * *"},
            "enabled": True,
            "prompt": "call fg_run_dream_daily now",
            "model": "kimi-for-coding",
            "skip_memory": True,
            "deliver": "origin",
            "last_delivery_error": "no delivery target resolved for deliver=origin",
            "enabled_toolsets": ["focus_guardian"],
            "metadata": {
                "fg_managed": True,
                "role": "heartbeat",
                "session_kind": "heartbeat",
            },
        }
        path.write_text(
            json.dumps({"jobs": [hourly, daily]}, indent=2),
            encoding="utf-8",
        )

        result = register_dream_cron_jobs(replace=False)

        assert result["hourly"]["enabled"] is False
        assert result["hourly"]["metadata"]["session_kind"] == "hourly_dream"
        assert result["hourly"]["metadata"]["surface_type"] == "memory_only"
        assert result["hourly"]["metadata"]["fg_managed"] is True
        assert "role" not in result["hourly"]["metadata"]
        assert result["hourly"]["model"] == "kimi-k2.7-code"
        assert result["hourly"]["skip_memory"] is False
        assert result["hourly"]["deliver"] == "local"
        assert result["hourly"]["last_delivery_error"] is None
        assert result["hourly"].get("enabled_toolsets") is None
        assert "fg_run_dream_" not in result["hourly"]["prompt"]

        assert result["daily"]["metadata"]["session_kind"] == "daily_dream"
        assert result["daily"]["metadata"]["surface_type"] == "memory_only"
        assert result["daily"]["model"] == "kimi-k2.7-code"
        assert result["daily"]["skip_memory"] is False
        assert result["daily"]["deliver"] == "local"
        assert result["daily"]["last_delivery_error"] is None
        assert result["daily"].get("enabled_toolsets") is None
        assert "fg_run_dream_" not in result["daily"]["prompt"]

        on_disk = {
            j["id"]: j
            for j in json.loads(path.read_text(encoding="utf-8"))["jobs"]
        }
        assert on_disk[HOURLY_CRON_JOB_ID]["metadata"]["session_kind"] == "hourly_dream"
        assert on_disk[DAILY_CRON_JOB_ID]["metadata"]["session_kind"] == "daily_dream"
        assert on_disk[HOURLY_CRON_JOB_ID]["deliver"] == "local"
        assert on_disk[DAILY_CRON_JOB_ID]["deliver"] == "local"
        assert on_disk[HOURLY_CRON_JOB_ID]["last_delivery_error"] is None
        assert on_disk[DAILY_CRON_JOB_ID]["last_delivery_error"] is None


# ============================================================
# Legacy Python backfill smoke tests (no LLM, no real events)
# ============================================================

class TestDreamBackfillHelpers:
    """Verify the no-arg run_hourly_dream / run_daily_dream functions
    don't crash on a fresh install (no events → skipped path).

    The LLM path is covered by dedicated tests with mocks. These helpers are
    not exposed to the Agent tool registry; they remain direct Python
    backfill and compatibility utilities.
    """

    def test_run_hourly_dream_skips_when_empty(self, tmp_path, monkeypatch):
        # Isolate FG memory root
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
        from plugins.memory.focus_guardian.dream.cron_jobs import run_hourly_dream

        result = run_hourly_dream()
        assert isinstance(result, dict)
        # Empty memory: HourlyDigest skips with below_min_events_threshold
        assert result.get("skipped") is True
        assert result.get("reason") == "below_min_events_threshold"

    def test_run_daily_dream_skips_when_no_hourly(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
        from plugins.memory.focus_guardian.dream.cron_jobs import run_daily_dream

        result = run_daily_dream()
        assert isinstance(result, dict)
        assert result.get("skipped") is True
        assert result.get("reason") == "no_hourly_digests"


# ============================================================
# Tools registration
# ============================================================

class TestDreamToolsRegistration:
    """Dream is a RunProfile-based Agent Worker, not a callable FG tool."""

    def test_handlers_not_registered(self):
        from plugins.memory.focus_guardian.tools import TOOL_HANDLERS
        assert "fg_run_dream_hourly" not in TOOL_HANDLERS
        assert "fg_run_dream_daily" not in TOOL_HANDLERS

    def test_schemas_hidden_by_default(self):
        from plugins.memory.focus_guardian.tools import TOOL_SCHEMAS
        names = {s["name"] for s in TOOL_SCHEMAS}
        assert "fg_run_dream_hourly" not in names
        assert "fg_run_dream_daily" not in names

    def test_dream_tools_do_not_register_even_with_legacy_debug_flag(self, monkeypatch):
        """The former debug flag no longer re-exposes dream entry tools."""
        calls = []

        class FakeRegistry:
            def register(self, **kwargs):
                calls.append(kwargs)

        from plugins.memory.focus_guardian import tools

        tools.register(FakeRegistry())
        assert "fg_run_dream_hourly" not in {c["name"] for c in calls}

        calls.clear()
        monkeypatch.setenv("FG_ENABLE_LEGACY_DREAM_TOOLS", "1")
        tools.register(FakeRegistry())

        names = {c["name"] for c in calls}
        assert "fg_run_dream_hourly" not in names
        assert "fg_run_dream_daily" not in names


# ============================================================
# Daemon bootstrap integration
# ============================================================

class TestDaemonDreamCronBootstrapIntegration:
    """Verify daemon bootstrap handles the dream leg correctly:

      * Primary context → fg.heartbeat / fg.dream_hourly / fg.dream_daily
                          all registered
      * agent_context=cron → no recursive cron registration underneath the
                              running scheduler
      * Re-init idempotent → still exactly one of each job in jobs.json

    Managed cron registration is an explicit runtime-bootstrap action.
    """

    def test_primary_context_registers_heartbeat_and_dream(
        self, tmp_path, monkeypatch,
    ):
        """Primary context = mac-app daemon spawn. All three cron jobs register."""
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path / "fg"))
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

        from plugins.memory.focus_guardian.bootstrap import bootstrap_managed_runtime
        result = bootstrap_managed_runtime(agent_context="primary", platform="gateway")
        assert result["skipped"] is False
        assert set(result["dream"].keys()) == {"hourly", "daily"}

        cron_path = tmp_path / "hermes" / "cron" / "jobs.json"
        assert cron_path.exists()
        envelope = json.loads(cron_path.read_text())
        jobs = envelope.get("jobs", []) if isinstance(envelope, dict) else envelope
        ids = {j["id"] for j in jobs}
        assert "fg.heartbeat" in ids
        assert "fg.dream_hourly" in ids
        assert "fg.dream_daily" in ids

    def test_idempotent_across_inits(self, tmp_path, monkeypatch):
        """Re-initializing bootstrap 3× doesn't duplicate cron entries."""
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path / "fg"))
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

        from plugins.memory.focus_guardian.bootstrap import bootstrap_managed_runtime
        for i in range(3):
            bootstrap_managed_runtime(agent_context="primary", platform="gateway")

        cron_path = tmp_path / "hermes" / "cron" / "jobs.json"
        envelope = json.loads(cron_path.read_text())
        jobs = envelope.get("jobs", []) if isinstance(envelope, dict) else envelope
        for jid in ("fg.heartbeat", "fg.dream_hourly", "fg.dream_daily"):
            matching = [j for j in jobs if j["id"] == jid]
            assert len(matching) == 1, f"{jid} appears {len(matching)}× (expected 1)"

    def test_cron_context_skips_dream_registration(self, tmp_path, monkeypatch):
        """When a hermes cron context starts, don't recursively register
        the dream cron jobs."""
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path / "fg"))
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

        from plugins.memory.focus_guardian.bootstrap import bootstrap_managed_runtime
        result = bootstrap_managed_runtime(agent_context="cron", platform="cron")
        assert result["skipped"] is True

        # No registrations (cron_skipped=True suppresses the register calls).
        cron_path = tmp_path / "hermes" / "cron" / "jobs.json"
        if cron_path.exists():
            envelope = json.loads(cron_path.read_text())
            jobs = envelope.get("jobs", []) if isinstance(envelope, dict) else envelope
            ids = {j.get("id") for j in jobs}
            assert "fg.dream_hourly" not in ids
            assert "fg.dream_daily" not in ids
