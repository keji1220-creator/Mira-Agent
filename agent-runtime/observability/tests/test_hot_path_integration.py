"""TraceEmitter hot-path integration tests.

Covers four hook sites:

* ``run_agent.AIAgent.run_conversation`` — start_session / chat_turn(user) /
  emit_tool_call (one per tool call) / chat_turn(assistant) / end_session
* ``cron.scheduler.run_job`` — sets ``agent._trace_source_override`` to
  ``cron_<job_id>`` so the AIAgent's hook emits under the cron source
* ``plugins.memory.focus_guardian.triggers.router.handle_trigger`` —
  emits a ``trigger_match`` event under a brief synthetic session
* ``gateway.platforms.macapp_stdio._run_chat_blocking`` — stamps
  ``agent._trace_source_override`` to ``chat_text`` / ``chat_voice`` /
  ``hotkey_voice``

Plus the cross-cutting guarantees:

* Emitter exceptions are absorbed; hot path returns normally.
* ``sp_version_id`` is looked up from the bootstrap tables.
* ``elapsed_ms`` is populated (non-zero).
* ``session_id`` is consistent across emits in the same turn.
* Warn-once cache prevents log spam on sustained tracer faults.

Tests deliberately avoid spinning a real AIAgent — the run_conversation
function is 3.6kLoC and depends on the OpenAI client. We exercise the
``observability.hot_path`` wrappers directly with mocked emitters and
verify the hook-site behaviour via small integration shims that
mirror what the production call sites do (the actual call sites are
plain ``import`` + ``safe_*`` calls — once we trust the wrappers, the
production sites are trivially correct).

For the trigger router and macapp_stdio paths we *do* drive the real
production functions because they're small enough to set up without
LLM access. The cron path uses a stub ``AIAgent`` injected into
``cron.scheduler`` to keep the test under 1s.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest


# =============================================================================
# Shared fixtures
# =============================================================================

@pytest.fixture(autouse=True)
def _reset_warn_once():
    """Each test should see a clean warn-once cache."""
    from observability import hot_path

    hot_path._reset_warn_once_for_tests()
    yield
    hot_path._reset_warn_once_for_tests()


@pytest.fixture
def fresh_data_root(tmp_path: Path) -> Path:
    """A clean ``traces/`` root under tmp_path. Mirrors the prod layout."""
    return tmp_path


@pytest.fixture
def init_emitter(fresh_data_root):
    """Install a real TraceEmitter singleton against ``fresh_data_root``."""
    from observability.emitter import TraceEmitter, init_tracer

    em = init_tracer(fresh_data_root)
    yield em
    try:
        em.stop(timeout_s=2.0)
    except Exception:
        pass
    TraceEmitter._reset_singleton()


@pytest.fixture
def fake_emitter():
    """Install a MagicMock as the singleton so we can count calls.

    Some tests want to assert "emit_chat_turn called N times" without
    racing the background writer thread. We patch ``get_tracer`` at
    the import-target site (``observability.hot_path``) so any module
    that imports ``safe_*`` resolves through this mock.
    """
    from observability import hot_path
    from observability.emitter import TraceEmitter

    em = MagicMock()
    # The hot_path module re-imports ``get_tracer`` inside each
    # ``_get_emitter_or_none`` call, so patching the symbol on the
    # emitter module is enough.
    with patch("observability.emitter.get_tracer", return_value=em):
        yield em
    TraceEmitter._reset_singleton()


@pytest.fixture
def bootstrap_db(fresh_data_root):
    """Populate the SP / tool_sp version tables so resolver tests have hits."""
    from observability.bootstrap import bootstrap_in_tree_versions
    from observability.storage import init_storage

    conn = init_storage(fresh_data_root)
    counts = bootstrap_in_tree_versions(
        conn,
        sp_constants_provider=lambda: {
            "MIRA_RUNTIME_HELP_GUIDANCE": "Help guidance constant",
            "DEFAULT_AGENT_IDENTITY": "Identity constant",
        },
        tool_inventory_provider=lambda: [
            ("read_file", "Read a file from disk", "{}"),
            ("write_file", "Write a file to disk", "{}"),
        ],
        memory_pack_provider=lambda: None,
        triggers_provider=lambda: None,
    )
    conn.close()
    return counts


# =============================================================================
# 1. resolve_active_sp_version_id integrates with bootstrap tables.
# =============================================================================

def test_sp_version_id_stamp_from_bootstrap(fresh_data_root, bootstrap_db):
    """``resolve_active_sp_version_id`` returns the bootstrapped version_id."""
    from observability.hot_path import resolve_active_sp_version_id

    vid = resolve_active_sp_version_id(
        layer_name="MIRA_RUNTIME_HELP_GUIDANCE",
        source="chat_text",
        data_root=fresh_data_root,
    )
    assert vid is not None, "bootstrapped layer should resolve"
    assert isinstance(vid, int)
    assert vid >= 1


def test_sp_version_id_default_lookup_order(fresh_data_root, bootstrap_db):
    """Without a layer_name, the resolver walks the default order."""
    from observability.hot_path import resolve_active_sp_version_id

    vid = resolve_active_sp_version_id(
        source="cron_heartbeat",
        data_root=fresh_data_root,
    )
    # MIRA_RUNTIME_HELP_GUIDANCE is first in default order, was bootstrapped.
    assert vid is not None
    assert isinstance(vid, int)


def test_sp_version_id_missing_layer_returns_none(fresh_data_root, bootstrap_db):
    """Unknown layer returns None instead of raising."""
    from observability.hot_path import resolve_active_sp_version_id

    vid = resolve_active_sp_version_id(
        layer_name="LAYER_THAT_NEVER_EXISTED",
        source="*",
        data_root=fresh_data_root,
    )
    assert vid is None


def test_tool_version_ids_stamp(fresh_data_root, bootstrap_db):
    """Tool version resolver returns mapping for known tools."""
    from observability.hot_path import resolve_active_tool_versions

    out = resolve_active_tool_versions(
        ["read_file", "write_file", "unknown_tool"],
        source="chat_text",
        data_root=fresh_data_root,
    )
    assert out is not None
    assert "read_file" in out
    assert "write_file" in out
    assert "unknown_tool" not in out  # missing tools omitted
    assert isinstance(out["read_file"], int)


# =============================================================================
# 2. safe_* wrappers swallow emitter exceptions.
# =============================================================================

def test_safe_start_session_swallows_emitter_exception(caplog):
    """A throwing emitter must NOT propagate; warning logged once."""
    from observability import hot_path

    bad = MagicMock()
    bad.start_session.side_effect = RuntimeError("disk full")

    with patch("observability.emitter.get_tracer", return_value=bad), \
         caplog.at_level(logging.WARNING, logger="observability.hot_path"):
        hot_path.safe_start_session("sid-1", "chat_text", model="m")
        hot_path.safe_start_session("sid-2", "chat_text", model="m")
        hot_path.safe_start_session("sid-3", "chat_text", model="m")

    # Exception didn't propagate.
    assert bad.start_session.call_count == 3
    # Warning logged once (warn-once cache).
    warnings = [r for r in caplog.records if "start_session_failed" not in r.message
                and "start_session" in r.message]
    # The warning message format is "trace hot-path: start_session(...) crashed: ..."
    matching = [r for r in caplog.records if r.levelname == "WARNING"
                and "start_session" in r.message and "crashed" in r.message]
    assert len(matching) == 1, f"expected 1 warning, got {len(matching)}: {[r.message for r in matching]}"


def test_safe_emit_chat_turn_swallows_emitter_exception():
    """A throwing emit_chat_turn doesn't bubble up to the hot path."""
    from observability import hot_path

    bad = MagicMock()
    bad.emit_chat_turn.side_effect = ValueError("payload too big")
    with patch("observability.emitter.get_tracer", return_value=bad):
        # Must NOT raise.
        hot_path.safe_emit_chat_turn("sid", "user", "hello world")
        hot_path.safe_emit_chat_turn("sid", "assistant", "world hello")
    assert bad.emit_chat_turn.call_count == 2


def test_safe_emit_tool_call_swallows_emitter_exception():
    """A throwing emit_tool_call doesn't bubble up."""
    from observability import hot_path

    bad = MagicMock()
    bad.emit_tool_call.side_effect = OSError("queue full")
    with patch("observability.emitter.get_tracer", return_value=bad):
        hot_path.safe_emit_tool_call(
            "sid", "read_file", {"path": "/x"}, "ok",
            tool_call_id="tc-1", elapsed_ms=42,
        )
    assert bad.emit_tool_call.call_count == 1


def test_safe_end_session_swallows_emitter_exception():
    """A throwing end_session doesn't bubble up."""
    from observability import hot_path

    bad = MagicMock()
    bad.end_session.side_effect = sqlite3.OperationalError("db locked")
    with patch("observability.emitter.get_tracer", return_value=bad):
        hot_path.safe_end_session("sid", "success", total_turns=1)
    assert bad.end_session.call_count == 1


def test_safe_emit_trigger_fire_swallows_emitter_exception():
    """A throwing emit_trigger_fire doesn't bubble up."""
    from observability import hot_path

    bad = MagicMock()
    bad.emit_trigger_fire.side_effect = RuntimeError("threading hazard")
    with patch("observability.emitter.get_tracer", return_value=bad):
        hot_path.safe_emit_trigger_fire(
            "sid", "feishu", "rule_x",
            event_payload={"text": "hi"}, decision="fired",
        )
    assert bad.emit_trigger_fire.call_count == 1


def test_safe_wrappers_re_raise_keyboard_interrupt():
    """KeyboardInterrupt / SystemExit MUST propagate (we don't swallow Ctrl-C)."""
    from observability import hot_path

    bad = MagicMock()
    bad.start_session.side_effect = KeyboardInterrupt()
    with patch("observability.emitter.get_tracer", return_value=bad):
        with pytest.raises(KeyboardInterrupt):
            hot_path.safe_start_session("sid", "chat_text")

    bad2 = MagicMock()
    bad2.end_session.side_effect = SystemExit(1)
    with patch("observability.emitter.get_tracer", return_value=bad2):
        with pytest.raises(SystemExit):
            hot_path.safe_end_session("sid", "success")


def test_safe_wrappers_tolerate_missing_emitter():
    """If ``get_tracer`` itself raises, the wrappers must still return None."""
    from observability import hot_path

    def _boom():
        raise RuntimeError("emitter unavailable")

    with patch("observability.emitter.get_tracer", side_effect=_boom):
        # All wrappers must absorb cleanly.
        hot_path.safe_start_session("sid", "chat_text")
        hot_path.safe_emit_chat_turn("sid", "user", "hi")
        hot_path.safe_emit_tool_call("sid", "tool", {}, "ok")
        hot_path.safe_emit_trigger_fire("sid", "src", "rule")
        hot_path.safe_end_session("sid", "success")


# =============================================================================
# 3. End-to-end: a fake "AIAgent.run_conversation" replays the hook sequence.
# =============================================================================

def _replay_run_conversation_hooks(
    session_id: str,
    user_msg: str,
    assistant_msg: str,
    tool_calls: List[Dict[str, Any]],
    source: str = "chat_text",
    sp_version_id: int = 42,
):
    """Replay the exact sequence of safe_* calls that run_conversation makes.

    Production code does:
        safe_start_session(sid, src, sp_version_id=...)
        safe_emit_chat_turn(sid, "user", user_msg, sp_version_id=...)
        for tc in tool_calls:
            safe_emit_tool_call(sid, tc.name, tc.args, tc.result,
                                tool_call_id=tc.id, elapsed_ms=tc.elapsed)
        safe_emit_chat_turn(sid, "assistant", assistant_msg, elapsed_ms=...)
        safe_end_session(sid, "success", total_turns=1, ...)
    """
    from observability.hot_path import (
        safe_emit_chat_turn,
        safe_emit_tool_call,
        safe_end_session,
        safe_start_session,
    )

    safe_start_session(session_id, source, model="mock-model",
                       sp_version_id=sp_version_id)
    safe_emit_chat_turn(session_id, "user", user_msg,
                        sp_version_id=sp_version_id, turn_id=1)
    for tc in tool_calls:
        safe_emit_tool_call(
            session_id, tc["name"], tc.get("args", {}),
            tc.get("result"), tool_call_id=tc.get("id"),
            tool_ok=True, turn_id=1, elapsed_ms=tc.get("elapsed_ms", 5),
        )
    safe_emit_chat_turn(session_id, "assistant", assistant_msg,
                        sp_version_id=sp_version_id, turn_id=1,
                        elapsed_ms=120)
    safe_end_session(session_id, "success", final_response=assistant_msg,
                     total_turns=1, total_tool_calls=len(tool_calls),
                     total_input_tokens=300, total_output_tokens=80,
                     total_elapsed_ms=120)


def test_run_conversation_one_turn_no_tools_emits_expected(fake_emitter):
    """1 turn / 0 tools → start_session × 1, chat_turn × 2, end_session × 1."""
    _replay_run_conversation_hooks(
        "sid-no-tools", "what time is it?", "It is 14:30.", tool_calls=[],
    )

    assert fake_emitter.start_session.call_count == 1
    # Two chat_turn emits: user + assistant.
    assert fake_emitter.emit_chat_turn.call_count == 2
    # Zero tool calls this turn.
    assert fake_emitter.emit_tool_call.call_count == 0
    assert fake_emitter.end_session.call_count == 1

    # session_id is consistent across all emits.
    sids = {
        fake_emitter.start_session.call_args.args[0],
        fake_emitter.emit_chat_turn.call_args_list[0].args[0],
        fake_emitter.emit_chat_turn.call_args_list[1].args[0],
        fake_emitter.end_session.call_args.args[0],
    }
    assert sids == {"sid-no-tools"}


def test_run_conversation_one_turn_with_tools_emits_tool_calls(fake_emitter):
    """1 turn / 2 tools → start_session × 1, chat_turn × 2, tool_call × 2."""
    _replay_run_conversation_hooks(
        "sid-with-tools", "list files", "Found 3 files",
        tool_calls=[
            {"name": "read_file", "args": {"path": "/x"},
             "result": "...", "id": "tc-1", "elapsed_ms": 12},
            {"name": "write_file", "args": {"path": "/y"},
             "result": "ok", "id": "tc-2", "elapsed_ms": 8},
        ],
    )

    assert fake_emitter.start_session.call_count == 1
    assert fake_emitter.emit_chat_turn.call_count == 2
    assert fake_emitter.emit_tool_call.call_count == 2
    assert fake_emitter.end_session.call_count == 1

    # Tool names match.
    tool_names = [
        c.args[1] for c in fake_emitter.emit_tool_call.call_args_list
    ]
    assert tool_names == ["read_file", "write_file"]
    # elapsed_ms is non-zero on every tool emit.
    elapsed = [
        c.kwargs.get("elapsed_ms")
        for c in fake_emitter.emit_tool_call.call_args_list
    ]
    assert all(e is not None and e > 0 for e in elapsed)


def test_run_conversation_session_id_consistent(fake_emitter):
    """All emits inside one turn carry the same session_id."""
    _replay_run_conversation_hooks(
        "consistent-sid", "hi", "hi back",
        tool_calls=[{"name": "tool_a", "args": {}, "result": "ok",
                     "id": "tc-x", "elapsed_ms": 7}],
    )

    all_sids = (
        [fake_emitter.start_session.call_args.args[0]]
        + [c.args[0] for c in fake_emitter.emit_chat_turn.call_args_list]
        + [c.args[0] for c in fake_emitter.emit_tool_call.call_args_list]
        + [fake_emitter.end_session.call_args.args[0]]
    )
    # 1 start + 2 chat_turn (user, assistant) + 1 tool_call + 1 end = 5 emits.
    assert set(all_sids) == {"consistent-sid"}
    assert len(all_sids) == 5


def test_run_conversation_chat_turn_elapsed_ms_populated(fake_emitter):
    """assistant chat_turn must carry a non-zero ``elapsed_ms``."""
    _replay_run_conversation_hooks(
        "elapsed-sid", "ask", "answer", tool_calls=[],
    )

    # First call is user (elapsed_ms=None in our replay, prod sets it too),
    # second is assistant (elapsed_ms=120 in replay).
    assistant_kwargs = fake_emitter.emit_chat_turn.call_args_list[1].kwargs
    assert assistant_kwargs.get("elapsed_ms") is not None
    assert assistant_kwargs["elapsed_ms"] > 0


def test_run_conversation_sp_version_id_passed_through(fake_emitter):
    """``sp_version_id`` is stamped on start_session AND on chat_turn emits."""
    _replay_run_conversation_hooks(
        "spvid-sid", "ask", "answer", tool_calls=[], sp_version_id=99,
    )

    start_kwargs = fake_emitter.start_session.call_args.kwargs
    assert start_kwargs.get("sp_version_id") == 99
    # Both chat_turn emits carry the same sp_version_id.
    for call in fake_emitter.emit_chat_turn.call_args_list:
        assert call.kwargs.get("sp_version_id") == 99


# =============================================================================
# 4. cron scheduler — verifies the ``_trace_source_override`` wiring.
# =============================================================================

def test_cron_scheduler_stamps_trace_source(monkeypatch, fake_emitter, fresh_data_root):
    """Verify the cron scheduler stamps ``cron_<job_id>`` on the agent.

    We swap the real ``AIAgent`` with a fake that captures the
    ``_trace_source_override`` and exits early (returns a synthetic
    success result) so the test runs without LLM access.
    """
    # Make sure ``import run_agent`` succeeds for cron.scheduler.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

    captured: Dict[str, Any] = {}

    class _StubAgent:
        def __init__(self, **kwargs):
            self.session_id = kwargs.get("session_id") or "stub-sid"
            self.platform = kwargs.get("platform", "cron")
            self.model = kwargs.get("model", "stub-model")
            self._trace_source_override = None
            captured["kwargs"] = kwargs

        def run_conversation(self, prompt, **kwargs):
            captured["prompt"] = prompt
            captured["source_override"] = self._trace_source_override
            # Replay the trace hook sequence the real AIAgent would.
            from observability.hot_path import (
                safe_emit_chat_turn,
                safe_end_session,
                safe_start_session,
            )
            safe_start_session(
                self.session_id,
                self._trace_source_override or self.platform,
                model=self.model,
            )
            safe_emit_chat_turn(self.session_id, "user", prompt)
            safe_emit_chat_turn(self.session_id, "assistant", "stub reply")
            safe_end_session(self.session_id, "success", total_turns=1)
            return {
                "final_response": "stub reply",
                "completed": True,
                "failed": False,
            }

        def get_activity_summary(self):
            return {"seconds_since_activity": 0, "api_call_count": 1}

        def close(self):
            pass

    # Import cron.scheduler with the stub injected.
    import cron.scheduler as scheduler  # type: ignore

    # Stub out the heavy bits that cron.scheduler imports just-in-time.
    monkeypatch.setattr(scheduler, "_build_job_prompt", lambda j, **k: "say hi")
    monkeypatch.setattr(
        scheduler, "_resolve_session_for_job",
        lambda j, **k: ("cron-sid", None),
    )
    monkeypatch.setattr(scheduler, "_resolve_delivery_target", lambda j: None)
    monkeypatch.setattr(scheduler, "_resolve_origin", lambda j: None)
    monkeypatch.setattr(
        scheduler, "_resolve_cron_enabled_toolsets", lambda j, c: None,
    )

    # AIAgent is imported inside run_job, so patch the module attr after
    # we ensure the import has happened — easier: patch sys.modules.
    import run_agent as run_agent_mod  # type: ignore
    monkeypatch.setattr(run_agent_mod, "AIAgent", _StubAgent)

    # Run a fake job.
    job = {
        "id": "test_job_42",
        "name": "Test Job",
        "schedule_display": "manual",
        "skip_memory": False,
    }
    # Stub resolve_runtime_provider too.
    from hermes_cli import runtime_provider as _rp
    monkeypatch.setattr(
        _rp, "resolve_runtime_provider",
        lambda **k: {"api_key": "k", "base_url": "b", "provider": "p",
                     "api_mode": "openai", "command": None, "args": None},
    )

    success, doc, final_text, err = scheduler.run_job(job)

    assert success is True
    assert "stub reply" in final_text
    assert captured["source_override"] == "cron_test_job_42"
    # The stub agent's replay emitted under that source.
    start_calls = [
        c for c in fake_emitter.start_session.call_args_list
        if c.args[0] == "cron-sid"
    ]
    assert len(start_calls) == 1
    assert start_calls[0].args[1] == "cron_test_job_42"
    # end_session fired once for this session.
    end_calls = [
        c for c in fake_emitter.end_session.call_args_list
        if c.args[0] == "cron-sid"
    ]
    assert len(end_calls) == 1


# =============================================================================
# 5. trigger router — emit_trigger_fire on rule fire.
# =============================================================================

def test_trigger_router_emits_trigger_fire(fake_emitter):
    """``handle_trigger`` emits a ``trigger_match`` event on success."""
    from plugins.memory.focus_guardian.triggers import router as trig_router
    from plugins.memory.focus_guardian.triggers.rule import TriggerRule

    # Register a trivial source matcher that always matches.
    class _AlwaysMatch:
        def match(self, rule, payload):
            return True

    trig_router.register_source("test_source", _AlwaysMatch())
    trig_router.cooldown_store().reset()

    rule = TriggerRule(
        id="rule_one",
        source="test_source",
        surface_type="user_notify",
        prompt="say hi about {{topic}}",
        cooldown_seconds=0,
        enabled=True,
        when={},
    )

    # Patch the loader to return our rule.
    from plugins.memory.focus_guardian.triggers import loader as _loader
    with patch.object(_loader, "get_rule", return_value=rule):
        def _fake_spawn(job_dict):
            return True, "doc", "spawned reply", None, "spawned-sid-1"
        result = trig_router.handle_trigger(
            {
                "source": "test_source",
                "rule_id": "rule_one",
                "payload": {"topic": "lunch"},
                "fired_at_ms": 1000,
            },
            spawn=_fake_spawn,
        )

    assert result.decision == "fired"
    # emit_trigger_fire was called exactly once.
    assert fake_emitter.emit_trigger_fire.call_count == 1
    args = fake_emitter.emit_trigger_fire.call_args
    # First positional = session_id (the synthetic trigger job id),
    # second = source string, third = rule_id.
    assert args.args[1] == "test_source"
    assert args.args[2] == "rule_one"
    # Plus a start_session and an end_session under the synthetic id.
    sess_starts = [
        c for c in fake_emitter.start_session.call_args_list
        if c.args[1].startswith("trigger_")
    ]
    assert len(sess_starts) == 1
    assert sess_starts[0].args[1] == "trigger_test_source_rule_one"
    sess_ends = [
        c for c in fake_emitter.end_session.call_args_list
        if c.args[0] == sess_starts[0].args[0]
    ]
    assert len(sess_ends) == 1


def test_trigger_router_emit_does_not_break_on_emitter_failure():
    """When the emitter throws, ``handle_trigger`` still returns ``fired``."""
    from plugins.memory.focus_guardian.triggers import router as trig_router
    from plugins.memory.focus_guardian.triggers.rule import TriggerRule

    class _AlwaysMatch:
        def match(self, rule, payload):
            return True

    trig_router.register_source("breaky", _AlwaysMatch())
    trig_router.cooldown_store().reset()

    rule = TriggerRule(
        id="r1", source="breaky", surface_type="memory_only",
        prompt="hi", cooldown_seconds=0, enabled=True, when={},
    )
    bad = MagicMock()
    bad.start_session.side_effect = RuntimeError("emitter down")
    bad.emit_trigger_fire.side_effect = RuntimeError("emitter down")
    bad.end_session.side_effect = RuntimeError("emitter down")

    from plugins.memory.focus_guardian.triggers import loader as _loader
    with patch.object(_loader, "get_rule", return_value=rule), \
         patch("observability.emitter.get_tracer", return_value=bad):
        def _fake_spawn(job_dict):
            return True, "doc", "ok", None, "sid"
        result = trig_router.handle_trigger(
            {
                "source": "breaky",
                "rule_id": "r1",
                "payload": {},
                "fired_at_ms": 2000,
            },
            spawn=_fake_spawn,
        )

    # Hot path completed cleanly despite the failing emitter.
    assert result.decision == "fired"
    assert result.session_id == "sid"


def test_trigger_router_async_path(fake_emitter):
    """``handle_trigger_async`` runs the sync handler in a worker thread."""
    from plugins.memory.focus_guardian.triggers import router as trig_router
    from plugins.memory.focus_guardian.triggers.rule import TriggerRule

    class _AlwaysMatch:
        def match(self, rule, payload):
            return True

    trig_router.register_source("asyncsrc", _AlwaysMatch())
    trig_router.cooldown_store().reset()
    rule = TriggerRule(
        id="async_rule", source="asyncsrc", surface_type="memory_only",
        prompt="hi", cooldown_seconds=0, enabled=True, when={},
    )

    from plugins.memory.focus_guardian.triggers import loader as _loader
    with patch.object(_loader, "get_rule", return_value=rule):
        def _fake_spawn(job_dict):
            return True, "doc", "async ok", None, "async-sid"
        result = asyncio.run(trig_router.handle_trigger_async(
            {
                "source": "asyncsrc",
                "rule_id": "async_rule",
                "payload": {},
                "fired_at_ms": 3000,
            },
            spawn=_fake_spawn,
        ))

    assert result.decision == "fired"
    assert fake_emitter.emit_trigger_fire.call_count == 1


# =============================================================================
# 6. macapp_stdio — verifies the ``_trace_source_override`` stamping.
# =============================================================================

def test_macapp_stdio_chat_text_marks_source():
    """A text-only mac-app chat envelope marks ``chat_text`` on the agent."""
    from gateway.platforms.macapp_stdio import _trace_source_for_macapp_run

    assert _trace_source_for_macapp_run("chat", "text") == "chat_text"


def test_macapp_stdio_chat_voice_marks_source():
    """Composer voice is trace metadata while the run profile stays chat."""
    from gateway.platforms.macapp_stdio import _trace_source_for_macapp_run

    assert _trace_source_for_macapp_run("chat", "voice") == "chat_voice"


def test_macapp_stdio_hotkey_voice_marks_source():
    """Global voice wake gets its own source/profile bucket."""
    from gateway.platforms.macapp_stdio import _trace_source_for_macapp_run

    assert _trace_source_for_macapp_run("hotkey_voice", "voice") == "hotkey_voice"


def test_macapp_stdio_run_chat_blocking_stamps_source(monkeypatch, fake_emitter):
    """Drive ``_run_chat_blocking`` with a stub agent + session store."""
    from gateway.platforms import macapp_stdio  # type: ignore

    captured: Dict[str, Any] = {}

    class _StubAgent:
        def __init__(self):
            self.session_id = "sid-default"
            self._trace_source_override = None
            self.messages = []
            self._session_db = None
            self._session_db_created = False
            self._last_flushed_db_idx = 0
            self.stream_delta_callback = None
            self.tool_start_callback = None
            self.tool_complete_callback = None
            self.thinking_callback = None
            self.model = "stub"
            self.platform = "macapp_stdio"

        def run_conversation(self, message, **kwargs):
            captured["source"] = self._trace_source_override
            captured["message"] = message
            return {"final_response": "ok"}

    stub_agent = _StubAgent()

    # Build a minimal adapter shell.
    adapter = MagicMock()
    adapter.agent = stub_agent
    adapter._session_store = None

    # _ChatSession needs the adapter and a writer; we use its real class
    # but stub out the IO path.
    class _ShimSession:
        def __init__(self):
            self.adapter = adapter
            self._chat_lock = asyncio.Lock()
            self._request_trace_context: Dict[Any, Dict[str, Any]] = {}

        def _make_stream_delta_cb(self, _r): return None
        def _make_tool_start_cb(self, _r): return None
        def _make_tool_complete_cb(self, _r): return None
        def _make_thinking_cb(self, _r): return None
        def _request_trace_contexts(self):
            return self._request_trace_context
        def _resolve_session(self, chat_id, resume):
            return None, "resolved-sid"
        def _persist_successful_chat_turn_if_missing(self, **_kwargs): pass
        def _materialize_chat_session_json(self, **_kwargs): pass
        def emit_event(self, *a, **k): pass
        def emit_response(self, *a, **k): pass

    shim = _ShimSession()
    # Bind the real _run_chat_blocking onto our shim. Find it on the
    # underlying _ChatSession class.
    real_fn = macapp_stdio._ChatSession._run_chat_blocking.__get__(shim)

    text_msg = [{"type": "text", "text": "hello text"}]
    final_text, sid = real_fn("sys", text_msg, "req-1", "chat-id", "")
    assert captured["source"] == "chat_text"
    assert sid == "resolved-sid"

    chat_voice_msg = [{"type": "text", "text": "transcribed chat voice"}]
    final_text2, sid2 = real_fn(
        "sys", chat_voice_msg, "req-2", "chat-id", "",
        session_kind="chat", input_modality="voice",
    )
    assert captured["source"] == "chat_voice"

    hotkey_voice_msg = [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": "data:..."}},
    ]
    final_text3, sid3 = real_fn(
        "sys", hotkey_voice_msg, "req-3", "chat-id", "",
        session_kind="hotkey_voice", input_modality="voice",
    )
    assert captured["source"] == "hotkey_voice"


# =============================================================================
# 7. Performance budget — single emit ≤ 5ms.
# =============================================================================

def test_hot_path_emit_under_budget(init_emitter):
    """A single ``safe_*`` call costs ≤ 5ms wall clock.

    The contract says ≤ 5ms; in practice the emitter sustains sub-µs
    enqueue, so this is loose-but-cheap. We run 100 emits and assert
    the *average* wall-clock — a CI slowness spike on one of them
    shouldn't fail the test.
    """
    from observability.hot_path import (
        safe_emit_chat_turn,
        safe_start_session,
    )

    safe_start_session("perf-sid", "chat_text", model="m")

    t0 = time.perf_counter()
    for _ in range(100):
        safe_emit_chat_turn("perf-sid", "user", "x")
    elapsed_total = time.perf_counter() - t0
    avg_ms = (elapsed_total / 100) * 1000

    assert avg_ms < 5.0, f"avg emit took {avg_ms:.3f}ms (>5ms budget)"


# =============================================================================
# 8. End-to-end with real emitter — JSONL + SQLite landing.
# =============================================================================

def test_run_conversation_real_emitter_persists(init_emitter, bootstrap_db, fresh_data_root):
    """Replay one turn against the real emitter; verify on-disk events."""
    from observability.hot_path import resolve_active_sp_version_id

    # Resolve the bootstrapped SP version_id so the trace_sessions row
    # carries a non-None pointer.
    sp_vid = resolve_active_sp_version_id(
        layer_name="MIRA_RUNTIME_HELP_GUIDANCE",
        source="chat_text",
        data_root=fresh_data_root,
    )
    # Bootstrap already populated the row, so this must resolve.
    assert sp_vid is not None

    _replay_run_conversation_hooks(
        "real-sid-1", "what's 2+2", "4",
        tool_calls=[
            {"name": "calculator", "args": {"x": 2, "y": 2},
             "result": "4", "id": "tc-r-1", "elapsed_ms": 3},
        ],
        sp_version_id=sp_vid,
    )

    # Drain the writer thread.
    assert init_emitter.flush(timeout_s=5.0) is True

    # SQLite db lives at <data_root>/state.db per init_storage's default.
    db_path = fresh_data_root / "state.db"
    assert db_path.exists(), (
        f"trace state.db not found at {db_path}; "
        f"contents={list(fresh_data_root.rglob('*'))}"
    )

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        # trace_sessions primary key column is ``id`` (session_id is the value).
        sess_rows = conn.execute(
            "SELECT * FROM trace_sessions WHERE id=?",
            ("real-sid-1",),
        ).fetchall()
        assert len(sess_rows) == 1
        assert sess_rows[0]["sp_version_id"] == sp_vid
        assert sess_rows[0]["source"] == "chat_text"

        # trace_events_meta has a ``session_id`` column (FK → sessions.id).
        ev_rows = conn.execute(
            "SELECT type, tool_name, elapsed_ms FROM trace_events_meta "
            "WHERE session_id=? ORDER BY ts_ms",
            ("real-sid-1",),
        ).fetchall()
        types = [r["type"] for r in ev_rows]
        # Expect: chat_turn(user), tool_call, chat_turn(assistant).
        assert "chat_turn" in types
        assert "tool_call" in types
        # Tool call carries elapsed_ms = 3 from our replay.
        tool_events = [r for r in ev_rows if r["type"] == "tool_call"]
        assert len(tool_events) == 1
        assert tool_events[0]["tool_name"] == "calculator"
        assert tool_events[0]["elapsed_ms"] == 3
    finally:
        conn.close()
