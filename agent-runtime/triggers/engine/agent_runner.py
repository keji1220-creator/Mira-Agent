"""Agent runner — execute one trigger-fired rule against a backend.

The runner is the part of the engine that actually moves the LLM. The
engine's earlier stages (``match`` + ``cooldown`` + ``prompt_build``)
decide WHETHER and WHAT to ask; this module answers HOW the question is
answered.

Two backends still exist at the engine boundary, dispatched by
``Rule.backend``:

* ``our_agent`` — the existing in-process ``AIAgent`` (run_agent.py). This
  preserves the Hermes runtime loop, shared SessionStore, provider resolver,
  and RunProfile tool filters. Used for rules that want the product Agent
  plumbing: memory tools, connector tools, mac-app surfaces, etc.

* ``claude_code`` — a subprocess ``claude -p`` invocation against the
  user's installed Claude Code CLI. This is a legacy/debug backend and is
  disabled unless ``FG_ENABLE_LEGACY_BACKENDS=1`` is set.

Why both? The unified engine is the place where a rule author picks the
right backend for the job without hard-coding a model provider into trigger
runtime itself.

Design invariants
-----------------
* **Always writes a trace_sessions row.** Even on exceptions. The trace
  UI's "what fired" pivot has to find a row keyed by ``rule_id`` for
  every fire, success or fail; an opaque crash is worse than an
  outcome=failed row.
* **Never raises out of ``run``.** Returns an ``AgentRunResult`` with
  ``ok=False`` and ``error=<str>`` on any failure. The engine's
  ``handle_event`` would otherwise have to wrap every per-rule run in
  its own try/except.
* **Backend isolation.** ``_run_our_agent`` only imports ``run_agent``
  when actually invoked, so the ``claude_code``-only test path can run
  without the full hermes import graph.
* **trace_writer is duck-typed.** Tests pass a ``Mock`` with
  ``record_trace_session``; production callers pass an adapter
  that wraps either the storage helper directly or
  ``observability.hot_path.safe_start_session``. We don't import
  observability here so unit tests stay fast.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import shutil
import subprocess  # noqa: F401 — re-exported for tests that want to patch
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from agent.run_profiles import ResolvedRunProfile, resolve_run_profile

from .rule_store import Rule

logger = logging.getLogger(__name__)


def _env_truthy(name: str) -> bool:
    value = os.environ.get(name)
    return value is not None and value.strip().lower() in {"1", "true", "yes", "on"}


def _legacy_backends_enabled() -> bool:
    """Whether debug-only trigger backends may run.

    The mac-app hides legacy backend selectors in beta, but old YAML rules
    can still pin ``backend: claude_code``. Keep the runtime gate here so
    stale rule files cannot bypass product policy.
    """
    return _env_truthy("FG_ENABLE_LEGACY_BACKENDS")


# =============================================================================
# Backend resolution — wire rule.backend to user-facing config.json
# =============================================================================
#
# The mac-app's Settings pane writes ``triggers.default_backend`` into
# ``~/.focusguardian/config.json`` whenever the user picks an agent in the
# trigger-engine picker (see ``SettingsPaneView.swift::triggerEngineSection``
# + ``ConfigManager.swift::triggerBackendKey``).
#
# Before this helper, the daemon-side router only read ``Rule.backend``,
# so the Settings picker was cosmetic — the user's choice never reached
# the engine.
#
# Resolution policy:
#
#   1. If ``rule.backend`` is explicitly NOT the dataclass default
#      (``"our_agent"``), use it. This honours per-rule overrides: a yaml
#      rule that pins ``backend: claude_code`` is the rule author's
#      explicit choice and beats any global default.
#
#   2. Otherwise (rule.backend is the dataclass default OR empty),
#      consult ``config.json::triggers.default_backend``. If set, use it.
#
#   3. Fallback chain: config missing/malformed → ``rule.backend`` →
#      hardcoded ``"our_agent"``.
#
# The ambiguity the spec calls out — "yaml says `backend: our_agent`
# explicitly" vs "yaml omitted the field" — is collapsed in favour of
# the user's UI setting. Rationale: ``rule_store.from_dict`` migration
# fills missing ``backend`` with ``"our_agent"`` already, so by the
# time we see a Rule with ``backend="our_agent"`` we can't tell the
# difference. Treating "our_agent" as "use the global default" matches
# what the user expects from the Settings picker: flipping it to
# ``claude_code`` should re-route all non-pinned rules.
# =============================================================================

_CONFIG_PATH = Path("~/.focusguardian/config.json").expanduser()


def _resolve_backend(rule: Rule) -> str:
    """Pick the effective backend for a rule, factoring in config.json.

    Returns the backend string to dispatch on. See the module-level
    "Backend resolution" comment block for the policy.
    """
    rule_backend = (rule.backend or "").strip()

    # Step 1: explicit non-default rule backend wins.
    if rule_backend and rule_backend != "our_agent":
        return rule_backend

    # Step 2: consult config.json. Never raises — every failure mode
    # falls through to the rule default.
    try:
        with _CONFIG_PATH.open("r", encoding="utf-8") as f:
            cfg = json.load(f)
        if isinstance(cfg, dict):
            triggers = cfg.get("triggers")
            if isinstance(triggers, dict):
                default = triggers.get("default_backend")
                if isinstance(default, str) and default.strip():
                    return default.strip()
    except FileNotFoundError:
        pass
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug(
            "trigger backend resolve: config.json unreadable (%s); "
            "falling back to rule default", exc,
        )

    # Step 3: rule's own value (or the absolute fallback).
    return rule_backend or "our_agent"


# =============================================================================
# Result envelope
# =============================================================================

@dataclass
class AgentRunResult:
    """Outcome of one rule-fire dispatched to an agent backend.

    ``session_id`` is the trace session id we minted for this run (always
    non-empty on success, empty when we never even got to write a trace
    row — e.g. trace_writer raised before we logged).

    ``backend`` mirrors ``rule.backend`` for convenience so the
    surface / mac-app layer can render per-backend chrome (e.g. a
    "Claude Code" badge) without re-looking-up the rule.
    """

    rule_id: str
    backend: str
    session_id: str
    ok: bool
    final_response: str
    error: str | None = None
    duration_ms: int = 0
    total_turns: int = 0
    surface_type: str = "user_notify"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "backend": self.backend,
            "session_id": self.session_id,
            "ok": self.ok,
            "final_response": self.final_response,
            "error": self.error,
            "duration_ms": self.duration_ms,
            "total_turns": self.total_turns,
            "surface_type": self.surface_type,
        }


class BackendUnavailable(RuntimeError):
    """Raised internally when a backend can't run on this machine
    (e.g. ``claude_code`` requested but ``claude`` is not on PATH).

    Surfaced to the caller through ``AgentRunResult.error`` rather than
    propagated — this is operator-visible state, not a programming bug.
    """


# =============================================================================
# Trace helpers — duck-typed writer + jsonl path placeholder
# =============================================================================

def _safe_record_trace_start(
    trace_writer: Any,
    *,
    session_id: str,
    rule: Rule,
    started_at_ms: int,
    backend: Optional[str] = None,
) -> None:
    """Best-effort trace_sessions INSERT. Never raises.

    Calls ``trace_writer.record_trace_session(...)`` with the storage-layer
    signature. The ``jsonl_path`` is a placeholder string: trigger
    sessions do not emit per-turn JSONL events through the emitter; only the
    row exists in ``trace_sessions``.

    The ``backend`` kwarg lets the caller override the field stamped
    on the row — used by ``run`` to record the post-``_resolve_backend``
    effective value rather than the unresolved ``rule.backend``. When
    omitted, falls back to ``rule.backend``.
    """
    if trace_writer is None:
        return
    try:
        trace_writer.record_trace_session(
            session_id=session_id,
            source=f"trigger:{rule.source}",
            started_at_ms=started_at_ms,
            jsonl_path=f"/dev/null/trigger-{session_id}.jsonl",
            rule_id=rule.id,
            backend=backend if backend is not None else rule.backend,
        )
    except Exception as exc:
        # Tracing failure is non-fatal; the run still proceeds.
        logger.warning(
            "trigger trace start failed for rule=%s session=%s: %s",
            rule.id, session_id, exc,
        )


def _safe_record_trace_end(
    trace_writer: Any,
    *,
    session_id: str,
    ended_at_ms: int,
    outcome: str,
    final_response: str,
    total_turns: int,
) -> None:
    """Best-effort trace_sessions UPDATE. Never raises.

    Uses ``trace_writer.update_trace_session_end(...)`` if the writer
    exposes it; if not, we silently skip — the row at least has the
    started_at_ms + rule_id + backend stamp, which is sufficient for
    the "what fired" pivot.
    """
    if trace_writer is None:
        return
    update_fn = getattr(trace_writer, "update_trace_session_end", None)
    if update_fn is None:
        return
    try:
        update_fn(
            session_id=session_id,
            ended_at_ms=ended_at_ms,
            outcome=outcome,
            final_response_preview=(final_response or "")[:500],
            total_turns=total_turns,
        )
    except Exception as exc:
        logger.warning(
            "trigger trace end failed for session=%s: %s", session_id, exc,
        )


# =============================================================================
# Backend dispatch
# =============================================================================

async def run(
    rule: Rule,
    event: dict,
    prompt: str,
    *,
    agent_factory: Optional[Callable[[], Any]] = None,
    trace_writer: Optional[Any] = None,
    max_turns: int = 6,
    timeout_s: float = 60.0,
) -> AgentRunResult:
    """Dispatch one rule to its backend. Always returns; never raises.

    Args:
        rule: The matched ``Rule`` from rule_store. ``rule.backend``
            picks the executor.
        event: The trigger event envelope (passed through to the
            our_agent backend as the optional ``event`` kwarg the
            agent may inspect; ignored by claude_code which only sees
            the rendered prompt).
        prompt: The XML-rendered prompt from ``prompt_build.build``.
        agent_factory: Zero-arg callable that returns an AIAgent-like.
            Required for the ``our_agent`` backend; None falls back to
            constructing the default AIAgent (only viable in-process).
            Test code passes a Mock here.
        trace_writer: Duck-typed object with ``record_trace_session(...)``
            (and optionally ``update_trace_session_end(...)``). Production
            callers wire this to ``observability.storage``. Tests
            pass ``unittest.mock.MagicMock()``.
        max_turns: Ceiling on agent turns. Forwarded to ``claude -p
            --max-turns`` and used as the ``max_iterations`` ceiling in
            our_agent (when AIAgent exposes one — current run_agent.py
            doesn't have a kwarg for this; the limit becomes advisory).
        timeout_s: Hard wall-clock cap on the run. our_agent inherits
            this via ``asyncio.wait_for`` around the to_thread call;
            claude_code via ``asyncio.timeout`` around the subprocess
            stream loop.

    Returns:
        ``AgentRunResult`` — see dataclass docstring. Always populated;
        on error, ``ok=False`` + ``error`` carries the explanation.
    """
    started_at_ms = int(time.time() * 1000)
    session_id = (
        f"trigger_{rule.id}_{started_at_ms}_{uuid.uuid4().hex[:6]}"
    )

    # Resolve the effective backend BEFORE the trace row so the row
    # records what we'll actually run (not the unresolved rule field).
    # The trace row's ``backend`` column powers the "what fired" UI
    # filter; if it stamped the unresolved value, a Settings flip
    # from our_agent → claude_code would never appear in trace logs.
    backend = _resolve_backend(rule).strip().lower()

    _safe_record_trace_start(
        trace_writer,
        session_id=session_id,
        rule=rule,
        started_at_ms=started_at_ms,
        backend=backend,
    )

    final_response = ""
    total_turns = 0
    ok = False
    error: Optional[str] = None

    try:
        if backend == "our_agent":
            run_profile = resolve_run_profile("trigger", entrypoint="trigger")
            result = await _run_our_agent(
                prompt,
                agent_factory=agent_factory,
                run_profile=run_profile,
                timeout_s=timeout_s,
            )
        elif backend == "claude_code":
            if not _legacy_backends_enabled():
                raise BackendUnavailable(
                    "legacy backend 'claude_code' is disabled; set "
                    "FG_ENABLE_LEGACY_BACKENDS=1 for debug-only use"
                )
            result = await _run_claude_code(
                prompt,
                max_turns=max_turns,
                timeout_s=timeout_s,
            )
        else:
            raise BackendUnavailable(
                f"unknown backend {backend!r} for rule {rule.id!r}"
            )
        final_response = result.get("final_response", "") or ""
        total_turns = int(result.get("total_turns", 0) or 0)
        ok = bool(result.get("ok", False))
        error = result.get("error")
    except BackendUnavailable as exc:
        error = str(exc)
        ok = False
    except asyncio.TimeoutError:
        error = f"timeout after {timeout_s}s"
        ok = False
    except Exception as exc:
        logger.exception(
            "agent_runner backend=%s rule=%s crashed: %s",
            backend, rule.id, exc,
        )
        error = f"{type(exc).__name__}: {exc}"
        ok = False

    ended_at_ms = int(time.time() * 1000)
    duration_ms = ended_at_ms - started_at_ms

    _safe_record_trace_end(
        trace_writer,
        session_id=session_id,
        ended_at_ms=ended_at_ms,
        outcome="success" if ok else "failed",
        final_response=final_response,
        total_turns=total_turns,
    )

    return AgentRunResult(
        rule_id=rule.id,
        backend=backend,
        session_id=session_id,
        ok=ok,
        final_response=final_response,
        error=error,
        duration_ms=duration_ms,
        total_turns=total_turns,
    )


# =============================================================================
# Backend: our_agent (in-process AIAgent)
# =============================================================================

async def _run_our_agent(
    prompt: str,
    *,
    agent_factory: Optional[Callable[..., Any]],
    run_profile: Optional[ResolvedRunProfile],
    timeout_s: float,
) -> dict[str, Any]:
    """Run the prompt through an in-process AIAgent.

    Pattern mirrors the legacy router._default_spawn → cron.run_job →
    AIAgent.run_conversation chain, but skips the cron job wrapper:
    triggers go DIRECTLY to ``run_conversation`` with the XML prompt
    as the user message.

    The agent_factory contract:
        - Takes no args, or accepts a ``run_profile`` argument.
        - Returns an object exposing ``run_conversation(user_message)``
          returning a dict with at least ``{"final_response": str}``.
        - Test code passes a Mock; production code passes a closure
          that applies the trigger RunProfile to the adapter's provider /
          tool configuration.

    When ``agent_factory`` is None we attempt to build a default AIAgent
    via ``run_agent.AIAgent()`` with the trigger RunProfile applied. This is
    primarily an escape hatch for ad-hoc scripts; production wiring always
    supplies a factory.
    """
    def _build_default(profile: Optional[ResolvedRunProfile] = None) -> Any:
        from run_agent import AIAgent  # type: ignore
        kwargs: dict[str, Any] = {
            "quiet_mode": True,
            "save_trajectories": False,
        }
        if profile is not None:
            if profile.enabled_toolsets is not None:
                kwargs["enabled_toolsets"] = profile.enabled_toolsets
            if profile.disabled_toolsets is not None:
                kwargs["disabled_toolsets"] = profile.disabled_toolsets
            if profile.max_iterations is not None:
                kwargs["max_iterations"] = profile.max_iterations
            if profile.skip_memory is not None:
                kwargs["skip_memory"] = profile.skip_memory
            if profile.ephemeral_system_prompt is not None:
                kwargs["ephemeral_system_prompt"] = profile.ephemeral_system_prompt
        return AIAgent(**kwargs)

    factory = agent_factory or _build_default

    def _factory_accepts_profile(fn: Callable[..., Any]) -> bool:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        for param in sig.parameters.values():
            if param.kind in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            ):
                return True
            if param.name in {"profile", "run_profile"}:
                return True
            if param.kind in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            ) and param.default is inspect.Parameter.empty:
                return True
        return False

    def _build_from_factory() -> Any:
        if run_profile is not None and _factory_accepts_profile(factory):
            return factory(run_profile)
        return factory()

    def _invoke() -> dict[str, Any]:
        agent = _build_from_factory()
        if agent is None:
            return {
                "ok": False,
                "final_response": "",
                "total_turns": 0,
                "error": "agent_factory returned None",
            }
        try:
            result = agent.run_conversation(prompt)
        except Exception as exc:
            logger.exception("our_agent run_conversation crashed: %s", exc)
            return {
                "ok": False,
                "final_response": "",
                "total_turns": 0,
                "error": f"{type(exc).__name__}: {exc}",
            }
        # AIAgent returns a dict-like with final_response + messages.
        if isinstance(result, dict):
            final = str(result.get("final_response", "") or "")
            msgs = result.get("messages") or result.get("conversation_history") or []
            # Count assistant-role turns as the "turns" metric. Falls
            # back to len(messages) when role isn't tagged.
            turn_count = 0
            try:
                for m in msgs:
                    if isinstance(m, dict) and m.get("role") == "assistant":
                        turn_count += 1
            except Exception:
                turn_count = 0
            if turn_count == 0 and msgs:
                turn_count = len(msgs)
            agent_failed = (
                result.get("failed") is True
                or result.get("completed") is False
            )
            error = result.get("error")
            if agent_failed and not error:
                error = final or "agent reported failure"
            return {
                "ok": not agent_failed,
                "final_response": final,
                "total_turns": turn_count,
                "error": str(error) if error else None,
            }
        # Stringly-typed escape hatch for ad-hoc agents that return raw text.
        return {
            "ok": True,
            "final_response": str(result or ""),
            "total_turns": 1,
            "error": None,
        }

    # ``run_conversation`` is sync + multi-second; wait_for + to_thread
    # gives us a hard ceiling without blocking the event loop. On
    # timeout the worker thread keeps running (no async cancellation
    # path through hermes), but the caller has already moved on.
    return await asyncio.wait_for(asyncio.to_thread(_invoke), timeout=timeout_s)


# =============================================================================
# Backend: claude_code (subprocess `claude -p`)
# =============================================================================

# Stream-json line types we care about. Anything else is ignored (system
# init / rate_limit_event / post_turn_summary / etc).
_CC_ASSISTANT = "assistant"
_CC_RESULT = "result"

# Default tools allowed for claude_code-backed triggers: read-only + Bash +
# Glob. Caller can override via rule-side
# config later; we don't surface that knob yet.
_CC_DEFAULT_ALLOWED_TOOLS = "Read,Grep,Bash,Glob"


async def _run_claude_code(
    prompt: str,
    *,
    max_turns: int,
    timeout_s: float,
) -> dict[str, Any]:
    """Run the prompt through the user's installed Claude Code CLI.

    Returns a normalised dict ``{ok, final_response, total_turns,
    error}``. Never raises directly — all subprocess / parse failures
    become an ``ok=False`` result. The single exception is timeout,
    which we let propagate as ``asyncio.TimeoutError`` so ``run`` can
    label it uniformly with the our_agent path.

    Stream-json parse strategy:

    * Each line is one JSON object.
    * ``type=="assistant"``: increment ``total_turns``. The assistant's
      ``message.content`` is a list of blocks (``text``, ``tool_use``,
      etc.); we collect ``text`` blocks into a rolling ``last_text``
      string so we have a fallback if the ``result`` line never arrives.
    * ``type=="result"``: definitive end. ``result.result`` is the
      final user-facing string; ``result.is_error`` is the success flag;
      ``result.num_turns`` overrides our incremental count.
    * Other types are ignored.

    The CLI emits exactly one ``result`` line per run. If it crashes
    before that line we fall back to the last assistant text + a non-zero
    exit code.
    """
    if shutil.which("claude") is None:
        raise BackendUnavailable("claude CLI not found in PATH")

    # ``--`` terminates flag parsing — without it, a prompt that starts
    # with ``--`` (e.g. ``"--audit the diff in /tmp/...."``, or a
    # user-authored YAML prompt that begins with a literal flag-shaped
    # token) gets interpreted by the claude CLI as an unknown option and
    # the subprocess exits with a parse error before stream-json ever
    # opens. Adding ``--`` is the standard POSIX way to say "everything
    # after this is positional, not a flag."
    cmd = [
        "claude", "-p",
        "--output-format", "stream-json",
        "--max-turns", str(max_turns),
        "--allowedTools", _CC_DEFAULT_ALLOWED_TOOLS,
        "--verbose",  # required for stream-json on recent CLI versions
        "--",
        prompt,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    last_text = ""
    total_turns = 0
    final_response: Optional[str] = None
    is_error = False

    async def _drain_stdout() -> None:
        nonlocal last_text, total_turns, final_response, is_error
        assert proc.stdout is not None
        async for raw_line in proc.stdout:
            if not raw_line:
                continue
            try:
                event = json.loads(raw_line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            etype = event.get("type")
            if etype == _CC_ASSISTANT:
                total_turns += 1
                # Collect text blocks defensively — the schema varies a
                # bit across CLI versions ("message.content" is a list
                # of {type, text} blocks).
                msg = event.get("message") or {}
                content = msg.get("content") or []
                if isinstance(content, list):
                    parts: list[str] = []
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "text":
                            parts.append(str(blk.get("text", "")))
                    if parts:
                        last_text = "\n".join(parts)
            elif etype == _CC_RESULT:
                # The CLI uses ``result`` for the final string, ``is_error``
                # for the success flag, ``num_turns`` for the authoritative
                # turn count.
                final_response = str(event.get("result", "") or "")
                is_error = bool(event.get("is_error", False))
                nt = event.get("num_turns")
                if isinstance(nt, int) and nt > 0:
                    total_turns = nt

    try:
        async with asyncio.timeout(timeout_s):
            await _drain_stdout()
            await proc.wait()
    except asyncio.TimeoutError:
        # Kill the runaway subprocess and re-raise so ``run`` labels
        # this as a timeout uniformly with the our_agent path.
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        raise

    # If the CLI exited without emitting a result line, surface the
    # stderr tail so the operator can debug.
    if final_response is None:
        stderr_bytes = b""
        if proc.stderr is not None:
            try:
                stderr_bytes = await proc.stderr.read()
            except Exception:
                stderr_bytes = b""
        stderr_tail = stderr_bytes.decode("utf-8", errors="replace")[-500:]
        return {
            "ok": False,
            "final_response": last_text,
            "total_turns": total_turns,
            "error": (
                f"claude CLI exited rc={proc.returncode} without a result line; "
                f"stderr_tail={stderr_tail!r}"
            ),
        }

    ok = (proc.returncode == 0) and not is_error
    return {
        "ok": ok,
        "final_response": final_response,
        "total_turns": total_turns,
        "error": None if ok else f"claude CLI is_error={is_error} rc={proc.returncode}",
    }


__all__ = [
    "AgentRunResult",
    "BackendUnavailable",
    "run",
]
