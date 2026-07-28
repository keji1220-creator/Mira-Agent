"""Bootstrap in-tree SP / tool SP / memory / triggers into version tables.

Why this exists
---------------
On a fresh DB the version tables are empty,
which means ``get_active_version()`` returns ``None`` for every layer
and the runtime falls back to in-tree constants verbatim.

The editor needs a known baseline for diffs. At daemon start
we walk every in-tree source-of-truth (SP layer constants in
``agent/prompt_builder.py``, every tool's description + JSON schema
registered into ``tools.registry``, the built-in default soul, etc.)
and ``insert_version(author='in_tree', status='active')`` each one.
The insert is idempotent on ``(subkey, content_sha256)`` so re-running
on every daemon restart is a no-op.

After each kind's rows are inserted we also stamp ``active_versions``
with ``source_filter='*'`` so the resolver has a default baseline to
return until a user-authored draft is promoted.

What we deliberately skip
-------------------------
* ``~/.focusguardian/triggers.yaml`` — user runtime state, not in-tree.
  When no in-tree default exists (currently) we just skip; the table
  stays empty; ``get_active_version(kind='trigger_rule_set')`` returns
  None and the runtime keeps reading the yaml file directly. No template
  means no bootstrap row.
* ``~/.focusguardian/{MEMORY,USER}.md`` — same reasoning. The runtime
  does ship ``hermes_cli.default_soul.DEFAULT_SOUL_MD``, so we bootstrap
  a minimal memory snapshot with that built-in soul plus empty MEMORY/USER.
  Once the user edits theirs at runtime, later snapshots supersede it.

Design notes
------------
* All inserts go through ``observability.storage`` — this module owns
  *no* SQL, only the "which strings count as in-tree?" knowledge. Tests
  patch a fake ``ToolRegistry`` and ``sp_constants_provider`` to stay
  hermetic.
* ``bootstrap_in_tree_versions`` is the only public entry point. It
  returns counts so the caller can log "bootstrapped 13 SP / 47 tool_sp
  rows" and tests can assert.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from observability.storage import (
    SOURCE_FILTER_ANY,
    activate_version,
    insert_version,
)

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────
# In-tree asset discovery
# ─────────────────────────────────────────────────────────────────────────

# The named SP layer constants that live in ``agent/prompt_builder.py``.
# Each one becomes a row in ``sp_versions`` keyed by ``layer_name``.
# Order is deliberate: matches the order constants appear in prompt_builder
# so reading the file top-to-bottom maps onto reading the DB rows.
_NAMED_SP_LAYERS: Tuple[str, ...] = (
    "DEFAULT_AGENT_IDENTITY",
    "MIRA_RUNTIME_HELP_GUIDANCE",
    "MEMORY_GUIDANCE",
    "SESSION_SEARCH_GUIDANCE",
    "SKILLS_GUIDANCE",
    "KANBAN_GUIDANCE",
    "TOOL_USE_ENFORCEMENT_GUIDANCE",
    "OPENAI_MODEL_EXECUTION_GUIDANCE",
    "GOOGLE_MODEL_OPERATIONAL_GUIDANCE",
    "WSL_ENVIRONMENT_HINT",
)


def _default_sp_constants_provider() -> Dict[str, str]:
    """Return ``{layer_name: content}`` for every in-tree SP constant.

    Pulls both the named constants enumerated in ``_NAMED_SP_LAYERS`` and
    every entry of ``PLATFORM_HINTS`` (keyed as ``PLATFORM_HINTS:<name>``,
    matching the schema comment in ``schema.sql`` line 95).

    Import is deferred to call time so ``observability/bootstrap.py`` does
    not pay the prompt_builder import cost at module-import time (which
    would chain into ``hermes_constants`` and slow down every test that
    only wants to touch storage).
    """
    from agent import prompt_builder  # type: ignore

    layers: Dict[str, str] = {}
    for name in _NAMED_SP_LAYERS:
        val = getattr(prompt_builder, name, None)
        if isinstance(val, str) and val.strip():
            layers[name] = val

    platform_hints = getattr(prompt_builder, "PLATFORM_HINTS", None) or {}
    for plat_name, hint in sorted(platform_hints.items()):
        if isinstance(hint, str) and hint.strip():
            layers[f"PLATFORM_HINTS:{plat_name}"] = hint

    return layers


def _default_tool_inventory_provider() -> List[Tuple[str, str, str]]:
    """Return ``[(tool_name, description, schema_json), ...]`` for every
    tool currently registered in the global ``tools.registry``.

    The registry is mutated by ``register_all`` calls in
    ``MacappStdioAdapter._build_agent``, so this function only returns
    useful data once the agent has been built (or the caller has
    explicitly imported the relevant tool modules). The bootstrap caller
    is responsible for sequencing — we don't force the agent build here
    because some hosts (CLI tests) want to bootstrap without spawning
    the entire model_tools dependency chain.

    Tools whose schema isn't JSON-serializable (shouldn't happen — every
    tool schema is a plain dict per ``registry.register()``) are logged
    and skipped so a single bad tool doesn't fail the whole bootstrap.
    """
    try:
        from tools.registry import registry  # type: ignore
    except Exception as exc:
        logger.debug(
            "observability.bootstrap: tools.registry import failed (skip tool_sp): %s",
            exc,
        )
        return []

    out: List[Tuple[str, str, str]] = []
    try:
        names = list(registry.get_all_tool_names())
    except Exception as exc:
        logger.warning(
            "observability.bootstrap: registry.get_all_tool_names() raised %s", exc,
        )
        return []
    for name in names:
        entry = registry.get_entry(name)
        if entry is None:
            continue
        description = entry.description or (entry.schema or {}).get("description", "") or ""
        try:
            schema_json = json.dumps(entry.schema or {}, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            logger.warning(
                "observability.bootstrap: tool %s schema not JSON-serializable: %s — skip",
                name, exc,
            )
            continue
        out.append((name, str(description), schema_json))
    return out


def _default_memory_pack_provider() -> Optional[Tuple[str, str, str]]:
    """Return the built-in default soul with empty user memory layers.

    ``MEMORY.md`` and ``USER.md`` are inherently per-user and are not source
    assets. The runtime's canonical default identity lives in
    ``hermes_cli.default_soul.DEFAULT_SOUL_MD``; reusing that constant keeps
    bootstrap aligned with first-run behavior without a second template file.
    """
    from hermes_cli.default_soul import DEFAULT_SOUL_MD

    return ("", "", DEFAULT_SOUL_MD)


def _default_triggers_provider() -> Optional[str]:
    """Return the in-tree default triggers.yaml text, or ``None``.

    No in-tree default ships today (see ``plugins/memory/focus_guardian/
    triggers/loader.py`` — it reads ``~/.focusguardian/triggers.yaml`` at
    runtime, no fallback constant). Returning None here means
    ``_bootstrap_triggers_default`` is a no-op; the trigger_rule_sets
    table stays empty until a future ``triggers.default.yaml`` is added
    to the repo.
    """
    return None


# ─────────────────────────────────────────────────────────────────────────
# Per-kind bootstrap helpers
# ─────────────────────────────────────────────────────────────────────────


def _bootstrap_sp(
    conn: sqlite3.Connection,
    *,
    sp_constants_provider: Callable[[], Mapping[str, str]],
) -> int:
    """Insert every in-tree SP layer constant and stamp it active.

    Returns the number of distinct ``layer_name`` values seen (not the
    number of *new* rows). Rerun on the same DB returns the same count
    because the insert is sha-idempotent — every (layer, hash) pair maps
    back to its existing id.
    """
    layers = sp_constants_provider()
    if not layers:
        logger.info(
            "observability.bootstrap: no in-tree SP layers found — skipping sp insert",
        )
        return 0
    for layer_name, content in layers.items():
        try:
            version_id = insert_version(
                conn,
                kind="sp",
                subkey=layer_name,
                content=content,
                status="active",
                author="in_tree",
                note="bootstrap from agent/prompt_builder.py",
            )
            activate_version(
                conn,
                kind="sp",
                subkey=layer_name,
                version_id=version_id,
                source_filter=SOURCE_FILTER_ANY,
                activated_by="in_tree",
            )
        except Exception as exc:
            logger.warning(
                "observability.bootstrap: failed to insert SP layer %r: %s",
                layer_name, exc,
            )
    return len(layers)


def _bootstrap_tool_sp(
    conn: sqlite3.Connection,
    *,
    tool_inventory_provider: Callable[[], Iterable[Tuple[str, str, str]]],
) -> int:
    """Insert every tool's description + schema and stamp it active.

    The tool registry is a singleton mutated by ``register_all`` calls.
    When this runs *before* the FG plugin has been registered the count
    will be small (just hermes built-ins); we accept that — re-bootstrap
    after agent build picks up the rest via the sha-idempotent insert.
    """
    inventory = list(tool_inventory_provider())
    if not inventory:
        logger.info(
            "observability.bootstrap: tool registry empty — skipping tool_sp insert "
            "(daemon hasn't built agent yet; later bootstrap will catch them)",
        )
        return 0
    count = 0
    for tool_name, description, schema_json in inventory:
        try:
            version_id = insert_version(
                conn,
                kind="tool_sp",
                subkey=tool_name,
                content=description,
                schema_json=schema_json,
                status="active",
                author="in_tree",
                note="bootstrap from tools.registry",
            )
            activate_version(
                conn,
                kind="tool_sp",
                subkey=tool_name,
                version_id=version_id,
                source_filter=SOURCE_FILTER_ANY,
                activated_by="in_tree",
            )
            count += 1
        except Exception as exc:
            logger.warning(
                "observability.bootstrap: failed to insert tool_sp %r: %s",
                tool_name, exc,
            )
    return count


def _bootstrap_memory_default(
    conn: sqlite3.Connection,
    *,
    memory_pack_provider: Callable[[], Optional[Tuple[str, str, str]]],
) -> int:
    """Insert the default memory pack as a single memory snapshot.

    Returns 1 when bootstrap inserted (or sha-deduped to) a row; 0 when an
    injected provider returns no pack. ``memory_snapshot`` has no subkey, so
    ``activate_version`` uses ``subkey=''``.
    """
    pack = memory_pack_provider()
    if pack is None:
        logger.info(
            "observability.bootstrap: memory provider returned no pack — skipping "
            "memory_snapshot insert",
        )
        return 0
    memory_md, user_md, soul_md = pack
    try:
        version_id = insert_version(
            conn,
            kind="memory_snapshot",
            subkey="",
            content=memory_md,
            user_md_content=user_md,
            soul_md_content=soul_md,
            status="active",
            author="in_tree",
            note="bootstrap from hermes_cli.default_soul.DEFAULT_SOUL_MD",
        )
        activate_version(
            conn,
            kind="memory_snapshot",
            subkey="",
            version_id=version_id,
            source_filter=SOURCE_FILTER_ANY,
            activated_by="in_tree",
        )
    except Exception as exc:
        logger.warning(
            "observability.bootstrap: memory_snapshot insert failed: %s", exc,
        )
        return 0
    return 1


def _bootstrap_triggers_default(
    conn: sqlite3.Connection,
    *,
    triggers_provider: Callable[[], Optional[str]],
) -> int:
    """Insert the in-tree default triggers.yaml as a single trigger_rule_set.

    Returns 1 when bootstrap inserted; 0 when no in-tree template exists.
    The yaml file shipped today lives in user runtime (``~/.focusguardian/
    triggers.yaml``) and is explicitly *not* read here.
    """
    yaml_text = triggers_provider()
    if yaml_text is None:
        logger.info(
            "observability.bootstrap: no in-tree triggers template — skipping "
            "trigger_rule_set insert",
        )
        return 0
    try:
        version_id = insert_version(
            conn,
            kind="trigger_rule_set",
            subkey="",
            content=yaml_text,
            status="active",
            author="in_tree",
            note="bootstrap from in-tree default triggers.yaml",
        )
        activate_version(
            conn,
            kind="trigger_rule_set",
            subkey="",
            version_id=version_id,
            source_filter=SOURCE_FILTER_ANY,
            activated_by="in_tree",
        )
    except Exception as exc:
        logger.warning(
            "observability.bootstrap: trigger_rule_set insert failed: %s", exc,
        )
        return 0
    return 1


# ─────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────


def bootstrap_in_tree_versions(
    conn: sqlite3.Connection,
    *,
    sp_constants_provider: Optional[Callable[[], Mapping[str, str]]] = None,
    tool_inventory_provider: Optional[Callable[[], Iterable[Tuple[str, str, str]]]] = None,
    memory_pack_provider: Optional[Callable[[], Optional[Tuple[str, str, str]]]] = None,
    triggers_provider: Optional[Callable[[], Optional[str]]] = None,
) -> Dict[str, int]:
    """Import in-tree default SP / tool SP / memory / triggers into version tables.

    Called once at daemon start (and safe to re-call — every per-kind
    insert is sha-idempotent via the ``UNIQUE(layer_name, content_sha256)``
    index, so re-imports of unchanged content are no-ops). When a constant
    *does* change between releases, the new content hashes to a new row
    and ``activate_version()`` flips the pointer to it; the previous row
    stays in the table for diffs.

    All four providers are dependency-injected with in-tree defaults so
    tests can supply hermetic data without touching the global
    ``tools.registry`` or import the full ``prompt_builder``.

    Returns a counts dict::

        {"sp": 27, "tool_sp": 47, "memory": 1, "triggers": 0}

    Caller (``MacappStdioAdapter.connect``) should log this at INFO so
    operators can confirm the bootstrap happened. Returning the counts
    rather than raising on partial failure is deliberate: bootstrap is
    advisory (the runtime still falls back to in-tree constants if the
    table is empty), so a transient SQLite write error shouldn't crash
    the daemon.
    """
    sp_provider = sp_constants_provider or _default_sp_constants_provider
    tool_provider = tool_inventory_provider or _default_tool_inventory_provider
    mem_provider = memory_pack_provider or _default_memory_pack_provider
    trg_provider = triggers_provider or _default_triggers_provider

    counts: Dict[str, int] = {
        "sp": 0,
        "tool_sp": 0,
        "memory": 0,
        "triggers": 0,
    }
    try:
        counts["sp"] = _bootstrap_sp(conn, sp_constants_provider=sp_provider)
    except Exception as exc:
        logger.warning("observability.bootstrap: SP phase crashed: %s", exc)
    try:
        counts["tool_sp"] = _bootstrap_tool_sp(
            conn, tool_inventory_provider=tool_provider,
        )
    except Exception as exc:
        logger.warning("observability.bootstrap: tool_sp phase crashed: %s", exc)
    try:
        counts["memory"] = _bootstrap_memory_default(
            conn, memory_pack_provider=mem_provider,
        )
    except Exception as exc:
        logger.warning("observability.bootstrap: memory phase crashed: %s", exc)
    try:
        counts["triggers"] = _bootstrap_triggers_default(
            conn, triggers_provider=trg_provider,
        )
    except Exception as exc:
        logger.warning("observability.bootstrap: triggers phase crashed: %s", exc)

    return counts


__all__ = ["bootstrap_in_tree_versions"]
