"""Session-type dashboard renderer.

Renders ``/dashboard/sessions`` HTML for the viewer. Pure functions —
no HTTP / no DB connection lifecycle stuff. ``viewer_server`` calls
``render_sessions_dashboard()`` and ``handle_invalidate_sp_post()``.

Design notes:
- Single-file HTML, inline CSS, no JS framework. Matches the viewer's
  vanilla philosophy. Tables only, no SPA hash-router shenanigans.
- ``preview_layers`` from ``agent.prompt_builder`` is the source of
  truth for per-layer breakdown — this module just lays it out.
- Live counters (active session count, last triggered, avg tokens) read
  from ``observability.api_storage`` (sessions + events tables) and
  ``~/.focusguardian/cron/jobs.json`` (for last_run_at on cron jobs).
- The invalidate endpoint dispatches to
  ``observability.version_change_hook.notify_active_version_change``
  so any subscribed cache (prompt_builder, tool registry) refreshes.
"""
from __future__ import annotations

import html
import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────
# Session-type catalog
# ─────────────────────────────────────────────────────────────────────────
#
# Row labels for the top-level table. Order matches ARCHITECTURE.md so users reading the doc + dashboard see the same
# layout.
#
# Each entry: (session_type_key, display_label, cron_job_id, description).
# cron_job_id is None for non-cron session types (chat / voice / trigger);
# those rows pull from session DB instead of jobs.json.

SESSION_CATALOG: Tuple[Tuple[str, str, Optional[str], str], ...] = (
    ("chat",          "chat (输入框)",        None,                "用户在 mac-app 输入框打字 → daemon RPC → AIAgent"),
    ("voice",         "voice (语音唤醒)",     None,                "右 ⌘ → STT → hotkey_voice profile (screenshot-only)"),
    ("user_cron",     "user cron",            None,                "用户自定义 cron job (non-FG-managed)"),
    ("heartbeat",     "heartbeat",            "fg.heartbeat",      "*/15 min 决策要不要打扰用户"),
    ("dream_hourly",  "dream_hourly",         "fg.dream_hourly",   "L1 → L2 hourly digest"),
    ("dream_daily",   "dream_daily",          "fg.dream_daily",    "L2 daily distill"),
    ("trigger",       "trigger task",         None,                "Event-triggered (feishu / memory commitment / screen)"),
)


def _fg_data_root() -> Path:
    return Path(os.environ.get("FG_DATA_ROOT") or (Path.home() / ".focusguardian"))


def _load_jobs_json() -> List[Dict[str, Any]]:
    """Read ~/.focusguardian/cron/jobs.json. Returns [] on any error."""
    path = _fg_data_root() / "cron" / "jobs.json"
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.debug("dashboard: jobs.json parse failed: %s", exc)
        return []
    if isinstance(raw, dict):
        jobs = raw.get("jobs")
        return jobs if isinstance(jobs, list) else []
    return raw if isinstance(raw, list) else []


def _get_job(jobs: List[Dict[str, Any]], job_id: str) -> Optional[Dict[str, Any]]:
    for j in jobs:
        if isinstance(j, dict) and j.get("id") == job_id:
            return j
    return None


def _query_session_stats(
    db_path: Path,
    source_prefix: Optional[str] = None,
    source_equals: Optional[str] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    """Return active count + last_started_at_ms + avg_tokens for matching sessions.

    Trace ``sessions`` table holds one row per AIAgent session. We aggregate by
    source string. Approximations:
      - active count = sessions with outcome NULL / 'in_progress' (last 7 days).
      - last_started_at_ms = MAX(started_at_ms) for matching sessions.
      - avg_tokens = mean of input_tokens + output_tokens across last N sessions.
    Missing DB / missing table → safe defaults.
    """
    out = {"active_count": 0, "last_started_at_ms": None, "avg_tokens": 0}
    if not db_path.exists():
        return out
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.OperationalError:
        return out
    try:
        conn.row_factory = sqlite3.Row
        where_parts = []
        params: List[Any] = []
        if source_equals is not None:
            where_parts.append("source = ?")
            params.append(source_equals)
        elif source_prefix is not None:
            where_parts.append("source LIKE ?")
            params.append(source_prefix + "%")
        where_clause = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""

        try:
            row = conn.execute(
                "SELECT COUNT(*) AS n, MAX(started_at_ms) AS last_ms "
                f"FROM sessions{where_clause}",
                params,
            ).fetchone()
            if row:
                out["active_count"] = int(row["n"] or 0)
                out["last_started_at_ms"] = row["last_ms"]

            # avg tokens — sum input + output across the recent N matching sessions.
            token_row = conn.execute(
                "SELECT AVG(COALESCE(tokens_input, 0) + COALESCE(tokens_output, 0)) AS avg_t "
                f"FROM (SELECT tokens_input, tokens_output FROM sessions{where_clause} "
                f"ORDER BY started_at_ms DESC LIMIT ?)",
                params + [limit],
            ).fetchone()
            if token_row and token_row["avg_t"] is not None:
                out["avg_tokens"] = int(token_row["avg_t"])
        except sqlite3.OperationalError as exc:
            # Schema may not have tokens_input / outcome — degrade gracefully.
            logger.debug("dashboard: stats query degraded: %s", exc)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return out


def _format_ts(ms: Optional[int]) -> str:
    """Format unix-ms as compact local datetime. Empty when None."""
    if not ms:
        return "—"
    try:
        dt = datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc).astimezone()
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "—"


def _gather_overview_rows(db_path: Path) -> List[Dict[str, Any]]:
    """Compose the top-table rows for all 7 session types (incl. dream_daily)."""
    jobs = _load_jobs_json()
    rows: List[Dict[str, Any]] = []
    for key, label, cron_job_id, description in SESSION_CATALOG:
        # Trace source string mapping — keep in sync with how AIAgent
        # tags sessions in run_conversation.
        if key == "chat":
            stats = _query_session_stats(db_path, source_equals="chat_text")
        elif key == "voice":
            stats = _query_session_stats(db_path, source_equals="chat_voice")
        elif key == "trigger":
            stats = _query_session_stats(db_path, source_prefix="trigger_")
        elif key == "user_cron":
            stats = _query_session_stats(db_path, source_prefix="cron_")
        elif cron_job_id is not None:
            stats = _query_session_stats(db_path, source_equals=f"cron_{cron_job_id}")
        else:
            stats = {"active_count": 0, "last_started_at_ms": None, "avg_tokens": 0}

        # For FG-managed cron jobs, prefer last_run_at from jobs.json (more
        # accurate than trace DB which may not have been written yet).
        last_label = _format_ts(stats["last_started_at_ms"])
        cron_status = "—"
        if cron_job_id is not None:
            job = _get_job(jobs, cron_job_id)
            if job:
                cron_status = "enabled" if job.get("enabled") else "disabled"
                last_run = job.get("last_run_at")
                if last_run:
                    last_label = str(last_run)[:16].replace("T", " ")

        rows.append({
            "key": key,
            "label": label,
            "description": description,
            "active_count": stats["active_count"],
            "last_label": last_label,
            "avg_tokens": stats["avg_tokens"],
            "cron_status": cron_status,
            "cron_job_id": cron_job_id,
        })
    return rows


# ─────────────────────────────────────────────────────────────────────────
# HTML rendering
# ─────────────────────────────────────────────────────────────────────────

_PAGE_HEAD = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>FG Session Profile Dashboard</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
           background: #fafbfc; color: #24292e; margin: 0; padding: 24px; line-height: 1.5; }
    h1 { font-size: 20px; margin: 0 0 8px 0; }
    .meta { color: #6a737d; font-size: 13px; margin-bottom: 24px; }
    .meta a { color: #0366d6; text-decoration: none; }
    .meta a:hover { text-decoration: underline; }
    table { border-collapse: collapse; width: 100%; background: #fff;
            border: 1px solid #d1d5da; border-radius: 6px; overflow: hidden;
            margin-bottom: 24px; font-size: 14px; }
    th, td { padding: 8px 12px; text-align: left; border-bottom: 1px solid #eaecef; }
    th { background: #f6f8fa; font-weight: 600; color: #24292e; }
    tr:last-child td { border-bottom: none; }
    tr.session-row { cursor: pointer; }
    tr.session-row:hover { background: #f6f8fa; }
    .pill { display: inline-block; padding: 1px 8px; border-radius: 9999px;
            font-size: 12px; font-weight: 500; }
    .pill-enabled { background: #dcfce7; color: #166534; }
    .pill-disabled { background: #fee2e2; color: #991b1b; }
    .pill-none { background: #e5e7eb; color: #4b5563; }
    .num { font-variant-numeric: tabular-nums; text-align: right; }
    .small { color: #6a737d; font-size: 12px; }
    h2 { font-size: 17px; margin: 32px 0 12px 0; }
    .layer-source { font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
                    font-size: 12px; color: #6a737d; }
    .button-row { margin: 16px 0; display: flex; gap: 8px; flex-wrap: wrap; }
    .btn { display: inline-block; padding: 6px 12px; background: #0366d6;
           color: #fff; text-decoration: none; border-radius: 4px; font-size: 13px;
           border: none; cursor: pointer; }
    .btn:hover { background: #0256bf; }
    .btn-secondary { background: #6a737d; }
    .btn-secondary:hover { background: #525a63; }
    details { margin-top: 8px; }
    summary { cursor: pointer; padding: 4px 0; font-weight: 500; }
  </style>
</head>
<body>
"""

_PAGE_FOOT = """
<script>
function invalidateSP() {
  fetch("/api/dashboard/invalidate_sp", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ layer: null })
  }).then(r => r.json()).then(j => {
    if (j.ok) {
      alert("SP cache invalidated. Next session will rebuild from disk.");
    } else {
      alert("Invalidate failed: " + JSON.stringify(j));
    }
  }).catch(e => alert("Error: " + e));
}
</script>
</body>
</html>
"""


def _render_overview_table(rows: List[Dict[str, Any]]) -> str:
    parts = [
        "<table>",
        "<thead><tr>"
        "<th>Session Type</th>"
        "<th>Active (历史 session 数)</th>"
        "<th>Last triggered</th>"
        "<th class='num'>Avg tokens</th>"
        "<th>Cron status</th>"
        "<th>说明</th>"
        "</tr></thead>",
        "<tbody>",
    ]
    for r in rows:
        if r["cron_status"] == "enabled":
            status_html = "<span class='pill pill-enabled'>enabled</span>"
        elif r["cron_status"] == "disabled":
            status_html = "<span class='pill pill-disabled'>disabled</span>"
        else:
            status_html = "<span class='pill pill-none'>—</span>"
        href = f"#session-{html.escape(r['key'])}"
        parts.append(
            f"<tr class='session-row' onclick=\"window.location.hash='{href}'\">"
            f"<td><a href='{href}'>{html.escape(r['label'])}</a></td>"
            f"<td class='num'>{r['active_count']}</td>"
            f"<td>{html.escape(r['last_label'])}</td>"
            f"<td class='num'>{r['avg_tokens']:,}</td>"
            f"<td>{status_html}</td>"
            f"<td class='small'>{html.escape(r['description'])}</td>"
            "</tr>"
        )
    parts.append("</tbody></table>")
    return "\n".join(parts)


def _render_detail_block(key: str, label: str) -> str:
    """Render the per-session-type detail card with preview_layers data."""
    from agent.prompt_builder import preview_layers

    preview = preview_layers(key)
    layers = preview.get("layers", [])
    total_bytes = preview.get("total_bytes", 0)
    total_tokens = preview.get("total_tokens_est", 0)

    parts = [
        f"<h2 id='session-{html.escape(key)}'>{html.escape(label)} — SP composition</h2>",
        "<table>",
        "<thead><tr>"
        "<th>Layer</th>"
        "<th class='num'>Bytes</th>"
        "<th class='num'>Tokens (est)</th>"
        "<th>Source</th>"
        "<th>说明</th>"
        "</tr></thead>",
        "<tbody>",
    ]
    for layer in layers:
        name = html.escape(str(layer.get("name", "")))
        size = int(layer.get("size_bytes") or 0)
        tokens = int(layer.get("tokens") or 0)
        source = html.escape(str(layer.get("source") or ""))
        desc = html.escape(str(layer.get("description") or ""))
        parts.append(
            f"<tr><td>{name}</td>"
            f"<td class='num'>{size:,}</td>"
            f"<td class='num'>{tokens:,}</td>"
            f"<td class='layer-source'>{source}</td>"
            f"<td class='small'>{desc}</td></tr>"
        )
    parts.append(
        f"<tr><th>TOTAL</th>"
        f"<th class='num'>{total_bytes:,}</th>"
        f"<th class='num'>{total_tokens:,}</th>"
        "<th></th><th></th></tr>"
    )
    parts.append("</tbody></table>")

    if preview.get("error") == "unknown":
        parts.append(f"<p class='small'>(session type 未识别: {html.escape(key)})</p>")

    return "\n".join(parts)


def render_sessions_dashboard(db_path: Path) -> str:
    """Render /dashboard/sessions HTML. db_path → trace state.db."""
    rows = _gather_overview_rows(db_path)
    pieces = [_PAGE_HEAD]
    pieces.append("<h1>FG Session Profile Dashboard</h1>")
    pieces.append(
        "<div class='meta'>"
        "FG daemon 当前支持 7 种 session 类型；当前公开边界见仓库根目录 "
        "<code>ARCHITECTURE.md</code>。"
        "点击行打开 detail; '总览数字' 来自 trace state.db 和 "
        "<code>~/.focusguardian/cron/jobs.json</code>。"
        "</div>"
    )
    pieces.append(_render_overview_table(rows))

    pieces.append("<div class='button-row'>")
    pieces.append(
        "<button class='btn' onclick='invalidateSP()'>Invalidate SP cache</button>"
    )
    pieces.append("<a class='btn btn-secondary' href='/editor/memory'>Open /editor/memory</a>")
    pieces.append("<a class='btn btn-secondary' href='/editor/trigger'>Open /editor/trigger</a>")
    pieces.append("</div>")

    for key, label, _cron, _desc in SESSION_CATALOG:
        pieces.append(_render_detail_block(key, label))

    pieces.append(_PAGE_FOOT)
    return "".join(pieces)


# ─────────────────────────────────────────────────────────────────────────
# Invalidate SP POST handler
# ─────────────────────────────────────────────────────────────────────────

def handle_invalidate_sp_post(body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    """Trigger SP cache invalidation via version_change_hook.

    Body: ``{"layer": <name>|null}``. With layer=null all subscribers see a
    wildcard event; with a layer name, only that subkey is broadcast.
    Returns ``(status, payload)``.

    We synthesize a ``VersionChangeEvent`` with ``kind='sp'`` and dispatch
    it; the subscriber side (``prompt_builder.invalidate_sp_layer_cache_on_event``)
    drops the cached SP layer. version_id is set to 0 (we're not promoting a
    new version, just nudging caches to reread from disk).
    """
    from observability import version_change_hook as _hook

    layer = body.get("layer") if isinstance(body, dict) else None
    if layer is not None and not isinstance(layer, str):
        return 400, {"error": "layer must be a string or null"}
    try:
        _hook.notify_active_version_change(
            kind="sp",
            subkey=(layer or ""),
            source_filter="*",
            version_id=0,
        )
    except Exception as exc:
        logger.exception("invalidate_sp: notify failed")
        return 500, {"error": f"notify failed: {exc}"}
    return 200, {"ok": True, "layer": layer or "*"}


__all__ = [
    "SESSION_CATALOG",
    "render_sessions_dashboard",
    "handle_invalidate_sp_post",
]
