"""Compatibility CRUD for ``triggers.yaml`` and retired screen-rule storage.

The current Agent-facing writer is ``triggers.engine.rule_store``. This module
remains for old list/delete callers, migration from ``screen_triggers.yaml``,
and regression tests.

For compatibility it still validates the older source-specific screen shape.
Only ``app_activated`` and ``focused_window_changed`` are accepted as current
screen events. Legacy AX ``condition`` keys may be preserved for old callers,
but they are not evaluated by the active generic matcher.

Atomic writes use a temporary file plus ``os.replace`` so Python readers never
observe a partial YAML document. The Swift screen layer is a pure emitter and
does not watch or read either YAML file.
"""
from __future__ import annotations

import logging
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

from .loader import (
    _read_yaml,
    get_legacy_screen_rules_path,
    get_rules_path,
    normalize_legacy_row,
)
from .rule import (
    DEFAULT_COOLDOWN_SECONDS,
    KNOWN_SOURCES,
    MIN_COOLDOWN_SECONDS,
    SUPPORTED_SURFACE_TYPES,
    TriggerRule,
)

logger = logging.getLogger(__name__)


# =============================================================================
# Compatibility ``when`` validators
# =============================================================================

WhenValidator = Callable[[Dict[str, Any]], None]

_VALIDATORS: Dict[str, WhenValidator] = {}


def register_when_validator(source: str, validator: WhenValidator) -> None:
    """Register a compatibility source validator. Idempotent."""
    _VALIDATORS[source] = validator


def _validate_screen_when(when: Dict[str, Any]) -> None:
    """Validate the compatibility screen shape.

    The legacy condition vocabulary is accepted for lossless old-client
    handling; it is not an active-engine capability.
    """
    from .sources.screen import SUPPORTED_CONDITIONS, SUPPORTED_EVENTS

    app = when.get("app")
    event = when.get("event")
    if not app or not isinstance(app, str):
        raise ValueError("when.app is required (bundle_id string)")
    if not event or not isinstance(event, str):
        raise ValueError("when.event is required")
    if event not in SUPPORTED_EVENTS:
        raise ValueError(
            f"when.event={event!r} not in current emitted set "
            f"{sorted(SUPPORTED_EVENTS)}"
        )
    condition = when.get("condition") or {}
    if not isinstance(condition, dict):
        raise ValueError("when.condition must be a mapping")
    for k, v in condition.items():
        if k not in SUPPORTED_CONDITIONS:
            raise ValueError(
                f"legacy when.condition[{k!r}] not in compatibility set "
                f"{sorted(SUPPORTED_CONDITIONS)}"
            )
        if not isinstance(v, (str, int, float, bool)):
            raise ValueError(
                f"when.condition[{k!r}] must be a scalar (got {type(v).__name__})"
            )


register_when_validator("screen", _validate_screen_when)


# =============================================================================
# YAML round-trip helpers
# =============================================================================

_WRITE_LOCK = threading.Lock()


def _write_yaml_atomic(path: Path, rows: List[Dict[str, Any]]) -> None:
    """Rewrite YAML atomically using a sibling temporary file."""
    text = yaml.safe_dump(
        rows, allow_unicode=True, sort_keys=False, default_flow_style=False,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with _WRITE_LOCK:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)


# =============================================================================
# Validation + normalization
# =============================================================================

def _validate_rule_dict(rule: Dict[str, Any]) -> None:
    """Validate a compatibility rule before writing it."""
    source = rule.get("source")
    if not source or not isinstance(source, str):
        raise ValueError("source is required (e.g. 'screen', 'feishu')")

    prompt = rule.get("prompt")
    if not prompt or not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt is required (non-empty string)")

    when = rule.get("when") or {}
    if not isinstance(when, dict):
        raise ValueError("when must be a mapping")

    surface_type = rule.get("surface_type", "user_notify")
    if surface_type not in SUPPORTED_SURFACE_TYPES:
        raise ValueError(
            f"surface_type={surface_type!r} not in {SUPPORTED_SURFACE_TYPES}"
        )

    cooldown_seconds = int(rule.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS))
    if cooldown_seconds < MIN_COOLDOWN_SECONDS:
        raise ValueError(
            f"cooldown_seconds={cooldown_seconds} below minimum "
            f"{MIN_COOLDOWN_SECONDS}s (anti-flood)"
        )

    validator = _VALIDATORS.get(source)
    if validator is not None:
        validator(when)


def _normalize_for_write(rule: Dict[str, Any]) -> Dict[str, Any]:
    """Build a stable compatibility row and fill audit defaults."""
    out: Dict[str, Any] = dict(rule)

    # Auto-id: ``<source>_<bundle_or_event>_<random>``
    if not out.get("id"):
        source = out["source"]
        when = out.get("when") or {}
        bundle = (when.get("app") or "unknown").split(".")[-1]
        ev = when.get("event") or "event"
        out["id"] = f"{source}_{bundle}_{ev}_{uuid.uuid4().hex[:6]}"

    if not out.get("created_at"):
        out["created_at"] = (
            datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        )

    # Preserve old condition values in their normalized string form.
    when = dict(out.get("when") or {})
    condition = when.get("condition")
    if isinstance(condition, dict):
        when["condition"] = {k: str(v) for k, v in condition.items()}
        out["when"] = when

    out.setdefault("surface_type", "user_notify")
    out.setdefault("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS)
    out.setdefault("enabled", True)
    out.setdefault("created_by", "agent")
    return out


# =============================================================================
# Public compatibility CRUD
# =============================================================================

def list_rules() -> List[TriggerRule]:
    """List canonical and retired-file rows through the compatibility loader."""
    from .loader import load_rules
    return load_rules()


def register_rule(rule: Dict[str, Any], *, overwrite: bool = False) -> TriggerRule:
    """Persist one compatibility rule to canonical ``triggers.yaml``.

    If the id already exists in the canonical or retired filename and
    ``overwrite`` is false, raise ``KeyError``. Overwriting migrates a matching
    retired-file row into the canonical store.
    """
    _validate_rule_dict(rule)
    normalized = _normalize_for_write(rule)

    trigger_rule = TriggerRule.from_yaml_row(normalized)
    rid = trigger_rule.id

    v1_path = get_rules_path()
    legacy_path = get_legacy_screen_rules_path()

    v1_rows = _read_yaml(v1_path)
    legacy_rows = _read_yaml(legacy_path)

    existing_v1 = next((r for r in v1_rows if r.get("id") == rid), None)
    existing_legacy = next((r for r in legacy_rows if r.get("id") == rid), None)
    if (existing_v1 is not None or existing_legacy is not None) and not overwrite:
        raise KeyError(
            f"rule id {rid!r} already exists "
            f"(pass overwrite=True to replace)"
        )

    new_row = trigger_rule.to_yaml_row()

    if existing_v1 is not None:
        v1_rows = [new_row if r.get("id") == rid else r for r in v1_rows]
    else:
        v1_rows = v1_rows + [new_row]
    _write_yaml_atomic(v1_path, v1_rows)

    if existing_legacy is not None:
        legacy_rows = [r for r in legacy_rows if r.get("id") != rid]
        _write_yaml_atomic(legacy_path, legacy_rows)

    return trigger_rule


def delete_rule(rule_id: str) -> bool:
    """Remove a rule from canonical or retired compatibility storage."""
    if not rule_id:
        return False

    v1_path = get_rules_path()
    legacy_path = get_legacy_screen_rules_path()
    removed = False

    v1_rows = _read_yaml(v1_path)
    new_v1 = [r for r in v1_rows if r.get("id") != rule_id]
    if len(new_v1) != len(v1_rows):
        _write_yaml_atomic(v1_path, new_v1)
        removed = True

    legacy_rows = _read_yaml(legacy_path)
    new_legacy = [r for r in legacy_rows if r.get("id") != rule_id]
    if len(new_legacy) != len(legacy_rows):
        _write_yaml_atomic(legacy_path, new_legacy)
        removed = True

    return removed


def get_rule(rule_id: str) -> Optional[TriggerRule]:
    """Return one compatibility-visible rule by id."""
    from .loader import get_rule as _loader_get_rule
    return _loader_get_rule(rule_id)


def get_triggers_path() -> Path:
    """Return the canonical rule path."""
    return get_rules_path()


__all__ = [
    "register_when_validator",
    "register_rule",
    "delete_rule",
    "list_rules",
    "get_rule",
    "get_triggers_path",
    "DEFAULT_COOLDOWN_SECONDS",
    "MIN_COOLDOWN_SECONDS",
    "SUPPORTED_SURFACE_TYPES",
]
