"""
Focus Guardian episodic-memory search tool.

Registers the ``search_screen_history`` tool on the hermes registry so the
agent can query the Tier 2 (episodic) memory on demand. The handler runs
an FTS5 lookup against ``screen_events_fts`` and returns a JSON envelope
with the matched events.

Why a tool, not a system-prompt injection: there are too many low-level
events to fit into the system prompt every turn. The agent pulls them in
when it actually needs historical context (e.g. "when did I last open
Cursor?", "what was I doing yesterday afternoon?").

Tier separation:
  * Tier 1 (working): take_ui_snapshot result lives in messages.
  * Tier 2 (episodic): THIS tool -- random-access search over raw events.
  * Tier 3 (semantic): consolidation skill distills events into MEMORY.md.
  * Tier 4 (procedural): hermes' built-in skill system.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import episodic_writer

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

SEARCH_SCREEN_HISTORY_SCHEMA = {
    "name": "search_screen_history",
    "description": (
        "搜索用户最近的屏幕活动历史。返回从 FTS5 索引匹配的 event "
        "（窗口标题 + AX summary）。\n\n"
        "WHEN TO USE:\n"
        "- 用户问 '昨天下午 3 点我在做什么？' / 'when did I last open Cursor?'\n"
        "- 需要历史 context (如检测 flow break / 行为模式 / app 使用 timeline)\n"
        "- 想确认某个 app / 项目是否真的被打开过、持续多久\n\n"
        "DO NOT USE:\n"
        "- 当前状态用 take_ui_snapshot, 不用这个\n"
        "- 长期 user fact 用 memory tool, 不用这个\n"
        "- 完全自由形式的浏览（结果会被截断），优先精确 query 词；如果用户问最近/"
        "今天在做什么且没有关键词，可传空字符串按时间倒序取最近事件\n\n"
        "Output format: JSON "
        "{\"events\": [{\"ts\": ..., \"app\": ..., \"window_title\": ..., \"summary\": ...}, ...], "
        "\"count\": int, \"truncated\": bool}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "搜索关键词 (FTS5 match against window title + AX summary). "
                    "Trigram tokenizer -- substrings work, including CJK. "
                    "Use a multi-word query to AND terms (e.g. 'PRD Notion'). "
                    "May be empty when combined with since/until to inspect recent activity."
                ),
            },
            "since": {
                "type": "string",
                "description": (
                    "ISO 8601 时间下界 (default: 24h ago). "
                "Examples: '2030-01-15T14:00:00Z', '2030-01-15T14:00:00+08:00'."
                ),
            },
            "until": {
                "type": "string",
                "description": "ISO 8601 时间上界 (default: now).",
            },
            "app_filter": {
                "type": "string",
                "description": (
                    "可选: 只看特定 app 的 event. Match on frontmost_app or "
                    "bundle_id (case-insensitive substring)."
                ),
            },
            "limit": {
                "type": "integer",
                "default": 20,
                "maximum": 100,
                "description": "Max number of events to return (1-100).",
            },
        },
        "required": ["query"],
    },
}


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------

# How much of ax_summary we keep per row before truncating. The agent
# rarely needs the full JSON blob, and we'd rather return more rows than
# more depth.
_AX_SUMMARY_PREVIEW_CHARS = 400
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 100


def _parse_iso(s: Optional[str]) -> Optional[float]:
    """Accept ISO 8601 with or without timezone. Naive strings -> UTC."""
    if not s:
        return None
    try:
        # Python 3.11 fromisoformat accepts a trailing 'Z' since 3.11; for
        # older patches that bail, normalize manually.
        normalized = s.replace("Z", "+00:00") if s.endswith("Z") else s
        dt = datetime.fromisoformat(normalized)
    except ValueError as e:
        raise ValueError(f"Invalid ISO 8601 timestamp '{s}': {e}") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _escape_fts5_query(q: str) -> str:
    """Wrap each whitespace-separated token in double quotes so FTS5 treats
    user input as data, not syntax. ``"`` characters inside a token are
    doubled per FTS5 rules.

    The trigram tokenizer matches arbitrary substrings, so we don't need
    prefix wildcards -- but we DO need to neuter the FTS5 query operators
    (NEAR, AND, OR, NOT, parens, hyphen, colon) that would otherwise turn
    a user query like ``open: cursor`` into a syntax error.
    """
    tokens = q.split()
    if not tokens:
        return ""
    quoted = ['"' + t.replace('"', '""') + '"' for t in tokens]
    return " ".join(quoted)


def _truncate(s: Optional[str], n: int) -> Optional[str]:
    if s is None:
        return None
    if len(s) <= n:
        return s
    return s[:n] + "..."


def _row_to_event(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "ts": row["ts"],
        "ts_iso": datetime.fromtimestamp(row["ts"], tz=timezone.utc).isoformat(),
        "source": row["source"],
        "app": row["frontmost_app"],
        "bundle_id": row["bundle_id"],
        "window_title": row["window_title"],
        "summary": _truncate(row["ax_summary"], _AX_SUMMARY_PREVIEW_CHARS),
        "screenshot_path": row["screenshot_path"],
    }


def _build_search_sql(
    has_app_filter: bool,
    has_query: bool,
) -> str:
    """The FTS5 join + filtering is identical regardless of app_filter; we
    just optionally tack on a LIKE clause. Empty query uses a simple
    time-window scan so "what was I doing today?" can inspect recent context.
    """
    if has_query:
        base = """
        SELECT screen_events.*
        FROM screen_events
        JOIN screen_events_fts ON screen_events_fts.rowid = screen_events.id
        WHERE screen_events_fts MATCH ?
          AND screen_events.ts >= ?
          AND screen_events.ts <= ?
    """
    else:
        base = """
        SELECT screen_events.*
        FROM screen_events
        WHERE screen_events.ts >= ?
          AND screen_events.ts <= ?
    """
    if has_app_filter:
        base += (
            "  AND ("
            "    LOWER(screen_events.frontmost_app) LIKE ? "
            "    OR LOWER(screen_events.bundle_id) LIKE ?"
            "  )\n"
        )
    base += "ORDER BY screen_events.ts DESC LIMIT ?"
    return base


def search_screen_history(
    query: str,
    since: Optional[str] = None,
    until: Optional[str] = None,
    app_filter: Optional[str] = None,
    limit: int = _DEFAULT_LIMIT,
    db_path: Optional[Path] = None,
) -> dict:
    """Library entry point. Returns a Python dict (the tool wrapper
    JSON-encodes it). Raises ValueError on bad input."""
    raw_query = (query or "").strip()
    fts_query = _escape_fts5_query(raw_query) if raw_query else ""

    # Default time window: last 24 hours.
    now_ts = datetime.now(tz=timezone.utc).timestamp()
    since_ts = _parse_iso(since) if since else (now_ts - 86400.0)
    until_ts = _parse_iso(until) if until else now_ts

    if since_ts > until_ts:
        raise ValueError(
            f"'since' ({since}) must be earlier than or equal to 'until' ({until})"
        )

    if not isinstance(limit, int) or limit < 1:
        limit = _DEFAULT_LIMIT
    limit = min(limit, _MAX_LIMIT)

    has_app_filter = bool(app_filter and app_filter.strip())
    sql = _build_search_sql(has_app_filter, bool(fts_query))

    params: List[Any] = [since_ts, until_ts]
    if fts_query:
        params.insert(0, fts_query)
    if has_app_filter:
        pattern = f"%{app_filter.strip().lower()}%"
        params.extend([pattern, pattern])
    params.append(limit + 1)  # +1 so we can detect truncation

    with episodic_writer._connect(db_path) as conn:  # noqa: SLF001 -- internal helper, intentionally shared
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.execute(sql, params)
            rows = cur.fetchall()
        except sqlite3.OperationalError as e:
            # Most common cause: malformed FTS5 query that slipped past
            # _escape_fts5_query (e.g. caller passed already-escaped input).
            raise ValueError(f"FTS5 query failed: {e}") from e

    truncated = len(rows) > limit
    rows = rows[:limit]

    events = [_row_to_event(r) for r in rows]
    if not events and (db_path is None or os.environ.get("FG_DATA_ROOT")):
        events = _fallback_macapp_index_events(
            query=raw_query,
            since_ts=since_ts,
            until_ts=until_ts,
            app_filter=app_filter,
            limit=limit,
        )
        truncated = len(events) > limit
        events = events[:limit]
    return {
        "events": events,
        "count": len(events),
        "truncated": truncated,
        "window": {
            "since_ts": since_ts,
            "until_ts": until_ts,
        },
    }


def _fallback_macapp_index_events(
    *,
    query: str,
    since_ts: float,
    until_ts: float,
    app_filter: Optional[str],
    limit: int,
) -> List[Dict[str, Any]]:
    """Fallback to mac-app capture metadata when legacy episodic is empty.

    This preserves the existing truth source (``~/.focusguardian/index.db``)
    and deliberately returns only metadata fields, not OCR/AX text payloads.
    """
    try:
        from plugins.memory.focus_guardian.screen_adapter import ScreenAdapter
    except Exception as exc:  # noqa: BLE001
        logger.debug("screen history fallback unavailable: %s", exc)
        return []

    minutes_back = max(
        1,
        int((datetime.now(tz=timezone.utc).timestamp() - since_ts) / 60) + 1,
    )
    filter_text = None
    if not _is_generic_screen_history_query(query):
        filter_text = query or None
    try:
        rows = ScreenAdapter().query_recent(
            minutes_back=minutes_back,
            filter_app=app_filter,
            filter_text=filter_text,
            max_results=limit + 1,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("screen history fallback query failed: %s", exc)
        return []

    events: List[Dict[str, Any]] = []
    for row in rows:
        ts_value = _screen_adapter_ts_to_epoch(row.get("ts"))
        if ts_value is None or ts_value < since_ts or ts_value > until_ts:
            continue
        events.append({
            "id": "macapp_index:"
            + str(row.get("ts") or row.get("screenshot_path") or len(events)),
            "ts": ts_value,
            "ts_iso": datetime.fromtimestamp(ts_value, tz=timezone.utc).isoformat(),
            "source": "macapp_index",
            "app": row.get("app_name"),
            "bundle_id": row.get("bundle_id"),
            "window_title": row.get("window_title"),
            "summary": None,
            "screenshot_path": row.get("screenshot_path"),
        })
    return events


def _is_generic_screen_history_query(query: str) -> bool:
    q = (query or "").strip().lower()
    if not q:
        return True
    return any(
        token in q
        for token in (
            "recent",
            "context",
            "screen",
            "activity",
            "刚刚",
            "最近",
            "屏幕",
            "在干啥",
            "在干嘛",
            "看什么",
        )
    )


def _screen_adapter_ts_to_epoch(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value)
    if not value:
        return None
    try:
        text = str(value)
        normalized = text.replace("Z", "+00:00") if text.endswith("Z") else text
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError):
        return None


def _handler(args: dict, **kw) -> str:
    """Hermes-shaped handler. Wraps ``search_screen_history`` with input
    validation and consistent error JSON."""
    # Local import so the module is importable without the hermes registry
    # on the path (e.g. for unit tests of search_screen_history alone).
    try:
        from tools.registry import tool_error, tool_result
    except ImportError:
        # Fallback: behave the same way the registry helpers do.
        def tool_error(message: str, **extra: Any) -> str:  # type: ignore[no-redef]
            d = {"error": str(message)}
            d.update(extra)
            return json.dumps(d, ensure_ascii=False)

        def tool_result(data: dict = None, **kwargs: Any) -> str:  # type: ignore[no-redef]
            if data is not None:
                return json.dumps(data, ensure_ascii=False)
            return json.dumps(kwargs, ensure_ascii=False)

    try:
        result = search_screen_history(
            query=args.get("query", ""),
            since=args.get("since"),
            until=args.get("until"),
            app_filter=args.get("app_filter"),
            limit=int(args.get("limit", _DEFAULT_LIMIT)),
        )
    except ValueError as e:
        return tool_error(str(e))
    except FileNotFoundError as e:
        # Migration / DB not yet applied. Surface clearly so the agent
        # doesn't keep retrying.
        return tool_error(
            f"Episodic DB not initialised: {e}. Run init_db() once at startup."
        )
    except Exception as e:  # noqa: BLE001
        logger.exception("search_screen_history failed")
        return tool_error(f"Internal error: {e}")
    return tool_result(result)


def _check_requirements() -> bool:
    """The tool only needs sqlite3 (stdlib) and the migration file. We
    don't probe the DB itself -- it's lazily created on first write."""
    return episodic_writer.MIGRATION_PATH.exists()


def register(registry: Any = None) -> None:
    """Register this tool on the hermes registry. Called by fg_runtime.py
    at startup. Accepts an explicit registry for testing; falls back to
    importing the singleton from agent-runtime/tools/registry.py."""
    if registry is None:
        from tools.registry import registry as default_registry
        registry = default_registry

    registry.register(
        name="search_screen_history",
        toolset="focus_guardian",
        schema=SEARCH_SCREEN_HISTORY_SCHEMA,
        handler=_handler,
        check_fn=_check_requirements,
        emoji="🔍",
        max_result_size_chars=20_000,
    )
