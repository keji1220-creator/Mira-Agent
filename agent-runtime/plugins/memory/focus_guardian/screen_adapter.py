"""Read-only adapter for the macOS app's local ``index.db`` timeline.

The macOS capture pipeline owns ``~/.focusguardian/index.db`` and its schema;
this adapter projects available rows into the structured-memory query shape
without creating a second capture database. Schema migrations remain owned by
the app, and this module only reads bounded time windows.

``deny_apps`` and ``deny_window_patterns`` from ``forget_rules.yaml`` filter
query results. They do not claim to physically erase the underlying timeline
row. Storage, retention, and model-data boundaries are documented in the
repository-root ``ARCHITECTURE.md`` and ``SECURITY.md``.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import yaml  # type: ignore

logger = logging.getLogger(__name__)


# ============================================================
# Paths
# ============================================================

def get_macapp_index_db() -> Path:
    """mac-app's index.db. Honors FG_DATA_ROOT for tests."""
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        return Path(explicit).expanduser() / "index.db"
    return Path.home() / ".focusguardian" / "index.db"


def get_forget_rules_path() -> Path:
    """yaml file for deny_apps / deny_window_patterns."""
    explicit = os.environ.get("FG_DATA_ROOT")
    base = Path(explicit).expanduser() if explicit else (Path.home() / ".focusguardian")
    return base / "memory" / "forget_rules.yaml"


# ============================================================
# Forget-rules (privacy filter)
# ============================================================

# Default deny list. User can override / extend via forget_rules.yaml.
# Anything matching here NEVER appears in any ScreenAdapter query result —
# event row exists in mac-app's index.db (statistical signal preserved)
# but the adapter physically filters it out.
DEFAULT_DENY_APPS = [
    # Password managers
    "com.1password.1password7",
    "com.agilebits.onepassword7",
    "com.lastpass.LastPass",
    "com.dashlane.Dashlane",
    "com.bitwarden.desktop",
    # Banking / payment
    "com.alipay.macos",
    "com.tencent.WeChatPay",
    # System-level secrets
    "com.apple.keychainaccess",
    "com.apple.systempreferences.appletvremote",
]

DEFAULT_DENY_WINDOW_PATTERNS = [
    r"(?i)\bpassword\b",
    r"(?i)\bpasscode\b",
    r"(?i)private\s*:",
    r"(?i)incognito",
    r"(?i)\bssn\b",
    r"(?i)信用卡",
    r"(?i)身份证",
    r"^1Password",
]


@dataclass
class ForgetRules:
    deny_apps: List[str] = field(default_factory=list)
    deny_window_patterns: List[str] = field(default_factory=list)
    deny_keywords: List[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "ForgetRules":
        """Load yaml + merge with defaults. Missing file → defaults only."""
        path = path or get_forget_rules_path()
        rules = cls(
            deny_apps=list(DEFAULT_DENY_APPS),
            deny_window_patterns=list(DEFAULT_DENY_WINDOW_PATTERNS),
            deny_keywords=[],
        )
        if not path.exists():
            return rules
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception as e:
            logger.warning("forget_rules.yaml parse error: %s — using defaults", e)
            return rules
        # User entries are ADDED to defaults (defaults always win the safe
        # baseline). User can also use the magic key 'replace_defaults: true'
        # to opt out of defaults entirely (off by default — must be explicit).
        if data.get("replace_defaults"):
            rules.deny_apps = []
            rules.deny_window_patterns = []
        for k, target in [("deny_apps", rules.deny_apps),
                          ("deny_window_patterns", rules.deny_window_patterns),
                          ("deny_keywords", rules.deny_keywords)]:
            v = data.get(k)
            if isinstance(v, list):
                for item in v:
                    if isinstance(item, str) and item:
                        target.append(item)
        return rules

    def is_redacted(self, app_name: str, bundle_id: str, window_title: str,
                    text_content: str = "") -> bool:
        """Match the row against deny rules. Returns True if it should
        be hidden from query results (or content stripped).

        Unlike the architecture doc which suggests 'event remains, fields
        cleared, redacted=1', here we just don't return it (we only read).
        """
        import re
        # bundle id exact match
        if bundle_id and bundle_id in self.deny_apps:
            return True
        # window title regex
        for pat in self.deny_window_patterns:
            try:
                if re.search(pat, window_title or ""):
                    return True
            except re.error:
                continue
        # keyword match in any text content (last-resort scan)
        if text_content and self.deny_keywords:
            for kw in self.deny_keywords:
                if kw and kw.lower() in text_content.lower():
                    return True
        return False


# ============================================================
# Adapter (read-only)
# ============================================================

class ScreenAdapter:
    """Read-only adapter over mac-app's ~/.focusguardian/index.db captures."""

    def __init__(self, db_path: Optional[Path] = None,
                 forget_rules: Optional[ForgetRules] = None):
        self.db_path = db_path or get_macapp_index_db()
        self.forget = forget_rules or ForgetRules.load()
        self._available = self.db_path.exists()
        if not self._available:
            logger.info(
                "ScreenAdapter: mac-app index.db not found at %s (screen "
                "features limited until mac-app captures something). This is expected "
                "in CI / fresh installs.", self.db_path,
            )

    def is_available(self) -> bool:
        return self._available

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        # `mode=ro` so we never accidentally write into mac-app's table.
        # `immutable=1` is too strong (db actively grows from mac-app side).
        uri = f"file:{self.db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    # ---------- query: by time window ----------

    def query_recent(
        self,
        minutes_back: int = 30,
        filter_app: Optional[str] = None,
        filter_text: Optional[str] = None,
        max_results: int = 100,
    ) -> List[Dict[str, Any]]:
        """Recent screen events with privacy filtering applied.

        Returns: list of dicts shaped for tool consumption (NOT the raw
        SQLite row — we project to the architecture-doc schema).
        """
        if not self._available:
            return []

        cutoff_ts_iso = (datetime.now() - timedelta(minutes=minutes_back)).strftime(
            "%Y-%m-%dT%H:%M:%S")

        clauses = ["ts >= ?"]
        args: List[Any] = [cutoff_ts_iso]
        if filter_app:
            # Match by either app_name or bundle_id, case-insensitive
            clauses.append("(LOWER(app_name) LIKE ? OR LOWER(bundle_id) LIKE ?)")
            args.extend([f"%{filter_app.lower()}%", f"%{filter_app.lower()}%"])
        if filter_text:
            clauses.append(
                "(LOWER(window_title) LIKE ? OR LOWER(ocr_text) LIKE ? "
                "OR LOWER(focused_value) LIKE ? OR LOWER(web_text) LIKE ?)")
            t = f"%{filter_text.lower()}%"
            args.extend([t, t, t, t])

        where = " AND ".join(clauses)
        sql = (
            "SELECT ts, app_name, bundle_id, window_title, event_type, "
            "focused_role, focused_value, url, screenshot_path, ocr_text, "
            "selected_text, web_text, char_count "
            f"FROM captures WHERE {where} "
            "ORDER BY ts DESC LIMIT ?"
        )
        args.append(max_results * 3)  # fetch extra to compensate for filter

        with self._conn() as conn:
            try:
                rows = conn.execute(sql, tuple(args)).fetchall()
            except sqlite3.OperationalError as e:
                logger.warning("ScreenAdapter query failed: %s", e)
                return []

        out: List[Dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            # Apply privacy filter
            text_blob = " ".join(filter(None, [
                d.get("window_title") or "",
                d.get("focused_value") or "",
                # Don't scan full ocr_text/web_text for keywords (perf);
                # rely on app+window match for redaction
            ]))
            if self.forget.is_redacted(
                d.get("app_name") or "",
                d.get("bundle_id") or "",
                d.get("window_title") or "",
                text_blob,
            ):
                continue
            out.append(self._project(d))
            if len(out) >= max_results:
                break
        return out

    def query_session_summary(
        self,
        minutes_back: int = 60,
    ) -> Dict[str, Any]:
        """Aggregate stats over a recent window — for digests / triggers.

        Returns: {
            window_minutes, total_events, distinct_apps,
            top_apps: [{app, bundle_id, count, total_chars}, ...],
            session_state: 'focused' | 'fragmented' | 'idle',
            total_focus_switches, ...
        }
        """
        if not self._available:
            return {"available": False}
        cutoff_ts_iso = (datetime.now() - timedelta(minutes=minutes_back)).strftime(
            "%Y-%m-%dT%H:%M:%S")
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT app_name, bundle_id, COUNT(*) as c, "
                "SUM(COALESCE(char_count, 0)) as chars "
                "FROM captures WHERE ts >= ? GROUP BY app_name, bundle_id "
                "ORDER BY c DESC LIMIT 10",
                (cutoff_ts_iso,),
            ).fetchall()
            top_apps = []
            total = 0
            for r in rows:
                if self.forget.is_redacted(
                    r["app_name"] or "", r["bundle_id"] or "", "", ""
                ):
                    continue
                top_apps.append({
                    "app": r["app_name"],
                    "bundle_id": r["bundle_id"],
                    "count": r["c"],
                    "total_chars": r["chars"] or 0,
                })
                total += r["c"]
            distinct_apps = len(top_apps)
            # Cheap session-state heuristic
            if total == 0:
                state = "idle"
            elif distinct_apps == 1:
                state = "focused"
            elif distinct_apps >= 5 and total > 30:
                state = "fragmented"
            else:
                state = "available"
            return {
                "available": True,
                "window_minutes": minutes_back,
                "total_events": total,
                "distinct_apps": distinct_apps,
                "top_apps": top_apps,
                "session_state": state,
                "redacted_filtered": True,
            }

    # ---------- projection: mac-app row → architecture-doc shape ----------

    @staticmethod
    def _project(row: Dict[str, Any]) -> Dict[str, Any]:
        """Project mac-app capture row to the architecture doc concept.

        Note: ts in mac-app is ISO string; we keep it as ISO for tool
        consumption (LLM can read it directly).
        """
        ax_summary_parts: List[str] = []
        if row.get("focused_role"):
            ax_summary_parts.append(f"role={row['focused_role']}")
        if row.get("focused_value"):
            v = row["focused_value"]
            if len(v) > 200:
                v = v[:200] + "…"
            ax_summary_parts.append(f"focus={v!r}")
        if row.get("selected_text"):
            s = row["selected_text"]
            if len(s) > 100:
                s = s[:100] + "…"
            ax_summary_parts.append(f"sel={s!r}")
        ax_summary = " | ".join(ax_summary_parts) if ax_summary_parts else None

        return {
            "ts": row.get("ts"),
            "app_name": row.get("app_name"),
            "bundle_id": row.get("bundle_id"),
            "window_title": row.get("window_title"),
            "trigger": row.get("event_type"),  # AXTitleChanged / mouse_dwell / ...
            "url": row.get("url"),
            "ax_summary": ax_summary,
            "ocr_excerpt": (row.get("ocr_text") or "")[:300] or None,
            "web_excerpt": (row.get("web_text") or "")[:300] or None,
            "char_count": row.get("char_count"),
            "screenshot_path": row.get("screenshot_path"),  # local-only ref
        }
