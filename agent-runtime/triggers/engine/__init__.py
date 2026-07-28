"""Trigger engine — source-agnostic event → rule → agent dispatcher.

Public entry point: :func:`handle_event`. Callers (gateway adapters,
in-process source listeners and scheduled scanners) push a
normalized event envelope in; the engine matches it against the live
rule set, applies cooldown, builds the prompt, and dispatches to the
rule's backend (``our_agent`` or ``claude_code``).

This module owns ORCHESTRATION only. The data layers — rule storage,
matching, cooldown, prompt rendering, agent execution — each live in a
sibling module so they can be tested + replaced independently:

* :mod:`triggers.engine.rule_store`   — YAML CRUD + ``Rule`` dataclass
* :mod:`triggers.engine.match`        — event → matching rules
* :mod:`triggers.engine.cooldown`     — per-rule fire gate
* :mod:`triggers.engine.prompt_build` — XML prompt composer
* :mod:`triggers.engine.agent_runner` — backend dispatch + trace write

The top-level ``handle_event`` is the **only** function the rest of the
codebase should import. Everything else is an implementation detail.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from .agent_runner import AgentRunResult, run as run_agent
from .cooldown import allow as cooldown_allow, record_fire
from .match import match
from .prompt_build import build as build_prompt
from .rule_store import Rule, load_rules

logger = logging.getLogger(__name__)


def _connector_data_root() -> Path:
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        return Path(explicit).expanduser()
    try:
        from hermes_constants import get_hermes_home

        hermes_home = get_hermes_home()
        default_hermes_home = Path.home() / ".hermes"
        if (
            hermes_home != default_hermes_home
            or (hermes_home / "config.json").exists()
            or hermes_home.name == ".focusguardian"
        ):
            return hermes_home
    except Exception:
        pass
    return Path.home() / ".focusguardian"


def _source_connector_ids(source: str) -> tuple[str, ...]:
    normalized = str(source or "").strip().lower()
    if normalized == "feishu":
        return ("feishu",)
    if normalized == "screen":
        return ("screen",)
    if normalized == "macos_pim":
        return ("macos_pim", "calendar", "reminders")
    return ()


def _feishu_auth_configured() -> bool:
    """Return True when local lark-cli auth is configured enough to run."""
    path = Path.home() / ".lark-cli" / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    apps = data.get("apps") if isinstance(data, dict) else None
    if not isinstance(apps, list):
        return False
    for app in apps:
        if not isinstance(app, dict):
            continue
        users = app.get("users")
        if not isinstance(users, list):
            continue
        for user in users:
            if not isinstance(user, dict):
                continue
            if str(user.get("userOpenId") or user.get("userName") or "").strip():
                return True
    return False


def _trigger_source_enabled(source: str) -> bool:
    normalized = str(source or "").strip().lower()
    connector_ids = _source_connector_ids(source)
    if not connector_ids:
        return True
    try:
        from connectors.control_plane import connector_desired_enabled

        root = _connector_data_root()
        if connector_ids[0] == "macos_pim":
            desired_enabled = connector_desired_enabled(root, "macos_pim") and (
                connector_desired_enabled(root, "calendar")
                or connector_desired_enabled(root, "reminders")
            )
        else:
            desired_enabled = all(connector_desired_enabled(root, cid) for cid in connector_ids)
    except Exception as exc:
        logger.warning(
            "trigger handle_event: connector gate failed for source=%s: %s",
            source, exc,
        )
        return False
    if not desired_enabled:
        return False
    if normalized == "feishu" and not _feishu_auth_configured():
        logger.info(
            "trigger handle_event: source unauthorized, skipping source=%s",
            source,
        )
        return False
    return True


def _record_failed_trigger_diagnostic(
    trace_writer: Any,
    *,
    rule: Rule,
    error: str,
) -> str:
    if trace_writer is None:
        return ""
    session_id = f"trigger_{rule.id}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
    started_at_ms = int(time.time() * 1000)
    try:
        trace_writer.record_trace_session(
            session_id=session_id,
            source=f"trigger:{rule.source}",
            started_at_ms=started_at_ms,
            jsonl_path=f"/dev/null/trigger-{session_id}.jsonl",
            rule_id=rule.id,
            backend=rule.backend or "our_agent",
        )
    except Exception as exc:
        logger.warning(
            "trigger diagnostic trace start failed for rule=%s session=%s: %s",
            rule.id, session_id, exc,
        )
        return ""

    update_fn = getattr(trace_writer, "update_trace_session_end", None)
    if update_fn is not None:
        try:
            update_fn(
                session_id=session_id,
                ended_at_ms=int(time.time() * 1000),
                outcome="failed",
                final_response_preview=error,
                total_turns=0,
            )
        except Exception as exc:
            logger.warning(
                "trigger diagnostic trace end failed for rule=%s session=%s: %s",
                rule.id, session_id, exc,
            )
    return session_id


async def handle_event(
    event: dict,
    *,
    agent_factory: Optional[Callable[[], Any]] = None,
    trace_writer: Optional[Any] = None,
    max_turns: int = 6,
    timeout_s: float = 60.0,
    rules: Optional[list[Rule]] = None,
) -> list[AgentRunResult]:
    """Top-level entry. Match → cooldown → prompt → agent for one event.

    Args:
        event: Normalized event envelope. At minimum::

            {"source": "<src>", "type": "<event_type>",
             "time": "<iso8601>", "payload": {...}}

            See ``triggers.engine.match`` for the matching semantics.
        agent_factory: Forwarded to ``agent_runner.run`` for the
            ``our_agent`` backend. Production wiring closes over
            the long-lived ``MacappStdioAdapter._agent``.
        trace_writer: Duck-typed object with ``record_trace_session(...)``
            (and optionally ``update_trace_session_end(...)``).
            Production code passes the storage helper; tests
            pass a MagicMock.
        max_turns: Per-run agent turn ceiling. Default 6 mirrors what
            the legacy cron one-shots used.
        timeout_s: Per-run wall-clock timeout. Default 60s is generous
            for one trigger fire; aggressive multi-rule events can
            cap individual rules without starving the whole batch.
        rules: Optional pre-loaded rule list. When None we
            ``load_rules()`` fresh from the yaml. Tests pass a list
            here to keep the rule store off the filesystem.

    Returns:
        One ``AgentRunResult`` per rule that actually fired (matched +
        passed cooldown). Empty when no rules matched, all matches were
        cooled down, or rule loading itself failed.

    Failure semantics:
        * No raises. Every internal error becomes either a logged warning
          (top-level: rule load fail, no matches, all cooled down) or
          an ``AgentRunResult`` with ``ok=False`` (per-rule failures).
        * The result list is the ground truth for "what fired"; an empty
          list with no exception means "we looked but nothing matched
          or everything was throttled".
    """
    results: list[AgentRunResult] = []

    try:
        rule_list = rules if rules is not None else load_rules()
    except Exception as exc:
        logger.exception("trigger handle_event: load_rules failed: %s", exc)
        return results

    try:
        matched = match(event, rule_list)
    except Exception as exc:
        logger.exception("trigger handle_event: match failed: %s", exc)
        return results

    if not matched:
        logger.debug(
            "trigger handle_event: 0 rules matched source=%s type=%s",
            event.get("source"), event.get("type"),
        )
        return results

    event_source = str(event.get("source") or "")
    if not _trigger_source_enabled(event_source):
        logger.info(
            "trigger handle_event: source disabled, skipping source=%s type=%s matched=%d",
            event.get("source"), event.get("type"), len(matched),
        )
        return results

    for rule in matched:
        try:
            if not cooldown_allow(rule.id, rule.cooldown_seconds):
                logger.info(
                    "trigger %s/%s: cooldown active, skipping",
                    rule.source, rule.id,
                )
                continue

            # ``record_fire`` BEFORE prompt_build / agent run.
            #
            # Rationale: a malformed rule whose prompt_build raises (bad
            # template, unhashable payload, ...) would otherwise re-fire
            # every event of the same shape with zero cooldown, since
            # the old position recorded the fire only after a successful
            # prompt_build. That turned one broken rule into a log-storm
            # at screen-activation cadence.
            #
            # Trade-off: an agent exception now also burns the cooldown
            # window. We accept that — a broken rule firing once per
            # cooldown beats firing once per event, and the failed
            # AgentRunResult still surfaces the error to the caller.
            record_fire(rule.id)

            try:
                prompt = build_prompt(event, rule)
            except Exception as exc:
                error = f"prompt_build: {type(exc).__name__}: {exc}"
                logger.exception(
                    "trigger %s/%s: prompt_build failed: %s",
                    rule.source, rule.id, exc,
                )
                session_id = _record_failed_trigger_diagnostic(
                    trace_writer,
                    rule=rule,
                    error=error,
                )
                results.append(AgentRunResult(
                    rule_id=rule.id,
                    backend=rule.backend or "our_agent",
                    session_id=session_id,
                    ok=False,
                    final_response="",
                    error=error,
                ))
                continue

            result = await run_agent(
                rule, event, prompt,
                agent_factory=agent_factory,
                trace_writer=trace_writer,
                max_turns=max_turns,
                timeout_s=timeout_s,
            )
            result.surface_type = rule.surface_type or "user_notify"
            results.append(result)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            logger.exception(
                "trigger handle_event: per-rule loop crashed for %s: %s",
                rule.id, exc,
            )
            session_id = _record_failed_trigger_diagnostic(
                trace_writer,
                rule=rule,
                error=error,
            )
            results.append(AgentRunResult(
                rule_id=rule.id,
                backend=rule.backend or "our_agent",
                session_id=session_id,
                ok=False,
                final_response="",
                error=error,
                surface_type=rule.surface_type or "diagnostic",
            ))

    return results


__all__ = [
    "AgentRunResult",
    "handle_event",
]
