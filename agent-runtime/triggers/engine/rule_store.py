"""Rule store — YAML-backed CRUD for trigger rules.

The store provides:

- **Shared envelope with fail-closed screen constraints.** The matcher
  interprets ``when`` generically, while registration and loading reject
  unsafe screen rules that rely only on an ignored legacy condition or name
  an event the current Swift emitter cannot produce.
- **Soft delete.** ``soft_delete`` sets ``deleted_at`` instead of
  rewriting the file without the row, so the yaml stays an audit log
  of every rule the agent ever proposed (good for "why did this
  surface?" questions later).
- **Backend field.** Each rule carries ``backend`` (default
  ``"our_agent"``) so the engine can route a rule to ``claude_code`` /
  ``codex`` without a YAML migration.
- **Updated_at on every upsert.** So mac-app file watchers can detect
  in-place changes cheaply.

Atomic writes use the tmp+rename pattern so the mac-app's mtime poller
never sees a half-written file.
"""
from __future__ import annotations

import os
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import yaml


# Canonical user-facing yaml filename. Callers may pass ``path=...`` to all
# public functions to override (used by tests with tmp_path). The default path
# is resolved at call time so tests and daemon launches can isolate state with
# ``FG_DATA_ROOT`` after module import.
YAML_FILENAME = "triggers.yaml"
MIN_COOLDOWN_SECONDS = 60
SUPPORTED_SURFACE_TYPES = ("user_notify", "memory_only", "silent_action")
SUPPORTED_SOURCES = (
    "screen",
    "feishu",
    "macos_pim",
    "memory",
)
SUPPORTED_SCREEN_EVENTS = frozenset({
    "app_activated",
    "focused_window_changed",
})
SOURCES_REQUIRING_NARROWING = frozenset({"feishu", "macos_pim", "memory"})
USER_SCOPED_EVENT_ONLY_RULES = frozenset({
    # Feishu's first beta template is "someone mentioned me". The event
    # producer already scopes this to the current user, so requiring another
    # keyword/chat discriminator makes the product template impossible to save.
    ("feishu", "im_mention"),
})
_NON_NARROWING_KEYS = frozenset({"event", "condition"})
_OPERATOR_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("_contains", "contains"),
    ("_gte", "gte"),
    ("_lte", "lte"),
    ("_ne", "ne"),
    ("_in", "in"),
    ("_gt", "gt"),
    ("_lt", "lt"),
)


# Backwards-compat: rows missing these keys get filled at load time.
_DEFAULTS = {
    "when": dict,
    "prompt": str,
    "cooldown_seconds": lambda: 60,
    "backend": lambda: "our_agent",
    "enabled": lambda: True,
    "created_at": str,
    "created_by": lambda: "user",
    "updated_at": str,
    "deleted_at": lambda: None,
}


# Process-wide write lock. Yaml writes are infrequent (agent + user
# edits, not high-frequency) so global locking is fine and simpler
# than per-path.
_WRITE_LOCK = threading.Lock()


def _now_iso() -> str:
    """ISO8601 with local-zone offset, seconds precision."""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _slug_part(value: Any, fallback: str = "event") -> str:
    raw = str(value or fallback).strip().lower()
    out = []
    for ch in raw:
        if ch.isalnum():
            out.append(ch)
        elif ch in {"-", "_", ".", " "}:
            out.append("_")
    slug = "".join(out).strip("_")
    return slug or fallback


def _split_operator_key(key: str) -> tuple[str, str | None]:
    for suffix, op_name in _OPERATOR_SUFFIXES:
        if key.endswith(suffix) and len(key) > len(suffix):
            return key[: -len(suffix)], op_name
    return key, None


def _has_narrowing_condition(when: dict[str, Any]) -> bool:
    for raw_key, value in when.items():
        key = str(raw_key or "").strip()
        if not key:
            continue
        base_key, op_name = _split_operator_key(key)
        if base_key in _NON_NARROWING_KEYS:
            continue
        if op_name == "ne":
            continue
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, (list, tuple, set, dict)) and len(value) == 0:
            continue
        return True
    return False


def _has_screen_safe_condition(when: dict[str, Any]) -> bool:
    """Return True when an active matcher clause narrows a screen rule.

    ``event`` alone is too broad. The legacy nested ``condition`` field is
    ignored by the active matcher, so it must never count as a discriminator.
    """
    return _has_narrowing_condition(when)


def _is_user_scoped_event_only_rule(source: str, when: dict[str, Any]) -> bool:
    if set(when.keys()) != {"event"}:
        return False
    event = str(when.get("event") or "").strip()
    return (source, event) in USER_SCOPED_EVENT_ONLY_RULES


@dataclass
class Rule:
    """One trigger rule. Outer envelope is source-agnostic; ``when`` is
    the source-specific match conditions (interpreted by ``match.py``).

    Field ordering matters for ``to_dict`` round-trip — we keep the
    yaml row in a stable, human-readable order: id → source → enabled
    → prompt → when → cooldown → backend → audit fields.
    """

    id: str
    source: str
    when: dict[str, Any] = field(default_factory=dict)
    prompt: str = ""
    cooldown_seconds: int = 60
    backend: str = "our_agent"        # "our_agent" | "claude_code"
    enabled: bool = True
    created_at: str = ""              # ISO8601
    created_by: Literal["user", "agent"] = "user"
    updated_at: str = ""
    deleted_at: str | None = None
    # Legacy compatibility — older yaml had this; ignored but tolerated.
    surface_type: str | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Rule":
        """Tolerant constructor: ignores unknown fields, fills missing
        defaults. Raises on missing required ``id`` / ``source``."""
        if not isinstance(d, dict):
            raise ValueError(f"rule must be a dict, got {type(d).__name__}")
        rid = d.get("id")
        if not rid or not isinstance(rid, str):
            raise ValueError("rule.id is required (non-empty string)")
        source = d.get("source")
        if not source or not isinstance(source, str):
            raise ValueError(f"rule {rid!r}: 'source' is required (non-empty string)")

        # Pull recognised fields with light coercion. Anything not in
        # the recognised set is dropped — keeps the dataclass closed.
        return cls(
            id=rid,
            source=source,
            when=dict(d.get("when") or {}),
            prompt=str(d.get("prompt", "") or ""),
            cooldown_seconds=int(d.get("cooldown_seconds", 60)),
            backend=str(d.get("backend", "our_agent") or "our_agent"),
            enabled=bool(d.get("enabled", True)),
            created_at=str(d.get("created_at", "") or ""),
            created_by=d.get("created_by", "user") or "user",
            updated_at=str(d.get("updated_at", "") or ""),
            deleted_at=d.get("deleted_at"),
            surface_type=d.get("surface_type"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Yaml-serialisable dict. ``None`` values for optional fields
        are kept (so soft_delete shows up as ``deleted_at: <iso>``
        on disk for audit)."""
        out = asdict(self)
        # Drop legacy field if not set, to keep new rules clean.
        if out.get("surface_type") is None:
            out.pop("surface_type", None)
        return out


# ─────────────────────────────────────────────────────────────────────────────
# YAML I/O helpers
# ─────────────────────────────────────────────────────────────────────────────

def default_yaml_path() -> Path:
    root = os.environ.get("FG_DATA_ROOT")
    base = Path(root).expanduser() if root else Path.home() / ".focusguardian"
    return base / YAML_FILENAME


def _resolve_path(path: Path | None) -> Path:
    return Path(path) if path is not None else default_yaml_path()


def _read_rows(path: Path) -> list[dict[str, Any]]:
    """Read the yaml file as a list of dicts. Missing file → []. Empty
    file → []. Malformed (non-list) → []."""
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    if not raw.strip():
        return []
    try:
        loaded = yaml.safe_load(raw)
    except yaml.YAMLError:
        return []
    if loaded is None:
        return []
    if not isinstance(loaded, list):
        # Defensive: legacy callers occasionally wrote a single dict.
        return []
    return [r for r in loaded if isinstance(r, dict)]


def _write_rows_atomic(path: Path, rows: list[dict[str, Any]]) -> None:
    """Write yaml atomically (.tmp + os.replace). Creates parent dir
    if missing."""
    text = yaml.safe_dump(
        rows, allow_unicode=True, sort_keys=False, default_flow_style=False
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with _WRITE_LOCK:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────

def all_rules(path: Path | None = None) -> list[Rule]:
    """Every rule in the file, including disabled and soft-deleted.

    Useful for admin / audit views. The trigger engine itself wants
    ``load_rules`` instead, which filters.
    """
    p = _resolve_path(path)
    rows = _read_rows(p)
    rules: list[Rule] = []
    for row in rows:
        try:
            rules.append(Rule.from_dict(row))
        except ValueError:
            # Skip malformed rows silently — they shouldn't have been
            # written by us, and refusing to load the whole file because
            # of one bad row would brick the agent.
            continue
    return rules


def load_rules(path: Path | None = None) -> list[Rule]:
    """Return enabled, non-deleted rules that are safe for active matching.

    Malformed legacy screen rows remain visible through ``all_rules`` for
    migration/audit, but they cannot enter the live matcher.
    """
    return [
        r for r in all_rules(path)
        if r.enabled
        and r.deleted_at is None
        and (
            r.source != "screen"
            or (
                _has_screen_safe_condition(r.when)
                and (
                    r.when.get("event") is None
                    or r.when.get("event") in SUPPORTED_SCREEN_EVENTS
                )
            )
        )
    ]


def get_rule(rule_id: str, path: Path | None = None) -> Rule | None:
    """Single-rule lookup by id. Includes disabled / deleted (caller
    decides whether to honour those)."""
    for r in all_rules(path):
        if r.id == rule_id:
            return r
    return None


def upsert_rule(rule: Rule, path: Path | None = None) -> None:
    """Insert or replace a rule by id. Always sets ``updated_at`` to
    now. Sets ``created_at`` on first insert if absent."""
    p = _resolve_path(path)
    rows = _read_rows(p)

    now = _now_iso()
    rule.updated_at = now
    if not rule.created_at:
        rule.created_at = now

    new_row = rule.to_dict()
    found = False
    for i, r in enumerate(rows):
        if r.get("id") == rule.id:
            rows[i] = new_row
            found = True
            break
    if not found:
        rows.append(new_row)

    _write_rows_atomic(p, rows)


def rule_from_input(row: dict[str, Any], *, created_by: str = "user") -> Rule:
    """Build a validated Rule from API/tool input.

    The envelope is shared across sources. Screen rules additionally fail
    closed on unsupported emitted events and ignored legacy-only conditions.
    """
    if not isinstance(row, dict):
        raise ValueError("rule must be a mapping")
    source = row.get("source")
    if not source or not isinstance(source, str):
        raise ValueError("source is required (non-empty string)")
    source_clean = source.strip().lower()
    if source_clean not in SUPPORTED_SOURCES:
        raise ValueError(
            f"unsupported source {source_clean!r}; supported sources: "
            f"{', '.join(SUPPORTED_SOURCES)}"
        )
    when = row.get("when") or {}
    if not isinstance(when, dict):
        raise ValueError("when must be a mapping")
    if not when:
        raise ValueError("when must include at least one match condition")
    enabled = bool(row.get("enabled", True))
    screen_event = when.get("event")
    if (
        source_clean == "screen"
        and screen_event is not None
        and screen_event not in SUPPORTED_SCREEN_EVENTS
    ):
        raise ValueError(
            f"unsupported screen event {screen_event!r}; supported events: "
            f"{', '.join(sorted(SUPPORTED_SCREEN_EVENTS))}"
        )
    if source_clean == "screen" and enabled and not _has_screen_safe_condition(when):
        raise ValueError(
            "screen trigger rule is too broad; add a specific discriminator "
            "such as app, bundle_id, window_title_contains, ocr_text_contains, "
            "url_contains, or another actively matched payload field"
        )
    if (
        source_clean in SOURCES_REQUIRING_NARROWING
        and not _has_narrowing_condition(when)
        and not _is_user_scoped_event_only_rule(source_clean, when)
    ):
        raise ValueError(
            f"{source_clean} trigger rule is too broad; add a specific "
            "discriminator such as keyword_contains, chat_id, calendar_id, "
            "path_contains, or another source payload field"
        )
    prompt = row.get("prompt")
    if not prompt or not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt is required (non-empty string)")
    surface_type = row.get("surface_type")
    if surface_type is not None and surface_type not in SUPPORTED_SURFACE_TYPES:
        raise ValueError(
            f"surface_type={surface_type!r} not in {SUPPORTED_SURFACE_TYPES}"
        )
    cooldown_seconds = int(row.get("cooldown_seconds", 60))
    if cooldown_seconds < MIN_COOLDOWN_SECONDS:
        raise ValueError(
            f"cooldown_seconds={cooldown_seconds} below minimum "
            f"{MIN_COOLDOWN_SECONDS}s (anti-flood)"
        )

    rid = row.get("id")
    if rid is None or str(rid).strip() == "":
        event = when.get("event") or row.get("type") or "event"
        rid = f"{_slug_part(source, 'trigger')}_{_slug_part(event)}_{uuid.uuid4().hex[:6]}"

    return Rule.from_dict({
        **row,
        "id": str(rid).strip(),
        "source": source_clean,
        "when": dict(when),
        "prompt": prompt.strip(),
        "backend": str(row.get("backend") or "our_agent").strip() or "our_agent",
        "cooldown_seconds": cooldown_seconds,
        "surface_type": surface_type,
        "enabled": enabled,
        "created_by": row.get("created_by") or created_by,
    })


def register_rule(
    row: dict[str, Any] | Rule,
    *,
    overwrite: bool = False,
    path: Path | None = None,
) -> Rule:
    """Validate and persist a rule through the V1 engine store.

    ``overwrite=False`` preserves the agent-tool compatibility contract:
    duplicate IDs are rejected unless the caller explicitly confirms a
    replacement.
    """
    rule = row if isinstance(row, Rule) else rule_from_input(row)
    existing = get_rule(rule.id, path)
    if existing is not None and not overwrite:
        raise KeyError(f"rule id {rule.id!r} already exists")
    if existing is not None and not rule.created_at:
        rule.created_at = existing.created_at
    upsert_rule(rule, path)
    saved = get_rule(rule.id, path)
    return saved or rule


def soft_delete(rule_id: str, path: Path | None = None) -> None:
    """Mark a rule deleted by setting ``deleted_at`` to now. The yaml
    row stays on disk so we have an audit trail of every rule the
    agent ever created. ``load_rules`` filters them out."""
    p = _resolve_path(path)
    rows = _read_rows(p)
    now = _now_iso()
    changed = False
    for r in rows:
        if r.get("id") == rule_id:
            r["deleted_at"] = now
            r["updated_at"] = now
            changed = True
            break
    if changed:
        _write_rows_atomic(p, rows)


__all__ = [
    "YAML_FILENAME",
    "SUPPORTED_SOURCES",
    "default_yaml_path",
    "Rule",
    "all_rules",
    "load_rules",
    "get_rule",
    "upsert_rule",
    "rule_from_input",
    "register_rule",
    "soft_delete",
]
