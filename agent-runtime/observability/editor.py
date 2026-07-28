"""HTTP handlers for the SP/Tool/Memory/Trigger editor.

This module exposes pure-function request handlers. They never touch a
socket directly; the HTTP layer is responsible for matching the URL and calling
the right handler with a ``sqlite3.Connection`` + parsed inputs.

The handler functions return either:

* HTML string  — for GETs that render forms (``handle_GET_*``).
* ``(status_code, json_payload_dict)`` tuple — for POSTs and the
  ``handle_POST_*`` family (``api_*`` style).

Why split this way:

* Tests can exercise the handlers without spinning up an HTTP server —
  they call ``handle_GET_sp_editor(conn, layer_name='X')`` and assert on
  the returned HTML string.
* Server registration is isolated in ``register_editor_routes(server)`` at
  the bottom of this file.

CSRF defense: every POST handler requires the request to carry an
``X-Requested-With: trace-platform`` header. The HTTP layer extracts
this and passes it as ``x_requested_with`` to the handler. The handler
rejects the request with ``(403, {"error": "csrf"})`` if the header
value is wrong. This is not real auth — the editor is local-only — but
it prevents drive-by browser POSTs (a malicious page can't set this
header on a cross-origin request without a CORS preflight, which we
never advertise).

Supported editor surfaces
-------------------------
* Memory editor (``/editor/memory``) + 3-blob draft/activate/archive
  handlers (``memory_snapshots`` table).
* Trigger editor (``/editor/trigger``) + yaml draft/activate/archive
  handlers (``trigger_rule_sets`` table). Activate ALSO writes the yaml
  blob to ``~/.focusguardian/triggers.yaml`` atomically so the live
  rule engine (which still reads from disk) picks up the change.
* ``/diff/memory?from=&to=`` + ``/diff/trigger?from=&to=`` GET handlers
  using the new diff helpers in ``observability/diff.py``.
* ``rollout_pct`` + ``source_filter`` inputs threaded through the SP and
  Tool activate forms.

The storage primitives used here (``insert_version`` +
``activate_version``) already accept the right kind constants
(``memory_snapshot``, ``trigger_rule_set``).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import time
import copy
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from observability import storage
from observability.diff import (
    render_diff_page,
    render_memory_diff_page,
    render_trigger_diff_page,
)
from observability.render_editor import (
    render_editor_index,
    render_error_page,
    render_memory_editor,
    render_sp_editor,
    render_sp_list,
    render_tool_editor,
    render_tool_list,
    render_trigger_editor,
)

logger = logging.getLogger(__name__)


# Header value the editor's fetch() calls send. Used to gate POSTs.
CSRF_HEADER_NAME = "X-Requested-With"
CSRF_HEADER_VALUE = "trace-platform"


# ─────────────────────────────────────────────────────────────────────────
# triggers.yaml disk path resolver (DI-friendly)
# ─────────────────────────────────────────────────────────────────────────


# Default-injected resolver returns the canonical user-runtime location
# (``~/.focusguardian/triggers.yaml``). Tests override via the
# ``trigger_yaml_path_provider`` kwarg on the handler or by monkeypatching
# this module-level callable so the on-disk write goes under tmp_path.
def _default_trigger_yaml_path() -> Path:
    """Return the disk path the live rule engine reads from.

    Imports the plugin helper lazily so the editor module doesn't pay the
    `plugins/memory/focus_guardian/triggers/loader.py` import cost at
    module-load time (which would chain into yaml + plugin runtime). When
    the plugin isn't importable (unit-test env), fall back to the bare
    ``~/.focusguardian/triggers.yaml`` literal — that's the path the
    plugin would have returned anyway.
    """
    try:
        from plugins.memory.focus_guardian.triggers.loader import (
            get_rules_path,
        )
        return Path(get_rules_path())
    except Exception:
        return Path.home() / ".focusguardian" / "triggers.yaml"


# Module-level handle so tests can monkeypatch this once and have every
# handler in the module pick up the new path without per-call wiring.
trigger_yaml_path_provider: Callable[[], Path] = _default_trigger_yaml_path


def _atomic_write_text(path: Path, content: str) -> None:
    """Write *content* to *path* atomically (tmp + os.replace).

    Uses ``tempfile.NamedTemporaryFile`` in the same directory so the
    final ``os.replace`` is a same-filesystem atomic rename — readers
    (the rule engine's mtime poller) never see a half-written file.
    Mirrors the pattern in ``plugins/memory/focus_guardian/triggers/
    store.py`` so the on-disk file looks the same regardless of which
    writer touched it last.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                # fsync isn't supported on every fs (e.g. some tmpfs in
                # CI containers); the os.replace below is still atomic
                # at the directory level so we can ignore.
                pass
        os.replace(tmp_name, str(path))
    except Exception:
        # Best-effort cleanup if the rename never happened.
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ─────────────────────────────────────────────────────────────────────────
# CSRF helper
# ─────────────────────────────────────────────────────────────────────────


def _check_csrf(x_requested_with: Optional[str]) -> Optional[Tuple[int, Dict[str, Any]]]:
    """Return None when the header is valid, else a (403, error_payload) tuple.

    Centralized so every POST handler short-circuits identically.
    """
    if x_requested_with != CSRF_HEADER_VALUE:
        return 403, {"error": "csrf", "detail": (
            f"Missing or invalid {CSRF_HEADER_NAME} header — local-only API"
        )}
    return None


# ─────────────────────────────────────────────────────────────────────────
# GET handlers
# ─────────────────────────────────────────────────────────────────────────


def handle_GET_editor_index() -> str:
    """GET /editor → 4-kind top page."""
    return render_editor_index()


def handle_GET_sp_list(conn: sqlite3.Connection) -> str:
    """GET /editor/sp → list all SP layers."""
    layers = storage.list_sp_layers(conn)
    return render_sp_list(layers)


def handle_GET_sp_editor(conn: sqlite3.Connection, *, layer_name: str) -> str:
    """GET /editor/sp/<layer_name> → SP editor page.

    Resolution:
      1. Look up the active SP version (source='*').
      2. If none, the textarea seeds with empty string and the page
         displays "no active version (will fall back to in-tree)".
      3. History pulls the last 20 rows for this layer.
    """
    if not layer_name:
        return render_error_page(
            status=400, title="Bad request",
            detail="layer_name path component is required",
        )
    active = storage.get_active_version(conn, kind="sp", subkey=layer_name)
    current_content = active["content"] if active else ""
    current_active_id = active["version_id"] if active else None
    current_active_note = active.get("note") if active else None
    history = storage.list_sp_history(conn, layer_name=layer_name, limit=20)
    return render_sp_editor(
        layer_name=layer_name,
        current_content=current_content,
        current_active_id=current_active_id,
        current_active_note=current_active_note,
        history=history,
    )


def handle_GET_tool_list(conn: sqlite3.Connection) -> str:
    tools = storage.list_tool_sp_tools(conn)
    return render_tool_list(tools)


def handle_GET_tool_editor(conn: sqlite3.Connection, *, tool_name: str) -> str:
    if not tool_name:
        return render_error_page(
            status=400, title="Bad request",
            detail="tool_name path component is required",
        )
    active = storage.get_active_version(conn, kind="tool_sp", subkey=tool_name)
    current_description = active["content"] if active else ""
    current_schema_json = active.get("schema_json") if active else "{}"
    current_active_id = active["version_id"] if active else None
    current_active_note = active.get("note") if active else None
    history = storage.list_tool_sp_history(conn, tool_name=tool_name, limit=20)
    return render_tool_editor(
        tool_name=tool_name,
        current_description=current_description,
        current_schema_json=current_schema_json or "{}",
        current_active_id=current_active_id,
        current_active_note=current_active_note,
        history=history,
    )


def handle_GET_diff_sp(
    conn: sqlite3.Connection, *, a_id: int, b_id: int,
) -> str:
    """GET /diff/sp/<a_id>..<b_id> → unified diff."""
    a = storage.get_sp_version(conn, version_id=a_id)
    b = storage.get_sp_version(conn, version_id=b_id)
    if a is None or b is None:
        return render_error_page(
            status=404, title="Diff not found",
            detail=f"sp_versions row missing: a_id={a_id} b_id={b_id}",
        )
    layer = a["layer_name"]
    return render_diff_page(
        a["content"], b["content"],
        title=f"SP diff: {layer}  v.{a_id} → v.{b_id}",
        fromfile=f"sp/{layer}@v.{a_id}",
        tofile=f"sp/{layer}@v.{b_id}",
        back_url=f"/editor/sp/{layer}",
    )


def handle_GET_diff_tool(
    conn: sqlite3.Connection, *, a_id: int, b_id: int,
) -> str:
    """GET /diff/tool/<a_id>..<b_id> → unified diff."""
    a = storage.get_tool_sp_version(conn, version_id=a_id)
    b = storage.get_tool_sp_version(conn, version_id=b_id)
    if a is None or b is None:
        return render_error_page(
            status=404, title="Diff not found",
            detail=f"tool_sp_versions row missing: a_id={a_id} b_id={b_id}",
        )
    tname = a["tool_name"]
    return render_diff_page(
        a["description"], b["description"],
        title=f"Tool diff: {tname}  v.{a_id} → v.{b_id}",
        fromfile=f"tool/{tname}@v.{a_id}",
        tofile=f"tool/{tname}@v.{b_id}",
        back_url=f"/editor/tool/{tname}",
    )


# ─────────────────────────────────────────────────────────────────────────
# POST handlers — return (status_code, JSON dict)
# ─────────────────────────────────────────────────────────────────────────


def handle_POST_sp_draft(
    conn: sqlite3.Connection,
    *,
    layer_name: str,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/sp/<name>/draft → insert sp_versions(status='draft', author='user').

    Body: ``{"content": str, "note": str?}``.
    On duplicate ``content_sha256`` returns the existing version_id with
    ``{"existing": true}`` so the UI can surface "you didn't change
    anything; here's the row that already matches".
    """
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    content = body.get("content")
    if not isinstance(content, str):
        return 400, {"error": "content_required"}
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        return 400, {"error": "note_must_be_string"}
    if not layer_name:
        return 400, {"error": "layer_name_required"}
    try:
        version_id, existing = storage.insert_sp_draft(
            conn,
            layer_name=layer_name,
            content=content,
            note=note,
            author="user",
        )
    except Exception as exc:
        logger.exception("POST /api/sp/%s/draft failed", layer_name)
        return 500, {"error": "insert_failed", "detail": str(exc)}
    return 200, {"version_id": version_id, "existing": existing}


def handle_POST_sp_activate(
    conn: sqlite3.Connection,
    *,
    layer_name: str,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/sp/<name>/activate → flip active_versions pointer.

    Body: ``{"version_id": int, "source_filter": "*"?, "rollout_pct": 100?}``.

    Note: the layer_name in the path must match the layer_name of the
    referenced version_id. We don't enforce this in storage (you could in
    principle activate any version for any subkey via raw activate_version),
    but the editor's contract is one-tool-per-path so we check here.
    """
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    version_id = body.get("version_id")
    if not isinstance(version_id, int):
        return 400, {"error": "version_id_required"}
    source_filter = body.get("source_filter", storage.SOURCE_FILTER_ANY)
    if not isinstance(source_filter, str) or not source_filter:
        return 400, {"error": "source_filter_must_be_nonempty_string"}
    rollout_pct = body.get("rollout_pct", 100)
    if not isinstance(rollout_pct, int) or not (0 <= rollout_pct <= 100):
        return 400, {"error": "rollout_pct_must_be_0_to_100"}
    row = storage.get_sp_version(conn, version_id=version_id)
    if row is None:
        return 404, {"error": "version_not_found"}
    if row["layer_name"] != layer_name:
        return 400, {"error": "layer_name_mismatch", "detail":
                     f"version_id={version_id} belongs to layer {row['layer_name']!r},"
                     f" not {layer_name!r}"}
    try:
        storage.promote_sp(
            conn,
            version_id=version_id,
            source_filter=source_filter,
            rollout_pct=rollout_pct,
            activated_by="user",
        )
    except Exception as exc:
        logger.exception("POST /api/sp/%s/activate failed", layer_name)
        return 500, {"error": "activate_failed", "detail": str(exc)}
    return 200, {
        "ok": True,
        "version_id": version_id,
        "source_filter": source_filter,
        "rollout_pct": rollout_pct,
    }


def handle_POST_sp_archive(
    conn: sqlite3.Connection,
    *,
    layer_name: str,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/sp/<name>/archive → mark a version archived."""
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    version_id = body.get("version_id")
    if not isinstance(version_id, int):
        return 400, {"error": "version_id_required"}
    row = storage.get_sp_version(conn, version_id=version_id)
    if row is None:
        return 404, {"error": "version_not_found"}
    if row["layer_name"] != layer_name:
        return 400, {"error": "layer_name_mismatch"}
    try:
        storage.archive_sp(conn, version_id=version_id)
    except Exception as exc:
        logger.exception("POST /api/sp/%s/archive failed", layer_name)
        return 500, {"error": "archive_failed", "detail": str(exc)}
    return 200, {"ok": True, "version_id": version_id}


def handle_POST_tool_draft(
    conn: sqlite3.Connection,
    *,
    tool_name: str,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/tool/<name>/draft → insert tool_sp_versions(status='draft').

    Body: ``{"content": str, "note": str?, "schema_json": str?}``.

    If ``schema_json`` is omitted we reuse the schema from the currently
    active tool version (so a description-only edit keeps the schema
    fixed). If there's no active version yet the caller must provide
    a schema_json (HTTP 400 otherwise).
    """
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    content = body.get("content")
    if not isinstance(content, str):
        return 400, {"error": "content_required"}
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        return 400, {"error": "note_must_be_string"}
    if not tool_name:
        return 400, {"error": "tool_name_required"}
    schema_json = body.get("schema_json")
    if schema_json is None:
        active = storage.get_active_version(
            conn, kind="tool_sp", subkey=tool_name,
        )
        if active is None:
            return 400, {"error": "schema_json_required",
                         "detail": "no active version to inherit schema from"}
        schema_json = active.get("schema_json") or "{}"
    if not isinstance(schema_json, str):
        return 400, {"error": "schema_json_must_be_string"}
    try:
        version_id, existing = storage.insert_tool_sp_draft(
            conn,
            tool_name=tool_name,
            description=content,
            schema_json=schema_json,
            note=note,
            author="user",
        )
    except Exception as exc:
        logger.exception("POST /api/tool/%s/draft failed", tool_name)
        return 500, {"error": "insert_failed", "detail": str(exc)}
    return 200, {"version_id": version_id, "existing": existing}


def handle_POST_tool_activate(
    conn: sqlite3.Connection,
    *,
    tool_name: str,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/tool/<name>/activate."""
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    version_id = body.get("version_id")
    if not isinstance(version_id, int):
        return 400, {"error": "version_id_required"}
    source_filter = body.get("source_filter", storage.SOURCE_FILTER_ANY)
    if not isinstance(source_filter, str) or not source_filter:
        return 400, {"error": "source_filter_must_be_nonempty_string"}
    rollout_pct = body.get("rollout_pct", 100)
    if not isinstance(rollout_pct, int) or not (0 <= rollout_pct <= 100):
        return 400, {"error": "rollout_pct_must_be_0_to_100"}
    row = storage.get_tool_sp_version(conn, version_id=version_id)
    if row is None:
        return 404, {"error": "version_not_found"}
    if row["tool_name"] != tool_name:
        return 400, {"error": "tool_name_mismatch"}
    try:
        storage.promote_tool_sp(
            conn,
            version_id=version_id,
            source_filter=source_filter,
            rollout_pct=rollout_pct,
            activated_by="user",
        )
    except Exception as exc:
        logger.exception("POST /api/tool/%s/activate failed", tool_name)
        return 500, {"error": "activate_failed", "detail": str(exc)}
    return 200, {
        "ok": True,
        "version_id": version_id,
        "source_filter": source_filter,
        "rollout_pct": rollout_pct,
    }


def handle_POST_tool_archive(
    conn: sqlite3.Connection,
    *,
    tool_name: str,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/tool/<name>/archive."""
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    version_id = body.get("version_id")
    if not isinstance(version_id, int):
        return 400, {"error": "version_id_required"}
    row = storage.get_tool_sp_version(conn, version_id=version_id)
    if row is None:
        return 404, {"error": "version_not_found"}
    if row["tool_name"] != tool_name:
        return 400, {"error": "tool_name_mismatch"}
    try:
        storage.archive_tool_sp(conn, version_id=version_id)
    except Exception as exc:
        logger.exception("POST /api/tool/%s/archive failed", tool_name)
        return 500, {"error": "archive_failed", "detail": str(exc)}
    return 200, {"ok": True, "version_id": version_id}


# ─────────────────────────────────────────────────────────────────────────
# Memory + Trigger version-table query helpers
#
# These mirror what storage.py exposes for SP / tool_sp but query the
# singleton kinds directly. They stay local because memory + trigger
# have no subkey, so the storage layer's "list by subkey" shape does
# not naturally extend to them.
# ─────────────────────────────────────────────────────────────────────────


def _list_memory_history(
    conn: sqlite3.Connection, *, limit: int = 20,
) -> List[Dict[str, Any]]:
    """Return the last *limit* memory_snapshots rows, newest first."""
    rows = conn.execute(
        """
        SELECT id, memory_md_content, user_md_content, soul_md_content,
               content_sha256, parent_version_id, status, author, note,
               created_at_ms
        FROM memory_snapshots
        ORDER BY created_at_ms DESC, id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        out.append({
            "id": int(r["id"]),
            "memory_md": r["memory_md_content"] or "",
            "user_md": r["user_md_content"] or "",
            "soul_md": r["soul_md_content"] or "",
            "content_sha256": r["content_sha256"],
            "parent_version_id": (
                int(r["parent_version_id"])
                if r["parent_version_id"] is not None else None
            ),
            "status": r["status"],
            "author": r["author"],
            "note": r["note"],
            "created_at_ms": int(r["created_at_ms"]),
        })
    return out


def _get_memory_version(
    conn: sqlite3.Connection, *, version_id: int,
) -> Optional[Dict[str, Any]]:
    """Fetch a single memory_snapshots row by id."""
    row = conn.execute(
        """
        SELECT id, memory_md_content, user_md_content, soul_md_content,
               content_sha256, parent_version_id, status, author, note,
               created_at_ms
        FROM memory_snapshots WHERE id=?
        """,
        (version_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "memory_md": row["memory_md_content"] or "",
        "user_md": row["user_md_content"] or "",
        "soul_md": row["soul_md_content"] or "",
        "content_sha256": row["content_sha256"],
        "parent_version_id": (
            int(row["parent_version_id"])
            if row["parent_version_id"] is not None else None
        ),
        "status": row["status"],
        "author": row["author"],
        "note": row["note"],
        "created_at_ms": int(row["created_at_ms"]),
    }


def _list_trigger_history(
    conn: sqlite3.Connection, *, limit: int = 20,
) -> List[Dict[str, Any]]:
    """Return the last *limit* trigger_rule_sets rows, newest first."""
    rows = conn.execute(
        """
        SELECT id, yaml_content, content_sha256, parent_version_id,
               status, author, note, created_at_ms
        FROM trigger_rule_sets
        ORDER BY created_at_ms DESC, id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        out.append({
            "id": int(r["id"]),
            "yaml_content": r["yaml_content"] or "",
            "content_sha256": r["content_sha256"],
            "parent_version_id": (
                int(r["parent_version_id"])
                if r["parent_version_id"] is not None else None
            ),
            "status": r["status"],
            "author": r["author"],
            "note": r["note"],
            "created_at_ms": int(r["created_at_ms"]),
        })
    return out


def _get_trigger_version(
    conn: sqlite3.Connection, *, version_id: int,
) -> Optional[Dict[str, Any]]:
    """Fetch a single trigger_rule_sets row by id."""
    row = conn.execute(
        """
        SELECT id, yaml_content, content_sha256, parent_version_id,
               status, author, note, created_at_ms
        FROM trigger_rule_sets WHERE id=?
        """,
        (version_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "yaml_content": row["yaml_content"] or "",
        "content_sha256": row["content_sha256"],
        "parent_version_id": (
            int(row["parent_version_id"])
            if row["parent_version_id"] is not None else None
        ),
        "status": row["status"],
        "author": row["author"],
        "note": row["note"],
        "created_at_ms": int(row["created_at_ms"]),
    }


def _maybe_fire_version_change(
    *, kind: str, subkey: str, source_filter: str, version_id: int,
) -> None:
    """Notify subscribers (prompt_builder cache, etc) of an active flip.

    Local copy of storage._maybe_fire_version_change so memory + trigger
    activations get the same broadcast.
    """
    try:
        from observability.version_change_hook import notify_active_version_change
    except Exception:
        return
    try:
        notify_active_version_change(
            kind=kind, subkey=subkey, source_filter=source_filter,
            version_id=version_id,
        )
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug(
            "version_change_hook fire failed (non-fatal): %s", exc,
        )


# ─────────────────────────────────────────────────────────────────────────
# Memory editor handlers
# ─────────────────────────────────────────────────────────────────────────


def handle_GET_memory_editor(conn: sqlite3.Connection) -> str:
    """GET /editor/memory → 3-blob memory pack editor page."""
    active = storage.get_active_version(
        conn, kind="memory_snapshot", subkey="",
    )
    if active is not None:
        current_memory_md = active.get("content") or ""
        current_user_md = active.get("user_md_content") or ""
        current_soul_md = active.get("soul_md_content") or ""
        current_active_id = active["version_id"]
        current_active_note = active.get("note")
    else:
        current_memory_md = ""
        current_user_md = ""
        current_soul_md = ""
        current_active_id = None
        current_active_note = None
    history = _list_memory_history(conn, limit=20)
    return render_memory_editor(
        current_memory_md=current_memory_md,
        current_user_md=current_user_md,
        current_soul_md=current_soul_md,
        current_active_id=current_active_id,
        current_active_note=current_active_note,
        history=history,
    )


def handle_POST_memory_draft(
    conn: sqlite3.Connection,
    *,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/memory/draft → insert a new memory_snapshots row.

    Body shape::

        {"memory_md": str, "user_md": str, "soul_md": str, "note": str?}

    Composite hash covers all three blobs (matches
    ``insert_version(kind='memory_snapshot')`` semantics). If the
    composite already exists, returns ``existing=True`` with the
    existing row id — same idempotency contract as SP/Tool drafts.
    """
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    memory_md = body.get("memory_md")
    user_md = body.get("user_md")
    soul_md = body.get("soul_md")
    if not isinstance(memory_md, str):
        return 400, {"error": "memory_md_required"}
    if not isinstance(user_md, str):
        return 400, {"error": "user_md_required"}
    if not isinstance(soul_md, str):
        return 400, {"error": "soul_md_required"}
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        return 400, {"error": "note_must_be_string"}
    # Pre-check the composite hash so we can return existing=True without
    # raising IntegrityError. storage.insert_version itself catches the
    # error but we need the existing/new signal in the response.
    import hashlib as _hashlib
    composite = memory_md + "\x1f" + user_md + "\x1f" + soul_md
    sha = _hashlib.sha256(composite.encode("utf-8")).hexdigest()
    existing_row = conn.execute(
        "SELECT id FROM memory_snapshots WHERE content_sha256=?",
        (sha,),
    ).fetchone()
    if existing_row is not None:
        return 200, {
            "version_id": int(existing_row["id"]),
            "existing": True,
        }
    try:
        version_id = storage.insert_version(
            conn,
            kind="memory_snapshot",
            subkey="",
            content=memory_md,
            user_md_content=user_md,
            soul_md_content=soul_md,
            status="draft",
            author="user",
            note=note,
        )
    except Exception as exc:
        logger.exception("POST /api/memory/draft failed")
        return 500, {"error": "insert_failed", "detail": str(exc)}
    return 200, {"version_id": int(version_id), "existing": False}


def handle_POST_memory_activate(
    conn: sqlite3.Connection,
    *,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/memory/activate → flip the active_versions pointer.

    Body: ``{"version_id": int, "source_filter": "*"?, "rollout_pct": 100?}``.
    """
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    version_id = body.get("version_id")
    if not isinstance(version_id, int):
        return 400, {"error": "version_id_required"}
    source_filter = body.get("source_filter", storage.SOURCE_FILTER_ANY)
    if not isinstance(source_filter, str) or not source_filter:
        return 400, {"error": "source_filter_must_be_nonempty_string"}
    rollout_pct = body.get("rollout_pct", 100)
    if not isinstance(rollout_pct, int) or not (0 <= rollout_pct <= 100):
        return 400, {"error": "rollout_pct_must_be_0_to_100"}
    row = _get_memory_version(conn, version_id=version_id)
    if row is None:
        return 404, {"error": "version_not_found"}
    try:
        storage.activate_version(
            conn,
            kind="memory_snapshot",
            subkey="",
            version_id=version_id,
            source_filter=source_filter,
            rollout_pct=rollout_pct,
            activated_by="user",
        )
        conn.execute(
            "UPDATE memory_snapshots SET status='active' WHERE id=?",
            (version_id,),
        )
    except Exception as exc:
        logger.exception("POST /api/memory/activate db-phase failed")
        return 500, {"error": "activate_failed", "detail": str(exc)}
    # Write the three blobs to disk atomically. We do this *here*
    # (synchronously, before firing the hook) so the operator sees a 5xx
    # if the disk write fails — same UX as trigger editor's yaml write.
    # The subscriber fired below only reloads the live MemoryStore
    # (which needs an in-process ref the handler doesn't have); the
    # subscriber explicitly does NOT redo this disk write.
    try:
        from observability.memory_snapshot_writer import (
            sync_active_memory_snapshot_to_disk,
        )
        sync_active_memory_snapshot_to_disk(
            conn, source_filter=source_filter,
        )
    except Exception as exc:
        logger.exception("POST /api/memory/activate disk-write failed")
        return 500, {
            "error": "memory_disk_write_failed",
            "detail": str(exc),
            "version_id": version_id,
        }
    _maybe_fire_version_change(
        kind="memory_snapshot", subkey="",
        source_filter=source_filter, version_id=version_id,
    )
    return 200, {
        "ok": True,
        "version_id": version_id,
        "source_filter": source_filter,
        "rollout_pct": rollout_pct,
    }


def handle_POST_memory_archive(
    conn: sqlite3.Connection,
    *,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/memory/archive → mark a memory_snapshots row archived."""
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    version_id = body.get("version_id")
    if not isinstance(version_id, int):
        return 400, {"error": "version_id_required"}
    row = _get_memory_version(conn, version_id=version_id)
    if row is None:
        return 404, {"error": "version_not_found"}
    try:
        cur = conn.execute(
            "UPDATE memory_snapshots SET status='archived' WHERE id=?",
            (version_id,),
        )
        if cur.rowcount == 0:
            return 404, {"error": "version_not_found"}
    except Exception as exc:
        logger.exception("POST /api/memory/archive failed")
        return 500, {"error": "archive_failed", "detail": str(exc)}
    return 200, {"ok": True, "version_id": version_id}


# ─────────────────────────────────────────────────────────────────────────
# Trigger editor handlers
# ─────────────────────────────────────────────────────────────────────────


def handle_GET_trigger_editor(conn: sqlite3.Connection) -> str:
    """GET /editor/trigger → single yaml textarea editor page.

    Shows the on-disk ``triggers.yaml`` path so the operator knows
    where activation will write. When no DB row exists yet, seeds the
    textarea from the on-disk file (best-effort — if the file is missing
    the textarea starts empty).
    """
    active = storage.get_active_version(
        conn, kind="trigger_rule_set", subkey="",
    )
    if active is not None:
        current_yaml = active.get("content") or ""
        current_active_id = active["version_id"]
        current_active_note = active.get("note")
    else:
        # Best-effort seed from disk so the user has something to edit
        # rather than a blank textarea on first open.
        current_yaml = ""
        try:
            disk_path = trigger_yaml_path_provider()
            if disk_path.is_file():
                current_yaml = disk_path.read_text(encoding="utf-8")
        except Exception as exc:
            logger.debug("trigger editor: disk seed failed: %s", exc)
        current_active_id = None
        current_active_note = None
    history = _list_trigger_history(conn, limit=20)
    try:
        yaml_disk_path = str(trigger_yaml_path_provider())
    except Exception:
        yaml_disk_path = None
    return render_trigger_editor(
        current_yaml=current_yaml,
        current_active_id=current_active_id,
        current_active_note=current_active_note,
        history=history,
        yaml_disk_path=yaml_disk_path,
    )


def handle_POST_trigger_draft(
    conn: sqlite3.Connection,
    *,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/trigger/draft → insert a new trigger_rule_sets row.

    Body: ``{"yaml_content": str, "note": str?}``.

    We do *not* parse / validate the yaml here — the rule engine has its
    own validation when it loads the file. The editor is a free-form
    text editor; the operator owns correctness.
    """
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    yaml_content = body.get("yaml_content")
    if not isinstance(yaml_content, str):
        return 400, {"error": "yaml_content_required"}
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        return 400, {"error": "note_must_be_string"}
    import hashlib as _hashlib
    sha = _hashlib.sha256(yaml_content.encode("utf-8")).hexdigest()
    existing_row = conn.execute(
        "SELECT id FROM trigger_rule_sets WHERE content_sha256=?",
        (sha,),
    ).fetchone()
    if existing_row is not None:
        return 200, {
            "version_id": int(existing_row["id"]),
            "existing": True,
        }
    try:
        version_id = storage.insert_version(
            conn,
            kind="trigger_rule_set",
            subkey="",
            content=yaml_content,
            status="draft",
            author="user",
            note=note,
        )
    except Exception as exc:
        logger.exception("POST /api/trigger/draft failed")
        return 500, {"error": "insert_failed", "detail": str(exc)}
    return 200, {"version_id": int(version_id), "existing": False}


def handle_POST_trigger_activate(
    conn: sqlite3.Connection,
    *,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/trigger/activate → flip pointer + atomically write yaml to disk.

    Body: ``{"version_id": int, "source_filter": "*"?, "rollout_pct": 100?}``.

    Disk-write strategy: ``tempfile.mkstemp(dir=parent) + os.replace`` so
    the live rule engine's mtime-based reload never sees a half-written
    file. The DB UPDATE runs first; if it succeeds but disk write
    fails, we still return 500 and the runtime falls back to the
    previous on-disk content. The caller may retry activation to
    reconcile the database row with the on-disk file.
    """
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    version_id = body.get("version_id")
    if not isinstance(version_id, int):
        return 400, {"error": "version_id_required"}
    source_filter = body.get("source_filter", storage.SOURCE_FILTER_ANY)
    if not isinstance(source_filter, str) or not source_filter:
        return 400, {"error": "source_filter_must_be_nonempty_string"}
    rollout_pct = body.get("rollout_pct", 100)
    if not isinstance(rollout_pct, int) or not (0 <= rollout_pct <= 100):
        return 400, {"error": "rollout_pct_must_be_0_to_100"}
    row = _get_trigger_version(conn, version_id=version_id)
    if row is None:
        return 404, {"error": "version_not_found"}
    try:
        storage.activate_version(
            conn,
            kind="trigger_rule_set",
            subkey="",
            version_id=version_id,
            source_filter=source_filter,
            rollout_pct=rollout_pct,
            activated_by="user",
        )
        conn.execute(
            "UPDATE trigger_rule_sets SET status='active' WHERE id=?",
            (version_id,),
        )
    except Exception as exc:
        logger.exception("POST /api/trigger/activate db-phase failed")
        return 500, {"error": "activate_failed", "detail": str(exc)}
    # Atomic disk write of the yaml content so the live engine reloads it.
    yaml_written = False
    yaml_path: Optional[Path] = None
    try:
        yaml_path = trigger_yaml_path_provider()
        _atomic_write_text(yaml_path, row["yaml_content"])
        yaml_written = True
    except Exception as exc:
        logger.exception("POST /api/trigger/activate disk-write failed (%s)",
                         yaml_path)
        # DB pointer is already flipped; surface the disk-write failure
        # to the operator but leave the DB as-is. The next promote will
        # re-attempt the write.
        return 500, {
            "error": "yaml_disk_write_failed",
            "detail": str(exc),
            "version_id": version_id,
            "yaml_path": str(yaml_path) if yaml_path else None,
        }
    _maybe_fire_version_change(
        kind="trigger_rule_set", subkey="",
        source_filter=source_filter, version_id=version_id,
    )
    return 200, {
        "ok": True,
        "version_id": version_id,
        "source_filter": source_filter,
        "rollout_pct": rollout_pct,
        "yaml_written": yaml_written,
        "yaml_path": str(yaml_path) if yaml_path else None,
    }


def handle_POST_trigger_archive(
    conn: sqlite3.Connection,
    *,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/trigger/archive → mark a trigger_rule_sets row archived."""
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    version_id = body.get("version_id")
    if not isinstance(version_id, int):
        return 400, {"error": "version_id_required"}
    row = _get_trigger_version(conn, version_id=version_id)
    if row is None:
        return 404, {"error": "version_not_found"}
    try:
        cur = conn.execute(
            "UPDATE trigger_rule_sets SET status='archived' WHERE id=?",
            (version_id,),
        )
        if cur.rowcount == 0:
            return 404, {"error": "version_not_found"}
    except Exception as exc:
        logger.exception("POST /api/trigger/archive failed")
        return 500, {"error": "archive_failed", "detail": str(exc)}
    return 200, {"ok": True, "version_id": version_id}


# ─────────────────────────────────────────────────────────────────────────
# Memory + Trigger diff handlers
# ─────────────────────────────────────────────────────────────────────────


def handle_GET_diff_memory(
    conn: sqlite3.Connection, *, a_id: int, b_id: int,
) -> str:
    """GET /diff/memory?from=<a>&to=<b> → 3-blob unified diff page."""
    a = _get_memory_version(conn, version_id=a_id)
    b = _get_memory_version(conn, version_id=b_id)
    if a is None or b is None:
        return render_error_page(
            status=404, title="Diff not found",
            detail=f"memory_snapshots row missing: a_id={a_id} b_id={b_id}",
        )
    return render_memory_diff_page(
        a, b,
        title=f"Memory diff: v.{a_id} → v.{b_id}",
        back_url="/editor/memory",
    )


def handle_GET_diff_trigger(
    conn: sqlite3.Connection, *, a_id: int, b_id: int,
) -> str:
    """GET /diff/trigger?from=<a>&to=<b> → triggers.yaml unified diff page."""
    a = _get_trigger_version(conn, version_id=a_id)
    b = _get_trigger_version(conn, version_id=b_id)
    if a is None or b is None:
        return render_error_page(
            status=404, title="Diff not found",
            detail=f"trigger_rule_sets row missing: a_id={a_id} b_id={b_id}",
        )
    return render_trigger_diff_page(
        a["yaml_content"], b["yaml_content"],
        title=f"Trigger diff: v.{a_id} → v.{b_id}",
        back_url="/editor/trigger",
    )


# ─────────────────────────────────────────────────────────────────────────
# Triggers + Connectors management API
#
# These endpoints back the mac-app Settings pane's Triggers + Connectors
# sections. The pattern mirrors the existing editor handlers (pure
# functions returning ``(status, dict)``), but they read from the live
# triggers.yaml (via the rule loader) rather than the editor's
# trigger_rule_sets snapshot table — that way a toggle in Settings
# round-trips with the same yaml the engine reads at firing time.
#
# Three endpoints:
#   GET  /api/triggers                  → list of all rules
#   POST /api/triggers/<rule_id>/enabled → flip one rule's enabled bit
#   GET  /api/connectors                → static-list + runtime status
# ─────────────────────────────────────────────────────────────────────────


def _connector_data_root() -> Path:
    """Return the user-runtime root the connectors inspect (``$FG_DATA_ROOT``
    override or ``~/.focusguardian``)."""
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".focusguardian"


_TODAY_ACTION_KEYS = (
    "id",
    "title",
    "subtitle",
    "source",
    "source_kind",
    "due_at",
    "priority",
    "status",
    "session_id",
    "storage_ref",
    "created_at",
    "source_ref",
    "owner",
    "counterparty",
    "why",
    "evidence",
    "agent_can_do",
    "confidence",
    "updated_at",
    "last_refreshed_at",
)
_TODAY_VISIBLE_SOURCE_KINDS = {"heartbeat", "user_cron"}


def _safe_json_dict(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        data = json.loads(str(raw))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _first_surface_evidence_ref(evidence: Any) -> Optional[str]:
    if not isinstance(evidence, list):
        return None
    for item in evidence:
        if not isinstance(item, dict):
            continue
        for key in ("ref", "url", "source_ref", "raw_path", "path"):
            value = str(item.get(key) or "").strip()
            if value:
                return value
    return None


def _today_action_row(
    *,
    action_id: str,
    title: str,
    subtitle: str,
    source: str,
    source_kind: str,
    due_at: Any,
    priority: Any,
    status: str,
    session_id: Optional[str],
    created_at: Any,
    storage_ref: Any = None,
    source_ref: Any = None,
    why: Any = None,
    evidence: Any = None,
    agent_can_do: Any = None,
    confidence: Any = None,
    updated_at: Any = None,
    last_refreshed_at: Any = None,
) -> Dict[str, Any]:
    row = {
        "id": str(action_id),
        "title": str(title or "Untitled action"),
        "subtitle": str(subtitle or ""),
        "source": str(source or "unknown"),
        "source_kind": str(source_kind or "unknown"),
        "due_at": _json_time(due_at),
        "priority": priority,
        "status": str(status or ""),
        "session_id": str(session_id) if session_id else None,
        "storage_ref": str(storage_ref) if storage_ref else None,
        "created_at": _json_time(created_at),
        "source_ref": str(source_ref or action_id),
        "owner": None,
        "counterparty": None,
        "why": why,
        "evidence": evidence if isinstance(evidence, list) else [],
        "agent_can_do": agent_can_do if isinstance(agent_can_do, list) else [],
        "confidence": confidence,
        "updated_at": _json_time(updated_at),
        "last_refreshed_at": _json_time(last_refreshed_at),
    }
    return {k: row.get(k) for k in _TODAY_ACTION_KEYS}


def _query_surface_event_actions(db_path: Path) -> List[Dict[str, Any]]:
    if not db_path.is_file():
        return []
    try:
        from plugins.memory.focus_guardian.memory import MemoryStore

        store = MemoryStore(db_path=db_path)
        try:
            events = store.query_surface_events(surface_kind="today", status="active")
        finally:
            store.close()
    except Exception as exc:
        logger.debug("today actions: surface events probe failed: %s", exc)
        return []

    actions: List[Dict[str, Any]] = []
    for event in events:
        if event.source_kind not in _TODAY_VISIBLE_SOURCE_KINDS:
            continue
        source_ref = event.source_ref or _first_surface_evidence_ref(event.evidence) or event.id
        actions.append(
            _today_action_row(
                action_id=event.id,
                title=event.title,
                subtitle=event.body or "",
                source=event.source,
                source_kind=event.source_kind,
                due_at=event.due_at,
                priority=event.priority,
                status=event.status,
                session_id=event.session_id,
                storage_ref=event.debug_meta.get("storage_ref"),
                created_at=event.created_at,
                source_ref=source_ref,
                why=event.body,
                evidence=event.evidence,
                agent_can_do=event.agent_can_do,
                confidence=event.confidence,
                updated_at=event.updated_at,
                last_refreshed_at=event.updated_at,
            )
        )
    return actions


def _json_time(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number > 10_000_000_000:
        number = number / 1000.0
    import datetime as _dt
    return _dt.datetime.fromtimestamp(number).isoformat(timespec="seconds")


def _priority_bucket(value: Any) -> Optional[str]:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    if score >= 8.0:
        return "high"
    if score >= 5.0:
        return "medium"
    if score > 0:
        return "low"
    return None


def _sqlite_columns(db_path: Path, table: str) -> List[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return [str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")]
    finally:
        conn.close()


def _query_r5_commitment_actions(db_path: Path) -> List[Dict[str, Any]]:
    if not db_path.is_file():
        return []
    try:
        cols = set(_sqlite_columns(db_path, "commitments"))
        required = {"id", "text"}
        if not required.issubset(cols):
            return []
        select_cols = [
            "id",
            "text",
            "status" if "status" in cols else "NULL AS status",
            "due_at" if "due_at" in cols else "NULL AS due_at",
            "created_at" if "created_at" in cols else "NULL AS created_at",
            (
                "importance_score"
                if "importance_score" in cols
                else "NULL AS importance_score"
            ),
            "source_thread_id" if "source_thread_id" in cols else "NULL AS source_thread_id",
            "source_event_id" if "source_event_id" in cols else "NULL AS source_event_id",
            "meta" if "meta" in cols else "NULL AS meta",
        ]
        where = ""
        params: Tuple[Any, ...] = ()
        if "status" in cols:
            where = "WHERE status IN (?, ?, ?)"
            params = ("open", "in_progress", "active")
        sql = (
            f"SELECT {', '.join(select_cols)} FROM commitments {where} "
            "ORDER BY CASE WHEN due_at IS NULL THEN 1 ELSE 0 END, "
            "due_at ASC, COALESCE(created_at, 0) DESC LIMIT 100"
        )
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("today actions: commitments probe failed: %s", exc)
        return []

    actions: List[Dict[str, Any]] = []
    for row in rows:
        meta = _safe_json_dict(row["meta"])
        source = meta.get("source") or meta.get("connector") or "memory"
        session_id = meta.get("session_id") or meta.get("resume_session_id")
        subtitle_bits = []
        if row["source_thread_id"]:
            subtitle_bits.append(f"thread {row['source_thread_id']}")
        if row["source_event_id"]:
            subtitle_bits.append(f"event {row['source_event_id']}")
        source_ref = (
            meta.get("source_ref")
            or row["source_event_id"]
            or row["source_thread_id"]
            or row["id"]
        )
        actions.append(
            _today_action_row(
                action_id=f"commitment:{row['id']}",
                title=row["text"],
                subtitle=" · ".join(subtitle_bits) or "Active commitment",
                source=str(source),
                source_kind="commitment",
                due_at=row["due_at"],
                priority=_priority_bucket(row["importance_score"]),
                status=row["status"] or "open",
                session_id=str(session_id) if session_id else None,
                created_at=row["created_at"],
                source_ref=source_ref,
            )
        )
    return actions


def _query_legacy_commitment_actions(db_path: Path) -> List[Dict[str, Any]]:
    if not db_path.is_file():
        return []
    try:
        cols = set(_sqlite_columns(db_path, "commitments"))
        required = {"commitment_id", "text"}
        if not required.issubset(cols):
            return []
        select_cols = [
            "commitment_id",
            "text",
            "status" if "status" in cols else "NULL AS status",
            "due_at" if "due_at" in cols else "NULL AS due_at",
            "committed_at" if "committed_at" in cols else "NULL AS committed_at",
            "importance" if "importance" in cols else "NULL AS importance",
            "source" if "source" in cols else "NULL AS source",
            "source_event_id" if "source_event_id" in cols else "NULL AS source_event_id",
            "evidence" if "evidence" in cols else "NULL AS evidence",
        ]
        where = ""
        params: Tuple[Any, ...] = ()
        if "status" in cols:
            where = "WHERE status IN (?, ?)"
            params = ("open", "in_progress")
        sql = (
            f"SELECT {', '.join(select_cols)} FROM commitments {where} "
            "ORDER BY CASE WHEN due_at IS NULL THEN 1 ELSE 0 END, "
            "due_at ASC, COALESCE(committed_at, 0) DESC LIMIT 100"
        )
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("today actions: legacy commitments probe failed: %s", exc)
        return []

    actions: List[Dict[str, Any]] = []
    for row in rows:
        evidence = _safe_json_dict(row["evidence"])
        session_id = evidence.get("session_id") or evidence.get("resume_session_id")
        actions.append(
            _today_action_row(
                action_id=f"commitment:{row['commitment_id']}",
                title=row["text"],
                subtitle=(
                    f"event {row['source_event_id']}"
                    if row["source_event_id"]
                    else "Active commitment"
                ),
                source="memory",
                source_kind="commitment",
                due_at=row["due_at"],
                priority=_priority_bucket(row["importance"]),
                status=row["status"] or "open",
                session_id=str(session_id) if session_id else None,
                created_at=row["committed_at"],
                source_ref=row["source_event_id"] or row["commitment_id"],
            )
        )
    return actions


def _load_json_file(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.debug("today actions: failed to read %s: %s", path, exc)
        return None


_TODAY_SESSION_FILE_SCAN_LIMIT = 200
_TODAY_SESSION_INDEX_SCAN_LIMIT = 200


def _recent_session_json_paths(sessions_dir: Path) -> List[Path]:
    """Return recent per-session JSON files without reading every transcript."""
    if not sessions_dir.is_dir():
        return []
    candidates: List[Tuple[float, Path]] = []
    try:
        for path in sessions_dir.glob("*.json"):
            if path.name == "sessions.json" or not path.is_file():
                continue
            try:
                candidates.append((path.stat().st_mtime, path))
            except FileNotFoundError:
                continue
    except OSError as exc:
        logger.debug("today actions: failed to scan sessions dir %s: %s", sessions_dir, exc)
        return []
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [path for _mtime, path in candidates[:_TODAY_SESSION_FILE_SCAN_LIMIT]]


def _session_entry_sort_key(entry: Dict[str, Any]) -> str:
    for key in ("updated_at", "last_updated", "created_at", "session_start"):
        value = entry.get(key)
        if value:
            return str(value)
    return ""


def _recent_session_index_entries(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        entry = dict(value)
        entry.setdefault("session_key", key)
        candidates.append(entry)
    candidates.sort(key=_session_entry_sort_key, reverse=True)
    return candidates[:_TODAY_SESSION_INDEX_SCAN_LIMIT]


def _iter_session_entries(root: Path) -> Iterable[Dict[str, Any]]:
    sessions_dir = root / "sessions"
    index = sessions_dir / "sessions.json"
    data = _load_json_file(index) if index.is_file() else None
    if isinstance(data, dict):
        recent_entries = _recent_session_index_entries(data)
        if recent_entries:
            yield from recent_entries
            return

    if sessions_dir.is_dir():
        for path in _recent_session_json_paths(sessions_dir):
            data = _load_json_file(path)
            if not isinstance(data, dict):
                continue
            session_id = data.get("session_id") or path.stem
            messages = data.get("messages_history") or data.get("messages") or []
            title = data.get("display_name") or data.get("title")
            if not title and isinstance(messages, list) and messages:
                for message in reversed(messages):
                    if not isinstance(message, dict):
                        continue
                    if message.get("role") != "assistant":
                        continue
                    title = str(message.get("content") or "").strip()
                    break
                if not title:
                    last = messages[-1] if isinstance(messages[-1], dict) else {}
                    title = str(last.get("content") or "Recent session")[:120]
            yield {
                "session_id": session_id,
                "display_name": title or f"Chat session {session_id}",
                "platform": data.get("platform") or "macapp_stdio",
                "source": data.get("source") or data.get("platform") or "macapp_stdio",
                "created_at": data.get("created_at") or data.get("session_start"),
                "updated_at": data.get("updated_at") or data.get("last_updated"),
                "silent": data.get("silent", False),
                "messages": messages,
            }


def _session_is_silent(entry: Dict[str, Any]) -> bool:
    if entry.get("silent") is True:
        return True
    surface_type = str(entry.get("surface_type") or "").lower()
    if surface_type in {"silent", "memory_only", "none"}:
        return True
    status = str(entry.get("status") or "").lower()
    if status == "silent":
        return True
    messages = entry.get("messages")
    if isinstance(messages, list):
        for message in reversed(messages):
            if not isinstance(message, dict):
                continue
            if message.get("role") != "assistant":
                continue
            content = str(message.get("content") or "").strip().lower()
            return content in {"[silent]", "silent", "heartbeat_ok"}
    return False


def _session_action_candidates(root: Path) -> List[Dict[str, Any]]:
    actions: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for entry in _iter_session_entries(root):
        session_id = str(entry.get("session_id") or "").strip()
        if not session_id or session_id in seen or _session_is_silent(entry):
            continue
        seen.add(session_id)
        source = (
            entry.get("source")
            or entry.get("trigger_source")
            or entry.get("platform")
            or "session"
        )
        title = (
            entry.get("display_name")
            or entry.get("title")
            or entry.get("summary")
            or f"Review session {session_id}"
        )
        surface_type = str(entry.get("surface_type") or "").lower()
        surfaced = bool(entry.get("surfaced")) or surface_type == "user_notify"
        actions.append(
            _today_action_row(
                action_id=f"session:{session_id}",
                title=str(title),
                subtitle=str(entry.get("session_key") or entry.get("platform") or ""),
                source=str(source),
                source_kind="session",
                due_at=None,
                priority=entry.get("priority"),
                status="surfaced" if surfaced else "recent",
                session_id=session_id,
                created_at=entry.get("created_at") or entry.get("updated_at"),
                source_ref=entry.get("source_ref") or session_id,
            )
        )
    actions.sort(key=lambda a: str(a.get("created_at") or ""), reverse=True)
    return actions[:20]


_TODAY_ACTIONS_CACHE_TTL_SECONDS = 2.0
_TODAY_ACTIONS_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_TODAY_COMING_UP_CACHE_TTL_SECONDS = 2.0
_TODAY_COMING_UP_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_TODAY_ACTION_ALLOWED_STATUSES = {"active", "hidden", "dismissed", "resolved"}


def _today_actions_cache_key(root: Path) -> str:
    return str(root.expanduser().resolve())


def _clear_today_actions_cache(root: Path) -> None:
    _TODAY_ACTIONS_CACHE.pop(_today_actions_cache_key(root), None)


def handle_GET_today_actions() -> Tuple[int, List[Dict[str, Any]]]:
    """GET /api/today/actions -> read-only user attention surface.

    Today does not infer tasks from raw memory, commitments, or session logs.
    Agent runs that decide something deserves user attention must explicitly
    emit a surface event; this endpoint only reads those events.
    """
    root = _connector_data_root()
    cache_key = _today_actions_cache_key(root)
    now = time.monotonic()
    cached = _TODAY_ACTIONS_CACHE.get(cache_key)
    if cached is not None:
        expires_at, cached_body = cached
        if now < expires_at:
            return 200, copy.deepcopy(cached_body)

    r5_db = root / "memory" / "db" / "memory.sqlite"
    body = _query_surface_event_actions(r5_db)
    _TODAY_ACTIONS_CACHE[cache_key] = (
        now + _TODAY_ACTIONS_CACHE_TTL_SECONDS,
        copy.deepcopy(body),
    )
    return 200, body


def handle_POST_today_action_status(
    action_id: str,
    body: Optional[Mapping[str, Any]] = None,
    *,
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/today/actions/<id>/status.

    Today is not a task database, but dismissals need persistence so a hidden
    surface event does not reappear after refresh. This endpoint only
    mutates the status/debug metadata of an already-emitted surface event.
    """
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    clean_id = str(action_id or "").strip()
    if not clean_id or "/" in clean_id:
        return 400, {"ok": False, "error_kind": "invalid_id", "error": "invalid action id"}

    payload = body or {}
    status = str(payload.get("status") or "").strip()
    if status not in _TODAY_ACTION_ALLOWED_STATUSES:
        return 400, {
            "ok": False,
            "error_kind": "invalid_status",
            "error": f"status must be one of {sorted(_TODAY_ACTION_ALLOWED_STATUSES)}",
        }

    root = _connector_data_root()
    db_path = root / "memory" / "db" / "memory.sqlite"
    if not db_path.is_file():
        return 404, {"ok": False, "error_kind": "not_found", "error": "surface event not found"}

    import time as _time

    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT id FROM surface_events WHERE id = ?",
                (clean_id,),
            ).fetchone()
            if row is None:
                return 404, {
                    "ok": False,
                    "error_kind": "not_found",
                    "error": "surface event not found",
                }
            now_ms = int(_time.time() * 1000)
            conn.execute(
                "UPDATE surface_events SET status = ?, updated_at = ? WHERE id = ?",
                (status, now_ms, clean_id),
            )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return 500, {"ok": False, "error_kind": "sqlite_error", "error": str(exc)}

    _clear_today_actions_cache(root)
    return 200, {"ok": True, "id": clean_id, "status": status}


def _normalize_days(days: Any) -> int:
    try:
        value = int(days)
    except (TypeError, ValueError):
        return 7
    return max(1, min(value, 30))


def _read_macos_pim_last_run(root: Path) -> Dict[str, Any]:
    path = root / "memory" / "macos_pim" / "_sync" / "last_run.json"
    data = _load_json_file(path)
    return data if isinstance(data, dict) else {}


def _calendar_error_status(last_run: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    errors = last_run.get("errors")
    if not isinstance(errors, list):
        return None
    for err in errors:
        if not isinstance(err, dict):
            continue
        if str(err.get("domain") or "") != "calendar":
            continue
        kind = str(err.get("error_kind") or "").upper()
        if _is_runtime_offline_error_kind(kind):
            return {
                "status": "offline",
                "message": "runtime offline; waiting for mac-app reconnect",
                "remediation": (
                    err.get("remediation")
                    or "Open FocusGuardian and wait for the runtime socket to reconnect."
                ),
                "error_kind": kind,
                "runtime_status": "waiting_reconnect",
            }
        if kind in {"PERMISSION_DENIED", "NOT_AUTHORIZED", "TCC_DENIED"}:
            return {
                "status": "needs_permission",
                "message": "需要打开日历权限",
                "remediation": err.get("remediation") or "请在连接器里打开日历权限。",
                "error_kind": kind,
            }
        return {
            "status": "needs_sync",
            "message": "日历同步失败",
            "remediation": err.get("remediation") or "请稍后重试。",
            "error_kind": kind or "UNKNOWN",
        }
    return None


def _coerce_epoch_ms(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number < 10_000_000_000:
            number *= 1000
        return int(number)
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        pass
    else:
        if number < 10_000_000_000:
            number *= 1000
        return int(number)

    try:
        import datetime as _dt

        normalized = text.replace("Z", "+00:00")
        return int(_dt.datetime.fromisoformat(normalized).timestamp() * 1000)
    except Exception:
        return None


def _first_meta_time(meta: Dict[str, Any], keys: Tuple[str, ...]) -> Optional[int]:
    for key in keys:
        value = meta.get(key)
        parsed = _coerce_epoch_ms(value)
        if parsed is not None:
            return parsed
    payload = meta.get("payload")
    if isinstance(payload, dict):
        for key in keys:
            parsed = _coerce_epoch_ms(payload.get(key))
            if parsed is not None:
                return parsed
    return None


def _today_coming_up_row(row: sqlite3.Row) -> Optional[Dict[str, Any]]:
    meta = _safe_json_dict(row["meta"])
    record_type = str(row["record_type"] or "")
    if record_type == "calendar_event":
        start_at = _first_meta_time(meta, ("start_at", "start", "start_time"))
        end_at = _first_meta_time(meta, ("end_at", "end", "end_time"))
        calendar_name = str(meta.get("calendar_name") or meta.get("calendar_title") or "")
    elif record_type == "native_task":
        status = str(row["status"] or meta.get("status") or "").lower()
        if status in {"done", "completed", "deleted", "cancelled", "canceled"}:
            return None
        start_at = _first_meta_time(meta, ("due_at", "due_time", "deadline", "deadline_at", "reminder_time"))
        end_at = None
        calendar_name = str(meta.get("list_name") or meta.get("tasklist_name") or "")
    else:
        return None

    if start_at is None:
        return None
    record_id = str(row["id"])
    return {
        "id": record_id,
        "title": str(row["title"] or "Untitled event"),
        "source": str(row["source"] or "macos_pim"),
        "source_kind": record_type,
        "source_ref": str(row["source_ref_id"] or record_id),
        "calendar_name": calendar_name,
        "location": str(meta.get("location") or ""),
        "start_at": _json_time(start_at),
        "end_at": _json_time(end_at),
        "start_at_ms": int(start_at),
        "end_at_ms": int(end_at) if end_at is not None else None,
        "raw_path": row["raw_path"],
        "observed_at": _json_time(row["observed_at"]),
    }


def _query_today_calendar_events(db_path: Path, *, days: int) -> List[Dict[str, Any]]:
    if not db_path.is_file():
        return []
    now_ms = int(time.time() * 1000)
    horizon_ms = now_ms + _normalize_days(days) * 86_400_000
    try:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT id, record_type, title, source, source_ref_id,
                       raw_path, observed_at, status, meta
                FROM semantic_records
                WHERE record_type IN (?, ?)
                  AND source IN (?, ?)
                  AND COALESCE(status, 'active') != 'deleted'
                ORDER BY COALESCE(observed_at, updated_at, created_at) DESC
                LIMIT 200
                """,
                ("calendar_event", "native_task", "macos_pim", "feishu"),
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("today coming up: calendar event query failed: %s", exc)
        return []

    items: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        item = _today_coming_up_row(row)
        if item is None:
            continue
        start_ms = item.get("start_at_ms")
        if not isinstance(start_ms, int):
            continue
        if start_ms < now_ms - 3_600_000 or start_ms > horizon_ms:
            continue
        native_key = f"{item.get('source')}:{item.get('source_kind')}:{item.get('source_ref') or item['id']}"
        if native_key in seen:
            continue
        seen.add(native_key)
        items.append(item)
    items.sort(key=lambda x: (x.get("start_at_ms") or 0, x.get("title") or ""))
    return items[:20]


def _today_coming_up_payload(
    *,
    root: Path,
    days: int,
    items: List[Dict[str, Any]],
    sync_error: Optional[str] = None,
) -> Dict[str, Any]:
    last_run = _read_macos_pim_last_run(root)
    if items:
        status = "ok"
        message = ""
        remediation = None
    else:
        error_status = _calendar_error_status(last_run)
        if error_status is not None:
            status = str(error_status["status"])
            message = str(error_status["message"])
            remediation = error_status.get("remediation")
        elif not last_run:
            status = "needs_sync"
            message = "日历还没有同步，刷新后会显示即将开始的日程。"
            remediation = "请确认日历权限已打开，然后刷新。"
        elif last_run.get("ok") is True:
            status = "empty"
            message = "暂无即将开始的日程"
            remediation = None
        else:
            status = "needs_sync"
            message = "日历同步状态不可用"
            remediation = "请稍后重试。"
    return {
        "status": status,
        "items": items,
        "days": _normalize_days(days),
        "message": message,
        "remediation": remediation,
        "last_run": {
            "ok": last_run.get("ok"),
            "captured_at": _json_time(last_run.get("captured_at")),
            "domains": last_run.get("domains") if isinstance(last_run.get("domains"), dict) else {},
            "errors": last_run.get("errors") if isinstance(last_run.get("errors"), list) else [],
        },
        "sync_error": sync_error,
    }


def handle_GET_today_coming_up(*, days: int = 3) -> Tuple[int, Dict[str, Any]]:
    root = _connector_data_root()
    days = _normalize_days(days)
    if not _connector_is_enabled("macos_pim") or not _connector_is_enabled("calendar"):
        body = {
            "status": "disabled",
            "items": [],
            "days": days,
            "message": "日历连接器已暂停，打开后会恢复同步。",
            "remediation": "请在连接器页重新打开日历。",
            "last_run": {},
            "sync_error": None,
        }
        return 200, body
    cache_key = f"{_today_actions_cache_key(root)}:{days}"
    now = time.monotonic()
    cached = _TODAY_COMING_UP_CACHE.get(cache_key)
    if cached is not None:
        expires_at, cached_body = cached
        if now < expires_at:
            return 200, copy.deepcopy(cached_body)
    r5_db = root / "memory" / "db" / "memory.sqlite"
    items = _query_today_calendar_events(r5_db, days=days)
    body = _today_coming_up_payload(root=root, days=days, items=items)
    _TODAY_COMING_UP_CACHE[cache_key] = (
        now + _TODAY_COMING_UP_CACHE_TTL_SECONDS,
        copy.deepcopy(body),
    )
    return 200, body


def _run_macos_pim_calendar_ingest(*, data_root: Path, domains: List[str]) -> Any:
    from plugins.macos_pim.ingest_worker import run_once

    return run_once(data_root=data_root, domains=domains)


def handle_POST_today_coming_up_refresh(*, days: int = 3) -> Tuple[int, Dict[str, Any]]:
    root = _connector_data_root()
    days = _normalize_days(days)
    _TODAY_COMING_UP_CACHE.pop(f"{_today_actions_cache_key(root)}:{days}", None)
    if not _connector_is_enabled("macos_pim") or not _connector_is_enabled("calendar"):
        return 200, {
            "status": "disabled",
            "items": [],
            "days": days,
            "message": "日历连接器已暂停，打开后会恢复同步。",
            "remediation": "请在连接器页重新打开日历/提醒事项。",
            "last_run": {},
            "sync_error": None,
        }
    sync_error: Optional[str] = None
    try:
        _run_macos_pim_calendar_ingest(data_root=root, domains=["calendar", "reminders"])
    except Exception as exc:
        logger.warning("today coming up refresh: macos_pim ingest failed: %s", exc)
        sync_error = str(exc)
    r5_db = root / "memory" / "db" / "memory.sqlite"
    items = _query_today_calendar_events(r5_db, days=days)
    body = _today_coming_up_payload(
        root=root,
        days=days,
        items=items,
        sync_error=sync_error,
    )
    return 200, body


def handle_GET_triggers() -> Tuple[int, List[Dict[str, Any]]]:
    """GET /api/triggers → list of all rules in the live triggers.yaml.

    Reads via ``triggers.load_rules()`` so both ``triggers.yaml`` (v1) and
    ``screen_triggers.yaml`` (legacy auto-coerced) rules are included.
    The loader already filters invalid / unparseable rows.

    Rules with a populated ``deleted_at`` field are filtered out. Current
    TriggerRule objects do not emit that optional field.

    Response shape (per rule)::

        {
          "id": "...",
          "source": "screen",
          "enabled": true,
          "prompt": "...",
          "cooldown_seconds": 300,
          "surface_type": "user_notify",
          "backend": null,            # not on TriggerRule schema yet
          "when": {...},
          "created_at": "...",
          "created_by": "agent",
          "updated_at": null,         # not on TriggerRule schema yet
          "deleted_at": null,
        }
    """
    try:
        from triggers.engine.rule_store import all_rules
    except Exception as exc:
        logger.exception("GET /api/triggers: rule_store import failed")
        return 500, [{"error": "rule_store_unavailable", "detail": str(exc)}]
    try:
        rules = [
            r for r in all_rules()
            if r.deleted_at is None and str(r.prompt or "").strip()
        ]
    except Exception as exc:
        logger.exception("GET /api/triggers: all_rules() raised")
        return 500, [{"error": "load_rules_failed", "detail": str(exc)}]
    return 200, [_rule_to_api_row(r) for r in rules]


def handle_GET_trigger_diagnostics(
    conn: sqlite3.Connection,
    *,
    rule_id: Optional[str] = None,
    limit: int = 50,
) -> Tuple[int, Dict[str, Any]]:
    """Read-only failed-trigger diagnostics from trace_sessions."""
    try:
        limit_int = int(limit)
    except (TypeError, ValueError):
        return 400, {"error": "invalid_limit", "detail": "limit must be an integer"}
    if limit_int < 1:
        return 400, {"error": "invalid_limit", "detail": "limit must be >= 1"}
    limit_int = min(limit_int, 200)

    where = ["source LIKE 'trigger:%'", "outcome = 'failed'"]
    params: list[Any] = []
    if rule_id:
        where.append("rule_id = ?")
        params.append(rule_id)

    try:
        rows = conn.execute(
            f"""
            SELECT id, source, parent_session_id, started_at_ms, ended_at_ms,
                   outcome, final_response_preview, model, total_turns,
                   total_tool_calls, total_input_tokens, total_output_tokens,
                   total_cost_usd, total_elapsed_ms, sp_version_id,
                   memory_snapshot_id, trigger_rule_set_id, jsonl_path,
                   jsonl_bytes, rule_id, backend
            FROM trace_sessions
            WHERE {' AND '.join(where)}
            ORDER BY started_at_ms DESC, id DESC
            LIMIT ?
            """,
            (*params, limit_int),
        ).fetchall()
    except Exception as exc:
        logger.exception("GET /api/triggers/diagnostics failed")
        return 500, {"error": "trigger_diagnostics_failed", "detail": str(exc)}

    return 200, {
        "rule_id": rule_id,
        "diagnostics": [dict(row) for row in rows],
    }


def handle_GET_run_profile_tools() -> Tuple[int, Dict[str, Any]]:
    """Read-only RunProfile -> tool inventory for diagnostics."""
    try:
        from agent.run_profiles import (
            run_profile_tool_matrix,
            run_profile_tool_matrix_diagnostics,
        )

        matrix = run_profile_tool_matrix()
        diagnostics = run_profile_tool_matrix_diagnostics(tuple(matrix.keys()))
        profiles: Dict[str, Dict[str, Any]] = {}
        violations = []
        for kind, inventory in matrix.items():
            diagnostic = diagnostics.get(kind)
            diagnostic_payload = {
                "required_tools": list(diagnostic.required_tools) if diagnostic else [],
                "disallowed_tools": list(diagnostic.disallowed_tools) if diagnostic else [],
                "missing_required_tools": (
                    list(diagnostic.missing_required_tools) if diagnostic else []
                ),
                "leaked_disallowed_tools": (
                    list(diagnostic.leaked_disallowed_tools) if diagnostic else []
                ),
                "ok": bool(diagnostic.ok) if diagnostic else True,
            }
            if diagnostic and not diagnostic.ok:
                violations.append({
                    "session_kind": kind,
                    "missing_required_tools": list(diagnostic.missing_required_tools),
                    "leaked_disallowed_tools": list(diagnostic.leaked_disallowed_tools),
                })
            profiles[kind] = {
                "session_kind": inventory.session_kind,
                "visibility": inventory.visibility,
                "enabled_toolsets": (
                    list(inventory.enabled_toolsets)
                    if inventory.enabled_toolsets is not None
                    else None
                ),
                "disabled_toolsets": list(inventory.disabled_toolsets),
                "tool_names": list(inventory.tool_names),
                "diagnostics": diagnostic_payload,
            }
        return 200, {
            "profiles": profiles,
            "diagnostics": {
                "ok": not violations,
                "violations": violations,
            },
        }
    except Exception as exc:
        logger.exception("GET /api/run-profiles/tools failed")
        return 500, {"error": "run_profile_tools_failed", "detail": str(exc)}


def _rule_to_api_row(r: Any, *, legacy_placeholders: bool = True) -> Dict[str, Any]:
    """Stable Settings/API wire row for a V1 engine Rule."""
    return {
        "id": r.id,
        "source": r.source,
        "enabled": bool(r.enabled),
        "prompt": r.prompt,
        "cooldown_seconds": int(r.cooldown_seconds),
        "surface_type": r.surface_type or "user_notify",
        # Legacy rows had no backend/updated_at columns. Keep the old
        # Settings API placeholder contract for those rows while surfacing
        # V1 values for rules authored through the engine store.
        "backend": (
            None if legacy_placeholders and not r.updated_at
            else (r.backend or "our_agent")
        ),
        "when": _json_safe(r.when) if isinstance(r.when, dict) else {},
        "created_at": str(r.created_at) if r.created_at else "",
        "created_by": r.created_by or "user",
        "updated_at": str(r.updated_at) if r.updated_at else (
            None if legacy_placeholders else ""
        ),
        "deleted_at": _json_safe(r.deleted_at),
    }


def _trigger_rule_input_from_body(body: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize plural trigger API bodies into rule_store input."""
    natural_language = body.get("natural_language")
    prompt = body.get("prompt")
    if prompt is None and natural_language is not None:
        prompt = natural_language
    row: Dict[str, Any] = {
        "source": body.get("source"),
        "when": body.get("when") or {},
        "prompt": prompt,
        "cooldown_seconds": int(body.get("cooldown_seconds") or 60),
        "backend": body.get("backend") or "our_agent",
        "surface_type": body.get("surface_type") or "user_notify",
        "enabled": bool(body.get("enabled", True)),
        "created_by": body.get("created_by") or "user",
    }
    if body.get("id"):
        row["id"] = body["id"]
    return row


def handle_POST_triggers_draft(
    *,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/triggers/draft → build a confirmable rule preview.

    This is intentionally provider-neutral: the backend only validates and
    normalizes the explicit source/when fields plus the user's natural
    language prompt. It does not call an LLM to infer source-specific
    conditions.
    """
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    try:
        from triggers.engine.rule_store import rule_from_input

        rule = rule_from_input(_trigger_rule_input_from_body(body), created_by="user")
    except ValueError as exc:
        if "when" in str(exc):
            return 422, {
                "error": "missing_fields",
                "detail": str(exc),
                "missing_fields": ["when"],
                "persisted": False,
            }
        return 400, {"error": "invalid_rule", "detail": str(exc)}
    except Exception as exc:
        logger.exception("POST /api/triggers/draft failed")
        return 500, {"error": "draft_failed", "detail": str(exc)}
    return 200, {
        "ok": True,
        "persisted": False,
        "confirmation_required": True,
        "draft": _rule_to_api_row(rule, legacy_placeholders=False),
    }


def handle_POST_triggers_save(
    *,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/triggers/save → persist a confirmed draft."""
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    if body.get("confirm") is not True:
        return 400, {"error": "confirmation_required"}
    draft = body.get("draft") or body.get("rule")
    if not isinstance(draft, dict):
        return 400, {"error": "draft_required"}
    try:
        from triggers.engine.rule_store import register_rule, rule_from_input

        preview = rule_from_input(
            draft,
            created_by=draft.get("created_by") or "user",
        )
        if preview.enabled:
            blocked = _source_activation_blocker(preview.source, preview.when)
            if blocked is not None:
                return 409, blocked
        rule = register_rule(preview, overwrite=bool(body.get("overwrite", False)))
    except KeyError as exc:
        return 409, {"error": "rule_exists", "detail": str(exc)}
    except ValueError as exc:
        return 400, {"error": "invalid_rule", "detail": str(exc)}
    except Exception as exc:
        logger.exception("POST /api/triggers/save failed")
        return 500, {"error": "save_failed", "detail": str(exc)}
    return 200, {"ok": True, "rule": _rule_to_api_row(rule)}


def _json_safe(obj: Any) -> Any:
    """Recursively coerce yaml-parsed values into json-encodable shapes.

    yaml.safe_load parses ISO-8601 timestamps into ``datetime`` and
    bare integers/floats stay native — only the timestamp case bites
    us. We walk dict / list and ``str()`` anything outside the JSON
    primitive set.
    """
    import datetime as _dt
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    if isinstance(obj, (_dt.datetime, _dt.date)):
        return obj.isoformat()
    return str(obj)


def handle_POST_trigger_enabled(
    *,
    rule_id: str,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/triggers/<rule_id>/enabled → flip the rule's enabled bit.

    Body: ``{"enabled": true|false}``. CSRF-gated.

    Implementation reads the live rules via ``load_rules()``, finds the
    matching rule, replaces its ``enabled`` field, and calls
    ``register_rule(..., overwrite=True)`` to atomically rewrite the yaml.
    ``register_rule`` already handles the tmp + os.replace dance, so the
    rule engine's mtime watcher never sees a half-written file.

    Returns 200 + ``{ok, rule_id, enabled}`` on success, 404 if the
    rule_id doesn't exist, 400 on body errors, 403 on CSRF failure.
    """
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    if not rule_id or not isinstance(rule_id, str):
        return 400, {"error": "rule_id_required"}
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return 400, {"error": "enabled_must_be_bool"}
    try:
        from triggers.engine.rule_store import get_rule, upsert_rule
    except Exception as exc:
        logger.exception("POST /api/triggers/<id>/enabled: imports failed")
        return 500, {"error": "rule_store_unavailable", "detail": str(exc)}
    try:
        target = get_rule(rule_id)
    except Exception as exc:
        logger.exception("POST /api/triggers/<id>/enabled: get_rule failed")
        return 500, {"error": "load_rules_failed", "detail": str(exc)}
    if target is None:
        return 404, {"error": "rule_not_found", "rule_id": rule_id}
    if target.deleted_at is not None:
        return 404, {"error": "rule_not_found", "rule_id": rule_id}
    if enabled:
        blocked = _source_activation_blocker(target.source, target.when)
        if blocked is not None:
            return 409, blocked
    target.enabled = bool(enabled)
    try:
        upsert_rule(target)
    except Exception as exc:
        logger.exception("POST /api/triggers/%s/enabled: persist failed", rule_id)
        return 500, {"error": "persist_failed", "detail": str(exc)}
    return 200, {"ok": True, "rule_id": rule_id, "enabled": bool(enabled)}


def handle_POST_trigger_delete(
    *,
    rule_id: str,
    body: Dict[str, Any],
    x_requested_with: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST /api/triggers/<rule_id>/delete → soft-delete one rule."""
    csrf = _check_csrf(x_requested_with)
    if csrf is not None:
        return csrf
    if not rule_id or not isinstance(rule_id, str) or "/" in rule_id:
        return 400, {"error": "rule_id_required"}
    try:
        from triggers.engine.rule_store import get_rule, soft_delete
    except Exception as exc:
        logger.exception("POST /api/triggers/<id>/delete: imports failed")
        return 500, {"error": "rule_store_unavailable", "detail": str(exc)}
    try:
        target = get_rule(rule_id)
    except Exception as exc:
        logger.exception("POST /api/triggers/<id>/delete: get_rule failed")
        return 500, {"error": "load_rules_failed", "detail": str(exc)}
    if target is None or target.deleted_at is not None:
        return 404, {"error": "rule_not_found", "rule_id": rule_id}
    try:
        soft_delete(rule_id)
    except Exception as exc:
        logger.exception("POST /api/triggers/%s/delete: persist failed", rule_id)
        return 500, {"error": "persist_failed", "detail": str(exc)}
    return 200, {"ok": True, "rule_id": rule_id, "deleted": True}


def _connector_screen_status() -> Dict[str, Any]:
    """Inspect the screen connector — count buffered captures + last mtime.

    Looks under ``$FG_DATA_ROOT/capture-buffer/`` AND
    ``$FG_DATA_ROOT/capture_buffer/`` (both exist in the wild: dashed dir
    is the OCR pipeline's ringbuffer, underscored is CaptureRingBuffer's
    5s screenshot stream). Either one with content → ``active``;
    otherwise ``idle``.
    """
    root = _connector_data_root()
    total_count = 0
    latest_mtime: Optional[float] = None
    for sub in ("capture-buffer", "capture_buffer"):
        d = root / sub
        if not d.is_dir():
            continue
        try:
            for entry in d.iterdir():
                if not entry.is_file():
                    continue
                if entry.suffix.lower() != ".png":
                    continue
                total_count += 1
                try:
                    mt = entry.stat().st_mtime
                except OSError:
                    continue
                if latest_mtime is None or mt > latest_mtime:
                    latest_mtime = mt
        except OSError:
            continue
    if total_count == 0:
        return _apply_screen_capture_health(
            _apply_connector_last_run(
                {
                    "id": "screen",
                    "name": "screen",
                    "status": "idle",
                    "summary": "no captures yet",
                },
                "screen",
            )
        )
    stale_after_seconds = 15 * 60
    is_stale = (
        latest_mtime is not None
        and (time.time() - latest_mtime) > stale_after_seconds
    )
    if latest_mtime is not None:
        import datetime as _dt
        last = _dt.datetime.fromtimestamp(latest_mtime).isoformat(
            timespec="seconds",
        )
        if is_stale:
            summary = (
                f"ring buffer stale: {total_count} captures (last: {last})"
            )
        else:
            summary = f"ring buffer: {total_count} captures (last: {last})"
    else:
        summary = f"ring buffer: {total_count} captures"
    status = "needs_attention" if is_stale else "active"
    row = {
        "id": "screen",
        "name": "screen",
        "status": status,
        "summary": summary,
        "raw_capture_count": total_count,
        "raw_capture_latest_ms": int(latest_mtime * 1000) if latest_mtime else None,
    }
    if is_stale:
        row["remediation"] = (
            "Screen captures are stale. Check Screen Recording permission "
            "and whether FocusGuardian is actively capturing screenshots."
        )
    return _apply_screen_capture_health(_apply_connector_last_run(row, "screen"))


def _screen_capture_health_attention() -> Optional[Dict[str, Any]]:
    """Read mac-app's capture health without invoking ScreenCaptureKit.

    ``capture_status.json`` is written by the mac app's screenshot loops.
    It carries the app-side truth for TCC/capture failures, which is more
    actionable than guessing from stale PNG mtimes alone.
    """
    rel_path = Path("memory") / "screen" / "_sync" / "capture_status.json"
    path = _connector_data_root() / rel_path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    state = str(data.get("state") or "unavailable")
    pipeline = str(data.get("pipeline") or "screen_capture")
    captured_at = data.get("captured_at")
    if data.get("ok") is True:
        row: Dict[str, Any] = {
            "status": "active",
            "summary": f"capture {state} in {pipeline}",
            "status_source": str(rel_path),
            "last_checked_at": captured_at,
            "permission_status": "granted",
            "capture_ok": True,
            "capture_state": state,
            "capture_pipeline": pipeline,
        }
        raw_count = data.get("raw_capture_count")
        raw_latest = data.get("raw_capture_latest_ms")
        latest_path = data.get("latest_screenshot_path")
        if isinstance(raw_count, int):
            row["raw_capture_count"] = raw_count
        if isinstance(raw_latest, int):
            row["raw_capture_latest_ms"] = raw_latest
        if latest_path:
            row["latest_screenshot_path"] = str(latest_path)
        return row
    if data.get("ok") is not False:
        return None
    message = str(data.get("message") or "").strip()
    remediation = str(data.get("remediation") or "").strip()
    row: Dict[str, Any] = {
        "status": "needs_attention",
        "summary": (
            f"capture {state} in {pipeline}"
            + (f": {message}" if message else "")
        ),
        "status_source": str(rel_path),
        "last_checked_at": captured_at,
        "capture_status_ms": _coerce_epoch_ms(captured_at),
        "permission_status": "denied" if state == "permission_denied" else "unknown",
        "capture_ok": False,
        "capture_state": state,
        "capture_pipeline": pipeline,
    }
    error_domain = data.get("error_domain")
    error_code = data.get("error_code")
    error_description = data.get("error_description")
    if error_domain:
        row["capture_error_domain"] = str(error_domain)
    if isinstance(error_code, int):
        row["capture_error_code"] = error_code
    if error_description:
        row["capture_error"] = str(error_description)
    if remediation:
        row["remediation"] = remediation
    return row


def _apply_screen_capture_health(row: Dict[str, Any]) -> Dict[str, Any]:
    health = _screen_capture_health_attention()
    if health:
        capture_status_ms = _coerce_epoch_ms(health.get("capture_status_ms"))
        raw_capture_latest_ms = _coerce_epoch_ms(row.get("raw_capture_latest_ms"))
        raw_capture_is_newer = (
            raw_capture_latest_ms is not None
            and capture_status_ms is not None
            and raw_capture_latest_ms > capture_status_ms
        )
    else:
        raw_capture_is_newer = False
    if not health or raw_capture_is_newer:
        merged = dict(row)
    else:
        merged = dict(row)
        merged.update(health)
    recorded = _connector_recorded_permission_status("screen")
    if not recorded:
        return merged
    merged.update(recorded)
    if recorded["permission_status"] == "granted":
        if merged.get("capture_state") == "permission_denied":
            capture_status_ms = _coerce_epoch_ms(merged.get("capture_status_ms"))
            permission_checked_at = _coerce_epoch_ms(
                recorded.get("permission_checked_at")
            )
            capture_denial_is_newer = (
                capture_status_ms is not None
                and permission_checked_at is not None
                and capture_status_ms > permission_checked_at
            )
            if capture_denial_is_newer:
                merged["permission_status"] = "denied"
                merged["permission_checked_at"] = merged.get("last_checked_at")
                merged["permission_status_source"] = (
                    merged.get("status_source")
                    or "runtime_capture"
                )
            else:
                merged["status"] = "needs_attention"
                merged["summary"] = "屏幕录制已授权，等待 Mira 自动恢复屏幕采集"
                merged["remediation"] = "请保持 Mira 打开并刷新状态；屏幕采集会自动重新检查 macOS 屏幕录制权限。"
        elif merged.get("status") in {"idle", "not_configured"}:
            merged["status"] = "configured"
            merged["summary"] = "屏幕录制已授权，等待屏幕采集启动"
    elif recorded["permission_status"] == "denied":
        last_activity_at = (
            _coerce_epoch_ms(merged.get("raw_capture_latest_ms"))
            or _coerce_epoch_ms(merged.get("last_checked_at"))
        )
        permission_checked_at = _coerce_epoch_ms(recorded.get("permission_checked_at"))
        runtime_proves_permission = (
            merged.get("status") == "active"
            or str(merged.get("capture_state") or "").lower() == "capturing"
        )
        runtime_is_newer = (
            last_activity_at is None
            or permission_checked_at is None
            or last_activity_at >= permission_checked_at
        )
        if runtime_proves_permission and runtime_is_newer:
            merged["permission_status"] = "granted"
            merged["permission_checked_at"] = merged.get("last_checked_at")
            merged["permission_status_source"] = (
                merged.get("status_source")
                or "runtime_capture"
            )
            return merged
        merged["status"] = "needs_attention"
        if merged.get("capture_state") != "permission_denied":
            merged["summary"] = "需要授权屏幕录制"
        else:
            merged["permission_status_source"] = (
                merged.get("status_source")
                or merged.get("permission_status_source")
            )
            merged["permission_checked_at"] = (
                merged.get("last_checked_at")
                or merged.get("permission_checked_at")
            )
        merged.setdefault(
            "remediation",
            "请在系统设置 → 隐私与安全性 → 屏幕录制中允许 Mira。",
        )
    return merged


def _connector_kimi_vlm_status() -> Dict[str, Any]:
    """Expose Kimi Open Platform / vision readiness without a live LLM call."""
    try:
        from hermes_cli.auth import get_api_key_provider_status

        status = get_api_key_provider_status("kimi-coding-cn")
        coding_status = get_api_key_provider_status("kimi-coding")
    except Exception as exc:
        logger.debug("kimi_vlm connector status probe failed: %s", exc)
        return {
            "id": "kimi_vlm",
            "name": "kimi_vlm",
            "status": "not_configured",
            "summary": f"probe failed: {exc!s}",
        }

    base_url = str(status.get("base_url") or "").rstrip("/")
    provider = str(status.get("provider") or "kimi-coding-cn")
    if not status.get("configured"):
        if coding_status.get("configured"):
            return {
                "id": "kimi_vlm",
                "name": "kimi_vlm",
                "status": "needs_attention",
                "summary": (
                    "Kimi Coding key is configured, but product screen VLM "
                    "requires a Kimi Open Platform key (MOONSHOT_API_KEY / "
                    "KIMI_CN_API_KEY / MiraKimiAPIKey)."
                ),
                "provider": "kimi-coding-cn",
                "base_url": "https://api.moonshot.cn/v1",
                "vision_probe": "deferred",
                "remediation": "Configure a Kimi Open Platform key for Mira runtime.",
            }
        return {
            "id": "kimi_vlm",
            "name": "kimi_vlm",
            "status": "not_configured",
            "summary": "Kimi Open Platform API key not configured",
            "provider": provider,
            "base_url": base_url,
            "vision_probe": "deferred",
        }
    if base_url == "https://api.moonshot.cn/v1":
        return {
            "id": "kimi_vlm",
            "name": "kimi_vlm",
            "status": "configured",
            "summary": (
                "Kimi Open Platform configured; screen summary runs a vision "
                "probe on first VLM use and does not fallback to OpenRouter"
            ),
            "provider": provider,
            "base_url": base_url,
            "vision_probe": "deferred",
        }
    return {
        "id": "kimi_vlm",
        "name": "kimi_vlm",
        "status": "needs_attention",
        "summary": (
            f"Kimi key configured, but base_url is {base_url or 'empty'}; "
            "screen VLM expects Kimi Open Platform `https://api.moonshot.cn/v1`"
        ),
        "provider": provider,
        "base_url": base_url,
        "vision_probe": "deferred",
    }


def _connector_feishu_status() -> Dict[str, Any]:
    """Inspect the feishu connector — best-effort lark-cli auth detection.

    Strategy: look for the lark-cli's config under ``~/.lark-cli/config.json``
    (current shape — the apps[] array contains a ``users`` field with the
    OAuth'd user). If the file has at least one app + at least one user,
    we report ``configured``. Otherwise ``not_configured``. We never
    invoke ``lark-cli`` itself here — the daemon should not block on an
    external CLI inside an HTTP request, and not every install has the
    binary.

    All exceptions are swallowed and degraded to ``not_configured`` —
    this endpoint must not 500 just because lark-cli isn't installed.
    """
    lark_config_path = Path.home() / ".lark-cli" / "config.json"
    try:
        if not lark_config_path.is_file():
            return _apply_connector_last_run({
                "id": "feishu",
                "name": "feishu",
                "status": "not_configured",
                "summary": "Feishu account not authorized",
                "auth_configured": False,
                "auth_required": True,
                "auth_method": "lark_cli_local_oauth",
            }, "feishu")
        with lark_config_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        apps = data.get("apps") or []
        if not apps:
            return _apply_connector_last_run({
                "id": "feishu",
                "name": "feishu",
                "status": "not_configured",
                "summary": "lark-cli config has no apps",
                "auth_configured": False,
                "auth_required": True,
                "auth_method": "lark_cli_local_oauth",
            }, "feishu")
        users: List[str] = []
        for app in apps:
            for u in (app.get("users") or []):
                name = u.get("userName") or u.get("userOpenId") or ""
                if name:
                    users.append(str(name))
        if not users:
            return _apply_connector_last_run({
                "id": "feishu",
                "name": "feishu",
                "status": "not_configured",
                "summary": "lark-cli has app but no logged-in user",
                "auth_configured": False,
                "auth_required": True,
                "auth_method": "lark_cli_local_oauth",
            }, "feishu")
        auth_summary = f"authenticated as {', '.join(users[:2])}" + (
            " (+more)" if len(users) > 2 else ""
        )
        return _apply_connector_last_run({
            "id": "feishu",
            "name": "feishu",
            "status": "configured",
            "summary": auth_summary,
            "auth_configured": True,
            "auth_summary": auth_summary,
            "auth_required": False,
            "auth_method": "lark_cli_local_oauth",
        }, "feishu")
    except Exception as exc:
        logger.debug("feishu connector status probe failed: %s", exc)
        return _apply_connector_last_run({
            "id": "feishu",
            "name": "feishu",
            "status": "not_configured",
            "summary": f"probe failed: {exc!s}",
            "auth_configured": False,
            "auth_required": True,
            "auth_method": "lark_cli_local_oauth",
        }, "feishu")


def _connector_optional_dir_status(
    *,
    connector_id: str,
    name: str,
    rel_paths: Iterable[str],
    configured_summary: str,
    missing_summary: str,
) -> Dict[str, Any]:
    root = _connector_data_root()
    for rel in rel_paths:
        p = root / rel
        try:
            if p.exists():
                return {
                    "id": connector_id,
                    "name": name,
                    "status": "configured",
                    "summary": configured_summary,
                }
        except OSError:
            continue
    return {
        "id": connector_id,
        "name": name,
        "status": "not_configured",
        "summary": missing_summary,
    }


def _connector_last_run_attention(connector_id: str) -> Optional[Dict[str, Any]]:
    """Read deterministic ingest status without invoking a connector."""
    rel_path = Path("memory") / connector_id / "_sync" / "last_run.json"
    path = _connector_data_root() / rel_path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    captured_at = data.get("captured_at")
    if data.get("ok") is True:
        return {
            "status_source": str(rel_path),
            "last_checked_at": captured_at,
            "last_run_ok": True,
        }
    errors = data.get("errors")
    first_error = errors[0] if isinstance(errors, list) and errors else {}
    if not isinstance(first_error, dict):
        first_error = {}
    domain = str(first_error.get("domain") or "unknown")
    error_kind = str(first_error.get("error_kind") or "UNKNOWN")
    error = _sanitize_connector_product_text(first_error.get("error"))
    remediation = _sanitize_connector_product_text(first_error.get("remediation"))
    if _is_runtime_offline_error_kind(error_kind):
        return {
            "status": "offline",
            "summary": (
                "runtime offline; waiting for mac-app reconnect"
                + (f" — {error}" if error else "")
            ),
            "diagnostic_summary": (
                f"{domain}: {error_kind}"
                + (f" — {error}" if error else "")
            ),
            "status_source": str(rel_path),
            "last_checked_at": captured_at,
            "last_run_ok": False,
            "last_error_domain": domain,
            "last_error_kind": error_kind,
            "last_error": error,
            "runtime_status": "waiting_reconnect",
            "remediation": (
                remediation
                or "Open FocusGuardian and wait for the runtime socket to reconnect."
            ),
        }
    return {
        "status": "needs_attention",
        "summary": (
            f"last ingest error in {domain}: {error_kind}"
            + (f" — {error}" if error else "")
        ),
        "diagnostic_summary": (
            f"{domain}: {error_kind}"
            + (f" — {error}" if error else "")
        ),
        "status_source": str(rel_path),
        "last_checked_at": captured_at,
        "last_run_ok": False,
        "last_error_domain": domain,
        "last_error_kind": error_kind,
        "last_error": error,
        "remediation": remediation,
    }


def _macos_pim_domain_error(last_run: Dict[str, Any], domain: str) -> Optional[Dict[str, Any]]:
    errors = last_run.get("errors")
    if not isinstance(errors, list):
        return None
    target = str(domain or "").lower()
    for err in errors:
        if not isinstance(err, dict):
            continue
        if str(err.get("domain") or "").lower() == target:
            return err
    return None


def _macos_pim_cron_domain_error(root: Path, domain: str) -> Optional[Dict[str, Any]]:
    jobs_path = root / "cron" / "jobs.json"
    try:
        data = json.loads(jobs_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    jobs = data.get("jobs") if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        return None
    target_domain = str(domain or "").strip().lower()
    target_id = f"macos_pim_ingest_{target_domain}"
    for job in jobs:
        if not isinstance(job, dict):
            continue
        job_id = str(job.get("id") or "").strip()
        if job_id != target_id:
            continue
        if str(job.get("last_status") or "").lower() != "error":
            return None
        raw_error = str(job.get("last_error") or "").strip()
        upper_error = raw_error.upper()
        if "PERMISSION_DENIED" in upper_error or "TCC" in upper_error:
            error_kind = "PERMISSION_DENIED"
        else:
            error_kind = str(job.get("last_failure_kind") or "UNKNOWN").upper()
        return {
            "domain": target_domain,
            "error_kind": error_kind,
            "error": raw_error,
            "remediation": (
                "请在 系统设置 → 隐私与安全性 → 提醒事项 / 日历 里授权 FocusGuardian。"
                if error_kind == "PERMISSION_DENIED"
                else ""
            ),
            "captured_at": job.get("last_failure_at") or job.get("last_run_at"),
            "status_source": "cron/jobs.json",
        }
    return None


def _macos_pim_last_run_confirms_domain_ok(last_run: Dict[str, Any], domain: str) -> bool:
    if last_run.get("ok") is not True:
        return False
    domains = last_run.get("domains")
    if not isinstance(domains, dict):
        return True
    return str(domain or "").lower() in {str(key).lower() for key in domains}


def _macos_pim_error_row(
    base: Dict[str, Any],
    *,
    connector_id: str,
    error: Dict[str, Any],
) -> Dict[str, Any]:
    row = dict(base)
    kind = str(error.get("error_kind") or "UNKNOWN").upper()
    text = _sanitize_connector_product_text(error.get("error"))
    remediation = _sanitize_connector_product_text(error.get("remediation"))
    label = "日历" if connector_id == "calendar" else "提醒事项"
    captured_at = error.get("captured_at")
    status_source = str(error.get("status_source") or "memory/macos_pim/_sync/last_run.json")
    if _is_runtime_offline_error_kind(kind):
        row.update({
            "status": "offline",
            "summary": "runtime offline; waiting for mac-app reconnect",
            "diagnostic_summary": (
                f"{connector_id}: {kind}"
                + (f" — {text}" if text else "")
            ),
            "last_error_domain": connector_id,
            "last_error_kind": kind,
            "last_error": text,
            "runtime_status": "waiting_reconnect",
            "status_source": status_source,
            "remediation": (
                remediation
                or "Open FocusGuardian and wait for the runtime socket to reconnect."
            ),
        })
        if captured_at is not None:
            row["last_checked_at"] = captured_at
            row["last_run_ok"] = False
        return row
    row.update({
        "status": "needs_attention",
        "summary": (
            f"需要授权{label}访问"
            if kind == "PERMISSION_DENIED"
            else f"{label}同步失败"
        ),
        "diagnostic_summary": (
            f"{connector_id}: {kind}"
            + (f" — {text}" if text else "")
        ),
        "last_error_domain": connector_id,
        "last_error_kind": kind,
        "last_error": text,
        "status_source": status_source,
    })
    if captured_at is not None:
        row["last_checked_at"] = captured_at
        row["last_run_ok"] = False
    if remediation:
        row["remediation"] = remediation
    return row


def _sanitize_connector_product_text(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    replacements = {
        "Inspect raw_stderr for cause.": "请查看连接器诊断详情。",
        "Inspect raw_stderr for cause": "请查看连接器诊断详情。",
        "raw_stderr": "诊断详情",
    }
    for needle, replacement in replacements.items():
        text = text.replace(needle, replacement)
    return text


def _is_runtime_offline_error_kind(kind: str) -> bool:
    normalized = str(kind or "").upper()
    return normalized in {
        "RPC_UNAVAILABLE",
        "METHOD_UNREGISTERED",
        "RUNTIME_UNAVAILABLE",
        "DAEMON_UNAVAILABLE",
        "MACAPP_UNAVAILABLE",
    }


def _apply_connector_last_run(row: Dict[str, Any], connector_id: str) -> Dict[str, Any]:
    last_run = _connector_last_run_attention(connector_id)
    if not last_run:
        return row
    merged = dict(row)
    merged.update(last_run)
    auth_summary = str(row.get("auth_summary") or "").strip()
    if row.get("auth_configured") is True and auth_summary and last_run.get("status") == "needs_attention":
        # Product rows should not paste connector stderr / domain-specific
        # ingest failures into the primary status line. Keep the auth state
        # as the summary and expose ingest details through diagnostic fields.
        merged["summary"] = auth_summary
        merged["auth_configured"] = True
        merged["auth_summary"] = auth_summary
    return merged


def _connector_debug_status_enabled() -> bool:
    value = os.environ.get("FG_CONNECTOR_STATUS_DEBUG", "")
    return value.strip().lower() in {"1", "true", "yes", "on", "debug"}


def _connector_config_json() -> Dict[str, Any]:
    path = _connector_data_root() / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


try:
    from connectors.control_plane import connector_legacy_rows
except Exception:  # pragma: no cover - defensive fallback for minimal installs
    connector_legacy_rows = None  # type: ignore[assignment]


_PRODUCT_CONNECTOR_IDS = {
    "screen",
    "feishu",
    "calendar",
    "reminders",
    "microphone",
}
_CONNECTOR_PERMISSION_STATUSES = {"granted", "denied", "unknown"}


def _connector_is_enabled(connector_id: str) -> bool:
    cfg = _connector_config_json()
    connectors = cfg.get("connectors")
    if not isinstance(connectors, dict):
        return True
    value = connectors.get(connector_id)
    if isinstance(value, dict) and "enabled" in value:
        return bool(value.get("enabled"))
    return True


def _connector_config_entry(connector_id: str) -> Dict[str, Any]:
    cfg = _connector_config_json()
    connectors = cfg.get("connectors")
    if not isinstance(connectors, dict):
        return {}
    value = connectors.get(connector_id)
    return dict(value) if isinstance(value, dict) else {}


def _connector_recorded_permission_status(connector_id: str) -> Optional[Dict[str, Any]]:
    entry = _connector_config_entry(connector_id)
    status = str(entry.get("permission_status") or "").strip().lower()
    if status not in _CONNECTOR_PERMISSION_STATUSES:
        return None
    return {
        "permission_status": status,
        "permission_checked_at": entry.get("permission_checked_at"),
        "permission_status_source": entry.get("permission_status_source") or "config",
    }


def _with_connector_enabled(row: Dict[str, Any]) -> Dict[str, Any]:
    connector_id = str(row.get("id") or row.get("name") or "")
    enabled = _connector_is_enabled(connector_id)
    out = dict(row)
    out["enabled"] = enabled
    if not enabled:
        out["status"] = "disabled"
        if out.get("auth_configured") is True:
            out["summary"] = "已暂停，授权仍保留"
        elif out.get("auth_configured") is False:
            out["summary"] = "已暂停，未授权"
        else:
            out["summary"] = "已暂停"
    return out


def _macos_pim_connector_ids_for_when(when: Dict[str, Any]) -> List[str]:
    event = str(when.get("event") or "").lower()
    domain = str(
        when.get("domain")
        or when.get("calendar_or_reminder")
        or when.get("kind")
        or ""
    ).lower()
    if (
        "reminder" in event
        or domain in {"reminder", "reminders"}
        or when.get("reminder_id")
        or when.get("list_id")
    ):
        return ["reminders"]
    if (
        "calendar" in event
        or domain == "calendar"
        or when.get("calendar_id")
        or when.get("event_id")
    ):
        return ["calendar"]
    return ["calendar", "reminders"]


def _source_activation_blocker(source: str, when: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return an API error payload if an active rule cannot run safely.

    Drafts may be stored disabled, but an enabled rule must not be created
    for a source the user paused or has not authorized yet.
    """
    source = str(source or "").strip().lower()
    if source == "memory":
        return None

    if source == "feishu":
        if not _connector_is_enabled("feishu"):
            return {
                "error": "source_unavailable",
                "action": "ACTION_REQUIRED",
                "reason": "disabled",
                "source": source,
                "detail": "source feishu is disabled",
            }
        row = _connector_feishu_status()
        if row.get("auth_required") and not row.get("auth_configured"):
            return {
                "error": "source_unavailable",
                "action": "ACTION_REQUIRED",
                "reason": "auth_required",
                "source": source,
                "detail": "source feishu is not authorized",
            }
        return None

    if source == "screen":
        if not _connector_is_enabled("screen"):
            return {
                "error": "source_unavailable",
                "action": "ACTION_REQUIRED",
                "reason": "disabled",
                "source": source,
                "detail": "source screen is disabled",
            }
        row = _connector_screen_status()
        if str(row.get("permission_status") or "").lower() == "denied":
            return {
                "error": "source_unavailable",
                "action": "ACTION_REQUIRED",
                "reason": "permission_denied",
                "source": source,
                "detail": "source screen permission is denied",
            }
        return None

    if source == "macos_pim":
        connector_ids = _macos_pim_connector_ids_for_when(when)
        disabled = [cid for cid in connector_ids if not _connector_is_enabled(cid)]
        if len(disabled) == len(connector_ids):
            return {
                "error": "source_unavailable",
                "action": "ACTION_REQUIRED",
                "reason": "disabled",
                "source": source,
                "detail": f"source macos_pim is disabled for {', '.join(disabled)}",
            }
        statuses = _calendar_reminders_runtime_statuses()
        denied = [
            cid for cid in connector_ids
            if str((statuses.get(cid) or {}).get("permission_status") or "").lower()
            == "denied"
        ]
        if len(denied) == len(connector_ids):
            return {
                "error": "source_unavailable",
                "action": "ACTION_REQUIRED",
                "reason": "permission_denied",
                "source": source,
                "detail": (
                    "source macos_pim permission is denied for "
                    f"{', '.join(denied)}"
                ),
            }
        return None

    return None


def handle_POST_connector_enabled(
    *,
    connector_id: str,
    body: Dict[str, Any],
    x_requested_with: Optional[str],
) -> Tuple[int, Dict[str, Any]]:
    if x_requested_with != CSRF_HEADER_VALUE:
        return 403, {"error": "csrf"}
    if connector_id not in _PRODUCT_CONNECTOR_IDS:
        return 404, {"error": "unknown_connector", "connector_id": connector_id}
    if "enabled" not in body or not isinstance(body.get("enabled"), bool):
        return 400, {"error": "enabled_must_be_bool"}

    path = _connector_data_root() / "config.json"
    cfg = _connector_config_json()
    connectors = cfg.get("connectors")
    if not isinstance(connectors, dict):
        connectors = {}
    current = connectors.get(connector_id)
    if not isinstance(current, dict):
        current = {}
    current["enabled"] = bool(body["enabled"])
    connectors[connector_id] = current
    cfg["connectors"] = connectors
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    except Exception as exc:
        logger.exception("POST /api/connectors/%s/enabled: persist failed", connector_id)
        return 500, {"error": "persist_failed", "detail": str(exc)}
    return 200, {"ok": True, "connector_id": connector_id, "enabled": bool(body["enabled"])}


def handle_POST_connector_permission_status(
    *,
    connector_id: str,
    body: Dict[str, Any],
    x_requested_with: Optional[str],
) -> Tuple[int, Dict[str, Any]]:
    if x_requested_with != CSRF_HEADER_VALUE:
        return 403, {"error": "csrf"}
    if connector_id not in _PRODUCT_CONNECTOR_IDS:
        return 404, {"error": "unknown_connector", "connector_id": connector_id}
    status = str(body.get("permission_status") or body.get("status") or "").strip().lower()
    if status not in _CONNECTOR_PERMISSION_STATUSES:
        return 400, {
            "error": "permission_status_invalid",
            "allowed": sorted(_CONNECTOR_PERMISSION_STATUSES),
        }

    path = _connector_data_root() / "config.json"
    cfg = _connector_config_json()
    connectors = cfg.get("connectors")
    if not isinstance(connectors, dict):
        connectors = {}
    current = connectors.get(connector_id)
    if not isinstance(current, dict):
        current = {}
    current["permission_status"] = status
    current["permission_checked_at"] = int(time.time() * 1000)
    current["permission_status_source"] = "macapp"
    connectors[connector_id] = current
    cfg["connectors"] = connectors
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    except Exception as exc:
        logger.exception("POST /api/connectors/%s/permission: persist failed", connector_id)
        return 500, {"error": "persist_failed", "detail": str(exc)}
    return 200, {
        "ok": True,
        "connector_id": connector_id,
        "permission_status": status,
    }


def _calendar_reminders_runtime_statuses() -> Dict[str, Dict[str, Any]]:
    legacy_row = _connector_mac_pim_status()
    raw_last_run = _read_macos_pim_last_run(_connector_data_root())
    error_domain = str(legacy_row.get("last_error_domain") or "").lower()

    def _split_row(connector_id: str, idle_summary: str) -> Dict[str, Any]:
        row = dict(legacy_row)
        row.update({"id": connector_id, "name": connector_id})
        domain_success = _macos_pim_last_run_confirms_domain_ok(raw_last_run, connector_id)
        domain_error = _macos_pim_domain_error(raw_last_run, connector_id)
        if domain_error is None and not domain_success:
            domain_error = _macos_pim_cron_domain_error(_connector_data_root(), connector_id)
        if domain_error is not None:
            row = _macos_pim_error_row(
                row,
                connector_id=connector_id,
                error=domain_error,
            )
        target_has_error = domain_error is not None or error_domain in {"", "unknown", connector_id}
        if legacy_row.get("status") == "needs_attention" and not target_has_error:
            row["status"] = "idle"
            row["summary"] = idle_summary
            for key in (
                "diagnostic_summary",
                "last_error",
                "last_error_domain",
                "last_error_kind",
                "remediation",
            ):
                row.pop(key, None)
        if target_has_error and row.get("last_error_kind") == "PERMISSION_DENIED":
            row["permission_status"] = "denied"
        elif row.get("status") in {"configured", "active"}:
            row["permission_status"] = "granted"
        else:
            row.setdefault("permission_status", "unknown")
        row.setdefault("auth_configured", False)
        row.setdefault("auth_required", False)
        row["summary"] = str(row.get("summary") or idle_summary)
        recorded = _connector_recorded_permission_status(connector_id)
        if recorded:
            last_run_checked_at = _coerce_epoch_ms(row.get("last_checked_at"))
            permission_checked_at = _coerce_epoch_ms(recorded.get("permission_checked_at"))
            last_run_denial_is_newer = (
                row.get("last_error_kind") == "PERMISSION_DENIED"
                and (
                    last_run_checked_at is None
                    or permission_checked_at is None
                    or last_run_checked_at > permission_checked_at
                )
            )
            if last_run_denial_is_newer:
                row["permission_status"] = "denied"
                row["permission_checked_at"] = row.get("last_checked_at")
                row["permission_status_source"] = row.get("status_source")
                row["status"] = "needs_attention"
                row["summary"] = (
                    "需要授权日历访问" if connector_id == "calendar"
                    else "需要授权提醒事项访问"
                )
                return row
            row.update(recorded)
            if recorded["permission_status"] == "granted":
                if domain_success:
                    row["status"] = "active"
                    row["summary"] = f"已授权并已同步{('日历' if connector_id == 'calendar' else '提醒事项')}状态"
                    row["status_source"] = "memory/macos_pim/_sync/last_run.json"
                    row["last_checked_at"] = raw_last_run.get("captured_at")
                    row["last_run_ok"] = True
                    for key in (
                        "diagnostic_summary",
                        "last_error",
                        "last_error_domain",
                        "last_error_kind",
                        "remediation",
                    ):
                        row.pop(key, None)
                else:
                    row["status"] = "configured"
                    row["summary"] = f"已授权，等待 Mira 同步{('日历' if connector_id == 'calendar' else '提醒事项')}状态"
            elif recorded["permission_status"] == "denied":
                row["status"] = "needs_attention"
                row["summary"] = (
                    "需要授权日历访问" if connector_id == "calendar"
                    else "需要授权提醒事项访问"
                )
                row["remediation"] = (
                    "请在系统设置 → 隐私与安全性中允许 Mira 访问"
                    + ("日历。" if connector_id == "calendar" else "提醒事项。")
                )
        return row

    calendar = _split_row("calendar", "No calendar runtime activity yet")
    reminders = _split_row("reminders", "No reminder runtime activity yet")
    return {"calendar": calendar, "reminders": reminders}


def _beta_connector_runtime_statuses() -> Dict[str, Dict[str, Any]]:
    statuses: Dict[str, Dict[str, Any]] = {
        "screen": _connector_screen_status(),
        "feishu": _connector_feishu_status(),
    }
    statuses.update(_calendar_reminders_runtime_statuses())
    return statuses


def _connector_notion_status() -> Dict[str, Any]:
    notion_auth = Path.home() / ".config" / "ntn" / "auth.json"
    try:
        if notion_auth.is_file():
            return _apply_connector_last_run({
                "id": "notion",
                "name": "notion",
                "status": "configured",
                "summary": "ntn auth configured",
            }, "notion")
    except OSError:
        pass
    return _apply_connector_last_run(_connector_optional_dir_status(
        connector_id="notion",
        name="notion",
        rel_paths=("memory/notion", "connectors/notion", "notion"),
        configured_summary="local Notion ingest state present",
        missing_summary="no local Notion ingest state found",
    ), "notion")


def _connector_obsidian_status() -> Dict[str, Any]:
    cfg = _connector_config_json()
    obsidian_cfg = (cfg.get("connectors") or {}).get("obsidian")
    if isinstance(obsidian_cfg, dict):
        vaults = obsidian_cfg.get("vaults")
        if isinstance(vaults, list) and vaults:
            return _apply_connector_last_run({
                "id": "obsidian",
                "name": "obsidian",
                "status": "configured",
                "summary": f"{len(vaults)} vaults configured",
            }, "obsidian")
    return _apply_connector_last_run(_connector_optional_dir_status(
        connector_id="obsidian",
        name="obsidian",
        rel_paths=("memory/obsidian", "connectors/obsidian", "obsidian"),
        configured_summary="local Obsidian ingest state present",
        missing_summary="no local Obsidian ingest state found",
    ), "obsidian")


def _connector_mac_pim_status() -> Dict[str, Any]:
    row = _connector_optional_dir_status(
        connector_id="macos_pim",
        name="macos_pim",
        rel_paths=("memory/macos_pim", "macos_pim", "calendar", "reminders"),
        configured_summary="Mac Calendar/Reminders ingest state present",
        missing_summary="no Mac Calendar/Reminders ingest state found",
    )
    return _apply_connector_last_run(row, "macos_pim")


def _connector_cron_status() -> Dict[str, Any]:
    """Inspect the cron connector — count entries in jobs.json."""
    jobs_path = _connector_data_root() / "cron" / "jobs.json"
    try:
        if not jobs_path.is_file():
            return {
                "id": "cron",
                "name": "cron",
                "status": "idle",
                "summary": "no jobs.json (cron not bootstrapped)",
            }
        with jobs_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        jobs = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(jobs, list):
            return {
                "id": "cron",
                "name": "cron",
                "status": "idle",
                "summary": "jobs.json malformed",
            }
        n_total = len(jobs)
        n_enabled = sum(1 for j in jobs if j.get("enabled", True))
        if n_total == 0:
            return {
                "id": "cron",
                "name": "cron",
                "status": "idle",
                "summary": "0 jobs registered",
            }
        return {
            "id": "cron",
            "name": "cron",
            "status": "active" if n_enabled > 0 else "idle",
            "summary": f"{n_enabled}/{n_total} jobs enabled",
        }
    except Exception as exc:
        logger.debug("cron connector status probe failed: %s", exc)
        return {
            "id": "cron",
            "name": "cron",
            "status": "idle",
            "summary": f"probe failed: {exc!s}",
        }


def handle_GET_connectors() -> Tuple[int, List[Dict[str, Any]]]:
    """GET /api/connectors → V1 connector status list.

    No CSRF needed (read-only). Each probe is best-effort and swallows
    its own exceptions; this endpoint should NEVER 500 just because one
    connector's filesystem layout is unexpected. Worst case a connector
    row reports ``status: idle`` + ``summary: probe failed: ...`` so the
    UI can surface "something's off" without breaking the whole page.
    """
    if callable(connector_legacy_rows):
        rows = connector_legacy_rows(
            _connector_data_root(),
            _beta_connector_runtime_statuses(),
        )
    else:
        rows = [
            _with_connector_enabled(_connector_screen_status()),
            _with_connector_enabled(_connector_feishu_status()),
            _with_connector_enabled(_connector_mac_pim_status()),
        ]
    if _connector_debug_status_enabled():
        rows.extend([
            _with_connector_enabled(_connector_notion_status()),
            _with_connector_enabled(_connector_obsidian_status()),
        ]
        )
    return 200, rows


# ─────────────────────────────────────────────────────────────────────────
# Server registration hook
# ─────────────────────────────────────────────────────────────────────────


def register_editor_routes(server: Any) -> None:
    """Register editor handlers on an HTTP server.

    The server is expected to expose the registration interface documented
    below. This function remains a thin wrapper around URL-to-handler mapping.

    Usage from the server module::

        from observability.editor import register_editor_routes
        register_editor_routes(server)

    The expected ``server`` interface:

    * ``server.add_GET(path_pattern, fn)`` — fn takes ``(conn, path_kwargs)``
      and returns an HTML string.
    * ``server.add_POST(path_pattern, fn)`` — fn takes
      ``(conn, body_dict, headers_dict, path_kwargs)`` and returns
      ``(status, json_dict)``.

    If the server doesn't implement these we raise AttributeError early
    so the caller has a chance to surface the integration mismatch.
    """
    add_GET = getattr(server, "add_GET", None)
    add_POST = getattr(server, "add_POST", None)
    if not callable(add_GET) or not callable(add_POST):
        raise AttributeError(
            "server must expose add_GET(path, fn) and add_POST(path, fn)"
        )

    add_GET("/editor", lambda conn, kw: handle_GET_editor_index())
    add_GET("/editor/sp", lambda conn, kw: handle_GET_sp_list(conn))
    add_GET(
        "/editor/sp/<layer_name>",
        lambda conn, kw: handle_GET_sp_editor(conn, layer_name=kw["layer_name"]),
    )
    add_GET("/editor/tool", lambda conn, kw: handle_GET_tool_list(conn))
    add_GET(
        "/editor/tool/<tool_name>",
        lambda conn, kw: handle_GET_tool_editor(conn, tool_name=kw["tool_name"]),
    )
    add_GET("/editor/memory", lambda conn, kw: handle_GET_memory_editor(conn))
    add_GET("/editor/trigger", lambda conn, kw: handle_GET_trigger_editor(conn))
    add_GET(
        "/diff/sp/<a_id>..<b_id>",
        lambda conn, kw: handle_GET_diff_sp(
            conn, a_id=int(kw["a_id"]), b_id=int(kw["b_id"]),
        ),
    )
    add_GET(
        "/diff/tool/<a_id>..<b_id>",
        lambda conn, kw: handle_GET_diff_tool(
            conn, a_id=int(kw["a_id"]), b_id=int(kw["b_id"]),
        ),
    )
    # Memory / trigger diff routes use query-string ids (`?from=&to=`)
    # because the singleton kinds have no path-segment subkey. Callers
    # that only support path-style routes can synthesize the same shape
    # with ``/diff/memory/<a>..<b>`` if needed — both shapes accepted.
    add_GET(
        "/diff/memory/<a_id>..<b_id>",
        lambda conn, kw: handle_GET_diff_memory(
            conn, a_id=int(kw["a_id"]), b_id=int(kw["b_id"]),
        ),
    )
    add_GET(
        "/diff/trigger/<a_id>..<b_id>",
        lambda conn, kw: handle_GET_diff_trigger(
            conn, a_id=int(kw["a_id"]), b_id=int(kw["b_id"]),
        ),
    )

    def _post_adapter(handler):
        def _w(conn, body, headers, kw):
            return handler(
                conn,
                body=body,
                x_requested_with=headers.get(CSRF_HEADER_NAME),
                **kw,
            )
        return _w

    add_POST("/api/sp/<layer_name>/draft", _post_adapter(handle_POST_sp_draft))
    add_POST("/api/sp/<layer_name>/activate", _post_adapter(handle_POST_sp_activate))
    add_POST("/api/sp/<layer_name>/archive", _post_adapter(handle_POST_sp_archive))
    add_POST("/api/tool/<tool_name>/draft", _post_adapter(handle_POST_tool_draft))
    add_POST("/api/tool/<tool_name>/activate", _post_adapter(handle_POST_tool_activate))
    add_POST("/api/tool/<tool_name>/archive", _post_adapter(handle_POST_tool_archive))
    # Memory + trigger POSTs have no subkey path segment — the singleton
    # kinds are addressed by URL alone, the body carries version_id.
    add_POST("/api/memory/draft", _post_adapter(handle_POST_memory_draft))
    add_POST("/api/memory/activate", _post_adapter(handle_POST_memory_activate))
    add_POST("/api/memory/archive", _post_adapter(handle_POST_memory_archive))
    add_POST("/api/trigger/draft", _post_adapter(handle_POST_trigger_draft))
    add_POST("/api/trigger/activate", _post_adapter(handle_POST_trigger_activate))
    add_POST("/api/trigger/archive", _post_adapter(handle_POST_trigger_archive))

    # Settings UI management API. These endpoints read
    # live filesystem state (triggers.yaml, capture-buffer dir, cron
    # jobs.json) — they do NOT need a sqlite conn — so we register them
    # via thin wrappers that just discard the conn the server passes.
    add_GET("/api/triggers", lambda conn, kw: _json_pair(handle_GET_triggers()))
    add_GET("/api/connectors", lambda conn, kw: _json_pair(handle_GET_connectors()))
    add_GET(
        "/api/today/actions",
        lambda conn, kw: _json_pair(handle_GET_today_actions()),
    )
    add_POST(
        "/api/triggers/draft",
        lambda conn, body, headers, kw: handle_POST_triggers_draft(
            body=body,
            x_requested_with=headers.get(CSRF_HEADER_NAME),
        ),
    )
    add_POST(
        "/api/triggers/save",
        lambda conn, body, headers, kw: handle_POST_triggers_save(
            body=body,
            x_requested_with=headers.get(CSRF_HEADER_NAME),
        ),
    )
    add_POST(
        "/api/triggers/<rule_id>/enabled",
        lambda conn, body, headers, kw: handle_POST_trigger_enabled(
            rule_id=kw["rule_id"],
            body=body,
            x_requested_with=headers.get(CSRF_HEADER_NAME),
        ),
    )
    add_POST(
        "/api/triggers/<rule_id>/delete",
        lambda conn, body, headers, kw: handle_POST_trigger_delete(
            rule_id=kw["rule_id"],
            body=body,
            x_requested_with=headers.get(CSRF_HEADER_NAME),
        ),
    )
    add_POST(
        "/api/today/actions/<action_id>/status",
        lambda conn, body, headers, kw: handle_POST_today_action_status(
            action_id=kw["action_id"],
            body=body,
            x_requested_with=headers.get(CSRF_HEADER_NAME),
        ),
    )
    add_POST(
        "/api/connectors/<connector_id>/enabled",
        lambda conn, body, headers, kw: handle_POST_connector_enabled(
            connector_id=kw["connector_id"],
            body=body,
            x_requested_with=headers.get(CSRF_HEADER_NAME),
        ),
    )
    add_POST(
        "/api/connectors/<connector_id>/permission",
        lambda conn, body, headers, kw: handle_POST_connector_permission_status(
            connector_id=kw["connector_id"],
            body=body,
            x_requested_with=headers.get(CSRF_HEADER_NAME),
        ),
    )


def _json_pair(pair: Tuple[int, Any]) -> Tuple[int, Any]:
    """Pass-through so the lambda signature matches the server's expected
    ``(status, payload)`` tuple shape — kept tiny for readability at the
    registration site."""
    return pair
