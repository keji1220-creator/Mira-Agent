"""Legacy Focus Guardian trigger package.

The production event pipeline lives in top-level ``triggers.engine``:

    canonical ~/.focusguardian/triggers.yaml
      -> generic match
      -> connector/readiness gate
      -> cooldown
      -> XML prompt
      -> Hermes AIAgent with RunProfile(trigger)

The macOS ``ScreenTriggerEngine`` is a pure emitter and currently sends only
``app_activated`` and ``focused_window_changed``. Trigger execution is
experimental and disabled unless ``MIRA_TRIGGER_ENGINE_ENABLED=1``.

This older package remains importable for migration from the retired
``screen_triggers.yaml`` filename, compatibility list/delete helpers,
observability readers, and regression tests. Its per-source AX condition
matcher is not the active production matcher.

Compatibility surface:

    TriggerRule
    TriggerResult
    load_rules()
    get_rule(rule_id)
    handle_trigger(event)
    handle_trigger_async()
    register_source(name, matcher)
    cooldown_store()
    register_rule(dict)
    delete_rule(id)
"""
from __future__ import annotations

from .rule import TriggerRule
from .loader import load_rules, get_rule, get_rules_path
from .router import (
    TriggerResult,
    NotifyCallback,
    cooldown_store,
    handle_trigger,
    handle_trigger_async,
    register_source,
    render_prompt,
)
from .store import (
    register_rule,
    delete_rule,
    list_rules,
    get_triggers_path,
)

# Register matchers only with this compatibility router.
from .sources import screen as _screen_source  # noqa: F401
from .sources import feishu as _feishu_source  # noqa: F401
from .sources import obsidian as _obsidian_source  # noqa: F401


__all__ = [
    "TriggerRule",
    "TriggerResult",
    "NotifyCallback",
    "cooldown_store",
    "handle_trigger",
    "handle_trigger_async",
    "register_source",
    "load_rules",
    "get_rule",
    "get_rules_path",
    "render_prompt",
    "register_rule",
    "delete_rule",
    "list_rules",
    "get_triggers_path",
]
