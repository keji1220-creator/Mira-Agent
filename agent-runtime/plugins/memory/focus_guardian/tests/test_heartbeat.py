"""Tests for the heartbeat foundation.

Coverage:
  - HEARTBEAT.md parser: quiet hours / budget / per-task intervals
  - PreSpawnFilter chain: pass / defer / drop decisions across surface types
  - TaskState load/save + due_subtasks logic
  - Cron job registration (direct file edit path)

These tests are pure / file-based; no LLM calls, no daemon required.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

import pytest


# ============================================================
# Filters
# ============================================================

class TestQuietHoursParse:
    def test_basic(self):
        from plugins.memory.focus_guardian.heartbeat.filters import parse_quiet_hours
        assert parse_quiet_hours("## quiet hours: 23:00-08:00") == ((23, 0), (8, 0))

    def test_with_underscore(self):
        from plugins.memory.focus_guardian.heartbeat.filters import parse_quiet_hours
        assert parse_quiet_hours("## quiet_hours: 22:30-09:00") == ((22, 30), (9, 0))

    def test_em_dash(self):
        from plugins.memory.focus_guardian.heartbeat.filters import parse_quiet_hours
        # OpenClaw doc uses en/em dash sometimes; tolerate it
        assert parse_quiet_hours("## quiet hours: 23:00—08:00") == ((23, 0), (8, 0))

    def test_missing_returns_none(self):
        from plugins.memory.focus_guardian.heartbeat.filters import parse_quiet_hours
        assert parse_quiet_hours("# Heartbeat\nsome content\n") is None

    def test_invalid_hours_returns_none(self):
        from plugins.memory.focus_guardian.heartbeat.filters import parse_quiet_hours
        assert parse_quiet_hours("## quiet hours: 25:00-08:00") is None
        assert parse_quiet_hours("## quiet hours: 23:60-08:00") is None


class TestQuietHoursWindow:
    def test_simple_window(self):
        """09:00-17:00 work hours: midday is 'in', evening is 'out'."""
        from plugins.memory.focus_guardian.heartbeat.filters import is_in_quiet_hours
        qh = ((9, 0), (17, 0))
        assert is_in_quiet_hours(qh, datetime(2026, 5, 9, 12, 0))
        assert not is_in_quiet_hours(qh, datetime(2026, 5, 9, 20, 0))

    def test_wraps_midnight(self):
        """23:00-08:00 wraps; 02:00 is in, 14:00 is out."""
        from plugins.memory.focus_guardian.heartbeat.filters import is_in_quiet_hours
        qh = ((23, 0), (8, 0))
        assert is_in_quiet_hours(qh, datetime(2026, 5, 9, 2, 30))
        assert is_in_quiet_hours(qh, datetime(2026, 5, 9, 23, 30))
        assert is_in_quiet_hours(qh, datetime(2026, 5, 9, 7, 59))
        assert not is_in_quiet_hours(qh, datetime(2026, 5, 9, 8, 0))   # exact end is OUT
        assert not is_in_quiet_hours(qh, datetime(2026, 5, 9, 14, 0))


class TestBudgetParse:
    def test_basic(self):
        from plugins.memory.focus_guardian.heartbeat.filters import parse_budget
        d, h = parse_budget("## daily budget: 12 messages, 3 per hour")
        assert (d, h) == (12, 3)

    def test_short(self):
        from plugins.memory.focus_guardian.heartbeat.filters import parse_budget
        d, h = parse_budget("## daily budget: 20")
        # Default hourly = daily // 4 when not specified
        assert d == 20
        assert h == 5

    def test_default_when_missing(self):
        from plugins.memory.focus_guardian.heartbeat.filters import parse_budget
        d, h = parse_budget("# heartbeat\n no budget header here\n")
        assert (d, h) == (12, 3)


class TestFilterChain:
    @pytest.fixture
    def cfg(self):
        from plugins.memory.focus_guardian.heartbeat.filters import PreSpawnConfig
        return PreSpawnConfig(
            quiet_hours=((23, 0), (8, 0)),
            daily_budget=12,
            hourly_budget=3,
        )

    @pytest.fixture
    def filter(self, cfg):
        from plugins.memory.focus_guardian.heartbeat.filters import (
            PreSpawnFilter, StubSentCountProvider,
        )
        return PreSpawnFilter(cfg, sent_count_provider=StubSentCountProvider())

    def _user_cand(self):
        from plugins.memory.focus_guardian.heartbeat.filters import (
            TriggerCandidate, SurfaceType,
        )
        return TriggerCandidate(
            source="cron", source_id="fg.heartbeat",
            surface_type=SurfaceType.USER_NOTIFY,
        )

    def _dream_cand(self):
        from plugins.memory.focus_guardian.heartbeat.filters import (
            TriggerCandidate, SurfaceType,
        )
        return TriggerCandidate(
            source="cron", source_id="fg.dream_hourly",
            surface_type=SurfaceType.MEMORY_ONLY,
        )

    def test_user_notify_passes_outside_quiet(self, filter, monkeypatch):
        from plugins.memory.focus_guardian.heartbeat.filters import Decision
        # Force "now" to 14:00 (outside 23-08 quiet)
        # We use clock_ms + a fixed datetime for is_in_quiet_hours below — but
        # the quiet hours check uses datetime.now() internally. Test via real
        # time would be flaky, so we patch.
        import plugins.memory.focus_guardian.heartbeat.filters as f
        monkeypatch.setattr(f, "is_in_quiet_hours", lambda qh, now=None: False)

        cand = self._user_cand()
        result = filter.evaluate(cand)
        assert result.decision == Decision.PASS

    def test_user_notify_drops_in_quiet(self, filter, monkeypatch):
        from plugins.memory.focus_guardian.heartbeat.filters import Decision
        import plugins.memory.focus_guardian.heartbeat.filters as f
        monkeypatch.setattr(f, "is_in_quiet_hours", lambda qh, now=None: True)

        cand = self._user_cand()
        result = filter.evaluate(cand)
        assert result.decision == Decision.DROP
        assert "quiet" in result.reason.lower()

    def test_memory_only_passes_in_quiet(self, filter, monkeypatch):
        from plugins.memory.focus_guardian.heartbeat.filters import Decision
        import plugins.memory.focus_guardian.heartbeat.filters as f
        monkeypatch.setattr(f, "is_in_quiet_hours", lambda qh, now=None: True)

        cand = self._dream_cand()
        result = filter.evaluate(cand)
        # Dream skips notification gate even in quiet hours
        assert result.decision == Decision.PASS

    def test_busy_session_defers(self, filter):
        from plugins.memory.focus_guardian.heartbeat.filters import Decision
        filter.in_flight_tracker.increment()
        cand = self._user_cand()
        result = filter.evaluate(cand)
        assert result.decision == Decision.DEFER
        assert "busy" in result.reason.lower() or "skip" in result.reason.lower()

    def test_busy_defers_dream_too(self, filter):
        from plugins.memory.focus_guardian.heartbeat.filters import Decision
        filter.in_flight_tracker.increment()
        cand = self._dream_cand()
        result = filter.evaluate(cand)
        # skipWhenBusy applies to ALL surface types, not just user_notify
        assert result.decision == Decision.DEFER

    def test_daily_budget_exhausted_drops(self, cfg, monkeypatch):
        from plugins.memory.focus_guardian.heartbeat.filters import (
            PreSpawnFilter, SentCountProvider, Decision,
        )
        import plugins.memory.focus_guardian.heartbeat.filters as f
        monkeypatch.setattr(f, "is_in_quiet_hours", lambda qh, now=None: False)

        class BurnedProvider(SentCountProvider):
            def get_sent_count(self, *, surface_type, since_ms):
                return 99   # way over budget

        flt = PreSpawnFilter(cfg, sent_count_provider=BurnedProvider())
        result = flt.evaluate(self._user_cand())
        assert result.decision == Decision.DROP
        assert "budget" in result.reason.lower()

    def test_hourly_budget_separate(self, cfg, monkeypatch):
        """Daily OK but hourly cap hit → DROP."""
        from plugins.memory.focus_guardian.heartbeat.filters import (
            PreSpawnFilter, SentCountProvider, Decision,
        )
        import plugins.memory.focus_guardian.heartbeat.filters as f
        monkeypatch.setattr(f, "is_in_quiet_hours", lambda qh, now=None: False)

        class HourlyHit(SentCountProvider):
            def get_sent_count(self, *, surface_type, since_ms):
                # since_ms tells us which window: the call within last hour
                # gets >= hourly_budget. Trick: now-since gives the window
                # length; if it's ~1h, return 5 (over hourly=3); else return 5
                now_ms = int(time.time() * 1000)
                window_sec = (now_ms - since_ms) // 1000
                if 3500 < window_sec < 3700:   # ~1 hour window
                    return 5
                return 5   # also under daily=12

        flt = PreSpawnFilter(cfg, sent_count_provider=HourlyHit())
        result = flt.evaluate(self._user_cand())
        assert result.decision == Decision.DROP
        assert "hourly" in result.reason.lower() or "daily" in result.reason.lower()


class TestMergeWindow:
    def test_collapses_same_source_id(self):
        from plugins.memory.focus_guardian.heartbeat.filters import (
            MergeWindow, TriggerCandidate, SurfaceType,
        )
        w = MergeWindow(window_ms=250)
        c1 = TriggerCandidate(source="cron", source_id="fg.heartbeat",
                              surface_type=SurfaceType.USER_NOTIFY, priority=5)
        c2 = TriggerCandidate(source="cron", source_id="fg.heartbeat",
                              surface_type=SurfaceType.USER_NOTIFY, priority=8)
        c3 = TriggerCandidate(source="event", source_id="feishu.cal.event",
                              surface_type=SurfaceType.USER_NOTIFY, priority=6)
        w.offer(c1)
        w.offer(c2)
        w.offer(c3)
        survivors = w.drain()
        # Two distinct source_ids, but for fg.heartbeat the higher priority wins
        assert len(survivors) == 2
        ids = {c.source_id: c.priority for c in survivors}
        assert ids == {"fg.heartbeat": 8, "feishu.cal.event": 6}


class TestInFlightTracker:
    def test_increment_decrement(self):
        from plugins.memory.focus_guardian.heartbeat.filters import InFlightTracker
        t = InFlightTracker()
        assert t.in_flight_count() == 0
        t.increment()
        t.increment()
        assert t.in_flight_count() == 2
        t.decrement()
        assert t.in_flight_count() == 1
        t.decrement()
        t.decrement()  # over-decrement clamped to 0
        assert t.in_flight_count() == 0


class TestLoadConfigFromHeartbeatMd:
    def test_full_file(self, tmp_path):
        from plugins.memory.focus_guardian.heartbeat.filters import load_config_from_heartbeat_md
        p = tmp_path / "HEARTBEAT.md"
        p.write_text(
            "# heartbeat\n\n"
            "## quiet hours: 23:00-08:00\n"
            "## daily budget: 20 messages, 5 per hour\n",
            encoding="utf-8",
        )
        cfg = load_config_from_heartbeat_md(p)
        assert cfg.quiet_hours == ((23, 0), (8, 0))
        assert cfg.daily_budget == 20
        assert cfg.hourly_budget == 5

    def test_missing_file_uses_defaults(self, tmp_path):
        from plugins.memory.focus_guardian.heartbeat.filters import load_config_from_heartbeat_md
        cfg = load_config_from_heartbeat_md(tmp_path / "no_such_file.md")
        assert cfg.quiet_hours is None
        assert cfg.daily_budget == 12
        assert cfg.hourly_budget == 3


# ============================================================
# Heartbeat runner: sub-task interval parsing + due decision
# ============================================================

class TestParseSubtaskIntervals:
    def test_basic(self):
        from plugins.memory.focus_guardian.heartbeat.runner import parse_subtask_intervals
        text = (
            "## commitment-check: every 5 minutes\n"
            "## focus-state: every 15 min\n"
            "## inbox-triage: every 30m\n"
            "## interesting-pattern: every 1 hour\n"
        )
        result = parse_subtask_intervals(text)
        assert result == {
            "commitment-check": 300,
            "focus-state": 900,
            "inbox-triage": 1800,
            "interesting-pattern": 3600,
        }

    def test_excludes_config_headers(self):
        """## quiet hours: ... shouldn't be parsed as a sub-task."""
        from plugins.memory.focus_guardian.heartbeat.runner import parse_subtask_intervals
        text = (
            "## quiet hours: 23:00-08:00\n"
            "## daily budget: 12\n"
            "## focus-state: every 15 min\n"
        )
        result = parse_subtask_intervals(text)
        assert result == {"focus-state": 900}

    def test_seconds_unit(self):
        from plugins.memory.focus_guardian.heartbeat.runner import parse_subtask_intervals
        result = parse_subtask_intervals("## fast-check: every 30 seconds\n")
        assert result == {"fast-check": 30}

    def test_empty_returns_empty(self):
        from plugins.memory.focus_guardian.heartbeat.runner import parse_subtask_intervals
        assert parse_subtask_intervals("") == {}


class TestDueSubtasks:
    def test_never_run_all_due(self):
        from plugins.memory.focus_guardian.heartbeat.runner import (
            TaskState, due_subtasks,
        )
        state = TaskState()  # empty
        intervals = {"commitment-check": 300, "focus-state": 900}
        due = due_subtasks(state, intervals, now_ms=1_000_000_000_000)
        assert due == ["commitment-check", "focus-state"]

    def test_recently_run_not_due(self):
        from plugins.memory.focus_guardian.heartbeat.runner import (
            TaskState, due_subtasks,
        )
        now = 1_000_000_000_000
        state = TaskState(by_name={
            "commitment-check": {"last_run_ms": now - 60_000, "interval_sec": 300},
        })
        intervals = {"commitment-check": 300}
        due = due_subtasks(state, intervals, now_ms=now)
        assert due == []   # ran 60s ago, interval 300s — not due yet

    def test_partially_due(self):
        from plugins.memory.focus_guardian.heartbeat.runner import (
            TaskState, due_subtasks,
        )
        now = 1_000_000_000_000
        state = TaskState(by_name={
            "commitment-check": {"last_run_ms": now - 60_000, "interval_sec": 300},  # not due
            "focus-state": {"last_run_ms": now - 1_000_000, "interval_sec": 900},     # due
        })
        intervals = {"commitment-check": 300, "focus-state": 900}
        due = due_subtasks(state, intervals, now_ms=now)
        assert due == ["focus-state"]

    def test_deterministic_alphabetical(self):
        from plugins.memory.focus_guardian.heartbeat.runner import (
            TaskState, due_subtasks,
        )
        # 3 sub-tasks all due → output sorted alphabetically (test stability)
        state = TaskState()
        intervals = {"zebra": 60, "apple": 60, "mango": 60}
        due = due_subtasks(state, intervals, now_ms=1_000_000_000_000)
        assert due == ["apple", "mango", "zebra"]


class TestTaskStatePersistence:
    def test_round_trip(self, tmp_path):
        from plugins.memory.focus_guardian.heartbeat.runner import (
            TaskState, mark_subtasks_run,
        )
        state = TaskState()
        now = 1_715_000_000_000
        mark_subtasks_run(state, ["focus-state", "commitment-check"],
                         {"focus-state": 900, "commitment-check": 300},
                         now_ms=now)
        path = tmp_path / "state.json"
        state.save(path)

        reloaded = TaskState.load(path)
        assert reloaded.by_name == {
            "focus-state": {"last_run_ms": now, "interval_sec": 900},
            "commitment-check": {"last_run_ms": now, "interval_sec": 300},
        }

    def test_load_missing_returns_empty(self, tmp_path):
        from plugins.memory.focus_guardian.heartbeat.runner import TaskState
        state = TaskState.load(tmp_path / "nonexistent.json")
        assert state.by_name == {}

    def test_load_corrupt_returns_empty(self, tmp_path):
        from plugins.memory.focus_guardian.heartbeat.runner import TaskState
        bad = tmp_path / "bad.json"
        bad.write_text("not json {{{", encoding="utf-8")
        state = TaskState.load(bad)
        assert state.by_name == {}


# ============================================================
# Bootstrap helpers
# ============================================================

class TestEnsureHeartbeatMd:
    def test_creates_when_missing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            ensure_heartbeat_md, heartbeat_md_path,
        )
        path = ensure_heartbeat_md()
        assert path == heartbeat_md_path()
        assert path.exists()
        content = path.read_text(encoding="utf-8")
        assert "heartbeat_ok" in content
        assert "有事说 -> 正常完成本次 Mira run" in content
        assert "emit_surface_event" in content
        assert "不是最终回答工具" in content
        assert "全局规则" not in content

    def test_preserves_existing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            ensure_heartbeat_md, heartbeat_md_path,
        )
        # User created their own custom HEARTBEAT.md
        custom = "# my custom heartbeat\nrun every minute\n"
        target = heartbeat_md_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(custom, encoding="utf-8")

        ensure_heartbeat_md()
        # Must NOT overwrite
        assert target.read_text(encoding="utf-8") == custom


class TestEnsureTaskStateFile:
    def test_creates_empty(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            ensure_task_state_file,
        )
        p = ensure_task_state_file()
        assert p.exists()
        assert json.loads(p.read_text()) == {}


# ============================================================
# Cron registration (direct file edit path)
# ============================================================

class TestRegisterCronJobDirectFile:
    """Tests the fallback _direct_register_in_jobs_json path that doesn't
    require hermes cron module to be importable. The hermes-API path is
    integration-tested separately."""

    def test_creates_jobs_json_with_entry(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json, _hermes_cron_jobs_path,
            HEARTBEAT_CRON_JOB_ID,
        )
        result = _direct_register_in_jobs_json()
        assert result["id"] == HEARTBEAT_CRON_JOB_ID

        path = _hermes_cron_jobs_path()
        assert path.exists()
        # File shape is hermes' canonical envelope: {"jobs": [...], "updated_at": ...}
        envelope = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(envelope, dict) and "jobs" in envelope
        jobs = envelope["jobs"]
        assert len(jobs) == 1
        assert jobs[0]["id"] == HEARTBEAT_CRON_JOB_ID
        # Schedule is the parsed dict, not raw string — required by
        # cron.jobs._get_due_jobs_locked which calls schedule.get("kind").
        # See _build_heartbeat_job docstring.
        assert isinstance(jobs[0]["schedule"], dict)
        assert jobs[0]["schedule"]["kind"] == "cron"
        assert jobs[0]["schedule"]["expr"] == "*/15 * * * *"
        # cron.jobs invariants populated by _build_heartbeat_job
        assert jobs[0]["state"] == "scheduled"
        assert jobs[0]["paused_at"] is None
        # FG-specific metadata preserved
        assert jobs[0]["metadata"]["fg_managed"] is True

    def test_idempotent(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json, _hermes_cron_jobs_path,
        )
        _direct_register_in_jobs_json()
        _direct_register_in_jobs_json()
        _direct_register_in_jobs_json()
        path = _hermes_cron_jobs_path()
        jobs = json.loads(path.read_text(encoding="utf-8"))["jobs"]
        assert len(jobs) == 1   # not 3

    def test_replace_overrides(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json, _hermes_cron_jobs_path,
        )
        # First write with default
        _direct_register_in_jobs_json()
        path = _hermes_cron_jobs_path()
        # Manually mutate inside the envelope
        envelope = json.loads(path.read_text(encoding="utf-8"))
        envelope["jobs"][0]["enabled"] = False
        path.write_text(json.dumps(envelope), encoding="utf-8")

        # Without replace=True, idempotent skip
        result = _direct_register_in_jobs_json(replace=False)
        assert result.get("enabled") is False

        # With replace=True, overrides
        result = _direct_register_in_jobs_json(replace=True)
        assert result["enabled"] is True   # back to default

    def test_unregister(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json, _direct_unregister,
            _hermes_cron_jobs_path,
        )
        _direct_register_in_jobs_json()
        assert _direct_unregister() is True
        # Second time: nothing to remove
        assert _direct_unregister() is False
        # File remains with empty jobs array
        envelope = json.loads(_hermes_cron_jobs_path().read_text())
        assert envelope.get("jobs") == []

    def test_doesnt_clobber_other_jobs(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json, _hermes_cron_jobs_path,
        )
        # Pre-existing user cron job (in canonical envelope shape)
        path = _hermes_cron_jobs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        user_job = {"id": "user.daily_review", "schedule": "0 18 * * *", "prompt": "..."}
        path.write_text(json.dumps({"jobs": [user_job]}, indent=2), encoding="utf-8")

        _direct_register_in_jobs_json()
        jobs = json.loads(path.read_text(encoding="utf-8"))["jobs"]
        assert len(jobs) == 2
        ids = {j["id"] for j in jobs}
        assert ids == {"user.daily_review", "fg.heartbeat"}

    def test_legacy_bare_list_auto_migrates(self, tmp_path, monkeypatch):
        """A bare-list jobs.json is migrated to the canonical envelope
        shape so cron.jobs.load_jobs can read it."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json, _hermes_cron_jobs_path,
        )
        path = _hermes_cron_jobs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Legacy shape
        legacy_user_job = {"id": "user.legacy", "schedule": "0 9 * * *", "prompt": "..."}
        path.write_text(json.dumps([legacy_user_job], indent=2), encoding="utf-8")

        _direct_register_in_jobs_json()
        # File now in canonical envelope shape
        envelope = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(envelope, dict) and "jobs" in envelope
        ids = {j["id"] for j in envelope["jobs"]}
        assert ids == {"user.legacy", "fg.heartbeat"}

    def test_default_loads_hermes_native_memory_tools(self, tmp_path, monkeypatch):
        """Heartbeat must load Hermes-native memory/search toolsets so its
        prompt can call ``memory_search``."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json,
        )
        result = _direct_register_in_jobs_json()
        assert result.get("skip_memory") is False, (
            "fg.heartbeat must opt out of cron's default skip_memory=True "
            "or Hermes-native memory/search tools won't be registered"
        )
        assert result.get("enabled_toolsets") is None

    def test_default_heartbeat_contract_outputs_noop_or_normal_visible_run(
        self, tmp_path, monkeypatch
    ):
        """Heartbeat has one no-op token; real findings are normal visible runs.

        emit_surface_event is an extra Home/Today index, not a replacement for
        the agent's normal final output.
        """
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json,
        )

        result = _direct_register_in_jobs_json()
        prompt = result.get("prompt", "")

        assert "surface_type" not in result.get("metadata", {})
        assert result.get("enabled_toolsets") is None
        assert "heartbeat_ok" in prompt
        assert "有事" in prompt
        assert "emit_surface_event" in prompt
        assert "正常 Agent run" in prompt
        assert "正常完成工作" in prompt
        assert "直接输出给用户看的正常消息" not in prompt
        assert ("不要直接" + "输出普通消息") not in prompt
        assert "不要再输出解释性正文" not in prompt
        assert "调用后不要再输出" not in prompt
        assert "最终仍输出 `heartbeat_ok`" not in prompt
        assert "当前产品契约还没有主动 surface 协议" not in prompt
        assert "user_notify" not in json.dumps(
            result.get("metadata", {}), ensure_ascii=False
        )

    def test_legacy_entry_gets_memory_contract_patched(self, tmp_path, monkeypatch):
        """Existing on-disk entries from before the v0.2 schema bump are
        missing the `skip_memory` field and still use the old
        focus_guardian/file toolsets. On register (idempotent path,
        replace=False), we silently patch those memory-contract fields
        without clobbering user edits to user-facing fields (schedule,
        prompt). The stored model snapshot is managed and should be refreshed
        from current product config.
        """
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path / "fg"))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json, _hermes_cron_jobs_path,
            HEARTBEAT_CRON_JOB_ID,
        )
        from plugins.memory.focus_guardian.model_config import reset_cache
        reset_cache()
        path = _hermes_cron_jobs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Simulate a v0.1 on-disk entry: full schema except skip_memory absent,
        # plus a stale model snapshot from an old runtime.
        legacy = {
            "id": HEARTBEAT_CRON_JOB_ID,
            "schedule": {"kind": "cron", "expr": "*/15 * * * *", "display": "every 15m"},
            "name": "FG Heartbeat",
            "prompt": "..custom user prompt...",
            "skill": None, "skills": [], "provider": None, "base_url": None,
            "script": None, "no_agent": False, "context_from": None,
            "repeat": {"kind": "forever"},
            "state": "scheduled", "paused_at": None, "paused_reason": None,
            "created_at": "2030-01-09T03:00:00+00:00",
            "next_run_at": None, "last_run_at": None,
            "last_status": None, "last_error": None, "last_delivery_error": None,
            "deliver": "local", "origin": None, "workdir": None,
            "enabled": True, "enabled_toolsets": ["focus_guardian", "file"],
            "model": "anthropic/claude-sonnet-4-5",
            "metadata": {"fg_managed": True, "surface_type": "user_notify"},
            # NOTE: no skip_memory field — that's the v0.1 → v0.2 gap
        }
        path.write_text(
            json.dumps({"jobs": [legacy]}, indent=2), encoding="utf-8",
        )

        result = _direct_register_in_jobs_json(replace=False)
        # Migration patched skip_memory in
        assert result.get("skip_memory") is False
        assert result.get("enabled_toolsets") is None
        assert "surface_type" not in result.get("metadata", {})
        assert result.get("model") == "kimi-k2.7-code"
        # User custom prompt preserved
        assert result.get("prompt") == "..custom user prompt..."

        # Persisted to disk
        envelope = json.loads(path.read_text(encoding="utf-8"))
        on_disk = next(j for j in envelope["jobs"] if j["id"] == HEARTBEAT_CRON_JOB_ID)
        assert on_disk.get("skip_memory") is False
        assert on_disk.get("enabled_toolsets") is None
        assert "surface_type" not in on_disk.get("metadata", {})
        assert on_disk.get("model") == "kimi-k2.7-code"

    def test_existing_heartbeat_surface_type_gets_patched_without_replace(
        self, tmp_path, monkeypatch
    ):
        """Even native-toolset entries from the old contract must stop being
        classified as user-visible notification producers."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json, _hermes_cron_jobs_path,
            HEARTBEAT_CRON_JOB_ID,
        )
        path = _hermes_cron_jobs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = {
            "id": HEARTBEAT_CRON_JOB_ID,
            "schedule": {"kind": "cron", "expr": "*/15 * * * *"},
            "prompt": "..custom user prompt...",
            "enabled": True,
            "skip_memory": False,
            "enabled_toolsets": ["memory", "session_search", "file"],
            "metadata": {
                "fg_managed": True,
                "session_kind": "heartbeat",
                "surface_type": "user_notify",
                "custom_note": "preserve me",
            },
        }
        path.write_text(
            json.dumps({"jobs": [existing]}, indent=2), encoding="utf-8",
        )

        result = _direct_register_in_jobs_json(replace=False)

        assert result.get("prompt") == "..custom user prompt..."
        assert "surface_type" not in result.get("metadata", {})
        assert result.get("metadata", {}).get("custom_note") == "preserve me"

    def test_existing_heartbeat_without_surface_toolset_gets_patched(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json, _hermes_cron_jobs_path,
            HEARTBEAT_CRON_JOB_ID,
        )
        path = _hermes_cron_jobs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = {
            "id": HEARTBEAT_CRON_JOB_ID,
            "schedule": {"kind": "cron", "expr": "*/15 * * * *"},
            "prompt": "..custom user prompt...",
            "enabled": True,
            "skip_memory": False,
            "enabled_toolsets": ["memory", "session_search", "file"],
            "metadata": {
                "fg_managed": True,
                "role": "heartbeat",
                "session_kind": "heartbeat",
            },
        }
        path.write_text(
            json.dumps({"jobs": [existing]}, indent=2), encoding="utf-8",
        )

        result = _direct_register_in_jobs_json(replace=False)
        envelope = json.loads(path.read_text(encoding="utf-8"))
        on_disk = envelope["jobs"][0]

        assert result.get("prompt") == "..custom user prompt..."
        assert on_disk.get("enabled_toolsets") is None

    def test_existing_heartbeat_origin_delivery_gets_patched_to_local(
        self, tmp_path, monkeypatch
    ):
        """Managed heartbeat output is local/memory-owned.

        Older rows can keep ``deliver=origin`` from the interactive cron path.
        That produces noisy ``no delivery target resolved`` errors even when the
        heartbeat work itself succeeded. Re-registration must migrate the stale
        routing field and clear the stale delivery error.
        """
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            HEARTBEAT_CRON_JOB_ID,
            _direct_register_in_jobs_json,
            _hermes_cron_jobs_path,
        )

        path = _hermes_cron_jobs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = {
            "id": HEARTBEAT_CRON_JOB_ID,
            "schedule": {"kind": "cron", "expr": "*/15 * * * *"},
            "prompt": "..custom user prompt...",
            "enabled": True,
            "skip_memory": False,
            "deliver": "origin",
            "last_delivery_error": "no delivery target resolved for deliver=origin",
            "enabled_toolsets": ["memory", "session_search", "file_read", "surface"],
            "metadata": {
                "fg_managed": True,
                "role": "heartbeat",
                "session_kind": "heartbeat",
            },
        }
        path.write_text(
            json.dumps({"jobs": [existing]}, indent=2),
            encoding="utf-8",
        )

        result = _direct_register_in_jobs_json(replace=False)
        envelope = json.loads(path.read_text(encoding="utf-8"))
        on_disk = envelope["jobs"][0]

        assert result.get("prompt") == "..custom user prompt..."
        assert result.get("deliver") == "local"
        assert result.get("last_delivery_error") is None
        assert on_disk.get("deliver") == "local"
        assert on_disk.get("last_delivery_error") is None

    def test_existing_default_heartbeat_prompt_gets_visible_surface_contract(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _direct_register_in_jobs_json, _hermes_cron_jobs_path,
            HEARTBEAT_CRON_JOB_ID,
        )
        path = _hermes_cron_jobs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        stale_prompts = [
            (
                "**输出契约 (硬性)**:\n"
                "- 想静默 → 只能输出 `heartbeat_ok` 这 12 个字符, 一个字符前缀都不要加\n"
                "- 想让用户看到 → 输出正常消息; 任何非 `heartbeat_ok` 内容都会作为这次 heartbeat session 的结果\n"
                "- 有事 → 直接输出给用户看的正常消息, 不要带 `heartbeat_ok` 标记\n"
            ),
            (
                "**输出契约 (硬性)**:\n"
                "- 想静默 → 只能输出 `heartbeat_ok` 这 12 个字符, 一个字符前缀都不要加\n"
                "- 想让用户看到 → 必须调用 `emit_surface_event` 写入 surface_kind=`today`; 调用后"
                "不要再输出解释性正文\n"
                "- 有事 → 调用 `emit_surface_event` 写入 Today, 不要直接"
                "输出普通消息\n"
            ),
            (
                "你是 Focus Guardian heartbeat. 请按以下步骤工作:\n\n"
                "4. 按 HEARTBEAT.md 描述, 调 fg_query_* 工具看相关 memory / 屏幕状态\n"
                "5. 决定要不要打扰用户:\n"
                "   - 没事说 → 输出 'HEARTBEAT_OK' (单行)\n"
            ),
        ]

        for index, old_default_prompt in enumerate(stale_prompts):
            existing = {
                "id": HEARTBEAT_CRON_JOB_ID,
                "schedule": {"kind": "cron", "expr": "*/15 * * * *"},
                "prompt": old_default_prompt,
                "enabled": True,
                "skip_memory": False,
                "enabled_toolsets": ["memory", "session_search", "file"],
                "metadata": {
                    "fg_managed": True,
                    "role": "heartbeat",
                    "session_kind": "heartbeat",
                },
            }
            path.write_text(
                json.dumps({"jobs": [existing]}, indent=2), encoding="utf-8",
            )

            result = _direct_register_in_jobs_json(replace=False)
            envelope = json.loads(path.read_text(encoding="utf-8"))
            on_disk = envelope["jobs"][0]

            assert "emit_surface_event" in result.get("prompt", "")
            assert "memory_search / session_search" in result.get("prompt", "")
            assert "正常 Agent run" in result.get("prompt", "")
            assert "正常完成工作" in result.get("prompt", "")
            assert "直接输出给用户看的正常消息" not in result.get("prompt", "")
            assert ("不要直接" + "输出普通消息") not in result.get("prompt", "")
            assert "不要再输出解释性正文" not in result.get("prompt", "")
            assert "调用后不要再输出" not in result.get("prompt", "")
            assert "Focus Guardian heartbeat" not in result.get("prompt", "")
            assert "HEARTBEAT_OK" not in result.get("prompt", "")
            assert "fg_query_" not in result.get("prompt", "")
            assert "emit_surface_event" in on_disk.get("prompt", "")
            assert "正常 Agent run" in on_disk.get("prompt", "")
            assert on_disk.get("enabled_toolsets") is None, index


class TestHeartbeatMdMigration:
    """Heartbeat no-op migration: old [SILENT] heartbeat templates are
    re-templated to the explicit heartbeat_ok contract."""

    def test_legacy_silent_file_gets_remigrated(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            ensure_heartbeat_md, heartbeat_md_path,
        )
        # Plant a legacy HEARTBEAT.md that uses generic cron [SILENT].
        target = heartbeat_md_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        legacy_content = (
            "# Focus Guardian Heartbeat\n\n"
            "If nothing to say, output `[SILENT]`.\n"
        )
        target.write_text(legacy_content, encoding="utf-8")

        ensure_heartbeat_md()
        # Migrated content uses heartbeat_ok.
        new_content = target.read_text(encoding="utf-8")
        assert "heartbeat_ok" in new_content
        # Legacy backed up
        backup = target.with_suffix(target.suffix + ".bak")
        assert backup.exists()
        assert backup.read_text(encoding="utf-8") == legacy_content

    def test_modern_heartbeat_ok_file_left_alone(self, tmp_path, monkeypatch):
        """A user's already-modernized HEARTBEAT.md
        must NOT be re-templated even though we ship a new template; their
        custom edits stay."""
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            ensure_heartbeat_md, heartbeat_md_path,
        )
        target = heartbeat_md_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        custom = "# my custom heartbeat\nlet's go: respond `heartbeat_ok`\n"
        target.write_text(custom, encoding="utf-8")

        ensure_heartbeat_md()
        assert target.read_text(encoding="utf-8") == custom
        backup = target.with_suffix(target.suffix + ".bak")
        assert not backup.exists()

    def test_migration_is_idempotent_doesnt_clobber_backup(self, tmp_path, monkeypatch):
        """Regression: ensure_heartbeat_md must not re-fire on subsequent
        initializations.

        The trigger condition is "[SILENT] present AND heartbeat_ok absent" so
        a freshly migrated template does not re-trigger on subsequent daemon
        initializations.
        """
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
        from plugins.memory.focus_guardian.heartbeat.runner import (
            ensure_heartbeat_md, heartbeat_md_path,
        )
        target = heartbeat_md_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        legacy_content = (
            "# Focus Guardian Heartbeat\n\n"
            "If nothing to say, output `[SILENT]`.\n"
        )
        target.write_text(legacy_content, encoding="utf-8")
        backup_path = target.with_suffix(target.suffix + ".bak")

        # First call: real migration.
        ensure_heartbeat_md()
        assert backup_path.exists()
        assert backup_path.read_text(encoding="utf-8") == legacy_content
        new_content_after_first = target.read_text(encoding="utf-8")
        assert "heartbeat_ok" in new_content_after_first

        # Capture backup mtime + content. Run several more times — these
        # simulate subsequent initializations within the same daemon boot.
        backup_mtime_before = backup_path.stat().st_mtime
        backup_content_before = backup_path.read_text(encoding="utf-8")

        for _ in range(3):
            ensure_heartbeat_md()

        # Backup must NOT have been touched. Specifically:
        #   - mtime unchanged (the file was not rewritten)
        #   - content still equals the legacy text (NOT the new template)
        assert backup_path.stat().st_mtime == backup_mtime_before, (
            "Backup was rewritten on subsequent init — migration not idempotent"
        )
        assert backup_path.read_text(encoding="utf-8") == backup_content_before
        assert backup_path.read_text(encoding="utf-8") == legacy_content
        # Target should also still be the new content (not double-migrated
        # to something weird).
        assert target.read_text(encoding="utf-8") == new_content_after_first

    def test_template_uses_heartbeat_ok_token(self):
        """Sanity: bundled template uses heartbeat_ok as the no-op token."""
        from plugins.memory.focus_guardian.heartbeat.runner import (
            _bundled_template_path,
        )
        body = _bundled_template_path().read_text(encoding="utf-8")
        assert "heartbeat_ok" in body
        assert "[SILENT]" in body
        assert "有事说 -> 正常完成本次 Mira run" in body
        assert "emit_surface_event" in body
        assert "不是最终回答工具" in body
        assert ("也不要直接" + "输出普通消息") not in body
        assert "全局规则" not in body
        assert "当前没有 surface 协议" not in body
        assert "最终仍输出 `heartbeat_ok`" not in body


# ============================================================
# Daemon bootstrap integration
# ============================================================

class TestDaemonHeartbeatBootstrapIntegration:
    """Verify daemon bootstrap registers the
    fg.heartbeat cron job + bootstraps HEARTBEAT.md / task state file
    in the primary context, and skips both in cron contexts.

    Managed cron registration is an explicit runtime-bootstrap action.
    """

    def test_primary_context_creates_files_and_registers(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path / "fg"))
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

        from plugins.memory.focus_guardian.bootstrap import bootstrap_managed_runtime
        result = bootstrap_managed_runtime(agent_context="primary", platform="gateway")
        assert result["skipped"] is False
        assert result["heartbeat"]["id"] == "fg.heartbeat"

        # HEARTBEAT.md and task state created
        hb_md = tmp_path / "fg" / "HEARTBEAT.md"
        assert hb_md.exists()
        assert "heartbeat_ok" in hb_md.read_text()

        state = tmp_path / "fg" / "heartbeat_task_state.json"
        assert state.exists()

        cron_path = tmp_path / "hermes" / "cron" / "jobs.json"
        assert cron_path.exists()
        envelope = json.loads(cron_path.read_text())
        jobs = envelope.get("jobs", []) if isinstance(envelope, dict) else envelope
        assert any(j.get("id") == "fg.heartbeat" for j in jobs)

    def test_idempotent_across_inits(self, tmp_path, monkeypatch):
        """Re-initializing bootstrap doesn't duplicate the cron job."""
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path / "fg"))
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

        from plugins.memory.focus_guardian.bootstrap import bootstrap_managed_runtime
        for _ in range(3):
            bootstrap_managed_runtime(agent_context="primary", platform="gateway")

        cron_path = tmp_path / "hermes" / "cron" / "jobs.json"
        envelope = json.loads(cron_path.read_text())
        jobs = envelope.get("jobs", []) if isinstance(envelope, dict) else envelope
        fg_jobs = [j for j in jobs if j.get("id") == "fg.heartbeat"]
        assert len(fg_jobs) == 1

    def test_primary_context_disables_stale_ingest_jobs_for_disabled_connectors(
        self, tmp_path, monkeypatch,
    ):
        """Disabled connectors must not leave old memory-ingest cron rows active."""
        fg_root = tmp_path / "fg"
        hermes_home = tmp_path / "hermes"
        monkeypatch.setenv("FG_DATA_ROOT", str(fg_root))
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))

        fg_root.mkdir(parents=True)
        (fg_root / "config.json").write_text(
            json.dumps({
                "connectors": {
                    "notion": {"enabled": False},
                    "obsidian": {"enabled": False},
                },
            }),
            encoding="utf-8",
        )
        cron_path = hermes_home / "cron" / "jobs.json"
        cron_path.parent.mkdir(parents=True)
        cron_path.write_text(
            json.dumps({
                "jobs": [
                    {
                        "id": "notion_ingest_pages",
                        "enabled": True,
                        "state": "scheduled",
                        "metadata": {
                            "fg_managed": True,
                            "role": "memory_ingest",
                            "connector": "notion",
                        },
                    },
                    {
                        "id": "obsidian_ingest_vault_diff",
                        "enabled": True,
                        "state": "scheduled",
                        "metadata": {
                            "fg_managed": True,
                            "role": "memory_ingest",
                            "connector": "obsidian",
                        },
                    },
                    {
                        "id": "feishu_ingest_docs",
                        "enabled": True,
                        "state": "scheduled",
                        "metadata": {
                            "fg_managed": True,
                            "role": "memory_ingest",
                            "connector": "feishu",
                        },
                    },
                ],
            }),
            encoding="utf-8",
        )

        from plugins.memory.focus_guardian.bootstrap import bootstrap_managed_runtime
        result = bootstrap_managed_runtime(agent_context="primary", platform="gateway")

        assert result["connector_ingest_hygiene"]["disabled"] == [
            "notion_ingest_pages",
            "obsidian_ingest_vault_diff",
        ]
        envelope = json.loads(cron_path.read_text(encoding="utf-8"))
        jobs = {job["id"]: job for job in envelope["jobs"]}
        for job_id in ("notion_ingest_pages", "obsidian_ingest_vault_diff"):
            assert jobs[job_id]["enabled"] is False
            assert jobs[job_id]["state"] == "paused"
            assert jobs[job_id]["paused_reason"] == "connector_disabled"
        assert jobs["feishu_ingest_docs"]["enabled"] is True
        assert jobs["feishu_ingest_docs"]["state"] == "scheduled"

    def test_primary_context_reenables_hygiene_paused_screen_ingest_when_screen_ready(
        self, tmp_path, monkeypatch,
    ):
        """A stale hygiene pause must not permanently suppress screen summaries."""
        fg_root = tmp_path / "fg"
        hermes_home = tmp_path / "hermes"
        monkeypatch.setenv("FG_DATA_ROOT", str(fg_root))
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))

        fg_root.mkdir(parents=True)
        cron_path = hermes_home / "cron" / "jobs.json"
        cron_path.parent.mkdir(parents=True)
        cron_path.write_text(
            json.dumps({
                "jobs": [
                    {
                        "id": "screen_ingest_summary",
                        "enabled": False,
                        "state": "paused",
                        "paused_at": "2030-02-08T00:00:00+00:00",
                        "paused_reason": "connector_disabled",
                        "last_status": "skipped",
                        "last_error": None,
                        "metadata": {
                            "fg_managed": True,
                            "role": "memory_ingest",
                            "connector": "screen",
                            "disabled_by": "mira_connector_ingest_hygiene",
                            "disabled_connector": "screen",
                        },
                    },
                ],
            }),
            encoding="utf-8",
        )

        from plugins.memory.focus_guardian.bootstrap import bootstrap_managed_runtime
        result = bootstrap_managed_runtime(agent_context="primary", platform="gateway")

        assert result["connector_ingest_hygiene"]["reenabled"] == [
            "screen_ingest_summary",
        ]
        envelope = json.loads(cron_path.read_text(encoding="utf-8"))
        jobs = {job["id"]: job for job in envelope["jobs"]}
        job = jobs["screen_ingest_summary"]
        assert job["enabled"] is True
        assert job["state"] == "scheduled"
        assert job.get("paused_at") is None
        assert job.get("paused_reason") is None
        assert job["last_status"] == "pending"
        assert "disabled_by" not in job["metadata"]
        assert "disabled_connector" not in job["metadata"]

    def test_primary_context_keeps_screen_ingest_paused_when_screen_explicitly_disabled(
        self, tmp_path, monkeypatch,
    ):
        """Explicitly disabled screen connector must not be resurrected."""
        fg_root = tmp_path / "fg"
        hermes_home = tmp_path / "hermes"
        monkeypatch.setenv("FG_DATA_ROOT", str(fg_root))
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))

        fg_root.mkdir(parents=True)
        (fg_root / "config.json").write_text(
            json.dumps({"connectors": {"screen": {"enabled": False}}}),
            encoding="utf-8",
        )
        cron_path = hermes_home / "cron" / "jobs.json"
        cron_path.parent.mkdir(parents=True)
        cron_path.write_text(
            json.dumps({
                "jobs": [
                    {
                        "id": "screen_ingest_summary",
                        "enabled": False,
                        "state": "paused",
                        "paused_at": "2030-02-08T00:00:00+00:00",
                        "paused_reason": "connector_disabled",
                        "last_status": "skipped",
                        "last_error": None,
                        "metadata": {
                            "fg_managed": True,
                            "role": "memory_ingest",
                            "connector": "screen",
                            "disabled_by": "mira_connector_ingest_hygiene",
                            "disabled_connector": "screen",
                        },
                    },
                ],
            }),
            encoding="utf-8",
        )

        from plugins.memory.focus_guardian.bootstrap import bootstrap_managed_runtime
        result = bootstrap_managed_runtime(agent_context="primary", platform="gateway")

        assert result["connector_ingest_hygiene"]["reenabled"] == []
        envelope = json.loads(cron_path.read_text(encoding="utf-8"))
        jobs = {job["id"]: job for job in envelope["jobs"]}
        job = jobs["screen_ingest_summary"]
        assert job["enabled"] is False
        assert job["state"] == "paused"
        assert job["paused_reason"] == "connector_disabled"
        assert job["metadata"]["disabled_by"] == "mira_connector_ingest_hygiene"

    def test_cron_context_skips_registration(self, tmp_path, monkeypatch):
        """When a hermes cron context starts, don't recursively register
        heartbeat underneath the running scheduler."""
        monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path / "fg"))
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

        from plugins.memory.focus_guardian.bootstrap import bootstrap_managed_runtime
        result = bootstrap_managed_runtime(agent_context="cron", platform="cron")
        assert result["skipped"] is True

        # No HEARTBEAT.md (skipped because cron_skipped=True)
        assert not (tmp_path / "fg" / "HEARTBEAT.md").exists()
        cron_path = tmp_path / "hermes" / "cron" / "jobs.json"
        if cron_path.exists():
            envelope = json.loads(cron_path.read_text())
            jobs = envelope.get("jobs", []) if isinstance(envelope, dict) else envelope
            assert not any(j.get("id") == "fg.heartbeat" for j in jobs)
