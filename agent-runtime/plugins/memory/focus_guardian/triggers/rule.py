"""Compatibility TriggerRule dataclass.

The active production schema is ``triggers.engine.rule_store.Rule``. This
older dataclass remains for migration, observability readers, and tests under
``plugins.memory.focus_guardian.triggers``.

The outer envelope is shared across sources; compatibility-specific match
fields live under ``when``. A current screen-shaped row looks like::

    - id: my_rule
      source: screen
      surface_type: user_notify
      prompt: "..."
      cooldown_seconds: 300
      enabled: true
      when:
        app: com.apple.dt.Xcode
        event: app_activated
      created_at: 2026-05-11T18:00:00+08:00
      created_by: agent

The current Swift emitter produces only ``app_activated`` and
``focused_window_changed``. Old rows may still contain an AX ``condition``
mapping; the compatibility loader preserves it losslessly, but the active
generic matcher does not evaluate that legacy block.

Rows with no ``source`` field and an old top-level ``app`` + ``event`` shape
are coerced for migration by ``loader.normalize_legacy_row``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict


DEFAULT_COOLDOWN_SECONDS = 300
MIN_COOLDOWN_SECONDS = 60
SUPPORTED_SURFACE_TYPES = ("user_notify", "memory_only", "silent_action")
KNOWN_SOURCES = ("screen", "feishu", "notion", "slack", "google")


@dataclass
class TriggerRule:
    """One compatibility rule; production uses ``triggers.engine.Rule``."""

    id: str
    source: str
    prompt: str
    when: Dict[str, Any] = field(default_factory=dict)
    surface_type: str = "user_notify"
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS
    enabled: bool = True
    created_at: str = ""
    created_by: str = "agent"

    @classmethod
    def from_yaml_row(cls, row: Dict[str, Any]) -> "TriggerRule":
        """Build from a parsed YAML row and validate envelope fields.

        Callers should pre-normalize old rows with
        ``loader.normalize_legacy_row``.
        """
        rid = row.get("id")
        if not rid or not isinstance(rid, str):
            raise ValueError("rule.id is required (non-empty string)")

        source = row.get("source")
        if not source or not isinstance(source, str):
            raise ValueError(
                f"rule {rid!r}: 'source' is required (one of {KNOWN_SOURCES} "
                "or your own registered source)"
            )

        prompt = row.get("prompt")
        if not prompt or not isinstance(prompt, str):
            raise ValueError(f"rule {rid!r}: 'prompt' is required (non-empty string)")

        when = row.get("when") or {}
        if not isinstance(when, dict):
            raise ValueError(f"rule {rid!r}: 'when' must be a dict")

        surface_type = row.get("surface_type", "user_notify")
        if surface_type not in SUPPORTED_SURFACE_TYPES:
            raise ValueError(
                f"rule {rid!r}: surface_type must be one of "
                f"{SUPPORTED_SURFACE_TYPES} (got {surface_type!r})"
            )

        cooldown_seconds = int(row.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS))
        if cooldown_seconds < MIN_COOLDOWN_SECONDS:
            cooldown_seconds = MIN_COOLDOWN_SECONDS

        return cls(
            id=rid,
            source=source,
            prompt=prompt,
            when=when,
            surface_type=surface_type,
            cooldown_seconds=cooldown_seconds,
            enabled=bool(row.get("enabled", True)),
            created_at=row.get("created_at", "") or "",
            created_by=row.get("created_by", "agent") or "agent",
        )

    def to_yaml_row(self) -> Dict[str, Any]:
        """Round-trip to a YAML-friendly compatibility row."""
        return {
            "id": self.id,
            "source": self.source,
            "surface_type": self.surface_type,
            "prompt": self.prompt,
            "when": dict(self.when),
            "cooldown_seconds": self.cooldown_seconds,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "created_by": self.created_by,
        }


__all__ = [
    "TriggerRule",
    "DEFAULT_COOLDOWN_SECONDS",
    "MIN_COOLDOWN_SECONDS",
    "SUPPORTED_SURFACE_TYPES",
    "KNOWN_SOURCES",
]
