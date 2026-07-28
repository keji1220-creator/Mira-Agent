"""Legacy screen-source matcher retained for compatibility tests and migration.

The production screen path does not use this matcher. The Swift
``ScreenTriggerEngine`` is a pure emitter, and the daemon dispatches its
normalized events through ``triggers.engine``. Swift currently emits only:

* ``app_activated``
* ``focused_window_changed``

This module remains importable because the legacy
``plugins.memory.focus_guardian.triggers`` package, old YAML inspection tools,
and regression tests still reference it. Its AX ``condition`` evaluator is
legacy-only; the active generic matcher does not evaluate that block.

Compatibility rule shape::

    when:
      app: <bundle_id>
      event: app_activated | focused_window_changed
      condition:                  # legacy-only; not an active-engine feature
        window_title_contains: "Figma"
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict

from ..rule import TriggerRule
from ..router import register_source

logger = logging.getLogger(__name__)


# Legacy compatibility vocabulary. Keep the public symbol for old callers, but
# do not present these AX fields as capabilities of ``triggers.engine``.
SUPPORTED_CONDITIONS: Dict[str, Dict[str, str]] = {
    "ax_unread_at_mention": {
        "type": "int_compare",
        "doc": "Legacy-only AX condition; not evaluated by the active trigger engine.",
    },
    "ax_text_contains": {
        "type": "string_substring",
        "doc": "Legacy-only AX condition; not evaluated by the active trigger engine.",
    },
    "ax_focused_role": {
        "type": "string_equals",
        "doc": "Legacy-only AX condition; not evaluated by the active trigger engine.",
    },
    "idle_seconds": {
        "type": "int_compare",
        "doc": "Legacy-only AX condition; not evaluated by the active trigger engine.",
    },
    "window_title_contains": {
        "type": "string_substring",
        "doc": (
            "Legacy condition-block spelling. New rules may instead use the "
            "active generic matcher key when.window_title_contains."
        ),
    },
}

# Despite the compatibility-era symbol name, expose only event types the
# current Swift emitter can actually produce.
SUPPORTED_EVENTS = {
    "app_activated": "The target app became active.",
    "focused_window_changed": "The focused or main window changed.",
}

_COMPARATOR_RE = re.compile(r"^\s*(>=|<=|==|!=|>|<)\s*(-?\d+(?:\.\d+)?)\s*$")


# =============================================================================
# Legacy condition evaluators
# =============================================================================

def match_condition(field_: str, expected: str, payload: Dict[str, Any]) -> bool:
    """Evaluate one compatibility-only AX condition.

    This helper is retained for old package callers and regression tests. The
    active ``triggers.engine.match`` path does not call it.
    """
    spec = SUPPORTED_CONDITIONS.get(field_)
    if not spec:
        return False
    actual = payload.get(field_)
    kind = spec["type"]
    if kind == "int_compare":
        m = _COMPARATOR_RE.match(str(expected))
        if not m:
            try:
                return float(actual) == float(expected)
            except (TypeError, ValueError):
                return False
        op, threshold = m.group(1), float(m.group(2))
        try:
            v = float(actual)
        except (TypeError, ValueError):
            return False
        if op == ">":  return v > threshold
        if op == "<":  return v < threshold
        if op == ">=": return v >= threshold
        if op == "<=": return v <= threshold
        if op == "==": return v == threshold
        if op == "!=": return v != threshold
        return False
    if kind == "string_substring":
        if not isinstance(actual, str):
            return False
        return str(expected).lower() in actual.lower()
    if kind == "string_equals":
        return str(actual) == str(expected)
    return False


# =============================================================================
# Legacy matcher
# =============================================================================

class _ScreenMatcher:
    """Compatibility matcher; production screen events use ``triggers.engine``."""

    def match(self, rule: TriggerRule, payload: Dict[str, Any]) -> bool:
        if rule.source != "screen":
            return False
        when = rule.when
        expected_event = when.get("event")
        expected_app = when.get("app")
        if expected_event and payload.get("event_type") != expected_event:
            return False
        if expected_app and payload.get("bundle_id") != expected_app:
            return False
        condition = when.get("condition") or {}
        for field_, expected in condition.items():
            if not match_condition(field_, str(expected), payload):
                return False
        return True


_INSTANCE = _ScreenMatcher()

# Self-register only with the legacy compatibility router imported by
# ``plugins.memory.focus_guardian.triggers``.
register_source("screen", _INSTANCE)


__all__ = [
    "SUPPORTED_CONDITIONS",
    "SUPPORTED_EVENTS",
    "match_condition",
]
