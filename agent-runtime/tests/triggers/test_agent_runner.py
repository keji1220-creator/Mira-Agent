"""Tests for the trigger engine's agent_runner backend dispatch.

Coverage matrix:

* ``our_agent`` backend: factory-supplied AIAgent gets ``run_conversation``
  called with the prompt; result is mapped to AgentRunResult.
* ``claude_code`` backend: subprocess is invoked with the right argv,
  stream-json lines are parsed, the ``result`` event provides the final
  string + turn count; ``is_error=True`` flips ok to False.
* ``claude_code`` BackendUnavailable: when ``claude`` is not on PATH the
  run returns ``ok=False`` with a clear error (NOT raised).
* Timeouts: both backends produce ``ok=False`` + error="timeout..." when
  they exceed the wall-clock cap.
* Unknown backend: ``ok=False`` + error mentions the bad backend name.
* Trace writer: ``record_trace_session`` is always called once at run
  start with the rule_id + backend; ``update_trace_session_end`` is
  called at run end with outcome derived from ok.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from triggers.engine import agent_runner
from triggers.engine.agent_runner import (
    AgentRunResult,
    BackendUnavailable,
    run as run_agent,
)
from triggers.engine.rule_store import Rule


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_rule(*, backend: str = "our_agent", rid: str = "r1") -> Rule:
    return Rule(
        id=rid,
        source="screen",
        when={"event": "app_activated"},
        prompt="Do the thing",
        cooldown_seconds=0,
        backend=backend,
        enabled=True,
    )


def _trace_writer() -> MagicMock:
    """A trace_writer that supports both start + end."""
    writer = MagicMock()
    writer.record_trace_session = MagicMock()
    writer.update_trace_session_end = MagicMock()
    return writer


@pytest.fixture(autouse=True)
def _enable_legacy_backends_for_legacy_runner_tests(monkeypatch):
    """Opt legacy backend tests into the debug-only runtime surface."""
    monkeypatch.setenv("FG_ENABLE_LEGACY_BACKENDS", "1")


# ---------------------------------------------------------------------------
# Backend: our_agent
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_our_agent_factory_invoked_with_prompt():
    """The factory's agent receives run_conversation(prompt) and the result
    text + turn count flow through to AgentRunResult."""
    rule = _make_rule(backend="our_agent")
    event = {"source": "screen", "type": "app_activated"}
    prompt = "<event/><instruction>x</instruction>"

    agent = MagicMock()
    agent.run_conversation = MagicMock(return_value={
        "final_response": "ack",
        "messages": [
            {"role": "user", "content": "x"},
            {"role": "assistant", "content": "ack"},
        ],
    })
    factory = MagicMock(return_value=agent)
    writer = _trace_writer()

    result = await run_agent(
        rule, event, prompt,
        agent_factory=factory,
        trace_writer=writer,
        timeout_s=5.0,
    )

    factory.assert_called_once()
    agent.run_conversation.assert_called_once_with(prompt)
    assert result.ok is True
    assert result.final_response == "ack"
    assert result.total_turns == 1
    assert result.backend == "our_agent"
    assert result.rule_id == "r1"
    # Trace writer was called start + end.
    assert writer.record_trace_session.call_count == 1
    assert writer.update_trace_session_end.call_count == 1
    end_kwargs = writer.update_trace_session_end.call_args.kwargs
    assert end_kwargs["outcome"] == "success"


@pytest.mark.asyncio
async def test_our_agent_factory_receives_trigger_run_profile():
    """our_agent trigger runs must be constructed with the trigger RunProfile.

    The trigger backend should not reuse a generic all-tools agent; the
    factory receives the resolved profile so production can apply the
    profile's tool filter and iteration bounds.
    """
    rule = _make_rule(backend="our_agent")
    event = {"source": "screen", "type": "app_activated"}
    prompt = "<event/><instruction>x</instruction>"

    captured_profiles = []

    def factory(profile):
        captured_profiles.append(profile)
        agent = MagicMock()
        agent.run_conversation = MagicMock(return_value={
            "final_response": "ack",
            "messages": [{"role": "assistant", "content": "ack"}],
        })
        return agent

    result = await run_agent(
        rule, event, prompt,
        agent_factory=factory,
        trace_writer=_trace_writer(),
        timeout_s=5.0,
    )

    assert result.ok is True
    assert result.final_response == "ack"
    assert len(captured_profiles) == 1
    profile = captured_profiles[0]
    assert profile.session_kind == "trigger"
    assert profile.enabled_toolsets == ["memory", "session_search", "surface"]
    assert set(profile.disabled_toolsets or []) >= {"cronjob", "messaging", "clarify"}


@pytest.mark.asyncio
async def test_our_agent_string_result_supported():
    """Some agents return a bare string from run_conversation. Tolerated."""
    rule = _make_rule()
    agent = MagicMock()
    agent.run_conversation = MagicMock(return_value="just a string")
    factory = MagicMock(return_value=agent)

    result = await run_agent(rule, {}, "p", agent_factory=factory)
    assert result.ok is True
    assert result.final_response == "just a string"
    assert result.total_turns == 1


@pytest.mark.asyncio
async def test_our_agent_run_conversation_crash_is_captured():
    """AIAgent raising inside run_conversation → ok=False, error populated."""
    rule = _make_rule()
    agent = MagicMock()
    agent.run_conversation = MagicMock(side_effect=RuntimeError("model down"))
    factory = MagicMock(return_value=agent)

    result = await run_agent(rule, {}, "p", agent_factory=factory)
    assert result.ok is False
    assert result.error is not None and "model down" in result.error


@pytest.mark.asyncio
async def test_our_agent_failed_result_is_captured_and_surfaces_error():
    """AIAgent can return a failure envelope instead of raising.

    Trigger runtime must surface that as ok=False so callers can record and
    display the failed trigger result, not silently mark it successful just
    because a final_response string exists.
    """
    rule = _make_rule()
    agent = MagicMock()
    agent.run_conversation = MagicMock(return_value={
        "failed": True,
        "completed": False,
        "final_response": "provider exhausted all retries",
        "error": "HTTP 503 upstream unavailable",
        "messages": [
            {"role": "user", "content": "p"},
            {"role": "assistant", "content": "provider exhausted all retries"},
        ],
    })
    factory = MagicMock(return_value=agent)

    result = await run_agent(rule, {}, "p", agent_factory=factory)

    assert result.ok is False
    assert result.final_response == "provider exhausted all retries"
    assert result.error == "HTTP 503 upstream unavailable"
    assert result.total_turns == 1


@pytest.mark.asyncio
async def test_our_agent_factory_returns_none():
    """If agent_factory returns None we surface a clear error, not a crash."""
    rule = _make_rule()
    result = await run_agent(
        rule, {}, "p",
        agent_factory=lambda: None,
        trace_writer=_trace_writer(),
    )
    assert result.ok is False
    assert "None" in (result.error or "")


@pytest.mark.asyncio
async def test_our_agent_timeout_is_captured():
    """A run_conversation that exceeds timeout_s flips ok to False with the
    timeout label."""
    rule = _make_rule()

    def _slow():
        agent = MagicMock()
        def _block(_p):
            import time
            time.sleep(0.5)
            return {"final_response": "late"}
        agent.run_conversation = _block
        return agent

    result = await run_agent(
        rule, {}, "p",
        agent_factory=_slow,
        timeout_s=0.05,
    )
    assert result.ok is False
    assert "timeout" in (result.error or "").lower()


# ---------------------------------------------------------------------------
# Backend: claude_code — subprocess mocking
# ---------------------------------------------------------------------------

class _FakeStream:
    """Async iterable that yields pre-baked JSONL bytes for stdout.

    Mirrors asyncio.StreamReader's async-iter interface (each iteration
    yields a single bytes line including the trailing newline).
    """

    def __init__(self, lines: list[bytes]) -> None:
        self._iter = iter(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration

    async def read(self) -> bytes:
        return b""


class _FakeProc:
    """A minimal stand-in for asyncio.subprocess.Process."""

    def __init__(self, stdout_lines: list[bytes], returncode: int = 0) -> None:
        self.stdout = _FakeStream(stdout_lines)
        self.stderr = _FakeStream([])
        self.returncode = returncode
        self.killed = False

    async def wait(self) -> int:
        return self.returncode

    def kill(self) -> None:
        self.killed = True


def _stream_json_lines(*events: dict) -> list[bytes]:
    return [(json.dumps(e) + "\n").encode("utf-8") for e in events]


@pytest.mark.asyncio
async def test_claude_code_happy_path():
    """A normal claude run: system init, one assistant turn, then result."""
    rule = _make_rule(backend="claude_code")
    lines = _stream_json_lines(
        {"type": "system", "subtype": "init"},
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "text", "text": "intermediate thought"}],
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "Final answer.",
            "num_turns": 1,
        },
    )
    proc = _FakeProc(lines, returncode=0)

    with patch.object(
        agent_runner.shutil, "which", return_value="/usr/bin/claude",
    ), patch.object(
        agent_runner.asyncio, "create_subprocess_exec",
        new=AsyncMock(return_value=proc),
    ) as mock_spawn:
        result = await run_agent(rule, {}, "the prompt", timeout_s=5.0)

    # argv contains the expected flags.
    argv = mock_spawn.call_args.args
    assert argv[0] == "claude"
    assert "--output-format" in argv and "stream-json" in argv
    assert "--max-turns" in argv
    assert "the prompt" in argv

    assert result.ok is True
    assert result.final_response == "Final answer."
    assert result.total_turns == 1
    assert result.backend == "claude_code"
    assert result.error is None


@pytest.mark.asyncio
async def test_claude_code_disabled_without_debug_flag(monkeypatch):
    """Product default must not execute legacy Claude Code trigger rules."""
    monkeypatch.delenv("FG_ENABLE_LEGACY_BACKENDS", raising=False)
    rule = _make_rule(backend="claude_code")

    with patch.object(
        agent_runner.asyncio, "create_subprocess_exec",
        new=AsyncMock(),
    ) as mock_spawn:
        result = await run_agent(rule, {}, "prompt", timeout_s=5.0)

    assert result.backend == "claude_code"
    assert result.ok is False
    assert "disabled" in (result.error or "")
    mock_spawn.assert_not_called()


@pytest.mark.asyncio
async def test_claude_code_is_error_flips_ok_false():
    """When the result line says is_error=True the run is treated as failed
    even if the subprocess exits 0."""
    rule = _make_rule(backend="claude_code")
    lines = _stream_json_lines(
        {
            "type": "result",
            "is_error": True,
            "result": "partial",
            "num_turns": 1,
        },
    )
    proc = _FakeProc(lines, returncode=0)

    with patch.object(
        agent_runner.shutil, "which", return_value="/usr/bin/claude",
    ), patch.object(
        agent_runner.asyncio, "create_subprocess_exec",
        new=AsyncMock(return_value=proc),
    ):
        result = await run_agent(rule, {}, "p")

    assert result.ok is False
    assert result.final_response == "partial"
    assert "is_error" in (result.error or "")


@pytest.mark.asyncio
async def test_claude_code_no_result_line_uses_stderr():
    """If the CLI crashes mid-stream (no result line) we report rc + stderr
    tail; final_response falls back to the last assistant text we saw."""
    rule = _make_rule(backend="claude_code")
    lines = _stream_json_lines(
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "halfway"}]},
        },
    )
    proc = _FakeProc(lines, returncode=2)

    with patch.object(
        agent_runner.shutil, "which", return_value="/usr/bin/claude",
    ), patch.object(
        agent_runner.asyncio, "create_subprocess_exec",
        new=AsyncMock(return_value=proc),
    ):
        result = await run_agent(rule, {}, "p")

    assert result.ok is False
    assert result.final_response == "halfway"  # fallback to last assistant text
    assert "rc=2" in (result.error or "")


@pytest.mark.asyncio
async def test_claude_code_not_installed_returns_failure_not_raise():
    """shutil.which → None → BackendUnavailable is caught inside run() and
    surfaced as an ok=False AgentRunResult."""
    rule = _make_rule(backend="claude_code")
    with patch.object(agent_runner.shutil, "which", return_value=None):
        result = await run_agent(rule, {}, "p", trace_writer=_trace_writer())

    assert result.ok is False
    assert "claude CLI not found" in (result.error or "")
    assert result.backend == "claude_code"


@pytest.mark.asyncio
async def test_claude_code_timeout_kills_subprocess():
    """If the stdout loop runs past timeout_s we kill the proc + label as
    timeout. We simulate the timeout by making the stream loop block."""
    rule = _make_rule(backend="claude_code")

    class _BlockingStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            # Never yields, never raises StopAsyncIteration. Forces the
            # outer asyncio.timeout to fire.
            await asyncio.sleep(10)
            raise StopAsyncIteration

        async def read(self) -> bytes:
            return b""

    proc = _FakeProc([], returncode=0)
    proc.stdout = _BlockingStream()
    proc.stderr = _BlockingStream()

    with patch.object(
        agent_runner.shutil, "which", return_value="/usr/bin/claude",
    ), patch.object(
        agent_runner.asyncio, "create_subprocess_exec",
        new=AsyncMock(return_value=proc),
    ):
        result = await run_agent(rule, {}, "p", timeout_s=0.05)

    assert proc.killed is True
    assert result.ok is False
    assert "timeout" in (result.error or "").lower()


# ---------------------------------------------------------------------------
# Unknown backend
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_unknown_backend_returns_failure():
    rule = _make_rule(backend="bogus")
    result = await run_agent(rule, {}, "p", trace_writer=_trace_writer())
    assert result.ok is False
    assert "bogus" in (result.error or "")
    assert result.backend == "bogus"


# ---------------------------------------------------------------------------
# Trace writer integration
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_trace_writer_called_on_success():
    """record_trace_session + update_trace_session_end both fire on a
    happy our_agent run."""
    rule = _make_rule()
    agent = MagicMock()
    agent.run_conversation = MagicMock(return_value={"final_response": "ok"})
    factory = MagicMock(return_value=agent)
    writer = _trace_writer()

    result = await run_agent(
        rule, {}, "p",
        agent_factory=factory,
        trace_writer=writer,
    )

    writer.record_trace_session.assert_called_once()
    start_kwargs = writer.record_trace_session.call_args.kwargs
    # rule_id + backend stamps MUST be populated so the trace UI can group
    # sessions by them.
    assert start_kwargs["rule_id"] == rule.id
    assert start_kwargs["backend"] == "our_agent"
    assert start_kwargs["source"] == f"trigger:{rule.source}"
    assert start_kwargs["session_id"] == result.session_id

    writer.update_trace_session_end.assert_called_once()
    end_kwargs = writer.update_trace_session_end.call_args.kwargs
    assert end_kwargs["outcome"] == "success"
    assert end_kwargs["session_id"] == result.session_id


@pytest.mark.asyncio
async def test_trace_writer_called_on_failure():
    """End row is written with outcome=failed when the agent crashes."""
    rule = _make_rule()
    agent = MagicMock()
    agent.run_conversation = MagicMock(side_effect=RuntimeError("nope"))
    factory = MagicMock(return_value=agent)
    writer = _trace_writer()

    await run_agent(
        rule, {}, "p",
        agent_factory=factory,
        trace_writer=writer,
    )

    writer.update_trace_session_end.assert_called_once()
    end_kwargs = writer.update_trace_session_end.call_args.kwargs
    assert end_kwargs["outcome"] == "failed"


@pytest.mark.asyncio
async def test_trace_writer_optional():
    """trace_writer=None must work — engine returns a normal result."""
    rule = _make_rule()
    agent = MagicMock()
    agent.run_conversation = MagicMock(return_value={"final_response": "ok"})
    factory = MagicMock(return_value=agent)

    result = await run_agent(
        rule, {}, "p",
        agent_factory=factory,
        trace_writer=None,
    )
    assert result.ok is True


@pytest.mark.asyncio
async def test_trace_writer_record_failure_doesnt_break_run():
    """A trace_writer that raises on record_trace_session shouldn't crash
    the run — the agent still executes and we still return a result."""
    rule = _make_rule()
    agent = MagicMock()
    agent.run_conversation = MagicMock(return_value={"final_response": "ok"})
    factory = MagicMock(return_value=agent)
    writer = MagicMock()
    writer.record_trace_session = MagicMock(side_effect=RuntimeError("db locked"))
    writer.update_trace_session_end = MagicMock()

    result = await run_agent(
        rule, {}, "p",
        agent_factory=factory,
        trace_writer=writer,
    )

    assert result.ok is True
    # Update was still attempted even though start failed; trace_writer's
    # update method should be robust to start-fail too.
    writer.update_trace_session_end.assert_called_once()


# ---------------------------------------------------------------------------
# Fix #1: _resolve_backend reads config.json::triggers.default_backend
# ---------------------------------------------------------------------------
#
# These tests cover the Settings UI → daemon wiring. The picker writes
# triggers.default_backend; the daemon must read it. Without these tests
# the Settings picker is cosmetic (V1 bug).

@pytest.fixture
def _isolated_config(tmp_path, monkeypatch):
    """Redirect ``agent_runner._CONFIG_PATH`` to a temp file so tests
    don't read the real user's ~/.focusguardian/config.json."""
    fake_cfg = tmp_path / "config.json"
    monkeypatch.setattr(agent_runner, "_CONFIG_PATH", fake_cfg)
    return fake_cfg


def test_resolve_backend_no_config_falls_back_to_rule(_isolated_config):
    """File doesn't exist → use rule.backend."""
    assert not _isolated_config.exists()
    rule = _make_rule(backend="our_agent")
    assert agent_runner._resolve_backend(rule) == "our_agent"

    rule_cc = _make_rule(backend="claude_code")
    assert agent_runner._resolve_backend(rule_cc) == "claude_code"


def test_resolve_backend_config_with_default_overrides_rule_default(_isolated_config):
    """config.json::triggers.default_backend is set + rule.backend=='our_agent'
    (the dataclass default) → use config value.

    This is the load-bearing case: the Settings picker writes
    ``claude_code`` here and the user expects every non-pinned rule
    to start routing through Claude Code CLI."""
    _isolated_config.write_text(json.dumps({
        "triggers": {"default_backend": "claude_code"},
    }))
    rule = _make_rule(backend="our_agent")
    assert agent_runner._resolve_backend(rule) == "claude_code"


def test_resolve_backend_explicit_rule_backend_wins(_isolated_config):
    """rule.backend is explicitly NON-default (claude_code) → the rule
    wins over config.default_backend. This honours per-rule pins."""
    _isolated_config.write_text(json.dumps({
        "triggers": {"default_backend": "our_agent"},
    }))
    rule = _make_rule(backend="claude_code")
    assert agent_runner._resolve_backend(rule) == "claude_code"


def test_resolve_backend_config_missing_triggers_section(_isolated_config):
    """config.json exists but has no `triggers` section → rule wins."""
    _isolated_config.write_text(json.dumps({
        "llm": {"provider": "moonshot"},
    }))
    rule = _make_rule(backend="our_agent")
    assert agent_runner._resolve_backend(rule) == "our_agent"


def test_resolve_backend_config_missing_default_key(_isolated_config):
    """`triggers` section exists but lacks `default_backend` key."""
    _isolated_config.write_text(json.dumps({
        "triggers": {"some_other_key": "value"},
    }))
    rule = _make_rule(backend="our_agent")
    assert agent_runner._resolve_backend(rule) == "our_agent"


def test_resolve_backend_malformed_json(_isolated_config):
    """Damaged config.json → fail-safe to rule default, never raises."""
    _isolated_config.write_text("{ not valid json $$$ ")
    rule = _make_rule(backend="our_agent")
    # Should not raise; falls back to rule.
    assert agent_runner._resolve_backend(rule) == "our_agent"


def test_resolve_backend_config_root_not_a_dict(_isolated_config):
    """config.json with a non-dict root (e.g. accidentally a list)
    → fall through gracefully."""
    _isolated_config.write_text(json.dumps([{"triggers": {"default_backend": "x"}}]))
    rule = _make_rule(backend="our_agent")
    assert agent_runner._resolve_backend(rule) == "our_agent"


def test_resolve_backend_config_default_is_empty_string(_isolated_config):
    """An empty `default_backend` string must be ignored — otherwise a
    cleared UI field would silently route everything to ``""``."""
    _isolated_config.write_text(json.dumps({
        "triggers": {"default_backend": "   "},
    }))
    rule = _make_rule(backend="our_agent")
    assert agent_runner._resolve_backend(rule) == "our_agent"


def test_resolve_backend_config_default_is_wrong_type(_isolated_config):
    """Non-string default_backend (e.g. int from a buggy editor) is
    ignored rather than crashing the resolver."""
    _isolated_config.write_text(json.dumps({
        "triggers": {"default_backend": 42},
    }))
    rule = _make_rule(backend="our_agent")
    assert agent_runner._resolve_backend(rule) == "our_agent"


@pytest.mark.asyncio
async def test_resolve_backend_integrates_into_run_dispatch(_isolated_config):
    """End-to-end: rule.backend='our_agent' + config sets
    default_backend='claude_code' → run() actually dispatches to
    claude_code (we verify by patching subprocess + asserting the
    AgentRunResult.backend reflects the resolved value)."""
    _isolated_config.write_text(json.dumps({
        "triggers": {"default_backend": "claude_code"},
    }))
    rule = _make_rule(backend="our_agent")  # dataclass default

    lines = _stream_json_lines(
        {"type": "result", "is_error": False, "result": "OK", "num_turns": 1},
    )
    proc = _FakeProc(lines, returncode=0)
    writer = _trace_writer()

    with patch.object(
        agent_runner.shutil, "which", return_value="/usr/bin/claude",
    ), patch.object(
        agent_runner.asyncio, "create_subprocess_exec",
        new=AsyncMock(return_value=proc),
    ):
        result = await run_agent(
            rule, {}, "the prompt",
            trace_writer=writer,
            timeout_s=5.0,
        )

    assert result.backend == "claude_code"
    assert result.ok is True
    # Trace row records the *resolved* backend, not the unresolved
    # rule.backend — so the UI's "what fired" filter reflects what
    # actually ran.
    start_kwargs = writer.record_trace_session.call_args.kwargs
    assert start_kwargs["backend"] == "claude_code"


# ---------------------------------------------------------------------------
# Fix #8: claude_code argv includes `--` flag-terminator
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_claude_code_argv_has_flag_terminator():
    """``--`` must appear between the last flag and the prompt so a
    prompt starting with ``--audit ...`` isn't mis-parsed as a CLI
    flag and silently dropped."""
    rule = _make_rule(backend="claude_code")
    lines = _stream_json_lines(
        {"type": "result", "is_error": False, "result": "ok", "num_turns": 1},
    )
    proc = _FakeProc(lines, returncode=0)

    suspicious_prompt = "--audit the diff in /tmp/proposal.patch"
    with patch.object(
        agent_runner.shutil, "which", return_value="/usr/bin/claude",
    ), patch.object(
        agent_runner.asyncio, "create_subprocess_exec",
        new=AsyncMock(return_value=proc),
    ) as mock_spawn:
        await run_agent(rule, {}, suspicious_prompt, timeout_s=5.0)

    argv = list(mock_spawn.call_args.args)
    # The prompt must be the LAST positional argument.
    assert argv[-1] == suspicious_prompt
    # `--` must appear, and it must come immediately before the prompt
    # so every flag-shaped token after it is treated as positional.
    assert "--" in argv
    dash_idx = argv.index("--")
    assert dash_idx == len(argv) - 2, (
        f"`--` should be the second-to-last arg (got idx {dash_idx} "
        f"of {len(argv)}): {argv!r}"
    )
