#!/usr/bin/env python3
"""
Memory Search Tool — 跨 session memory L2 store query

The tool complements native `memory` writes and raw `session_search` by
querying the active L2 SQLite store, the legacy distilled store and
MEMORY.md/USER.md as a fallback.

Architecture (见 ARCHITECTURE.md):
- L4 SOUL.md       (人格,hermes 原版,memory tool 不动)
- L3 USER.md       (用户画像,hermes 原版,memory tool 写,memory_search 读)
- L2 memory.sqlite (操作索引: people / threads / events / commitments)
  + distilled.sqlite (legacy entities / digests / commitments)
- L1 sessions/<date>/dialog.jsonl + memory/<connector>/ + anchors (不直接查)

`memory_search` tool 唯一职责: 在 L2 + L3 上做关键字查询,把命中包装成
JSON 返回给 LLM。不写,不 dream,不 ingest。

返回 contract:
- 成功: ``{"ok": true, "type": "<type>", "results": [...], "total": N}``
- 失败: ``{"ok": false, "error_kind": "<kind>", "error": "<msg>"}``

每条 result 至少含 `kind` + `content`,带 `source` 标识来源 sqlite/markdown。
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

logger = logging.getLogger(__name__)

# Limits — keep return payload small enough for the LLM tool budget.
DEFAULT_LIMIT = 10
MAX_LIMIT = 30


# =============================================================================
# Path resolution
# =============================================================================
#
# L2 sqlite paths anchor on FG_DATA_ROOT (override) or ~/.focusguardian/.
# Hermes MEMORY.md/USER.md anchor on HERMES_HOME (override) or ~/.hermes/.
# Both are resolved at call time so test fixtures monkeypatching env vars
# work; we never cache paths at module load.


def _fg_memory_root() -> Path:
    """Return ~/.focusguardian/memory/ (or FG_DATA_ROOT/memory/)."""
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        return Path(explicit).expanduser() / "memory"
    return Path.home() / ".focusguardian" / "memory"


def _r5_memory_sqlite_path() -> Path:
    """L2 schema SQLite path (memory.sqlite)."""
    return _fg_memory_root() / "db" / "memory.sqlite"


def _distilled_sqlite_path() -> Path:
    """L2 legacy distilled sqlite path."""
    return _fg_memory_root() / "distilled" / "distilled.sqlite"


def _sessions_root() -> Path:
    """L1 dialog session summaries root: ~/.focusguardian/memory/sessions/."""
    return _fg_memory_root() / "sessions"


def _hermes_memory_md_path() -> Path:
    """Hermes 原版 MEMORY.md."""
    # Resolve lazily so HERMES_HOME monkeypatches in tests take effect.
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "memories" / "MEMORY.md"


def _hermes_user_md_path() -> Path:
    """Hermes 原版 USER.md."""
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "memories" / "USER.md"


# =============================================================================
# SQLite helpers
# =============================================================================


@contextmanager
def _open_sqlite(path: Path) -> Iterator[Optional[sqlite3.Connection]]:
    """Open a sqlite read connection; yields None when the file is missing.

    Callers MUST handle the None case — we treat "file not found" as
    "no data yet" rather than an error (fresh install, test isolation).
    """
    if not path.exists():
        yield None
        return
    conn = _connect_sqlite_readonly(path)
    try:
        yield conn
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _connect_sqlite_readonly(path: Path) -> Optional[sqlite3.Connection]:
    first_error: sqlite3.DatabaseError | None = None
    for immutable in (False, True):
        conn = None
        try:
            conn = sqlite3.connect(
                _sqlite_ro_uri(path, immutable=immutable),
                uri=True,
                timeout=5.0,
            )
            conn.row_factory = sqlite3.Row
            # Some macOS/TCC/WAL edge cases only fail on the first read, not at
            # connect() time. Probe before yielding so immutable fallback works.
            conn.execute("PRAGMA schema_version").fetchone()
            return conn
        except sqlite3.DatabaseError as exc:
            if first_error is None:
                first_error = exc
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
    logger.warning(
        "memory_search: cannot open %s: %s; immutable fallback failed",
        path,
        first_error,
    )
    return None


def _sqlite_ro_uri(path: Path, *, immutable: bool = False) -> str:
    query = "mode=ro"
    if immutable:
        query += "&immutable=1"
    return f"file:{path}?{query}"


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    """Check whether a table exists in the connection's DB."""
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        return row is not None
    except sqlite3.DatabaseError:
        return False


def _clamp_limit(limit: Any) -> int:
    """Coerce + clamp the user-supplied limit to [1, MAX_LIMIT]."""
    if not isinstance(limit, int):
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, limit))


# =============================================================================
# Type heuristics — auto dispatch
# =============================================================================
#
# Keyword 触发优先级 (上 > 下):
#   commitment  → "due / deadline / 承诺 / task / todo / 待办 / 周三前 / 之前要"
#   document    → "文档 / doc / notion / obsidian / 飞书文档"
#   entity      → "人 / person / 关系 / team / 谁是 / 项目 X"
#   event       → "会议 / meeting / 决策 / decision / 上次 / event"
#   session_summary → "总结 / summary / 压缩摘要"
#   digest      → "最近 / recent / 今天 / 这周 / 昨天 / today"
#   semantic    → "偏好 / 目标 / 项目状态 / 长期事实 / claim"
#   full_text   → fallback
#
# The ordered routing table keeps dispatch deterministic and inexpensive.


# 用 list-of-tuples 而非单个 dict 因为顺序决定优先级 (上层匹配胜出)。
_AUTO_HEURISTICS: List[tuple] = [
    # commitment first — explicit due/deadline keywords are highest signal.
    ("commitment", [
        "due", "deadline", "承诺", "task", "todo", "待办",
        "周一前", "周二前", "周三前", "周四前", "周五前",
        "之前要", "需要做", "答应", "owe",
    ]),
    ("document", [
        "文档", "doc", "docs", "document", "notion", "obsidian",
        "飞书文档", "知识库", "wiki", "page", "页面",
    ]),
    ("semantic", [
        "偏好", "preference", "目标", "goal", "长期", "long-term",
        "项目状态", "project state", "原则", "principle", "claim",
        "记住", "remember",
    ]),
    # session_summary before event — "总结 / 对话" is more specific than
    # "上次" (which session_summary queries often also contain).
    ("session_summary", [
        "总结", "summary", "压缩摘要", "distilled summary",
    ]),
    ("event", [
        "会议", "meeting", "决策", "decision", "event",
        "讨论", "约定", "见面", "上次",
    ]),
    ("digest", [
        "最近", "recent", "今天", "这周", "昨天", "today",
        "this week", "last week",
    ]),
    ("entity", [
        "人", "person", "关系", "relationship", "team",
        "谁是", "项目", "项目联系人", "同事",
    ]),
]


def _detect_type(query: str) -> str:
    """Auto-dispatch to one of the 6 types based on keyword heuristic.

    Returns "full_text" as fallback when nothing matches.
    """
    if _is_generic_screen_context_query(query):
        return "semantic"
    q_lower = query.lower()
    for type_name, keywords in _AUTO_HEURISTICS:
        for kw in keywords:
            if kw in q_lower or kw in query:
                return type_name
    return "full_text"


# =============================================================================
# Handler dispatch — one function per type
# =============================================================================


def _search_entities(query: str, limit: int) -> List[Dict[str, Any]]:
    """Search L2 entity store.

    Priority: memory.sqlite people table (L2) > distilled.sqlite entities (legacy).
    Both are queried; people results come first, deduplicated by display_name /
    canonical_name string match.
    """
    results: List[Dict[str, Any]] = []
    seen_names: set = set()

    # L2 people table — exact / LIKE match on display_name
    with _open_sqlite(_r5_memory_sqlite_path()) as conn:
        if conn is not None and _table_exists(conn, "people"):
            try:
                pattern = f"%{query}%"
                rows = conn.execute(
                    "SELECT id, display_name, emails, feishu_open_ids, "
                    "importance_score, last_seen_at "
                    "FROM people WHERE display_name LIKE ? "
                    "ORDER BY importance_score DESC, last_seen_at DESC LIMIT ?",
                    (pattern, limit),
                ).fetchall()
                for r in rows:
                    name = r["display_name"]
                    if name in seen_names:
                        continue
                    seen_names.add(name)
                    results.append({
                        "id": r["id"],
                        "kind": "entity",
                        "entity_type": "person",
                        "content": name,
                        "source": "memory.sqlite/people",
                        "importance_score": r["importance_score"] or 0.0,
                        "last_seen_at": r["last_seen_at"],
                    })
            except sqlite3.DatabaseError as e:
                logger.warning("memory_search entity (L2 people) failed: %s", e)

    if len(results) >= limit:
        return results[:limit]

    # Legacy entities — FTS5 phrase match
    with _open_sqlite(_distilled_sqlite_path()) as conn:
        if conn is not None and _table_exists(conn, "entities_fts"):
            try:
                escaped = query.replace('"', '""')
                rows = conn.execute(
                    "SELECT e.entity_id, e.type, e.canonical_name, "
                    "e.importance_score, e.last_seen "
                    "FROM entities e "
                    "JOIN entities_fts f ON e.entity_id = f.entity_id "
                    "WHERE entities_fts MATCH ? AND e.deleted_at IS NULL "
                    "ORDER BY e.importance_score DESC LIMIT ?",
                    (f'"{escaped}"', limit),
                ).fetchall()
                for r in rows:
                    name = r["canonical_name"]
                    if name in seen_names:
                        continue
                    seen_names.add(name)
                    results.append({
                        "id": r["entity_id"],
                        "kind": "entity",
                        "entity_type": r["type"],
                        "content": name,
                        "source": "distilled.sqlite/entities",
                        "importance_score": r["importance_score"] or 0.0,
                        "last_seen_at": r["last_seen"],
                    })
                    if len(results) >= limit:
                        break
            except sqlite3.DatabaseError as e:
                logger.warning("memory_search entity (legacy) failed: %s", e)

    return results[:limit]


def _search_semantic_records(query: str, limit: int) -> List[Dict[str, Any]]:
    """Search distilled L2 semantic records."""
    results: List[Dict[str, Any]] = []
    with _open_sqlite(_r5_memory_sqlite_path()) as conn:
        if conn is not None and _table_exists(conn, "semantic_records"):
            try:
                rows = []
                if _is_generic_screen_context_query(query):
                    rows = conn.execute(
                        """
                        SELECT id, record_type, title, body, source, writer_type,
                               confidence, status, subject_type, subject_id,
                               source_ref_id, source_session_id, source_message_id,
                               raw_path, observed_at, created_at, updated_at, meta
                        FROM semantic_records
                        WHERE status = 'active'
                          AND record_type = 'screen_summary'
                          AND source = 'screen'
                        ORDER BY CASE WHEN writer_type = 'vlm' THEN 0 ELSE 1 END,
                                 COALESCE(observed_at, updated_at, created_at) DESC
                        LIMIT ?
                        """,
                        (limit,),
                    ).fetchall()
                pattern = f"%{query}%"
                if not rows:
                    rows = conn.execute(
                        """
                        SELECT id, record_type, title, body, source, writer_type,
                               confidence, status, subject_type, subject_id,
                               source_ref_id, source_session_id, source_message_id,
                               raw_path, observed_at, created_at, updated_at, meta
                        FROM semantic_records
                        WHERE status = 'active'
                          AND (title LIKE ? OR body LIKE ? OR subject_id LIKE ?)
                        ORDER BY confidence DESC,
                                 COALESCE(observed_at, updated_at, created_at) DESC
                        LIMIT ?
                        """,
                        (pattern, pattern, pattern, limit),
                    ).fetchall()
                if not rows:
                    tokens = _semantic_query_tokens(query)
                    if tokens:
                        token_where = " AND ".join(
                            "(title LIKE ? OR body LIKE ? OR subject_id LIKE ?)"
                            for _ in tokens
                        )
                        token_params: list[Any] = []
                        for token in tokens:
                            token_pattern = f"%{token}%"
                            token_params.extend(
                                [token_pattern, token_pattern, token_pattern]
                            )
                        rows = conn.execute(
                            f"""
                            SELECT id, record_type, title, body, source, writer_type,
                                   confidence, status, subject_type, subject_id,
                                   source_ref_id, source_session_id, source_message_id,
                                   raw_path, observed_at, created_at, updated_at, meta
                            FROM semantic_records
                            WHERE status = 'active'
                              AND {token_where}
                            ORDER BY confidence DESC,
                                     COALESCE(observed_at, updated_at, created_at) DESC
                            LIMIT ?
                            """,
                            tuple(token_params + [limit]),
                        ).fetchall()
            except sqlite3.DatabaseError as e:
                logger.warning("memory_search semantic_records query failed: %s", e)
                rows = []
            for r in rows:
                body = r["body"] or ""
                title = r["title"] or ""
                content = title if title and query.lower() in title.lower() else body
                results.append({
                    "id": r["id"],
                    "kind": "semantic_record",
                    "record_type": r["record_type"],
                    "content": _extract_snippet(content, query),
                    "title": title,
                    "body": body,
                    "source": r["source"],
                    "writer_type": r["writer_type"],
                    "confidence": r["confidence"] or 0.0,
                    "status": r["status"],
                    "subject_type": r["subject_type"],
                    "subject_id": r["subject_id"],
                    "source_ref_id": r["source_ref_id"],
                    "source_session_id": r["source_session_id"],
                    "source_message_id": r["source_message_id"],
                    "raw_path": r["raw_path"],
                    "observed_at": r["observed_at"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                    "meta": _safe_json_dict(r["meta"]),
                })
    if not results and _is_generic_screen_context_query(query):
        results.extend(_screen_capture_metadata_fallback(limit))
    return results


def _screen_capture_metadata_fallback(limit: int) -> List[Dict[str, Any]]:
    """Return mac-app capture metadata when no screen summary exists.

    This is intentionally metadata-only: no OCR, AX focused text, selected text,
    or web excerpts are surfaced into memory_search output.
    """
    try:
        from plugins.memory.focus_guardian.screen_adapter import ScreenAdapter
    except Exception as exc:  # noqa: BLE001
        logger.debug("memory_search screen fallback unavailable: %s", exc)
        return []
    try:
        rows = ScreenAdapter().query_recent(minutes_back=60, max_results=limit)
    except Exception as exc:  # noqa: BLE001
        logger.debug("memory_search screen fallback query failed: %s", exc)
        return []

    results: List[Dict[str, Any]] = []
    for row in rows:
        ts_value = _screen_adapter_ts_to_epoch(row.get("ts"))
        results.append({
            "id": "macapp_index:" + str(
                row.get("ts") or row.get("screenshot_path") or len(results)
            ),
            "kind": "screen_capture",
            "content": row.get("window_title") or row.get("app_name") or "screen capture",
            "source": "macapp_index",
            "app": row.get("app_name"),
            "bundle_id": row.get("bundle_id"),
            "window_title": row.get("window_title"),
            "url": row.get("url"),
            "screenshot_path": row.get("screenshot_path"),
            "observed_at": int(ts_value * 1000) if ts_value is not None else None,
        })
    return results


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


def _is_generic_screen_context_query(query: str) -> bool:
    q = (query or "").strip().lower()
    if not q:
        return False
    exact_phrases = {
        "recent screen context",
        "screen context",
        "current screen",
        "what am i looking at",
        "what was i looking at",
        "what did i just look at",
    }
    exact_zh_phrases = {
        "屏幕上下文",
        "最近屏幕",
        "当前屏幕",
        "我刚刚在看什么",
        "我刚才在看什么",
        "我现在在看什么",
    }
    raw = (query or "").strip()
    if q in exact_phrases or raw in exact_zh_phrases:
        return True
    tokens = set(_semantic_query_tokens(query))
    generic_tokens = {
        "recent",
        "latest",
        "current",
        "screen",
        "context",
        "what",
        "am",
        "i",
        "was",
        "did",
        "just",
        "look",
        "looking",
        "at",
        "see",
        "seeing",
        "now",
    }
    return bool({"screen", "context"} <= tokens and tokens <= generic_tokens)


def _semantic_query_tokens(query: str) -> List[str]:
    """Small fallback for non-contiguous semantic queries.

    ``LIKE '%full phrase%'`` is fast and predictable, but agents often query
    distilled memory with a few important words rather than an exact phrase.
    Keep this intentionally simple: require all meaningful tokens to appear
    somewhere in title/body/subject_id.
    """
    tokens = re.findall(r"[\w\u4e00-\u9fff]+", query or "")
    stop = {"the", "and", "or", "a", "an", "to", "of", "in", "for", "with"}
    out: List[str] = []
    for token in tokens:
        lowered = token.lower()
        if len(lowered) <= 1 or lowered in stop:
            continue
        out.append(token)
        if len(out) >= 6:
            break
    return out


def _search_commitments(query: str, limit: int) -> List[Dict[str, Any]]:
    """Query memory.sqlite commitments where state != 'closed' (status != done/closed)."""
    results: List[Dict[str, Any]] = []
    pattern = f"%{query}%" if query else "%"

    with _open_sqlite(_r5_memory_sqlite_path()) as conn:
        if conn is not None and _table_exists(conn, "commitments"):
            try:
                rows = conn.execute(
                    "SELECT id, text, owner_person_id, status, due_at, "
                    "created_at, importance_score "
                    "FROM commitments "
                    "WHERE text LIKE ? AND (status IS NULL OR "
                    "status NOT IN ('done', 'closed', 'cancelled', 'expired')) "
                    "ORDER BY CASE WHEN due_at IS NULL THEN 1 ELSE 0 END, "
                    "due_at ASC, importance_score DESC LIMIT ?",
                    (pattern, limit),
                ).fetchall()
                for r in rows:
                    results.append({
                        "id": r["id"],
                        "kind": "commitment",
                        "content": r["text"],
                        "owner_person_id": r["owner_person_id"],
                        "status": r["status"],
                        "due_at": r["due_at"],
                        "created_at": r["created_at"],
                        "importance_score": r["importance_score"] or 0.0,
                        "source": "memory.sqlite/commitments",
                    })
            except sqlite3.DatabaseError as e:
                logger.warning("memory_search commitment failed: %s", e)

    return results


def _search_events(query: str, limit: int) -> List[Dict[str, Any]]:
    """Query memory.sqlite events table (order by occurred_at desc)."""
    results: List[Dict[str, Any]] = []
    pattern = f"%{query}%" if query else "%"

    with _open_sqlite(_r5_memory_sqlite_path()) as conn:
        if conn is not None and _table_exists(conn, "events"):
            try:
                # LIKE filter on event_type + payload (JSON serialized so substring
                # search hits keywords). Cheaper than json_each.
                rows = conn.execute(
                    "SELECT id, source, event_type, payload, occurred_at, "
                    "ingested_at, importance_score "
                    "FROM events "
                    "WHERE event_type LIKE ? OR payload LIKE ? "
                    "ORDER BY occurred_at DESC LIMIT ?",
                    (pattern, pattern, limit),
                ).fetchall()
                for r in rows:
                    payload_str = r["payload"] or ""
                    # Truncate large payloads for tool output budget.
                    if len(payload_str) > 300:
                        payload_str = payload_str[:300] + "...[truncated]"
                    results.append({
                        "id": r["id"],
                        "kind": "event",
                        "content": payload_str or r["event_type"],
                        "event_type": r["event_type"],
                        "source_system": r["source"],
                        "occurred_at": r["occurred_at"],
                        "importance_score": r["importance_score"] or 0.0,
                        "source": "memory.sqlite/events",
                    })
            except sqlite3.DatabaseError as e:
                logger.warning("memory_search event failed: %s", e)

    return results


def _search_documents(query: str, limit: int) -> List[Dict[str, Any]]:
    """Query memory.sqlite documents with connector provenance fields."""
    results: List[Dict[str, Any]] = []
    pattern = f"%{query}%" if query else "%"

    with _open_sqlite(_r5_memory_sqlite_path()) as conn:
        if conn is not None and _table_exists(conn, "documents"):
            try:
                rows = conn.execute(
                    "SELECT id, source, source_doc_id, title, url, "
                    "owner_person_id, last_modified_at, meta "
                    "FROM documents "
                    "WHERE title LIKE ? OR source_doc_id LIKE ? OR url LIKE ? "
                    "ORDER BY COALESCE(last_modified_at, 0) DESC LIMIT ?",
                    (pattern, pattern, pattern, limit),
                ).fetchall()
                for r in rows:
                    meta = _safe_json_dict(r["meta"])
                    title = r["title"] or r["source_doc_id"] or r["url"] or r["id"]
                    results.append({
                        "id": r["id"],
                        "kind": "document",
                        "content": title,
                        "source_system": r["source"],
                        "source_doc_id": r["source_doc_id"],
                        "url": r["url"],
                        "owner_person_id": r["owner_person_id"],
                        "last_modified_at": r["last_modified_at"],
                        "source_ref": meta.get("source_ref"),
                        "source": "memory.sqlite/documents",
                    })
            except sqlite3.DatabaseError as e:
                logger.warning("memory_search document failed: %s", e)

    return results


def _search_session_summaries(query: str, limit: int) -> List[Dict[str, Any]]:
    """Look at distilled digests (kind='session') + filesystem session/<date>/summary.md."""
    results: List[Dict[str, Any]] = []

    # 1) distilled.sqlite digests (the dream pipeline writes 'hourly' / 'daily' —
    #    'session' tier not currently in use, but query for forward compat).
    with _open_sqlite(_distilled_sqlite_path()) as conn:
        if conn is not None and _table_exists(conn, "digests"):
            try:
                escaped = query.replace('"', '""')
                if _table_exists(conn, "digests_fts"):
                    rows = conn.execute(
                        "SELECT d.digest_id, d.tier, d.summary, d.window_start "
                        "FROM digests d "
                        "JOIN digests_fts f ON d.digest_id = f.digest_id "
                        "WHERE digests_fts MATCH ? AND d.tier = 'session' "
                        "ORDER BY d.window_start DESC LIMIT ?",
                        (f'"{escaped}"', limit),
                    ).fetchall()
                else:
                    rows = []
                for r in rows:
                    summary = r["summary"] or ""
                    if len(summary) > 500:
                        summary = summary[:500] + "..."
                    results.append({
                        "id": r["digest_id"],
                        "kind": "session_summary",
                        "content": summary,
                        "window_start": r["window_start"],
                        "source": "distilled.sqlite/digests",
                    })
            except sqlite3.DatabaseError as e:
                logger.warning("memory_search session_summary (digests) failed: %s", e)

    if len(results) >= limit:
        return results[:limit]

    # 2) Filesystem sessions/<date>/summary.md grep — most recent days first.
    sessions_dir = _sessions_root()
    if sessions_dir.exists():
        try:
            date_dirs = sorted(
                (d for d in sessions_dir.iterdir() if d.is_dir()),
                reverse=True,
            )
            for date_dir in date_dirs:
                if len(results) >= limit:
                    break
                summary_md = date_dir / "summary.md"
                if not summary_md.exists():
                    continue
                try:
                    text = summary_md.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                if query.lower() in text.lower():
                    snippet = _extract_snippet(text, query, max_chars=400)
                    results.append({
                        "id": f"session/{date_dir.name}",
                        "kind": "session_summary",
                        "content": snippet,
                        "date": date_dir.name,
                        "source": f"sessions/{date_dir.name}/summary.md",
                    })
        except OSError as e:
            logger.warning("memory_search session_summary fs walk failed: %s", e)

    return results[:limit]


def _search_digests(query: str, limit: int) -> List[Dict[str, Any]]:
    """Query L2 semantic digest records plus legacy distilled digests."""
    results: List[Dict[str, Any]] = []
    recent_query = _is_recent_digest_query(query)

    with _open_sqlite(_r5_memory_sqlite_path()) as conn:
        if conn is not None and _table_exists(conn, "semantic_records"):
            try:
                if recent_query or not query.strip():
                    rows = conn.execute(
                        """
                        SELECT id, record_type, title, body, source, writer_type,
                               confidence, subject_type, subject_id,
                               source_session_id, observed_at, created_at, updated_at
                        FROM semantic_records
                        WHERE status = 'active'
                          AND record_type IN ('hourly_digest', 'daily_digest')
                        ORDER BY COALESCE(observed_at, updated_at, created_at) DESC
                        LIMIT ?
                        """,
                        (limit,),
                    ).fetchall()
                else:
                    like = f"%{query}%"
                    rows = conn.execute(
                        """
                        SELECT id, record_type, title, body, source, writer_type,
                               confidence, subject_type, subject_id,
                               source_session_id, observed_at, created_at, updated_at
                        FROM semantic_records
                        WHERE status = 'active'
                          AND record_type IN ('hourly_digest', 'daily_digest')
                          AND (title LIKE ? OR body LIKE ? OR subject_id LIKE ?)
                        ORDER BY COALESCE(observed_at, updated_at, created_at) DESC
                        LIMIT ?
                        """,
                        (like, like, like, limit),
                    ).fetchall()
                for r in rows:
                    body = r["body"] or ""
                    if len(body) > 500:
                        body = body[:500] + "..."
                    results.append({
                        "id": r["id"],
                        "kind": "digest",
                        "tier": str(r["record_type"]).replace("_digest", ""),
                        "record_type": r["record_type"],
                        "content": body,
                        "title": r["title"],
                        "window_start": r["observed_at"],
                        "writer_type": r["writer_type"],
                        "confidence": r["confidence"] or 0.0,
                        "subject_type": r["subject_type"],
                        "subject_id": r["subject_id"],
                        "source_session_id": r["source_session_id"],
                        "source": "memory.sqlite/semantic_records",
                    })
                    if len(results) >= limit:
                        return results[:limit]
            except sqlite3.DatabaseError as e:
                logger.warning("memory_search digest (L2 semantic_records) failed: %s", e)

    with _open_sqlite(_distilled_sqlite_path()) as conn:
        if conn is None or not _table_exists(conn, "digests"):
            return results
        try:
            # When query is empty or only whitespace, just return latest digests.
            # Otherwise, filter by substring on the summary column. We use LIKE
            # rather than FTS5 because FTS5 phrase queries are picky about
            # Chinese tokenization (no whitespace) — LIKE catches more.
            if recent_query or not query.strip():
                rows = conn.execute(
                    "SELECT digest_id, tier, summary, window_start, "
                    "top_apps, key_events "
                    "FROM digests WHERE tier IN ('hourly', 'daily') "
                    "ORDER BY window_start DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                like = f"%{query}%"
                rows = conn.execute(
                    "SELECT digest_id, tier, summary, window_start, "
                    "top_apps, key_events "
                    "FROM digests WHERE tier IN ('hourly', 'daily') "
                    "AND summary LIKE ? "
                    "ORDER BY window_start DESC LIMIT ?",
                    (like, limit),
                ).fetchall()

            for r in rows:
                summary = r["summary"] or ""
                if len(summary) > 500:
                    summary = summary[:500] + "..."
                results.append({
                    "id": r["digest_id"],
                    "kind": "digest",
                    "tier": r["tier"],
                    "content": summary,
                    "window_start": r["window_start"],
                    "source": f"distilled.sqlite/digests[{r['tier']}]",
                })
        except sqlite3.DatabaseError as e:
            logger.warning("memory_search digest (legacy) failed: %s", e)

    return results


def _is_recent_digest_query(query: str) -> bool:
    q = (query or "").strip().lower()
    raw = (query or "").strip()
    if not q:
        return True
    exact = {
        "recent",
        "recent context",
        "what have i been doing",
        "what am i doing",
        "today",
        "this week",
    }
    exact_zh = {
        "我最近在干啥",
        "我最近在做什么",
        "我刚刚在干啥",
        "最近在干啥",
        "最近在做什么",
        "今天在干啥",
        "今天做了什么",
    }
    return q in exact or raw in exact_zh


def _search_full_text(query: str, limit: int) -> List[Dict[str, Any]]:
    """Grep MEMORY.md + USER.md for the query (line-level matches)."""
    results: List[Dict[str, Any]] = []
    if not query.strip():
        return results

    q_lower = query.lower()
    for label, path in (
        ("MEMORY.md", _hermes_memory_md_path()),
        ("USER.md", _hermes_user_md_path()),
    ):
        if len(results) >= limit:
            break
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        # Per-line scan — each matched line is a separate result so the LLM
        # can see distinct entries.
        for line_num, line in enumerate(text.splitlines(), start=1):
            if len(results) >= limit:
                break
            if q_lower in line.lower():
                results.append({
                    "id": f"{label}#L{line_num}",
                    "kind": "full_text",
                    "content": line.strip(),
                    "file": label,
                    "line": line_num,
                    "source": f"hermes/{label}",
                })

    return results


def _extract_snippet(text: str, query: str, max_chars: int = 400) -> str:
    """Return a max_chars window around the first occurrence of *query*."""
    q_lower = query.lower()
    text_lower = text.lower()
    idx = text_lower.find(q_lower)
    if idx == -1:
        # Fall back to start
        return text[:max_chars] + ("..." if len(text) > max_chars else "")
    start = max(0, idx - max_chars // 3)
    end = min(len(text), start + max_chars)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(text) else ""
    return prefix + text[start:end] + suffix


def _safe_json_dict(raw: Optional[str]) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


# =============================================================================
# Main entry point
# =============================================================================


def memory_search_handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    """Top-level handler. Returns JSON string.

    See SCHEMA below for parameters. Errors return
    ``{"ok": false, "error_kind": "...", "error": "..."}`` — never raises.
    Optional kwargs (e.g. ``store=``, ``db=``) are accepted for registry
    parity with hermes' other tool handlers but are not consulted here;
    memory_search owns its sqlite connections via lazy ``_open_sqlite``.
    """
    try:
        query = (args.get("query") or "").strip()
        type_ = args.get("type") or "auto"
        raw_limit = args.get("limit", DEFAULT_LIMIT)
        limit = _clamp_limit(raw_limit)

        if not query:
            return json.dumps({
                "ok": False,
                "error_kind": "invalid_query",
                "error": "query is required and cannot be empty",
            }, ensure_ascii=False)

        valid_types = {"auto", "semantic", "entity", "commitment", "document", "event",
                       "session_summary", "digest", "full_text"}
        if type_ not in valid_types:
            return json.dumps({
                "ok": False,
                "error_kind": "invalid_type",
                "error": f"unknown type '{type_}'. valid: {sorted(valid_types)}",
            }, ensure_ascii=False)

        # Auto dispatch
        effective_type = type_
        if type_ == "auto":
            effective_type = _detect_type(query)

        # Dispatch table
        dispatchers = {
            "semantic": _search_semantic_records,
            "entity": _search_entities,
            "commitment": _search_commitments,
            "document": _search_documents,
            "event": _search_events,
            "session_summary": _search_session_summaries,
            "digest": _search_digests,
            "full_text": _search_full_text,
        }
        searcher = dispatchers.get(effective_type)
        if searcher is None:
            return json.dumps({
                "ok": False,
                "error_kind": "internal_error",
                "error": f"no dispatcher for type '{effective_type}'",
            }, ensure_ascii=False)

        results = searcher(query, limit)

        return json.dumps({
            "ok": True,
            "type": effective_type,
            "results": results,
            "total": len(results),
        }, ensure_ascii=False, default=str)

    except Exception as e:
        logger.exception("memory_search_handler crashed: %s", e)
        return json.dumps({
            "ok": False,
            "error_kind": "internal_error",
            "error": f"{type(e).__name__}: {e}",
        }, ensure_ascii=False)


# =============================================================================
# OpenAI Function-Calling Schema
# =============================================================================


SCHEMA = {
    "name": "memory_search",
    "description": (
        "查询跨 session 累积的 durable memory L2/L3 store (semantic records / people / "
        "threads / events / commitments / digests / compiled markdown)。Memory L2 由 connector ingest "
        "(飞书 / Notion / Obsidian / macOS PIM / 屏幕) 自动沉淀,加上 dream "
        "cycle 抽取的 entity / commitment / event。\n\n"
        "什么时候用:\n"
        "- 用户问 '我跟 Bob 当时怎么说 / 上次聊了啥' → 不用本工具,改用 session_search\n"
        "- 用户问 '这周飞书有啥 due 的 task' → type=commitment\n"
        "- 用户问 '我最近在干啥' → type=digest\n"
        "- 用户问 '我跟项目 X 相关的 context' → type=auto\n"
        "- 用户问 '我的长期偏好/目标/项目状态是什么' → type=semantic\n\n"
        "跟其他 memory tool 关系:\n"
        "- `memory` tool: 写 MEMORY.md / USER.md (hermes 原版 stable 笔记)\n"
        "- `memory_search` tool: 查 L2 sqlite + MEMORY.md/USER.md (长期/结构化 "
        "memory 检索,不写)\n"
        "- `session_search` tool: 查 raw session transcript / exact prior conversation evidence\n\n"
        "type=auto 走 keyword heuristic (中英文都支持) → 落到下面几种之一。\n"
        "返回 ``{\"ok\": true, \"type\": ..., \"results\": [...], \"total\": N}``;"
        "查不到不报错,返回空 results。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "自然语言查询。中文 / 英文 / 关键字都 OK。",
            },
            "type": {
                "type": "string",
                "enum": [
                    "auto",
                    "semantic",
                    "entity",
                    "commitment",
                    "document",
                    "event",
                    "session_summary",
                    "digest",
                    "full_text",
                ],
                "description": (
                    "查询类型:auto (自动 detect) / "
                    "semantic (长期事实 / 偏好 / 项目状态 / claim) / "
                    "entity (人 / 项目 / 关系) / "
                    "commitment (待办 / 承诺,带 due) / "
                    "document (飞书 / Notion / Obsidian 文档) / "
                    "event (重要事件 / 会议 / 决策) / "
                    "session_summary (长期压缩摘要,不是 raw transcript recall) / "
                    "digest (hourly / daily distilled summary) / "
                    "full_text (fallback grep MEMORY.md/USER.md)"
                ),
                "default": "auto",
            },
            "limit": {
                "type": "integer",
                "description": f"返回 K 条 (default {DEFAULT_LIMIT}, max {MAX_LIMIT})",
                "default": DEFAULT_LIMIT,
            },
        },
        "required": ["query"],
    },
}


def check_memory_search_requirements() -> bool:
    """memory_search is always available — sqlite + fs are stdlib."""
    return True


# =============================================================================
# Registry
# =============================================================================
from tools.registry import registry, tool_error  # noqa: E402

registry.register(
    name="memory_search",
    toolset="memory",
    schema=SCHEMA,
    handler=memory_search_handler,
    check_fn=check_memory_search_requirements,
    is_async=False,
    description=SCHEMA["description"],
    emoji="🔍",
)
