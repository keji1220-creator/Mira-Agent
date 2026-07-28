"""Tests for the in-memory cooldown gate."""

from __future__ import annotations

import time

import pytest

from triggers.engine import cooldown


@pytest.fixture(autouse=True)
def _clean_state():
    """Every test starts with an empty cooldown map."""
    cooldown.reset()
    yield
    cooldown.reset()


# ---------------------------------------------------------------------------
# allow / record_fire basics
# ---------------------------------------------------------------------------


def test_new_rule_is_allowed_immediately():
    assert cooldown.allow("never_fired", 60) is True


def test_record_fire_blocks_within_cooldown(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(cooldown.time, "time", lambda: t[0])

    cooldown.record_fire("r1")
    # 5 seconds later, cooldown=60 -> still blocked.
    t[0] = 1005.0
    assert cooldown.allow("r1", 60) is False


def test_allow_reopens_after_cooldown_elapses(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(cooldown.time, "time", lambda: t[0])

    cooldown.record_fire("r1")
    t[0] = 1061.0  # 61s later, cooldown=60 -> open again
    assert cooldown.allow("r1", 60) is True


def test_zero_cooldown_always_allows(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(cooldown.time, "time", lambda: t[0])

    cooldown.record_fire("r1")
    assert cooldown.allow("r1", 0) is True
    assert cooldown.allow("r1", -5) is True  # negative also disables


def test_real_clock_cooldown_elapses():
    """Sanity check that the real `time.time()` path works end-to-end."""
    cooldown.record_fire("real_clock_rule")
    assert cooldown.allow("real_clock_rule", 1) is False
    time.sleep(1.05)
    assert cooldown.allow("real_clock_rule", 1) is True


def test_rules_isolated_from_each_other(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(cooldown.time, "time", lambda: t[0])

    cooldown.record_fire("rule_a")
    # rule_b never fired -> still allowed.
    assert cooldown.allow("rule_a", 60) is False
    assert cooldown.allow("rule_b", 60) is True


# ---------------------------------------------------------------------------
# time_until_allow
# ---------------------------------------------------------------------------


def test_time_until_allow_zero_when_never_fired():
    assert cooldown.time_until_allow("fresh_rule", 60) == 0.0


def test_time_until_allow_zero_when_cooldown_disabled(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(cooldown.time, "time", lambda: t[0])
    cooldown.record_fire("r1")
    assert cooldown.time_until_allow("r1", 0) == 0.0


def test_time_until_allow_reports_remaining(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(cooldown.time, "time", lambda: t[0])

    cooldown.record_fire("r1")
    t[0] = 1010.0  # 10s in, 60s cooldown -> 50s remaining
    assert cooldown.time_until_allow("r1", 60) == pytest.approx(50.0)


def test_time_until_allow_clamps_to_zero_after_expiry(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(cooldown.time, "time", lambda: t[0])

    cooldown.record_fire("r1")
    t[0] = 1100.0  # well past cooldown
    assert cooldown.time_until_allow("r1", 60) == 0.0


# ---------------------------------------------------------------------------
# reset / state_snapshot
# ---------------------------------------------------------------------------


def test_reset_single_rule_leaves_others(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(cooldown.time, "time", lambda: t[0])

    cooldown.record_fire("rule_a")
    cooldown.record_fire("rule_b")
    cooldown.reset("rule_a")

    assert "rule_a" not in cooldown.state_snapshot()
    assert "rule_b" in cooldown.state_snapshot()
    assert cooldown.allow("rule_a", 60) is True       # cleared
    assert cooldown.allow("rule_b", 60) is False      # still blocked


def test_reset_all_clears_everything(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(cooldown.time, "time", lambda: t[0])

    cooldown.record_fire("rule_a")
    cooldown.record_fire("rule_b")
    cooldown.reset()
    assert cooldown.state_snapshot() == {}


def test_reset_unknown_rule_is_noop():
    cooldown.reset("never_seen")  # must not raise
    assert cooldown.state_snapshot() == {}


def test_state_snapshot_is_a_copy(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(cooldown.time, "time", lambda: t[0])

    cooldown.record_fire("rule_a")
    snap = cooldown.state_snapshot()
    snap["rule_a"] = 0.0
    snap["bogus"] = 1.0
    # Internal state is untouched.
    real = cooldown.state_snapshot()
    assert real["rule_a"] == 1000.0
    assert "bogus" not in real
