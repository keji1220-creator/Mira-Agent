"""HelperAgentFactory — single source of truth for non-main LLM calls.

All "auxiliary" LLM tasks in this plugin (entity extraction, hourly
digest, daily dream) go through hermes's AIAgent — same architecture as
the main conversation, just with:

  - ephemeral_system_prompt = the task-specific markdown SP
  - skip_context_files=True  (don't auto-inject SOUL.md / AGENTS.md)
  - skip_memory=True          (don't auto-inject MEMORY.md / USER.md)
  - enabled_toolsets controlled per-task (entity/dream = [])
  - quiet_mode=True
  - save_trajectories=False

Heartbeat is not a helper-agent call; it runs as a native cron session via
the gateway scheduler.

Why a factory instead of new instances per call:
  AIAgent.__init__ does ~1.5s of startup work (system prompt assembly,
  tool registry probe, model resolution). Cheap if reused; expensive
  per-call. We cache one instance per named slot ("entity_extractor",
  "dream_hourly", "dream_daily", ...) and reset state between calls so
  messages don't accumulate.

Why one factory per FocusGuardianMemoryProvider (not module-global):
  The provider's lifecycle (initialize/shutdown) anchors the agent
  cache. Test isolation: a fresh provider gets a fresh factory.

Critical: between calls we set `agent.messages = []` and call
`reset_session_state()` to zero token counters. Without this, the
N-th hourly digest would carry the accumulated user/assistant from
the (N-1)-th call, producing nonsense.
"""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ============================================================
# Session-capture hook
# ============================================================
# Whoever owns this factory (typically FocusGuardianMemoryProvider) registers
# a callback that will be invoked once per .call() — after the LLM round-trip
# returns OR after the call raises. The callback's job is to write a row to
# agent_sessions in distilled.sqlite. We define the protocol as a TypedDict-
# ish dataclass so the call-site arity is stable; if we want to add a new
# field later (e.g. token usage), we can without touching every helper.

@dataclass
class HelperCallRecord:
    """One row of telemetry per HelperAgentFactory.call() invocation.

    `session_id` is generated up-front so callers (e.g. dream pipelines) can
    store it on related digests as an FK before the LLM
    response is even back. duration_ms is filled at the end of the call.
    """
    session_id: str
    slot: str
    session_type: str            # f"helper.{slot}"
    system_prompt: str
    user_message: str
    response: Optional[str]
    error: Optional[str]
    duration_ms: int
    model: Optional[str]
    parent_session_id: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)


SessionRecorder = Callable[[HelperCallRecord], None]


@dataclass
class HelperCallResult:
    """Returned from HelperAgentFactory.call(). Carries the response text +
    the session_id so callers can write FKs on related rows (e.g. digests).
    Backwards compat: `bool(result) is True` iff response was
    non-None — so existing `if (raw := factory.call(...)):` patterns
    continue to work because we accept HelperCallResult truthy → response
    is set."""
    response: Optional[str]
    session_id: str
    duration_ms: int
    model: Optional[str]
    error: Optional[str] = None

    def __bool__(self) -> bool:
        # Treat as truthy iff the call succeeded with a non-empty response.
        # Lets `if result:` shorten the common success check.
        return self.response is not None and self.response != ""


# ============================================================
# Config resolution per slot
# ============================================================

_DOUBAO_LITE_MODEL = "doubao-seed-2-0-lite-260428"
_VOLC_RESPONSES_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
_PRODUCT_KIMI_MODEL = "kimi-k2.7-code"
_STALE_KIMI_PRODUCT_MODELS = {"kimi-for-coding", "kimi-k2.6"}


def _read_config_json() -> Dict[str, Any]:
    p = Path.home() / ".focusguardian" / "config.json"
    if not p.exists():
        return {}
    try:
        import json
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def resolve_slot_api(slot: str) -> Tuple[Optional[str], Optional[str], str]:
    """Pick (api_key, base_url, model) for a named slot.

    Product beta defaults every helper slot to Kimi Open Platform. Legacy
    Doubao/OpenRouter helper providers are available only when
    ``FG_ENABLE_LEGACY_HELPER_PROVIDERS=1`` is set for debugging.

    Override via env:
      FG_HELPER_<SLOT>_API_KEY / FG_HELPER_<SLOT>_MODEL / FG_HELPER_<SLOT>_BASE_URL
    """
    SLOT = slot.upper()
    explicit_key = os.environ.get(f"FG_HELPER_{SLOT}_API_KEY")
    explicit_model = os.environ.get(f"FG_HELPER_{SLOT}_MODEL")
    explicit_base = os.environ.get(f"FG_HELPER_{SLOT}_BASE_URL")
    if explicit_key:
        return (
            explicit_key,
            _normalize_product_base_url(explicit_base),
            _normalize_product_model(explicit_model, slot),
        )

    cfg = _read_config_json()

    if slot == "commitments_extractor":
        volc_key, volc_base, volc_model = _resolve_volc_doubao_slot_api(
            cfg,
            explicit_model,
        )
        if volc_key:
            return volc_key, volc_base, volc_model

    product_key = _resolve_product_kimi_key(cfg)
    if product_key:
        return (
            product_key,
            _normalize_product_base_url(None),
            _normalize_product_model(explicit_model, slot),
        )

    if os.environ.get("FG_ENABLE_LEGACY_HELPER_PROVIDERS") == "1":
        legacy = _resolve_legacy_slot_api(slot, explicit_model, cfg)
        if legacy[0]:
            return legacy
    return None, None, ""


def _first_nonempty(*values: Any) -> Optional[str]:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _resolve_volc_doubao_slot_api(
    cfg: Dict[str, Any],
    explicit_model: Optional[str],
) -> Tuple[Optional[str], Optional[str], str]:
    volc = cfg.get("volc") if isinstance(cfg.get("volc"), dict) else {}
    vision = volc.get("vision") if isinstance(volc.get("vision"), dict) else {}
    api_key = _first_nonempty(
        os.environ.get("FG_DOUBAO_API_KEY"),
        os.environ.get("VOLC_VISION_API_KEY"),
        os.environ.get("VOLC_ARK_API_KEY"),
        os.environ.get("ARK_API_KEY"),
        vision.get("api_key"),
        volc.get("api_key"),
        _read_macos_keychain_password("MiraVolcVisionAPIKey"),
        _read_macos_keychain_password("MiraVolcArkAPIKey"),
    )
    if not api_key:
        return None, None, ""

    base_url = _first_nonempty(
        os.environ.get("FG_DOUBAO_BASE_URL"),
        os.environ.get("VOLC_VISION_BASE_URL"),
        vision.get("base_url"),
        volc.get("base_url"),
        _VOLC_RESPONSES_BASE_URL,
    )
    model_name = _first_nonempty(
        explicit_model,
        os.environ.get("FG_DOUBAO_MODEL"),
        os.environ.get("VOLC_VISION_MODEL"),
        vision.get("model"),
        volc.get("model"),
        _DOUBAO_LITE_MODEL,
    )
    return api_key, base_url, model_name or _DOUBAO_LITE_MODEL


def _resolve_product_kimi_key(cfg: Dict[str, Any]) -> Optional[str]:
    hermes = cfg.get("hermes") or {}
    hermes_provider = str(hermes.get("provider") or "").strip().lower()
    hermes_generic_key = (
        hermes.get("api_key")
        if hermes_provider in {"kimi", "moonshot", "kimi-cn", "moonshot-cn", "kimi-coding-cn", "kimi-open-platform", "kimi-platform"}
        else None
    )
    candidates = [
        os.environ.get("MOONSHOT_API_KEY"),
        os.environ.get("KIMI_CN_API_KEY"),
        os.environ.get("FG_API_KEY"),
        hermes.get("kimi_api_key"),
        hermes_generic_key,
        _read_macos_keychain_password("MiraKimiAPIKey"),
    ]
    for value in candidates:
        cleaned = _clean_product_kimi_key(value)
        if cleaned:
            return cleaned
    return None


def _clean_product_kimi_key(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    # Kimi Code membership keys are developer-agent credentials, not product
    # integration credentials. Product helper calls use Moonshot Open Platform.
    lowered = cleaned.lower()
    if not lowered.startswith("sk-"):
        return None
    if lowered.startswith("sk-kimi-"):
        return None
    return cleaned


def _normalize_product_base_url(base_url: Optional[str]) -> str:
    raw = (base_url or "").strip()
    if not raw:
        return "https://api.moonshot.cn/v1"
    normalized = raw.rstrip("/").lower()
    if normalized in {
        "https://api.kimi.com/coding",
        "https://api.kimi.com/coding/v1",
    } or "openrouter.ai" in normalized:
        return "https://api.moonshot.cn/v1"
    return raw


def _normalize_product_model(model: Optional[str], slot: str) -> str:
    raw = (model or "").strip()
    if raw and raw.lower() not in _STALE_KIMI_PRODUCT_MODELS:
        return raw
    try:
        from .model_config import get_model
        role = {
            "dream_hourly": "dream_hourly",
            "dream_daily": "dream_daily",
            "entity_extractor": "chat",
        }.get(slot, "chat")
        resolved = get_model(role)
        if (resolved or "").strip().lower() in _STALE_KIMI_PRODUCT_MODELS:
            return _PRODUCT_KIMI_MODEL
        return resolved
    except Exception:
        return _PRODUCT_KIMI_MODEL


def _read_macos_keychain_password(service: str) -> Optional[str]:
    try:
        from hermes_cli.auth import _read_macos_keychain_password as _read
    except Exception:
        return None
    return _read(service)


def _resolve_legacy_slot_api(
    slot: str,
    explicit_model: Optional[str],
    cfg: Dict[str, Any],
) -> Tuple[Optional[str], Optional[str], str]:
    cheap_slots = {"entity_extractor", "dream_hourly"}
    is_cheap = slot in cheap_slots

    if is_cheap:
        volc_key = (
            os.environ.get("FG_DOUBAO_API_KEY")
            or os.environ.get("VOLC_VISION_API_KEY")
            or cfg.get("volc", {}).get("vision", {}).get("api_key")
        )
        if volc_key:
            base = (cfg.get("volc", {}).get("vision", {}).get("base_url")
                    or "https://ark.cn-beijing.volces.com/api/v3")
            model = explicit_model or "doubao-seed-2-0-lite-260428"
            return volc_key, base, model
        or_key = (os.environ.get("OPENROUTER_API_KEY")
                  or cfg.get("hermes", {}).get("openrouter_api_key"))
        if or_key:
            return or_key, "https://openrouter.ai/api/v1", explicit_model or "deepseek/deepseek-chat"
        return None, None, ""

    or_key = (os.environ.get("OPENROUTER_API_KEY")
              or cfg.get("hermes", {}).get("openrouter_api_key"))
    if or_key:
        base = cfg.get("hermes", {}).get("base_url") or "https://openrouter.ai/api/v1"
        cfg_model = cfg.get("hermes", {}).get("model")
        return or_key, base, explicit_model or cfg_model or "deepseek/deepseek-v4-pro"
    return None, None, ""


# ============================================================
# Factory
# ============================================================

class HelperAgentFactory:
    """Lazy-init cache of AIAgent instances for auxiliary tasks.

    Use ``call(slot, ...)`` to reset state + run a single-shot chat.
    Use ``call_with_agent(slot, fn)`` if you need direct AIAgent access
    (e.g. for streaming callbacks).
    """

    def __init__(self, session_recorder: Optional[SessionRecorder] = None) -> None:
        self._agents: Dict[str, Any] = {}     # slot → AIAgent
        self._configs: Dict[str, Dict[str, Any]] = {}  # slot → init kwargs (for re-init if needed)
        self._lock = threading.Lock()
        # Optional hook called once per .call() to log session metadata. There
        # are no default subscribers.
        # tests / dev can leave it None.
        self._session_recorder: Optional[SessionRecorder] = session_recorder

    def set_session_recorder(self, recorder: Optional[SessionRecorder]) -> None:
        """Late binding for the recorder — convenient for the default global
        factory whose owner isn't known at construction time (tests, REPL)."""
        with self._lock:
            self._session_recorder = recorder

    def get_or_create(
        self,
        slot: str,
        *,
        ephemeral_system_prompt: str,
        enabled_toolsets: Optional[List[str]] = None,
        reasoning_disabled: bool = True,
    ) -> Optional[Any]:
        """Lazy-init the AIAgent for this slot. Returns None if api key missing.

        ``enabled_toolsets``:
            None → hermes default (all available)
            []   → no tools (single-shot generative call)
            [...] → whitelist
        """
        with self._lock:
            if slot in self._agents:
                return self._agents[slot]

            api_key, base_url, model = resolve_slot_api(slot)
            if not api_key:
                logger.warning("HelperAgent[%s] no API key — slot disabled", slot)
                return None

            try:
                from run_agent import AIAgent  # type: ignore
            except Exception as e:
                logger.error("HelperAgent[%s] cannot import AIAgent: %s", slot, e)
                return None

            reasoning_config = None
            if reasoning_disabled:
                # Doubao series uses body['thinking']={'type':'disabled'}; OpenRouter uses
                # reasoning_config. AIAgent supports both via reasoning_config — pass
                # 'effort: none' which disables for OpenRouter and is ignored otherwise.
                reasoning_config = {"enabled": False, "effort": "none"}

            try:
                agent = AIAgent(
                    base_url=base_url,
                    api_key=api_key,
                    model=model,
                    ephemeral_system_prompt=ephemeral_system_prompt,
                    skip_context_files=True,
                    skip_memory=True,
                    enabled_toolsets=(enabled_toolsets if enabled_toolsets is not None else []),
                    quiet_mode=True,
                    save_trajectories=False,
                    verbose_logging=False,
                    reasoning_config=reasoning_config,
                )
            except Exception as e:
                logger.exception("HelperAgent[%s] init failed: %s", slot, e)
                return None

            self._agents[slot] = agent
            self._configs[slot] = {
                "model": model,
                "base_url": base_url,
                "enabled_toolsets": enabled_toolsets,
            }
            logger.info("HelperAgent[%s] initialized (model=%s, toolsets=%s)",
                        slot, model, enabled_toolsets)
            return agent

    def call(
        self,
        slot: str,
        *,
        ephemeral_system_prompt: str,
        user_message: str,
        enabled_toolsets: Optional[List[str]] = None,
        reasoning_disabled: bool = True,
        parent_session_id: Optional[str] = None,
    ) -> Optional[str]:
        """Backwards-compat thin shim: returns response text or None.

        For sites that need the session_id (e.g. dream pipelines that FK
        digests to the LLM session), use ``call_full()`` instead.
        """
        result = self.call_full(
            slot=slot,
            ephemeral_system_prompt=ephemeral_system_prompt,
            user_message=user_message,
            enabled_toolsets=enabled_toolsets,
            reasoning_disabled=reasoning_disabled,
            parent_session_id=parent_session_id,
        )
        return result.response

    def call_full(
        self,
        slot: str,
        *,
        ephemeral_system_prompt: str,
        user_message: str,
        enabled_toolsets: Optional[List[str]] = None,
        reasoning_disabled: bool = True,
        parent_session_id: Optional[str] = None,
    ) -> HelperCallResult:
        """Single-shot call: reset state → chat → return rich result.

        Always emits a session-recorder row (one per call), even if the slot
        is unavailable or the call raises. The session_id is generated up
        front so the result can be referenced by FK from related rows.
        """
        session_id = "sess_" + uuid.uuid4().hex[:16]
        t0 = time.time()
        agent = self.get_or_create(
            slot,
            ephemeral_system_prompt=ephemeral_system_prompt,
            enabled_toolsets=enabled_toolsets,
            reasoning_disabled=reasoning_disabled,
        )
        if agent is None:
            duration_ms = int((time.time() - t0) * 1000)
            self._record(HelperCallRecord(
                session_id=session_id, slot=slot,
                session_type=f"helper.{slot}",
                system_prompt=ephemeral_system_prompt,
                user_message=user_message,
                response=None, error="no_api_key_or_init_failed",
                duration_ms=duration_ms,
                model=self.model_for_slot(slot),
                parent_session_id=parent_session_id,
            ))
            return HelperCallResult(
                response=None, session_id=session_id, duration_ms=duration_ms,
                model=self.model_for_slot(slot), error="no_api_key_or_init_failed",
            )

        # Reset state — critical so prior call doesn't contaminate this one
        try:
            agent.messages = []
            if hasattr(agent, "reset_session_state"):
                agent.reset_session_state()
        except Exception as e:
            logger.warning("HelperAgent[%s] reset failed: %s", slot, e)

        response: Optional[str] = None
        err: Optional[str] = None
        try:
            response = agent.chat(user_message)
        except Exception as e:
            logger.warning("HelperAgent[%s] chat failed: %s", slot, e)
            err = f"{type(e).__name__}: {e}"
        duration_ms = int((time.time() - t0) * 1000)
        self._record(HelperCallRecord(
            session_id=session_id, slot=slot,
            session_type=f"helper.{slot}",
            system_prompt=ephemeral_system_prompt,
            user_message=user_message,
            response=response, error=err,
            duration_ms=duration_ms,
            model=self.model_for_slot(slot),
            parent_session_id=parent_session_id,
        ))
        return HelperCallResult(
            response=response, session_id=session_id, duration_ms=duration_ms,
            model=self.model_for_slot(slot), error=err,
        )

    def _record(self, record: HelperCallRecord) -> None:
        """Fire the session_recorder hook. Recorder failures must not poison
        the helper call — they're logged + swallowed."""
        recorder = None
        with self._lock:
            recorder = self._session_recorder
        if recorder is None:
            return
        try:
            recorder(record)
        except Exception as e:
            logger.warning("HelperAgent session_recorder failed (non-fatal): %s", e)

    def model_for_slot(self, slot: str) -> Optional[str]:
        """Return the model string for an initialized slot, or None."""
        with self._lock:
            cfg = self._configs.get(slot)
            return cfg.get("model") if cfg else None

    def shutdown(self) -> None:
        """Release agent instances. Idempotent."""
        with self._lock:
            for slot, agent in list(self._agents.items()):
                try:
                    if hasattr(agent, "shutdown"):
                        agent.shutdown()
                except Exception as e:
                    logger.debug("HelperAgent[%s] shutdown ignored: %s", slot, e)
            self._agents.clear()
            self._configs.clear()


# ============================================================
# Module-level convenience for one-off scripts/tests
# ============================================================

_DEFAULT_FACTORY: Optional[HelperAgentFactory] = None


def default_factory() -> HelperAgentFactory:
    """A single shared factory for convenience usage (tests, dev).
    Production code should hold a factory instance per provider lifetime."""
    global _DEFAULT_FACTORY
    if _DEFAULT_FACTORY is None:
        _DEFAULT_FACTORY = HelperAgentFactory()
    return _DEFAULT_FACTORY
