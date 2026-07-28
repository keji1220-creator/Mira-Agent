"""HTTP route handlers for the trace platform read API.

Each handler is a pure function ``handle_<endpoint>(ctx, query, path_parts)``
returning a ``Response`` dataclass. The ``api.py`` dispatcher converts that
into actual HTTP wire bytes. Routes are split out so they're directly
unit-testable without bringing up a server.

Why a Response dataclass instead of HTTPResponse / tuples
---------------------------------------------------------
We need three independent axes for the response:

* status code (200 / 400 / 404 / 500)
* content-type (application/json vs application/x-ndjson)
* body bytes (already serialized, since we may want chunked NDJSON output)

A small dataclass keeps the call sites explicit. ``json_response(obj)``
and ``error_response(...)`` are the two factories every handler ends up
using.

Date parsing
------------
``from`` / ``to`` accept either ISO-8601 (``2026-05-12T12:00:00Z`` /
``2026-05-12``) or unix milliseconds (``1746345600000``). The duck
test: anything purely numeric is ms; anything else goes through
``datetime.fromisoformat``. Failing both → 400.

ISO-8601 with a trailing ``Z`` is not natively supported by
``datetime.fromisoformat`` before Python 3.11; we strip ``Z`` and
treat as UTC explicitly so the API behaves consistently on whatever
Python the daemon ships with.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import unquote

from observability.api_storage import (
    _coerce_limit_offset,
    aggregate_metrics,
    get_session,
    get_session_tool_versions,
    list_active_versions,
    list_events,
    list_sessions,
    list_versions,
    open_ro_conn,
    read_event_body,
)

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────
# Response model
# ─────────────────────────────────────────────────────────────────────────

JSON_CT = "application/json; charset=utf-8"
NDJSON_CT = "application/x-ndjson; charset=utf-8"


@dataclass
class Response:
    status: int
    body: bytes
    content_type: str = JSON_CT
    headers: Dict[str, str] = field(default_factory=dict)


def json_response(obj: Any, status: int = 200) -> Response:
    """Serialize ``obj`` as JSON and wrap in a Response."""
    try:
        body = json.dumps(obj, ensure_ascii=False, default=_json_default).encode("utf-8")
    except (TypeError, ValueError) as exc:
        logger.exception("api: json encode failed for %r", type(obj))
        body = json.dumps({"error": f"json encode failed: {exc}"}).encode("utf-8")
        status = 500
    return Response(status=status, body=body, content_type=JSON_CT)


def error_response(message: str, status: int = 400) -> Response:
    body = json.dumps({"error": message}).encode("utf-8")
    return Response(status=status, body=body, content_type=JSON_CT)


def _json_default(obj: Any) -> Any:
    """Fallback JSON encoder. Mirrors emitter._json_default."""
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (set, frozenset)):
        return list(obj)
    if isinstance(obj, bytes):
        try:
            return obj.decode("utf-8")
        except UnicodeDecodeError:
            return repr(obj)
    if isinstance(obj, _dt.datetime):
        return obj.isoformat()
    return repr(obj)


# ─────────────────────────────────────────────────────────────────────────
# Shared context
# ─────────────────────────────────────────────────────────────────────────

@dataclass
class ApiContext:
    """Mutable-once context shared across route handlers.

    ``db_path`` is the canonical trace DB (``<data_root>/state.db``).
    ``data_root`` is the ``~/.focusguardian``
    root so the JSONL stream endpoint can resolve relative paths.
    ``started_at`` is process start (wall clock) so /health can report
    uptime.

    The context is shared by reference across all handlers; the
    dispatcher (api.py) instantiates one per server.
    """
    db_path: Path
    data_root: Path
    started_at: float


# ─────────────────────────────────────────────────────────────────────────
# Date parsing
# ─────────────────────────────────────────────────────────────────────────

def parse_time_filter(raw: Optional[str], *, param_name: str) -> Optional[int]:
    """Parse a query-string time filter into unix ms.

    Accepts:
    * ``None`` / empty → ``None``
    * All-digit string → treat as unix ms
    * ISO-8601 → parsed via ``datetime.fromisoformat`` (Z suffix
      normalized to ``+00:00``)
    Raises ``ValueError`` on anything else.
    """
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    # Pure-numeric: unix ms or unix seconds. We treat 10-digit values
    # (<= ~2286 in seconds) as seconds and convert; 13+ digits as ms.
    if s.lstrip("-").isdigit():
        n = int(s)
        # If under 10^12 we assume seconds (~year 33000 wouldn't fit).
        # 10^12 = 1000-second precision floor of 2001-09-09. Reasonable.
        if abs(n) < 10**12:
            return n * 1000
        return n
    # ISO-8601. Python <3.11 doesn't accept trailing 'Z' so normalize.
    iso = s.replace("Z", "+00:00") if s.endswith("Z") else s
    try:
        dt = _dt.datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(
            f"{param_name} must be ISO-8601 or unix ms; got {raw!r} ({exc})"
        ) from exc
    # If naive, assume UTC for stability.
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return int(dt.timestamp() * 1000)


def _first(qs: Mapping[str, List[str]], key: str) -> Optional[str]:
    """Return the first value from a parse_qs dict, or None.

    ``parse_qs`` always gives us lists, but our API treats each param as
    scalar — first value wins.
    """
    vals = qs.get(key)
    if not vals:
        return None
    v = vals[0]
    if v == "":
        return None
    return v


def _bool_qparam(qs: Mapping[str, List[str]], key: str) -> bool:
    """Read a boolean-ish query param. ``1`` / ``true`` / ``yes`` → True."""
    v = _first(qs, key)
    if v is None:
        return False
    return v.lower() in ("1", "true", "yes", "on")


# ─────────────────────────────────────────────────────────────────────────
# /health
# ─────────────────────────────────────────────────────────────────────────

def handle_health(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    uptime = max(0.0, time.time() - ctx.started_at)
    return json_response({
        "ok": True,
        "uptime_sec": int(uptime),
        "db_path": str(ctx.db_path),
        "db_exists": ctx.db_path.exists(),
    })


# ─────────────────────────────────────────────────────────────────────────
# /api/sessions
# ─────────────────────────────────────────────────────────────────────────

def handle_sessions(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    try:
        from_ms = parse_time_filter(_first(qs, "from"), param_name="from")
        to_ms = parse_time_filter(_first(qs, "to"), param_name="to")
        limit, offset = _coerce_limit_offset(
            _first(qs, "limit"), _first(qs, "offset"),
        )
    except ValueError as exc:
        return error_response(str(exc), 400)

    filters = {
        "source": _first(qs, "source"),
        "outcome": _first(qs, "outcome"),
        "model": _first(qs, "model"),
    }
    q_text = _first(qs, "q")

    return _with_db(ctx, lambda conn: json_response(list_sessions(
        conn,
        filters=filters,
        from_ms=from_ms,
        to_ms=to_ms,
        q=q_text,
        limit=limit,
        offset=offset,
    )))


# ─────────────────────────────────────────────────────────────────────────
# /api/sessions/<sid>
# ─────────────────────────────────────────────────────────────────────────

def handle_session_detail(
    ctx: ApiContext,
    qs: Mapping[str, List[str]],
    session_id: str,
) -> Response:
    if not session_id:
        return error_response("session_id required", 400)

    def _inner(conn: sqlite3.Connection) -> Response:
        sess = get_session(conn, session_id)
        if sess is None:
            return error_response(f"session not found: {session_id}", 404)
        tools = get_session_tool_versions(conn, session_id)
        sess["tool_versions"] = tools
        return json_response(sess)

    return _with_db(ctx, _inner)


# ─────────────────────────────────────────────────────────────────────────
# /api/events
# ─────────────────────────────────────────────────────────────────────────

def handle_events(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    session_id = _first(qs, "session")
    if not session_id:
        return error_response("session query param required", 400)
    since_raw = _first(qs, "since")
    try:
        since_id = int(since_raw) if since_raw is not None else None
    except ValueError:
        return error_response(f"since must be an integer; got {since_raw!r}", 400)

    try:
        limit, _ = _coerce_limit_offset(
            _first(qs, "limit"), "0",
            default_limit=100, max_limit=500,
        )
    except ValueError as exc:
        return error_response(str(exc), 400)

    body_inline = _bool_qparam(qs, "body_inline")

    def _inner(conn: sqlite3.Connection) -> Response:
        events = list_events(
            conn,
            session_id=session_id,
            since_id=since_id,
            limit=limit,
        )
        if body_inline and events:
            # Resolve the JSONL path once per session (one DB lookup).
            sess = get_session(conn, session_id)
            jsonl_path_str = (sess or {}).get("jsonl_path")
            if jsonl_path_str:
                jsonl_path = Path(jsonl_path_str)
                for ev in events:
                    offset = ev.get("jsonl_byte_offset")
                    if offset is None:
                        ev["body"] = None
                        continue
                    body = read_event_body(jsonl_path, int(offset))
                    ev["body"] = body
        return json_response(events)

    return _with_db(ctx, _inner)


# ─────────────────────────────────────────────────────────────────────────
# /api/traces/latest
# ─────────────────────────────────────────────────────────────────────────

def handle_latest_traces(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    try:
        limit, _ = _coerce_limit_offset(
            _first(qs, "limit"), "0",
            default_limit=1, max_limit=25,
        )
    except ValueError as exc:
        return error_response(str(exc), 400)

    source = _first(qs, "source")
    body_inline = _bool_qparam(qs, "body_inline")

    def _inner(conn: sqlite3.Connection) -> Response:
        sessions = list_sessions(
            conn,
            filters={"source": source} if source else {},
            limit=limit,
            offset=0,
        )
        out = []
        for sess in sessions:
            events = list_events(
                conn,
                session_id=sess["id"],
                limit=500,
            )
            if body_inline and events:
                jsonl_path_str = sess.get("jsonl_path")
                if jsonl_path_str:
                    jsonl_path = Path(jsonl_path_str)
                    for ev in events:
                        offset = ev.get("jsonl_byte_offset")
                        ev["body"] = (
                            read_event_body(jsonl_path, int(offset))
                            if offset is not None else None
                        )
            out.append({"session": sess, "events": events})
        return json_response({"sessions": out})

    return _with_db(ctx, _inner)


# ─────────────────────────────────────────────────────────────────────────
# Version table endpoints
# ─────────────────────────────────────────────────────────────────────────

def handle_sp_versions(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    layer = _first(qs, "layer_name")
    status = _first(qs, "status")
    return _with_db(ctx, lambda conn: json_response(list_versions(
        conn, kind="sp", subkey_filter=layer, status_filter=status,
    )))


def handle_tool_sp_versions(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    tool = _first(qs, "tool_name")
    status = _first(qs, "status")
    return _with_db(ctx, lambda conn: json_response(list_versions(
        conn, kind="tool_sp", subkey_filter=tool, status_filter=status,
    )))


def handle_memory_snapshots(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    status = _first(qs, "status")
    return _with_db(ctx, lambda conn: json_response(list_versions(
        conn, kind="memory_snapshot", status_filter=status,
    )))


def handle_trigger_rule_sets(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    status = _first(qs, "status")
    return _with_db(ctx, lambda conn: json_response(list_versions(
        conn, kind="trigger_rule_set", status_filter=status,
    )))


def handle_active_versions(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    return _with_db(ctx, lambda conn: json_response(list_active_versions(conn)))


# ─────────────────────────────────────────────────────────────────────────
# /api/metrics
# ─────────────────────────────────────────────────────────────────────────

def handle_metrics(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    now_ms = int(time.time() * 1000)
    return _with_db(ctx, lambda conn: json_response(
        aggregate_metrics(conn, now_ms=now_ms),
    ))


# ─────────────────────────────────────────────────────────────────────────
# Product shell management endpoints
# ─────────────────────────────────────────────────────────────────────────

def _editor_json_pair(handler_name: str) -> Response:
    """Bridge live filesystem-backed editor handlers into the stdlib API.

    ``observability.editor`` owns triggers/connectors/today projections because
    the trace viewer also uses those handlers. The daemon-hosted API serves the
    same localhost port the mac-app talks to, so these routes must be reachable
    here as well. Import lazily to keep the core trace API light at module load.
    """
    try:
        from observability import editor
        handler = getattr(editor, handler_name)
        status, payload = handler()
        return json_response(payload, status=status)
    except Exception as exc:  # pragma: no cover - defensive route wrapper
        logger.exception("api: editor handler %s failed", handler_name)
        return error_response(f"{handler_name} failed: {exc}", 500)


def handle_triggers(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    return _editor_json_pair("handle_GET_triggers")


def handle_connectors(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    return _editor_json_pair("handle_GET_connectors")


def handle_run_profile_tools(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    return _editor_json_pair("handle_GET_run_profile_tools")


def handle_trigger_diagnostics(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    """Read failed trigger diagnostics from trace_sessions."""
    rule_id = _first(qs, "rule_id")
    limit_raw = _first(qs, "limit")
    try:
        limit = int(limit_raw) if limit_raw is not None else 50
    except ValueError:
        return error_response("limit must be an integer", 400)

    def _inner(conn: sqlite3.Connection) -> Response:
        from observability import editor

        status, payload = editor.handle_GET_trigger_diagnostics(
            conn,
            rule_id=rule_id,
            limit=limit,
        )
        return json_response(payload, status=status)

    return _with_db(ctx, _inner)


def handle_today_actions(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    return _editor_json_pair("handle_GET_today_actions")


def _days_qparam(qs: Mapping[str, List[str]]) -> int:
    raw = _first(qs, "days")
    try:
        return int(raw) if raw is not None else 3
    except ValueError:
        return 3


def handle_today_coming_up(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    try:
        from observability import editor

        status, payload = editor.handle_GET_today_coming_up(days=_days_qparam(qs))
        return json_response(payload, status=status)
    except Exception as exc:  # pragma: no cover - defensive route wrapper
        logger.exception("api: today coming-up failed")
        return error_response(f"today coming-up failed: {exc}", 500)


def handle_today_coming_up_refresh(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    try:
        from observability import editor

        status, payload = editor.handle_POST_today_coming_up_refresh(days=_days_qparam(qs))
        return json_response(payload, status=status)
    except Exception as exc:  # pragma: no cover - defensive route wrapper
        logger.exception("api: today coming-up refresh failed")
        return error_response(f"today coming-up refresh failed: {exc}", 500)


def handle_jobs(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    """List cron jobs for the product Scheduled Tasks page.

    The mac app talks to the stdlib observability daemon on port 9711,
    not the optional aiohttp API server. Serving the cron API here keeps
    the product shell self-contained and prevents the page from falling
    into a 404 when only the daemon is running.
    """
    try:
        from cron import jobs as cron_jobs

        include_disabled = _bool_qparam(qs, "include_disabled")
        return json_response({"jobs": cron_jobs.list_jobs(include_disabled=include_disabled)})
    except Exception as exc:  # pragma: no cover - defensive route wrapper
        logger.exception("api: jobs list failed")
        return error_response(f"jobs list failed: {exc}", 500)


def handle_job_action(
    ctx: ApiContext,
    qs: Mapping[str, List[str]],
    path: str,
    method: str,
) -> Response:
    """Handle GET/POST/DELETE for ``/api/jobs/<id>`` routes."""
    del ctx, qs
    parts = [part for part in path.split("/") if part]
    if len(parts) < 3 or parts[:2] != ["api", "jobs"]:
        return error_response("not found", 404)

    job_id = unquote(parts[2]).strip()
    if not job_id or "/" in job_id:
        return error_response("invalid job id", 400)

    try:
        from cron import jobs as cron_jobs

        if len(parts) == 3:
            if method == "GET":
                job = cron_jobs.get_job(job_id)
                if not job:
                    return error_response("Job not found", 404)
                return json_response({"job": job})
            if method == "DELETE":
                if not cron_jobs.remove_job(job_id):
                    return error_response("Job not found", 404)
                return json_response({"ok": True})
            return error_response(f"method {method} not allowed", 405)

        if len(parts) != 4 or method != "POST":
            return error_response("not found", 404)

        action = parts[3]
        if action == "pause":
            job = cron_jobs.pause_job(job_id)
        elif action == "resume":
            job = cron_jobs.resume_job(job_id)
        elif action == "run":
            job = cron_jobs.trigger_job(job_id)
        else:
            return error_response("not found", 404)

        if not job:
            return error_response("Job not found", 404)
        return json_response({"job": job})
    except Exception as exc:  # pragma: no cover - defensive route wrapper
        logger.exception("api: job action failed")
        return error_response(f"job action failed: {exc}", 500)


def handle_beta_doctor(ctx: ApiContext, qs: Mapping[str, List[str]]) -> Response:
    """Read-only beta doctor report with provider-neutral statuses."""
    try:
        from observability.beta_doctor import build_beta_doctor_report

        return json_response(build_beta_doctor_report(data_root=ctx.data_root))
    except Exception as exc:  # pragma: no cover - defensive route wrapper
        logger.exception("api: beta doctor failed")
        return error_response(f"beta doctor failed: {exc}", 500)


# ─────────────────────────────────────────────────────────────────────────
# /api/<sid>.jsonl  (raw stream)
# ─────────────────────────────────────────────────────────────────────────

def handle_session_jsonl(
    ctx: ApiContext,
    qs: Mapping[str, List[str]],
    session_id: str,
) -> Response:
    """Stream a session's raw JSONL file. Content-Type: application/x-ndjson.

    We resolve the path via SQLite (rather than guessing from
    ``jsonl_path_for``) because the session might have been emitted with
    a different started_at month than the current clock, and the DB row
    has the authoritative path.

    Returns 404 if the session is unknown or the file is missing. For
    bounded memory we read the file once into bytes — JSONL trace
    files are typically <1MB. If a single trace ever grows past, say,
    100MB, a streaming response would be more appropriate.
    """
    if not session_id:
        return error_response("session_id required", 400)

    def _inner(conn: sqlite3.Connection) -> Response:
        sess = get_session(conn, session_id)
        if sess is None:
            return error_response(f"session not found: {session_id}", 404)
        path_str = sess.get("jsonl_path")
        if not path_str:
            return error_response(f"session has no jsonl_path: {session_id}", 404)
        path = Path(path_str)
        if not path.exists():
            return error_response(f"jsonl file missing: {path}", 404)
        try:
            data = path.read_bytes()
        except OSError as exc:
            logger.warning("api: read %s failed: %s", path, exc)
            return error_response(f"read failed: {exc}", 500)
        return Response(status=200, body=data, content_type=NDJSON_CT)

    return _with_db(ctx, _inner)


# ─────────────────────────────────────────────────────────────────────────
# DB connection helper
# ─────────────────────────────────────────────────────────────────────────

def _with_db(ctx: ApiContext, fn) -> Response:
    """Open a read-only connection for the duration of ``fn(conn)``.

    Wraps the storage-layer ``OperationalError`` / ``FileNotFoundError``
    into HTTP responses so every handler doesn't repeat the try/except.
    """
    try:
        conn = open_ro_conn(ctx.db_path)
    except FileNotFoundError:
        return error_response(
            f"trace DB not initialised: {ctx.db_path}", 503,
        )
    except sqlite3.OperationalError as exc:
        return error_response(f"DB open failed: {exc}", 500)
    try:
        return fn(conn)
    except sqlite3.OperationalError as exc:
        logger.exception("api: DB query failed")
        return error_response(f"DB error: {exc}", 500)
    except ValueError as exc:
        return error_response(str(exc), 400)
    except Exception as exc:  # pragma: no cover — defensive last resort
        logger.exception("api: unhandled handler error")
        return error_response(f"internal error: {exc}", 500)
    finally:
        try:
            conn.close()
        except Exception:
            pass


__all__ = [
    "ApiContext",
    "JSON_CT",
    "NDJSON_CT",
    "Response",
    "error_response",
    "handle_active_versions",
    "handle_events",
    "handle_health",
    "handle_memory_snapshots",
    "handle_metrics",
    "handle_session_detail",
    "handle_session_jsonl",
    "handle_sessions",
    "handle_sp_versions",
    "handle_tool_sp_versions",
    "handle_connectors",
    "handle_run_profile_tools",
    "handle_trigger_diagnostics",
    "handle_beta_doctor",
    "handle_jobs",
    "handle_job_action",
    "handle_today_actions",
    "handle_today_coming_up",
    "handle_today_coming_up_refresh",
    "handle_triggers",
    "handle_trigger_rule_sets",
    "json_response",
    "parse_time_filter",
]
