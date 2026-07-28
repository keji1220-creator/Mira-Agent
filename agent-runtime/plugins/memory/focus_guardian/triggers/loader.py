"""Legacy-compatibility rule loader.

The production daemon engine is ``triggers.engine`` and reads the canonical
``~/.focusguardian/triggers.yaml`` store. This module belongs to the older
``plugins.memory.focus_guardian.triggers`` package and remains for migration,
inspection tools, and regression tests.

In addition to ``triggers.yaml``, this compatibility loader reads the retired
``screen_triggers.yaml`` v0 filename. Existing installs may still have rows
there with no ``source`` field, so they are auto-coerced to ``source: screen``
in memory without rewriting the file. Loading a legacy row does not make an
obsolete event or AX condition available to the active engine.

New rules must be written to ``triggers.yaml`` with an explicit ``source``.

Path resolution:
    Both compatibility paths live under ``$FG_DATA_ROOT`` (default
    ``~/.focusguardian/``). ``FG_DATA_ROOT`` is honored for test isolation.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from .rule import TriggerRule

logger = logging.getLogger(__name__)


# =============================================================================
# Path resolution
# =============================================================================

def _data_root() -> Path:
    explicit = os.environ.get("FG_DATA_ROOT")
    root = Path(explicit).expanduser() if explicit else Path.home() / ".focusguardian"
    root.mkdir(parents=True, exist_ok=True)
    return root


def get_rules_path() -> Path:
    """Return the canonical YAML path. New rules go here."""
    return _data_root() / "triggers.yaml"


def get_legacy_screen_rules_path() -> Path:
    """Return the retired v0 filename used only for compatibility migration."""
    return _data_root() / "screen_triggers.yaml"


# =============================================================================
# Legacy normalization — v0 row → v1 row (no file rewrite, in-memory only)
# =============================================================================

def normalize_legacy_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Coerce a v0 screen row with no ``source`` into the v1 envelope.

    Older rows may carry a top-level ``condition`` block. It is preserved so
    migration and inspection are lossless, but the production
    ``triggers.engine`` matcher does not evaluate legacy AX conditions.

    Already-v1 rows with ``source`` set pass through unchanged.
    """
    if row.get("source"):
        return row  # already v1

    normalized: Dict[str, Any] = dict(row)
    when = dict(normalized.pop("when", None) or {})

    # Two compatibility shapes:
    #   - v0a: app/event live under `when`.
    #   - v0b: app/event were placed at top level.
    if "app" not in when and "app" in normalized:
        when["app"] = normalized.pop("app")
    if "event" not in when and "event" in normalized:
        when["event"] = normalized.pop("event")

    # Preserve the retired top-level condition spelling during migration.
    cond = normalized.pop("condition", None)
    if cond is not None and "condition" not in when:
        when["condition"] = cond

    # Only call this a v0 screen row if it actually has the v0 markers
    # (app + event). Otherwise leave it untouched and let TriggerRule
    # validation raise its own clear error about missing source.
    if when.get("app") and when.get("event"):
        normalized["source"] = "screen"
        normalized["when"] = when
        return normalized

    # Not recognizable as legacy v0 → return original; caller will see the
    # "source required" validation error.
    return row


# =============================================================================
# Loader
# =============================================================================

def _read_yaml(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    try:
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or []
    except yaml.YAMLError as exc:
        logger.error("triggers loader: yaml parse failed for %s: %s", path, exc)
        return []
    if not isinstance(data, list):
        logger.error("triggers loader: %s is not a yaml list (got %s)",
                     path, type(data).__name__)
        return []
    return [r for r in data if isinstance(r, dict)]


def load_rules() -> List[TriggerRule]:
    """Read canonical plus legacy files for compatibility inspection.

    Rule IDs are de-duplicated keeping the first occurrence. Canonical v1 rows
    win over legacy rows on collision.
    """
    v1_path = get_rules_path()
    legacy_path = get_legacy_screen_rules_path()

    v1_rows = _read_yaml(v1_path)
    legacy_rows = _read_yaml(legacy_path)

    if legacy_rows:
        logger.info(
            "triggers loader: %d legacy rows in %s (will coerce to source=screen). "
            "Consider migrating to %s.",
            len(legacy_rows), legacy_path.name, v1_path.name,
        )

    seen: set[str] = set()
    rules: List[TriggerRule] = []

    for src_label, rows in [("v1", v1_rows), ("legacy", legacy_rows)]:
        for row in rows:
            normalized = normalize_legacy_row(row) if src_label == "legacy" else row
            try:
                rule = TriggerRule.from_yaml_row(normalized)
            except ValueError as exc:
                logger.warning("triggers loader: invalid row in %s: %s",
                               src_label, exc)
                continue
            if rule.id in seen:
                logger.warning(
                    "triggers loader: duplicate rule id %r (kept first); "
                    "later occurrence in %s ignored",
                    rule.id, src_label,
                )
                continue
            seen.add(rule.id)
            rules.append(rule)

    return rules


def get_rule(rule_id: str) -> Optional[TriggerRule]:
    """Return one compatibility rule by id, or ``None`` when missing."""
    for rule in load_rules():
        if rule.id == rule_id:
            return rule
    return None


__all__ = [
    "load_rules",
    "get_rule",
    "get_rules_path",
    "get_legacy_screen_rules_path",
    "normalize_legacy_row",
]
