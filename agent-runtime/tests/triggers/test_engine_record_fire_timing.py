"""Tests for the ``record_fire`` timing contract inside ``handle_event``.

``record_fire`` runs immediately after the cooldown gate but before both
``build_prompt`` and ``run_agent``. The invariants this file pins down:

* If cooldown blocks → record_fire is NOT called (no state mutation
  for a skipped fire — that's how subsequent calls within the same
  window stay skipped).
* If cooldown allows → record_fire is called exactly once, regardless
  of whether build_prompt or run_agent subsequently raises.
* The next event of the same shape, fired within the cooldown window,
  must produce zero AgentRunResults (not even an error one) because
  the cooldown gate intercepts before record_fire.

These tests intentionally use ``with patch(...)`` on the cooldown module
to count call invocations precisely — the engine module imports the
symbols at module-load time, so we patch the module's bound names.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from triggers.engine import handle_event
from triggers.engine import cooldown as cooldown_mod
from triggers.engine.agent_runner import AgentRunResult
from triggers.engine.rule_store import Rule


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _clean_cooldown():
    """Every test starts AND ends with an empty cooldown map."""
    cooldown_mod.reset()
    yield
    cooldown_mod.reset()


def _make_rule(
    *,
    rid: str = "rule1",
    source: str = "screen",
    when: dict | None = None,
    backend: str = "our_agent",
    cooldown_seconds: int = 60,
    prompt: str = "Do something",
) -> Rule:
    return Rule(
        id=rid,
        source=source,
        when=when or {},
        prompt=prompt,
        cooldown_seconds=cooldown_seconds,
        backend=backend,
        enabled=True,
    )


def _good_result(rule_id: str, backend: str = "our_agent") -> AgentRunResult:
    return AgentRunResult(
        rule_id=rule_id,
        backend=backend,
        session_id=f"trigger_{rule_id}_x",
        ok=True,
        final_response="done",
        error=None,
        duration_ms=1,
        total_turns=1,
    )


# ---------------------------------------------------------------------------
# Core invariants
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_record_fire_called_before_prompt_build_crash():
    """If build_prompt raises, record_fire must already have
    been called so the broken rule doesn't immediately re-fire."""
    rule = _make_rule(rid="exploder")
    event = {"source": "screen", "type": "app_activated", "payload": {}}

    # Use the real cooldown module but spy on record_fire to count calls.
    with patch(
        "triggers.engine.build_prompt",
        side_effect=ValueError("template explode"),
    ), patch(
        "triggers.engine.record_fire",
        wraps=cooldown_mod.record_fire,
    ) as spy_record:
        results = await handle_event(event, rules=[rule])

    # The failed result is surfaced.
    assert len(results) == 1
    assert results[0].ok is False
    assert "template explode" in (results[0].error or "")
    # record_fire WAS called (the key invariant of this fix).
    assert spy_record.call_count == 1
    spy_record.assert_called_once_with("exploder")
    # And state-wise: cooldown is now active for this rule.
    assert cooldown_mod.allow("exploder", 60) is False


@pytest.mark.asyncio
async def test_record_fire_called_even_when_agent_raises():
    """run_agent raising must NOT block the cooldown — a broken agent
    backend gets the same treatment as a broken template."""
    rule = _make_rule(rid="agent_crash")
    event = {"source": "screen", "type": "app_activated", "payload": {}}

    with patch(
        "triggers.engine.run_agent",
        new=AsyncMock(side_effect=RuntimeError("agent boom")),
    ), patch(
        "triggers.engine.record_fire",
        wraps=cooldown_mod.record_fire,
    ) as spy_record:
        results = await handle_event(event, rules=[rule])

    assert len(results) == 1
    assert results[0].ok is False
    assert "agent boom" in (results[0].error or "")
    assert spy_record.call_count == 1
    assert cooldown_mod.allow("agent_crash", 60) is False


@pytest.mark.asyncio
async def test_record_fire_NOT_called_when_cooldown_blocks():
    """Pre-existing cooldown → cooldown_allow returns False → we must
    short-circuit BEFORE record_fire (otherwise the cooldown clock
    resets on every blocked event, which would never let the rule fire)."""
    rule = _make_rule(rid="cooled", cooldown_seconds=60)
    event = {"source": "screen", "type": "app_activated", "payload": {}}

    # Pre-record a fire so the rule is in cooldown.
    cooldown_mod.record_fire("cooled")
    initial_state = dict(cooldown_mod.state_snapshot())
    assert "cooled" in initial_state

    with patch(
        "triggers.engine.run_agent",
        new=AsyncMock(return_value=_good_result("cooled")),
    ) as mock_run, patch(
        "triggers.engine.record_fire",
        wraps=cooldown_mod.record_fire,
    ) as spy_record:
        results = await handle_event(event, rules=[rule])

    # Nothing fired this round.
    assert results == []
    assert mock_run.await_count == 0
    # And critically: record_fire was NOT called (would have reset the clock).
    assert spy_record.call_count == 0
    # The stored timestamp is unchanged.
    assert cooldown_mod.state_snapshot() == initial_state


@pytest.mark.asyncio
async def test_subsequent_event_during_cooldown_returns_no_results():
    """End-to-end shape: fire once (success), then fire same event again
    inside the cooldown window. Round 2 must return zero results — NOT
    a result with an error — because cooldown intercepts at the gate."""
    rule = _make_rule(rid="rapid", cooldown_seconds=300)
    event = {"source": "screen", "type": "app_activated", "payload": {}}

    call_counter = {"n": 0}

    async def fake_run(*args, **kwargs):
        call_counter["n"] += 1
        return _good_result("rapid")

    with patch("triggers.engine.run_agent", new=fake_run):
        first = await handle_event(event, rules=[rule])
        second = await handle_event(event, rules=[rule])
        third = await handle_event(event, rules=[rule])

    assert len(first) == 1 and first[0].ok is True
    # The cooldown gate must yield empty lists, NOT failed AgentRunResults.
    assert second == []
    assert third == []
    # Agent was only invoked for the first fire.
    assert call_counter["n"] == 1


# ---------------------------------------------------------------------------
# Broken rule does not log-storm
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_broken_rule_does_not_log_storm():
    """A rule whose build_prompt always crashes, hit by N back-to-back
    events of the matching shape, must only fire-and-fail ONCE per
    cooldown window — the second + third hits hit the cooldown gate
    and return empty (no result, no run_agent attempt)."""
    rule = _make_rule(rid="permabad", cooldown_seconds=300)
    event = {"source": "screen", "type": "app_activated", "payload": {}}

    with patch(
        "triggers.engine.build_prompt",
        side_effect=ValueError("forever broken"),
    ), patch(
        "triggers.engine.run_agent",
        new=AsyncMock(return_value=_good_result("permabad")),
    ) as mock_run:
        r1 = await handle_event(event, rules=[rule])
        r2 = await handle_event(event, rules=[rule])
        r3 = await handle_event(event, rules=[rule])

    # First call: one failed result (build_prompt crashed).
    assert len(r1) == 1
    assert r1[0].ok is False
    # Subsequent calls in the cooldown window: zero results, no agent runs.
    assert r2 == []
    assert r3 == []
    assert mock_run.await_count == 0


# ---------------------------------------------------------------------------
# Multi-rule: one bad, one good — cooldown is per-rule
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_per_rule_cooldown_isolation_when_one_rule_crashes():
    """Two matched rules. The first rule's build_prompt crashes (records
    its OWN cooldown); the second rule succeeds (records its OWN
    cooldown). They must not contaminate each other."""
    bad_rule = _make_rule(rid="bad", cooldown_seconds=60)
    good_rule = _make_rule(rid="good", cooldown_seconds=60)
    event = {"source": "screen", "type": "app_activated", "payload": {}}

    # Patch build_prompt to fail only for the "bad" rule.
    def selective_build(ev, r):
        if r.id == "bad":
            raise ValueError("only bad rule explodes")
        from triggers.engine.prompt_build import build as real_build
        return real_build(ev, r)

    with patch(
        "triggers.engine.build_prompt",
        side_effect=selective_build,
    ), patch(
        "triggers.engine.run_agent",
        new=AsyncMock(return_value=_good_result("good")),
    ) as mock_run:
        results = await handle_event(event, rules=[bad_rule, good_rule])

    assert len(results) == 2
    # bad rule: failed result
    assert results[0].rule_id == "bad" and results[0].ok is False
    # good rule: success
    assert results[1].rule_id == "good" and results[1].ok is True
    # Both ran their cooldown (one via failure path, one via success).
    assert cooldown_mod.allow("bad", 60) is False
    assert cooldown_mod.allow("good", 60) is False
    # Only the good rule reached run_agent.
    assert mock_run.await_count == 1


if __name__ == "__main__":  # pragma: no cover - convenience
    pytest.main([__file__, "-v"])
