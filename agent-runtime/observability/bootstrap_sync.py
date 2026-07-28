"""Editor-facing wrappers around in-tree → DB bootstrap.

``bootstrap_in_tree_versions()`` in ``bootstrap.py`` does the heavy lifting:
walk ``agent.prompt_builder`` for named
SP layer constants + PLATFORM_HINTS, walk ``tools.registry`` for every
registered tool description + schema, hash each, and INSERT new rows
with ``author='in_tree' status='active'`` (idempotent on
``content_sha256`` so re-running on every daemon start is a no-op).

This module exposes the two function names the editor spec calls out:

* ``sync_in_tree_constants_to_sp_versions(conn)`` — kicks the SP slice.
* ``sync_in_tree_tool_descriptions_to_tool_sp_versions(conn)`` — kicks
  the tool_sp slice.

Both are thin facades over ``bootstrap._bootstrap_sp`` and
``bootstrap._bootstrap_tool_sp`` so the editor docs can say
"call sync_in_tree_constants_to_sp_versions on daemon startup" without
the reader having to learn the full bootstrap counts protocol.

The functions are safe to call repeatedly. Each is sha-idempotent: an
unchanged in-tree constant maps back to its existing row id and the
active pointer is reset (no-op). A new constant or an edited one
creates a new row. Tests cover both shapes — see
``test_bootstrap_sync.py``.

Memory + trigger user-runtime bootstrap wrappers:

* ``sync_user_memory_pack_to_memory_snapshots`` — reads the user's
  on-disk ``~/.focusguardian/memories/{MEMORY,USER}.md`` + ``SOUL.md``
  files (when present) and seeds an initial ``memory_snapshot`` so the
  editor has a row to display on first load. Falls back to the built-in
  ``hermes_cli.default_soul.DEFAULT_SOUL_MD`` through
  ``bootstrap._bootstrap_memory_default`` when user files are absent.
* ``sync_user_triggers_yaml_to_trigger_rule_sets`` — same shape for
  ``~/.focusguardian/triggers.yaml``. When no user yaml exists, falls
  back to the in-tree default provider (currently a no-op since no
  in-tree default ships).

Both are idempotent (sha-deduped via storage.insert_version), so the
daemon can call them on every start without bloating the table.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from observability.bootstrap import (
    _bootstrap_memory_default,
    _bootstrap_sp,
    _bootstrap_tool_sp,
    _bootstrap_triggers_default,
    _default_memory_pack_provider,
    _default_sp_constants_provider,
    _default_tool_inventory_provider,
    _default_triggers_provider,
)

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────
# User-runtime memory / trigger asset discovery (DI-friendly)
# ─────────────────────────────────────────────────────────────────────────


def _default_user_memory_root() -> Path:
    """Return the canonical user-memory directory.

    Today this is ``~/.hermes/memories/`` (the same root
    ``tools.memory_tool.get_memory_dir`` resolves to). We avoid
    importing tools/memory_tool here to keep bootstrap_sync light;
    tests override via the ``user_memory_root`` kwarg below.
    """
    try:
        # Lazy import — tools/memory_tool drags in agent runtime so we
        # only pay the cost if the daemon (which has it loaded anyway)
        # is the caller. Tests don't go through this code path.
        from tools.memory_tool import get_memory_dir  # type: ignore
        return Path(get_memory_dir())
    except Exception:
        return Path.home() / ".hermes" / "memories"


def _default_user_triggers_yaml_path() -> Path:
    """Return the canonical user-runtime triggers.yaml location."""
    try:
        from plugins.memory.focus_guardian.triggers.loader import (
            get_rules_path,
        )
        return Path(get_rules_path())
    except Exception:
        return Path.home() / ".focusguardian" / "triggers.yaml"


def sync_in_tree_constants_to_sp_versions(
    conn: sqlite3.Connection,
    *,
    sp_constants_provider: Optional[Callable[[], Mapping[str, str]]] = None,
) -> int:
    """Insert every in-tree SP layer constant into ``sp_versions``.

    For each layer:

    1. Compute ``content_sha256``.
    2. If a row with ``(layer_name, sha)`` exists already → return its id
       (idempotent).
    3. Otherwise INSERT with ``author='in_tree' status='active'``.
    4. UPSERT ``active_versions(kind='sp', subkey=layer_name,
       source_filter='*', version_id=<new>, rollout_pct=100,
       activated_by='in_tree')``.

    Returns the number of layers considered (not the number of NEW
    rows). This matches ``bootstrap_in_tree_versions``'s convention.

    The ``sp_constants_provider`` argument is dependency-injected for
    tests; production callers leave it None to use the live
    ``agent.prompt_builder`` walk.
    """
    provider = sp_constants_provider or _default_sp_constants_provider
    count = _bootstrap_sp(conn, sp_constants_provider=provider)
    logger.info(
        "sync_in_tree_constants_to_sp_versions: %d SP layers considered", count,
    )
    return count


def sync_in_tree_tool_descriptions_to_tool_sp_versions(
    conn: sqlite3.Connection,
    *,
    tool_inventory_provider: Optional[
        Callable[[], Iterable[Tuple[str, str, str]]]
    ] = None,
) -> int:
    """Insert every registered tool's description + JSON schema into ``tool_sp_versions``.

    Composite hash covers description + schema_json (so a description-only
    edit and a schema-only edit each produce a new row). Same idempotency
    behaviour as :func:`sync_in_tree_constants_to_sp_versions`.

    The ``tool_inventory_provider`` is dependency-injected for tests.
    Production callers leave it None to walk the global
    ``tools.registry`` singleton — note that the registry must be
    populated (via ``register_all`` from the FG plugin) before calling
    this, otherwise the function inserts only the hermes built-ins. The
    daemon's ``MacappStdioAdapter._build_agent`` sequences this
    correctly.
    """
    provider = tool_inventory_provider or _default_tool_inventory_provider
    count = _bootstrap_tool_sp(conn, tool_inventory_provider=provider)
    logger.info(
        "sync_in_tree_tool_descriptions_to_tool_sp_versions: %d tools inserted",
        count,
    )
    return count


# ─────────────────────────────────────────────────────────────────────────
# Memory + Trigger sync
# ─────────────────────────────────────────────────────────────────────────


def _read_text_or_empty(path: Path) -> str:
    """Read *path* as UTF-8 or return '' if unreadable / missing."""
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.debug("bootstrap_sync: cannot read %s: %s", path, exc)
    return ""


def sync_user_memory_pack_to_memory_snapshots(
    conn: sqlite3.Connection,
    *,
    user_memory_root: Optional[Path] = None,
    user_soul_path: Optional[Path] = None,
    fallback_to_in_tree_template: bool = True,
) -> int:
    """Seed ``memory_snapshots`` from the user's on-disk MEMORY/USER/SOUL files.

    Resolution order:

    1. Read ``<user_memory_root>/MEMORY.md`` and
       ``<user_memory_root>/USER.md`` (missing files become empty
       strings).
    2. SOUL.md lives at ``~/.focusguardian/SOUL.md`` historically (per
       ``agent.prompt_builder.get_hermes_home``); read it if present.
    3. If all three blobs are empty AND ``fallback_to_in_tree_template``
       is True, fall back to ``bootstrap._bootstrap_memory_default``, which
       seeds ``hermes_cli.default_soul.DEFAULT_SOUL_MD``.
    4. Otherwise insert a memory_snapshot with the three read blobs and
       stamp ``active_versions(kind='memory_snapshot', subkey='')`` to
       point at it. Idempotent on composite sha256.

    Returns 1 when a row was inserted or already existed; 0 if there
    was nothing to seed and the in-tree fallback also returned 0.

    Tests inject ``user_memory_root`` + ``user_soul_path`` pointing at
    tmp_path to stay hermetic.
    """
    from observability.storage import (  # local import — keep cold-path off load
        SOURCE_FILTER_ANY,
        activate_version,
        insert_version,
    )

    root = user_memory_root or _default_user_memory_root()
    memory_md = _read_text_or_empty(root / "MEMORY.md")
    user_md = _read_text_or_empty(root / "USER.md")

    if user_soul_path is None:
        # SOUL.md historically lives next to HERMES_HOME (~/.focusguardian)
        # not under the memories/ subdir.
        try:
            from agent.prompt_builder import get_hermes_home  # type: ignore
            user_soul_path = Path(get_hermes_home()) / "SOUL.md"
        except Exception:
            user_soul_path = Path.home() / ".focusguardian" / "SOUL.md"
    soul_md = _read_text_or_empty(user_soul_path)

    has_user_content = bool(memory_md.strip() or user_md.strip() or soul_md.strip())
    if not has_user_content and fallback_to_in_tree_template:
        # No user content — defer to the built-in runtime default soul.
        count = _bootstrap_memory_default(
            conn, memory_pack_provider=_default_memory_pack_provider,
        )
        logger.info(
            "sync_user_memory_pack_to_memory_snapshots: no user content; "
            "fell back to in-tree template (count=%d)", count,
        )
        return count
    if not has_user_content:
        logger.info(
            "sync_user_memory_pack_to_memory_snapshots: no user content + "
            "no in-tree fallback; skipping",
        )
        return 0
    try:
        version_id = insert_version(
            conn,
            kind="memory_snapshot",
            subkey="",
            content=memory_md,
            user_md_content=user_md,
            soul_md_content=soul_md,
            status="active",
            author="file_edit",
            note=f"bootstrap from {root} (+ SOUL at {user_soul_path})",
        )
        activate_version(
            conn,
            kind="memory_snapshot",
            subkey="",
            version_id=version_id,
            source_filter=SOURCE_FILTER_ANY,
            activated_by="file_edit",
        )
    except Exception as exc:
        logger.warning(
            "sync_user_memory_pack_to_memory_snapshots: insert failed: %s",
            exc,
        )
        return 0
    logger.info(
        "sync_user_memory_pack_to_memory_snapshots: seeded version_id=%d",
        version_id,
    )
    return 1


def sync_user_triggers_yaml_to_trigger_rule_sets(
    conn: sqlite3.Connection,
    *,
    user_triggers_path: Optional[Path] = None,
    fallback_to_in_tree_template: bool = True,
) -> int:
    """Seed ``trigger_rule_sets`` from the user's on-disk triggers.yaml.

    Resolution order:

    1. Read ``<user_triggers_path>`` (default
       ``~/.focusguardian/triggers.yaml``).
    2. If the file is empty / missing AND
       ``fallback_to_in_tree_template`` is True, fall back to
       ``bootstrap._bootstrap_triggers_default`` (which today is a
       no-op since no in-tree default ships).
    3. Otherwise insert a trigger_rule_set row with the yaml content
       and stamp the active pointer. Idempotent on sha256.

    Returns 1 when a row was inserted / already existed; 0 if there
    was nothing to seed.
    """
    from observability.storage import (  # local import
        SOURCE_FILTER_ANY,
        activate_version,
        insert_version,
    )

    path = user_triggers_path or _default_user_triggers_yaml_path()
    yaml_text = _read_text_or_empty(path)
    if not yaml_text.strip():
        if fallback_to_in_tree_template:
            count = _bootstrap_triggers_default(
                conn, triggers_provider=_default_triggers_provider,
            )
            logger.info(
                "sync_user_triggers_yaml_to_trigger_rule_sets: no user yaml "
                "at %s; in-tree fallback returned %d", path, count,
            )
            return count
        logger.info(
            "sync_user_triggers_yaml_to_trigger_rule_sets: no user yaml "
            "at %s; skipping", path,
        )
        return 0
    try:
        version_id = insert_version(
            conn,
            kind="trigger_rule_set",
            subkey="",
            content=yaml_text,
            status="active",
            author="file_edit",
            note=f"bootstrap from {path}",
        )
        activate_version(
            conn,
            kind="trigger_rule_set",
            subkey="",
            version_id=version_id,
            source_filter=SOURCE_FILTER_ANY,
            activated_by="file_edit",
        )
    except Exception as exc:
        logger.warning(
            "sync_user_triggers_yaml_to_trigger_rule_sets: insert failed: %s",
            exc,
        )
        return 0
    logger.info(
        "sync_user_triggers_yaml_to_trigger_rule_sets: seeded version_id=%d "
        "(yaml_path=%s)", version_id, path,
    )
    return 1
