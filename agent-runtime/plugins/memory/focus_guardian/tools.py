"""Focus Guardian plugin tool schemas and handlers.

The current authoring path is the source-agnostic ``register_trigger`` tool,
backed by ``triggers.engine.rule_store``. Trigger execution is experimental,
off by default, and requires ``MIRA_TRIGGER_ENGINE_ENABLED=1``.

The legacy-named screen CRUD tools remain registered for compatibility with
older prompts and YAML. They must not be read as a statement that the current
Swift emitter evaluates YAML or AX conditions: Swift is a pure emitter, the
daemon owns matching, and current screen events are limited to
``app_activated`` and ``focused_window_changed``. Legacy AX condition blocks
may be preserved in stored rows, but the active generic matcher ignores them
and they never count as a safe narrowing discriminator.

The L2 SQLite query path lives in the Hermes-native
``tools/memory_search_tool.py`` (``memory_search`` LLM tool). Dream jobs are
normal Hermes Agent runs resolved through ``hourly_dream`` / ``daily_dream``
RunProfiles, not Focus Guardian wrapper tools.

All handlers return a JSON string for the legacy Hermes contract.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict, List

from .store import DistilledStore

logger = logging.getLogger(__name__)


# ============================================================
# Tool schemas (OpenAI function calling format — Hermes wraps)
# ============================================================

TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "register_trigger",
        "description": (
            "Add or update one source-agnostic trigger rule in "
            "~/.focusguardian/triggers.yaml through triggers.engine.rule_store. "
            "This is the recommended authoring path. Trigger execution is "
            "experimental and disabled unless MIRA_TRIGGER_ENGINE_ENABLED=1. "
            "Returns: {ok, id, rule:{...}} or {ok:false, error}."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "Stable rule identifier. Auto-generated if omitted.",
                },
                "source": {
                    "type": "string",
                    "description": "Trigger source, e.g. screen, feishu, or macos_pim.",
                },
                "when": {
                    "type": "object",
                    "description": (
                        "Conditions interpreted by the active generic matcher. "
                        "For screen rules, narrow with event plus app/bundle_id; "
                        "do not use a legacy AX condition block."
                    ),
                    "additionalProperties": True,
                },
                "prompt": {
                    "type": "string",
                    "description": "User message handed to the agent when matched.",
                },
                "cooldown_seconds": {"type": "integer", "default": 60},
                "backend": {"type": "string", "default": "our_agent"},
                "surface_type": {
                    "type": "string",
                    "enum": ["user_notify", "memory_only", "silent_action"],
                    "default": "user_notify",
                },
                "enabled": {"type": "boolean", "default": True},
                "overwrite": {"type": "boolean", "default": False},
            },
            "required": ["source", "when", "prompt"],
        },
    },
    # Legacy-named screen helpers. Writes still land in canonical
    # ~/.focusguardian/triggers.yaml. Python compatibility readers may inspect
    # the retired screen_triggers.yaml file for migration; Swift reads neither
    # file and emits raw events over the local socket.
    {
        "name": "register_screen_trigger",
        "description": (
            "Compatibility adapter for adding a screen rule to "
            "~/.focusguardian/triggers.yaml. Prefer register_trigger. The "
            "current Swift emitter produces only app_activated and "
            "focused_window_changed, and execution is disabled unless "
            "MIRA_TRIGGER_ENGINE_ENABLED=1. Returns: {ok, id, rule:{...}} "
            "or {ok:false, error}."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "Stable rule identifier. Auto-generated if omitted.",
                },
                "surface_type": {
                    "type": "string",
                    "enum": ["user_notify", "memory_only", "silent_action"],
                    "default": "user_notify",
                },
                "when": {
                    "type": "object",
                    "properties": {
                        "app": {
                            "type": "string",
                            "description": "macOS bundle identifier of the target app.",
                        },
                        "event": {
                            "type": "string",
                            "enum": [
                                "app_activated",
                                "focused_window_changed",
                            ],
                        },
                    },
                    "required": ["app", "event"],
                },
                "condition": {
                    "type": "object",
                    "deprecated": True,
                    "description": (
                        "Legacy migration input only. It may be preserved in "
                        "YAML but is ignored by the active generic matcher and "
                        "does not narrow a rule. Do not set it for new rules."
                    ),
                    "additionalProperties": {"type": ["string", "number", "boolean"]},
                },
                "prompt": {
                    "type": "string",
                    "description": "User message handed to the agent when matched.",
                },
                "cooldown_seconds": {
                    "type": "integer",
                    "description": "Anti-flood. Minimum 60s; default 300s.",
                    "minimum": 60,
                    "default": 300,
                },
                "enabled": {"type": "boolean", "default": True},
                "overwrite": {
                    "type": "boolean",
                    "description": "Replace an existing rule with the same id.",
                    "default": False,
                },
            },
            "required": ["when", "prompt"],
        },
    },
    {
        "name": "list_screen_triggers",
        "description": (
            "Compatibility listing for source=screen rules. Reads canonical "
            "triggers.yaml plus the retired screen_triggers.yaml filename for "
            "migration visibility; this does not make obsolete events or AX "
            "conditions active. Returns: {ok, rules: [...]}."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "delete_screen_trigger",
        "description": (
            "Compatibility helper that removes one screen rule by id from "
            "canonical or retired migration storage. Returns: "
            "{ok, removed: true|false}."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "fg_list_supported_screen_conditions",
        "description": (
            "Compatibility introspection for the retired AX condition "
            "vocabulary. Returned conditions are marked legacy_only and are "
            "not evaluated by the active trigger engine. Returned events are "
            "limited to app_activated and focused_window_changed. Prefer "
            "register_trigger for new rules."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
]


def _schemas_for_registration() -> List[Dict[str, Any]]:
    return list(TOOL_SCHEMAS)


# ============================================================
# Handlers
# ============================================================

def _ok(payload: Any) -> str:
    return json.dumps({"ok": True, "result": payload}, ensure_ascii=False, default=str)


def _err(msg: str) -> str:
    return json.dumps({"ok": False, "error": msg}, ensure_ascii=False)


# ============================================================
# Trigger CRUD + compatibility introspection
# ============================================================

def handle_register_trigger(distilled: DistilledStore, args: Dict[str, Any]) -> str:
    """Add or update one current rule through the active engine store."""
    from triggers.engine.rule_store import register_rule

    row: Dict[str, Any] = {
        "source": args.get("source"),
        "when": args.get("when") or {},
        "prompt": args.get("prompt"),
        "surface_type": args.get("surface_type") or "user_notify",
        "cooldown_seconds": int(args.get("cooldown_seconds") or 60),
        "backend": args.get("backend") or "our_agent",
        "enabled": bool(args.get("enabled", True)),
        "created_by": args.get("created_by") or "agent",
    }
    if args.get("id"):
        row["id"] = args["id"]
    try:
        rule = register_rule(row, overwrite=bool(args.get("overwrite", False)))
    except KeyError as e:
        return _err(str(e))
    except ValueError as e:
        return _err(f"invalid rule: {e}")
    except Exception as e:
        logger.exception("register_trigger crashed: %s", e)
        return _err(f"register failed: {type(e).__name__}: {e}")
    return _ok({"id": rule.id, "rule": rule.to_dict()})


def handle_register_screen_trigger(distilled: DistilledStore, args: Dict[str, Any]) -> str:
    """Translate legacy-shaped arguments into a canonical active-engine row.

    ``condition`` is accepted only to preserve old callers' data. The active
    generic matcher ignores that nested block; new callers should use
    ``register_trigger`` with generic ``when`` keys.
    """
    when = args.get("when") or {}
    if not isinstance(when, dict) or not when.get("app") or not when.get("event"):
        return _err("when.app and when.event are both required")
    prompt_text = (args.get("prompt") or "").strip()
    if not prompt_text:
        return _err("prompt is required (non-empty string)")

    rule_when: Dict[str, Any] = {"app": when["app"], "event": when["event"]}
    condition = args.get("condition")
    if condition:
        rule_when["condition"] = condition

    row: Dict[str, Any] = {
        "source": "screen",
        "when": rule_when,
        "prompt": prompt_text,
        "surface_type": args.get("surface_type") or "user_notify",
        "cooldown_seconds": int(args.get("cooldown_seconds") or 300),
        "enabled": bool(args.get("enabled", True)),
        "created_by": "agent",
        "backend": args.get("backend") or "our_agent",
        "overwrite": bool(args.get("overwrite", False)),
    }
    if args.get("id"):
        row["id"] = args["id"]
    return handle_register_trigger(distilled, row)


def handle_list_screen_triggers(distilled: DistilledStore, args: Dict[str, Any]) -> str:
    """Return compatibility-visible source=screen rows."""
    from . import triggers as _tr
    try:
        rules = [r for r in _tr.list_rules() if r.source == "screen"]
    except Exception as e:
        logger.exception("list_screen_triggers crashed: %s", e)
        return _err(f"list failed: {type(e).__name__}: {e}")
    return _ok({"rules": [r.to_yaml_row() for r in rules]})


def handle_delete_screen_trigger(distilled: DistilledStore, args: Dict[str, Any]) -> str:
    """Remove one compatibility-visible screen rule by id."""
    from . import triggers as _tr
    rid = (args.get("id") or "").strip()
    if not rid:
        return _err("id is required")
    try:
        removed = _tr.delete_rule(rid)
    except Exception as e:
        logger.exception("delete_screen_trigger crashed: %s", e)
        return _err(f"delete failed: {type(e).__name__}: {e}")
    return _ok({"removed": removed, "id": rid})


def handle_list_supported_screen_conditions(
    distilled: DistilledStore,
    args: Dict[str, Any],
) -> str:
    """Describe legacy AX vocabulary without advertising it as active."""
    from .triggers import store as _store
    from .triggers.sources import screen as _screen_src

    conditions = [
        {
            "field": k,
            "type": v["type"],
            "description": v["doc"],
            "legacy_only": True,
            "active": False,
        }
        for k, v in _screen_src.SUPPORTED_CONDITIONS.items()
    ]
    events = [
        {"event": k, "description": v, "active": True}
        for k, v in _screen_src.SUPPORTED_EVENTS.items()
    ]
    return _ok({
        "status": "legacy_condition_vocabulary_only",
        "active_matcher": "triggers.engine.match",
        "conditions": conditions,
        "events": events,
        "surface_types": list(_store.SUPPORTED_SURFACE_TYPES),
        "cooldown_min_seconds": _store.MIN_COOLDOWN_SECONDS,
        "cooldown_default_seconds": _store.DEFAULT_COOLDOWN_SECONDS,
    })


# Registry: tool name → handler
TOOL_HANDLERS: Dict[str, Callable[..., str]] = {
    "register_trigger": handle_register_trigger,
    "register_screen_trigger": handle_register_screen_trigger,
    "list_screen_triggers": handle_list_screen_triggers,
    "delete_screen_trigger": handle_delete_screen_trigger,
    "fg_list_supported_screen_conditions": handle_list_supported_screen_conditions,
}


def _make_registry_handler(handler: Callable[..., str]) -> Callable[[Dict[str, Any]], str]:
    """Adapt legacy FG handler signature ``(distilled, args)`` to registry."""
    def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
        return handler(None, args or {})

    return _handler


def _requirements_available() -> bool:
    return True


def register(registry: Any = None) -> None:
    """Register current and compatibility tools in the FG toolset."""
    if registry is None:
        from tools.registry import registry as default_registry
        registry = default_registry

    for schema in _schemas_for_registration():
        name = schema["name"]
        handler = TOOL_HANDLERS.get(name)
        if handler is None:
            continue
        registry.register(
            name=name,
            toolset="focus_guardian",
            schema=schema,
            handler=_make_registry_handler(handler),
            check_fn=_requirements_available,
            emoji="🧠",
            max_result_size_chars=20_000,
        )


# Preserved for backward import compatibility; query tools now live in the
# Hermes-native memory_search path.
SCREEN_AWARE_TOOLS: set = set()
