"""Source-agnostic trigger router — dispatch + cooldown + spawn + surface.

The router doesn't know about screen events vs feishu events. It:

  1. Looks up the rule for ``event["rule_id"]``.
  2. Validates ``event["source"]`` matches ``rule.source``.
  3. Asks the per-source matcher to re-validate that the event actually
     fits the rule's conditions (defensive — the producer side already
     matched but the rule yaml may have changed since).
  4. Applies per-rule cooldown.
  5. Renders the rule's prompt template against ``event["payload"]``.
  6. Spawns a one-shot agent session via the existing cron infrastructure.
  7. Surfaces the result through the ``notify`` callback when
     ``surface_type=user_notify``.

The cooldown store is shared across sources so a rule that fires from
multiple sources (rare but possible) still has a single budget.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional, Protocol

from . import loader as _loader
from .rule import TriggerRule

logger = logging.getLogger(__name__)


# =============================================================================
# Per-rule cooldown — in-memory, single-daemon-process scope.
# =============================================================================

class _CooldownStore:
    """Tracks last-fire timestamp per rule_id. Thread-safe."""

    def __init__(self) -> None:
        self._last_fired_ms: Dict[str, int] = {}
        self._lock = threading.Lock()

    def is_cool(self, rule_id: str, cooldown_seconds: int, *,
                now_ms: Optional[int] = None) -> bool:
        if cooldown_seconds <= 0:
            return True
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        with self._lock:
            last = self._last_fired_ms.get(rule_id)
        return last is None or (now - last) >= cooldown_seconds * 1000

    def mark_fired(self, rule_id: str, *, now_ms: Optional[int] = None) -> None:
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        with self._lock:
            self._last_fired_ms[rule_id] = now

    def reset(self) -> None:
        """Test helper — clear all timestamps."""
        with self._lock:
            self._last_fired_ms.clear()


_DEFAULT_COOLDOWN = _CooldownStore()


def cooldown_store() -> _CooldownStore:
    """Module-level singleton."""
    return _DEFAULT_COOLDOWN


# =============================================================================
# Source matcher registry
# =============================================================================

class SourceMatcher(Protocol):
    """Each source registers an object satisfying this protocol.

    The matcher's job: given a rule and an event payload, decide whether
    the event matches the rule's conditions. This is the only
    source-specific code path; everything else (cooldown, spawn,
    surface) is shared.
    """

    def match(self, rule: TriggerRule, event_payload: Dict[str, Any]) -> bool:
        ...


_MATCHERS: Dict[str, SourceMatcher] = {}


def register_source(name: str, matcher: SourceMatcher) -> None:
    """Register a matcher for a source. Idempotent (later registrations
    overwrite — useful for tests)."""
    _MATCHERS[name] = matcher
    logger.debug("triggers: registered source matcher for %r", name)


def _get_matcher(source: str) -> Optional[SourceMatcher]:
    return _MATCHERS.get(source)


def _connector_data_root() -> Path:
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        return Path(explicit).expanduser()
    try:
        from utils import get_hermes_home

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


def _source_desired_enabled(source: str) -> bool:
    connector_id = {
        "feishu": "feishu",
        "screen": "screen",
        "macos_pim": "macos_pim",
    }.get(source)
    if connector_id is None:
        return True
    try:
        from connectors.control_plane import connector_desired_enabled

        return connector_desired_enabled(_connector_data_root(), connector_id)
    except Exception:
        return True


# =============================================================================
# Prompt template — minimal ``{{var}}`` substitution.
# =============================================================================

_TEMPLATE_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")

# AX-derived payload keys are not surfaced to the LLM.
# ocr_text / window_title / url 仍然 render;focused_role / focused_value
# 在模板替换时变成空串,即便 rule template 写了 {{focused_role}} 也注不进 prompt。
_AX_PAYLOAD_KEYS_STRIPPED = frozenset({
    "focused_role",
    "focused_value",
    "ax_focused_role",
    "ax_focused_value",
})


def render_prompt(template: str, payload: Dict[str, Any]) -> str:
    """Replace ``{{var}}`` with payload[var] (str-coerced). Missing keys
    become empty string. AX-derived keys (focused_role / focused_value)
    always render as empty string regardless of payload contents."""
    def repl(m: re.Match) -> str:
        key = m.group(1)
        if key in _AX_PAYLOAD_KEYS_STRIPPED:
            return ""
        v = payload.get(key)
        return "" if v is None else str(v)
    return _TEMPLATE_RE.sub(repl, template)


# =============================================================================
# Result envelope
# =============================================================================

@dataclass
class TriggerResult:
    """Outcome of one trigger firing."""

    rule_id: str
    source: str
    decision: str  # "fired" / "cooldown_dropped" / "rule_missing" / "match_invalid" / "source_unknown" / "source_disabled" / "error"
    surface_type: str = ""
    session_id: str = ""
    final_response: str = ""
    error: str = ""
    # Producer-supplied event type. The router does not interpret it; the
    # value is passed through to the result envelope.
    event_type: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "source": self.source,
            "decision": self.decision,
            "surface_type": self.surface_type,
            "session_id": self.session_id,
            "final_response": self.final_response,
            "error": self.error,
            "event_type": self.event_type,
        }


NotifyCallback = Callable[[TriggerResult], None]


# =============================================================================
# Spawn helper — build a cron-style one-shot job
# =============================================================================

def _build_one_shot_job(
    rule: TriggerRule,
    rendered_prompt: str,
    *,
    fired_at_ms: int,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Build a synthetic cron-job dict to run via ``cron.scheduler.run_job``."""
    job_id = f"trigger.{rule.source}.{rule.id}.{fired_at_ms}"
    return {
        "id": job_id,
        "name": f"Trigger: {rule.source}/{rule.id}",
        "prompt": rendered_prompt,
        "model": _resolve_trigger_model(rule.source),
        # Memory tools (hermes-native: memory + memory_search + session_search)
        # must load so the trigger handler can query L2 sqlite + MEMORY.md.
        "skip_memory": False,
        "enabled_toolsets": ["focus_guardian"],
        "metadata": {
            "trigger_source": rule.source,
            "rule_id": rule.id,
            "surface_type": rule.surface_type,
            "fired_at_ms": fired_at_ms,
            "match_payload": payload,
        },
    }


def _resolve_trigger_model(source: str) -> str:
    """Pick the LLM model for trigger-style 1-shot prompts.

    Resolution order:
        1. ``config.json::hermes.models.trigger_<source>``  (e.g. trigger_feishu)
        2. ``config.json::hermes.models.screen_event``  (legacy alias for screen)
        3. ``config.json::hermes.models.heartbeat``  (sensible default)
    """
    from ..model_config import get_model
    # Legacy: screen-source rules used to read ``screen_event`` key.
    if source == "screen":
        return get_model("screen_event")
    # For new sources we don't have a per-source key yet; fall back to heartbeat.
    # Future: extend model_config to know about each source's key.
    return get_model("heartbeat")


# =============================================================================
# Public entry — handle one trigger event
# =============================================================================

def handle_trigger(
    event: Dict[str, Any],
    *,
    notify: Optional[NotifyCallback] = None,
    cooldown: Optional[_CooldownStore] = None,
    spawn: Optional[Callable[[Dict[str, Any]], Any]] = None,
) -> TriggerResult:
    """Process one trigger event. Source-agnostic.

    Args:
        event: envelope dict with at minimum ``source``, ``rule_id``,
            optionally ``fired_at_ms`` and ``payload``.
        notify: optional callback for ``surface_type=user_notify`` results.
        cooldown: cooldown store (defaults to module singleton).
        spawn: callable to run the one-shot agent job (defaults to
            ``cron.scheduler.run_job``).

    Returns:
        TriggerResult describing the outcome.
    """
    cd = cooldown or _DEFAULT_COOLDOWN
    rule_id = str(event.get("rule_id") or "")
    source = str(event.get("source") or "")
    # Prefer the envelope event type and fall back to the payload for
    # compatibility with older producers.
    event_type = str(
        event.get("event_type")
        or (event.get("payload") or {}).get("event_type")
        or ""
    )

    if not rule_id:
        return TriggerResult(
            rule_id="", source=source, decision="error",
            event_type=event_type,
            error="event missing rule_id",
        )
    if not source:
        return TriggerResult(
            rule_id=rule_id, source="", decision="error",
            event_type=event_type,
            error="event missing source",
        )

    rule = _loader.get_rule(rule_id)
    if rule is None:
        logger.info("trigger %s/%s: rule no longer exists", source, rule_id)
        return TriggerResult(rule_id=rule_id, source=source,
                             event_type=event_type,
                             decision="rule_missing")
    if not rule.enabled:
        return TriggerResult(rule_id=rule_id, source=source,
                             event_type=event_type,
                             decision="rule_missing",
                             surface_type=rule.surface_type,
                             error="rule is disabled")
    if rule.source != source:
        return TriggerResult(
            rule_id=rule_id, source=source, decision="error",
            event_type=event_type,
            error=f"rule.source={rule.source!r} != event.source={source!r}",
        )
    if not _source_desired_enabled(source):
        return TriggerResult(
            rule_id=rule_id,
            source=source,
            decision="source_disabled",
            event_type=event_type,
            surface_type=rule.surface_type,
            error=f"CONNECTOR_DISABLED: {source} is disabled",
        )

    matcher = _get_matcher(source)
    if matcher is None:
        return TriggerResult(
            rule_id=rule_id, source=source, decision="source_unknown",
            event_type=event_type,
            error=f"no matcher registered for source {source!r}",
        )

    payload = event.get("payload") or {}
    # Producers (mac-app side / feishu listener) may also pass
    # ``event_type`` and ``bundle_id`` at the envelope level; for
    # source matchers it's easier to see everything in payload so
    # we make the matcher's life simple.
    server_payload = dict(payload)
    if "event_type" in event and "event_type" not in server_payload:
        server_payload["event_type"] = event.get("event_type")
    if "bundle_id" in event and "bundle_id" not in server_payload:
        server_payload["bundle_id"] = event.get("bundle_id")

    try:
        ok = matcher.match(rule, server_payload)
    except Exception as exc:
        logger.exception("trigger %s/%s: matcher crashed: %s",
                         source, rule_id, exc)
        return TriggerResult(
            rule_id=rule_id, source=source, decision="error",
            event_type=event_type,
            surface_type=rule.surface_type,
            error=f"matcher crash: {type(exc).__name__}: {exc}",
        )
    if not ok:
        logger.info("trigger %s/%s: server-side match invalidated", source, rule_id)
        return TriggerResult(rule_id=rule_id, source=source,
                             event_type=event_type,
                             decision="match_invalid",
                             surface_type=rule.surface_type)

    raw_fired = event.get("fired_at_ms")
    fired_at_ms = (int(raw_fired) if raw_fired is not None
                   else int(time.time() * 1000))
    if not cd.is_cool(rule_id, rule.cooldown_seconds, now_ms=fired_at_ms):
        return TriggerResult(rule_id=rule_id, source=source,
                             event_type=event_type,
                             decision="cooldown_dropped",
                             surface_type=rule.surface_type)

    rendered = render_prompt(rule.prompt, payload)
    job_dict = _build_one_shot_job(
        rule, rendered, fired_at_ms=fired_at_ms, payload=payload,
    )
    cd.mark_fired(rule_id, now_ms=fired_at_ms)

    # Emit a ``trigger_match`` event so the trace UI can
    # show the rule firing and the payload that matched. We open a brief
    # ``trigger_<src>_<rule>`` session keyed on the synthetic job id so
    # the firing has a proper source (otherwise the emitter auto-creates
    # a source='auto' row). The actual spawned agent session is
    # tracked separately by the AIAgent's own run_conversation hook
    # under whatever session_id ``_default_spawn`` allocates from the
    # SessionStore; ``parent_session_id`` joins the two.
    _trigger_session_id = job_dict["id"]
    _trigger_source_bucket = f"trigger_{source}_{rule_id}"
    try:
        from observability.hot_path import (
            safe_emit_trigger_fire as _trace_emit_trigger_fire,
            safe_start_session as _trace_start_session,
        )
        _trace_start_session(
            _trigger_session_id, _trigger_source_bucket,
            model=None,
        )
        _trace_emit_trigger_fire(
            _trigger_session_id, source, rule_id,
            event_payload=payload,
            decision="fired",
            rule_source=rule.source,
            surface_type=rule.surface_type,
            fired_at_ms=fired_at_ms,
        )
    except Exception as _exc:
        logger.debug("trace trigger_fire emit failed (non-fatal): %s", _exc)

    runner = spawn or _default_spawn
    try:
        spawn_result = runner(job_dict)
    except Exception as exc:
        logger.exception("trigger %s/%s: spawn crashed: %s",
                         source, rule_id, exc)
        return TriggerResult(
            rule_id=rule_id, source=source, decision="error",
            event_type=event_type,
            surface_type=rule.surface_type,
            error=f"{type(exc).__name__}: {exc}",
        )

    # _default_spawn returns 5-tuple (ok, doc, final, err, session_id)
    # so the router can surface the SessionStore-allocated session_id
    # via TriggerResult — that's the handle the mac-app uses for
    # resume_session_id on user follow-up. External test spawns may still
    # return the legacy 4-tuple; we fall back to job_dict["id"] in that
    # case so existing tests keep working.
    if isinstance(spawn_result, tuple) and len(spawn_result) >= 5:
        ok, _doc, final_response, err, spawned_session_id = spawn_result[:5]
    else:
        ok, _doc, final_response, err = spawn_result
        spawned_session_id = job_dict["id"]

    result = TriggerResult(
        rule_id=rule_id,
        source=source,
        decision="fired" if ok else "error",
        surface_type=rule.surface_type,
        session_id=spawned_session_id,
        final_response=(final_response or "").strip(),
        event_type=event_type,
        error=(err or "") if not ok else "",
    )

    # Close the trigger session now that the spawned agent
    # has completed. The agent's own session_id (``spawned_session_id``)
    # is recorded as the ``final_response`` payload so the UI can deep-
    # link from the trigger row to the full agent trace.
    try:
        from observability.hot_path import safe_end_session as _trace_end_session
        _trace_end_session(
            _trigger_session_id,
            "success" if ok else "failed",
            final_response=spawned_session_id,
        )
    except Exception as _exc:
        logger.debug("trace trigger end_session failed (non-fatal): %s", _exc)

    if (
        notify is not None
        and result.decision == "fired"
        and rule.surface_type == "user_notify"
        and result.final_response
        and result.final_response.upper() != "[SILENT]"
    ):
        try:
            notify(result)
        except Exception as exc:
            logger.warning("trigger %s/%s: notify callback failed: %s",
                           source, rule_id, exc)

    return result


def _default_spawn(job_dict: Dict[str, Any]):
    """Default spawner for trigger-fired one-shots.

    Pre-allocates a ``Platform.TRIGGER`` session in the shared
    ``SessionStore`` (when a gateway runner is in-process), then delegates
    the actual agent run to ``cron.scheduler.run_job`` via its
    ``session_id_override`` / ``session_db_override`` knobs.

    The router is the **authoritative session manager** for trigger sessions
    — it owns the session_key namespace (``trigger:<source>:<rule_id>``)
    and surfaces the resulting ``session_id`` through ``TriggerResult`` so
    mac-app can use it as ``resume_session_id`` on user follow-up.

    Returns:
        5-tuple ``(success, full_output_doc, final_response, error, session_id)``.
        The fifth element carries the allocated session id.
        Existing tests that supply their own ``spawn=`` callback returning
        a 4-tuple keep working: ``handle_trigger`` falls back to
        ``job_dict["id"]`` when the spawn return is < 5 elements.

    Lazy imports keep this module loadable before the agent toolchain.
    """
    job_id = str(job_dict["id"])
    job_name = job_dict.get("name", job_id)
    trigger_source = (job_dict.get("metadata") or {}).get("trigger_source") or "unknown"

    # Pre-allocate a TRIGGER session in the shared SessionStore. When the
    # gateway runner isn't booted yet (test harness / pre-boot), we let
    # run_job allocate the session_id internally via _resolve_session_for_job.
    session_id_override: Optional[str] = None
    session_db_override: Any = None
    try:
        from gateway.run import _gateway_runner_ref  # type: ignore
        _runner = _gateway_runner_ref()
    except Exception:
        _runner = None

    _session_store = (
        getattr(_runner, "session_store", None) if _runner is not None else None
    )
    if _session_store is not None:
        try:
            from gateway.session import SessionSource  # type: ignore
            from gateway.config import Platform  # type: ignore
            src = SessionSource(
                platform=Platform.TRIGGER,
                chat_id=f"{trigger_source}:{job_id}",
                user_id="system",
                chat_name=job_name,
                chat_type="trigger",
            )
            entry = _session_store.get_or_create_session(src, force_new=True)
            session_id_override = entry.session_id
            session_db_override = _session_store._db
        except Exception as exc:
            logger.warning(
                "trigger spawn: SessionStore allocation failed (%s); "
                "falling back to run_job-internal session", exc,
            )

    from cron.scheduler import run_job  # type: ignore
    ok, doc, final_response, err = run_job(
        job_dict,
        session_id_override=session_id_override,
        session_db_override=session_db_override,
    )

    # When pre-allocation succeeded, resolved_session_id = SessionStore's
    # session_id (the canonical handle for resume). When it didn't (no
    # runner / SessionStore error), run_job allocated a session_id
    # internally, but it's not surfaced — we fall back to the synthetic
    # job_id so handle_trigger still gets a non-empty identifier.
    resolved_session_id = session_id_override or job_id
    return ok, doc, final_response, err, resolved_session_id


# =============================================================================
# Async wrapper for asyncio adapters (gateway/platforms/macapp_stdio.py)
# =============================================================================

async def handle_trigger_async(
    event: Dict[str, Any],
    *,
    notify: Optional[NotifyCallback] = None,
    cooldown: Optional[_CooldownStore] = None,
    spawn: Optional[Callable[[Dict[str, Any]], Any]] = None,
) -> TriggerResult:
    """Awaitable wrapper — runs the sync handler in a worker thread so the
    asyncio loop stays responsive during the multi-second LLM round-trip."""
    return await asyncio.to_thread(
        handle_trigger, event,
        notify=notify, cooldown=cooldown, spawn=spawn,
    )


__all__ = [
    "TriggerResult",
    "NotifyCallback",
    "SourceMatcher",
    "cooldown_store",
    "handle_trigger",
    "handle_trigger_async",
    "register_source",
    "render_prompt",
]
