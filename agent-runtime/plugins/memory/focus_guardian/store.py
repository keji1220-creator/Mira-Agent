"""L1/L2/L3 storage layer for Focus Guardian memory provider.

Layer responsibility:
  L1 raw event store (per source, physically separated)
    - dialog: jsonl per session (append-only, fsync each line)
    - screen: SQLite (this module only owns the path)
    - connector: per-connector SQLite

  L2 distilled — unified semantic abstraction
    - entities, entity_event_refs, entity_relations
    - commitments
    - digests (micro/hourly/daily/weekly)
    - reflections (candidate ping pool)
    - patterns
    - audit_log
    Single SQLite at ~/.focusguardian/memory/distilled/distilled.sqlite
    Schema migrations idempotent (CREATE IF NOT EXISTS).

  L3 core — always in LLM context (≤10KB hard cap)
    - persona.md / user_model.md / today_focus.md (markdown)
    - active_commitments rendered live from L2
    - active_session_state.json (json)

All paths anchor on FG_DATA_ROOT (env) or ~/.focusguardian/.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

logger = logging.getLogger(__name__)


# ============================================================
# Path helpers
# ============================================================

def get_fg_memory_root() -> Path:
    """Return the FG memory root, honoring FG_DATA_ROOT env var.

    Default: ~/.focusguardian/memory/
    Env var FG_DATA_ROOT overrides ~/.focusguardian (the parent), under which
    we always live at <root>/memory/.
    """
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        return Path(explicit).expanduser() / "memory"
    return Path.home() / ".focusguardian" / "memory"


# ============================================================
# L1 dialog store (jsonl per session, append-only)
# ============================================================

class DialogStore:
    """Append-only jsonl event log per session.

    Path: ~/.focusguardian/memory/raw/dialog/<session_id>.jsonl
    Each event:
      {"event_id", "session_id", "ts", "type", "role", "content",
       "tool_name?", "tool_args?", "tool_output?",
       "importance", "entities", "redacted"}
    """

    def __init__(self, root: Path):
        self.dir = root / "raw" / "dialog"
        self.dir.mkdir(parents=True, exist_ok=True)

    def append(self, session_id: str, event: Dict[str, Any]) -> str:
        """Write one event. Returns event_id (assigned if missing)."""
        ev = dict(event)
        ev.setdefault("event_id", "evt_" + uuid.uuid4().hex[:24])
        ev.setdefault("session_id", session_id)
        ev.setdefault("ts", int(time.time() * 1000))
        path = self.dir / f"{session_id}.jsonl"
        line = json.dumps(ev, ensure_ascii=False)
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        return ev["event_id"]

    def read_session(self, session_id: str) -> List[Dict[str, Any]]:
        path = self.dir / f"{session_id}.jsonl"
        if not path.exists():
            return []
        out: List[Dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError as e:
                    logger.warning("malformed jsonl in %s: %s", path, e)
        return out

    def list_sessions(self) -> List[str]:
        return sorted(p.stem for p in self.dir.glob("*.jsonl"))


# ============================================================
# L2 distilled SQLite store
# ============================================================

_MIGRATIONS_DIR = Path(__file__).parent / "migrations"


class DistilledStore:
    """Unified L2 SQLite store.

    Idempotent schema bootstrap on every initialize() (CREATE IF NOT EXISTS).
    Single writer per process; SQLite WAL handles concurrent reads.
    """

    def __init__(self, root: Path):
        self.dir = root / "distilled"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.dir / "distilled.sqlite"
        self._apply_migrations()

    # ---------- migrations ----------

    def _apply_migrations(self) -> None:
        """Apply all SQL migrations in lexical order.

        Idempotency model:
          - CREATE TABLE / INDEX / VIRTUAL TABLE all use IF NOT EXISTS → safe
            to re-run.
          - ALTER TABLE ADD COLUMN does NOT support IF NOT EXISTS in SQLite,
            so on a second run it raises "duplicate column name". We split
            multi-statement migrations on `;` and run each statement
            individually, catching that specific error so subsequent CREATE
            statements in the same file still execute.
          - migration_meta.INSERT OR IGNORE records the version stamp; the
            second run becomes a no-op.
        """
        if not _MIGRATIONS_DIR.is_dir():
            logger.warning("No migrations dir at %s; skipping", _MIGRATIONS_DIR)
            return
        with self._conn() as conn:
            for sql_file in sorted(_MIGRATIONS_DIR.glob("*.sql")):
                logger.debug("applying migration %s", sql_file.name)
                self._run_sql_file(conn, sql_file)
            conn.commit()

    @staticmethod
    def _run_sql_file(conn: sqlite3.Connection, sql_file: Path) -> None:
        """Execute a .sql file. Idempotent re-runs of ALTER TABLE ADD COLUMN
        are tolerated.

        Strategy:
          1. Try `executescript` (the canonical way; handles comments + multi-
             statement files cleanly).
          2. If it errors with "duplicate column name" (the only non-idempotent
             statement we use is ALTER TABLE ADD COLUMN, all others are
             CREATE ... IF NOT EXISTS or INSERT OR IGNORE), fall back to
             statement-by-statement so subsequent CREATEs in the same file
             still apply.
        """
        text = sql_file.read_text(encoding="utf-8")
        try:
            conn.executescript(text)
            return
        except sqlite3.OperationalError as e:
            if "duplicate column name" not in str(e).lower():
                raise
            logger.debug("migration %s already partially applied; running tolerant pass",
                         sql_file.name)
        # Tolerant pass — split on top-level `;`, strip pure-comment
        # statements, and skip "duplicate column name" errors.
        # Parser is small but deliberate: tracks string literals AND -- line
        # comments. `;` inside a `--` line comment is NOT a statement
        # terminator (cf. "duration_ms INTEGER, -- LLM round-trip; ..." which
        # would otherwise split the CREATE TABLE in half).
        statements: List[str] = []
        buf: list[str] = []
        in_str = False
        in_line_comment = False
        i = 0
        while i < len(text):
            ch = text[i]
            buf.append(ch)
            if in_line_comment:
                if ch == "\n":
                    in_line_comment = False
            elif in_str:
                if ch == "'":
                    in_str = False
            else:
                if ch == "'":
                    in_str = True
                elif ch == "-" and i + 1 < len(text) and text[i + 1] == "-":
                    in_line_comment = True
                elif ch == ";":
                    stmt = "".join(buf).strip()
                    if stmt and stmt != ";":
                        statements.append(stmt)
                    buf = []
            i += 1
        tail = "".join(buf).strip()
        if tail:
            statements.append(tail)
        for stmt in statements:
            # Strip leading line comments — SQLite rejects pure-comment input
            # ("incomplete input") when fed via execute() one stmt at a time.
            lines = [ln for ln in stmt.splitlines()
                     if ln.strip() and not ln.strip().startswith("--")]
            if not lines:
                continue
            cleaned = "\n".join(lines)
            try:
                conn.execute(cleaned)
            except sqlite3.OperationalError as e:
                msg = str(e).lower()
                if "duplicate column name" in msg:
                    logger.debug("migration %s: skip already-applied %s",
                                 sql_file.name, cleaned[:60])
                    continue
                raise

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    # ---------- entities ----------

    def upsert_entity(
        self,
        type_: str,
        canonical_name: str,
        aliases: Optional[List[str]] = None,
        attributes: Optional[Dict[str, Any]] = None,
        importance_delta: float = 1.0,
        source: str = "dialog",
    ) -> str:
        """Upsert by (type, canonical_name). Merges aliases/attributes.

        source: 'dialog' | 'screen' | 'connector' — bumps the matching counter.
        Returns entity_id.
        """
        if source not in ("dialog", "screen", "connector"):
            raise ValueError(f"invalid source: {source}")
        now = int(time.time() * 1000)
        aliases_in = aliases or []
        attrs_in = attributes or {}

        with self._conn() as conn:
            row = conn.execute(
                "SELECT entity_id, attributes, aliases FROM entities "
                "WHERE type=? AND canonical_name=? AND deleted_at IS NULL",
                (type_, canonical_name),
            ).fetchone()

            if row:
                eid = row["entity_id"]
                # merge aliases (unique union, sorted)
                cur_aliases = set(json.loads(row["aliases"] or "[]"))
                for a in aliases_in:
                    if a:
                        cur_aliases.add(a)
                # merge attributes (incoming wins on conflict, keep existing for non-overlap)
                cur_attrs = json.loads(row["attributes"] or "{}")
                cur_attrs.update(attrs_in)
                aliases_json = json.dumps(sorted(cur_aliases), ensure_ascii=False)
                attrs_json = json.dumps(cur_attrs, ensure_ascii=False)
                conn.execute(
                    "UPDATE entities SET last_seen=?, mention_count=mention_count+1, "
                    "importance_score=importance_score+?, "
                    "aliases=?, attributes=?, "
                    f"source_{source}_count=source_{source}_count+1 "
                    "WHERE entity_id=?",
                    (now, importance_delta, aliases_json, attrs_json, eid),
                )
                # Refresh FTS row
                conn.execute("DELETE FROM entities_fts WHERE entity_id=?", (eid,))
                conn.execute(
                    "INSERT INTO entities_fts(entity_id, canonical_name, aliases, attributes) "
                    "VALUES (?, ?, ?, ?)",
                    (eid, canonical_name, aliases_json, attrs_json),
                )
            else:
                eid = "ent_" + uuid.uuid4().hex[:16]
                aliases_json = json.dumps(sorted(set(aliases_in)), ensure_ascii=False)
                attrs_json = json.dumps(attrs_in, ensure_ascii=False)
                conn.execute(
                    "INSERT INTO entities(entity_id, type, canonical_name, aliases, attributes, "
                    "first_seen, last_seen, mention_count, importance_score, "
                    f"source_{source}_count) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, 1)",
                    (eid, type_, canonical_name, aliases_json, attrs_json, now, now, importance_delta),
                )
                conn.execute(
                    "INSERT INTO entities_fts(entity_id, canonical_name, aliases, attributes) "
                    "VALUES (?, ?, ?, ?)",
                    (eid, canonical_name, aliases_json, attrs_json),
                )
            conn.commit()
        return eid

    def add_entity_event_ref(self, entity_id: str, event_id: str, source: str, ts: int) -> None:
        """Create reverse index for entity → events lookups."""
        if source not in ("dialog", "screen", "connector"):
            raise ValueError(f"invalid source: {source}")
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO entity_event_refs(entity_id, event_id, source, ts) "
                "VALUES (?, ?, ?, ?)",
                (entity_id, event_id, source, ts),
            )
            conn.commit()

    def query_entity(
        self,
        name: str,
        include_recent_events: bool = False,
        max_recent: int = 10,
    ) -> Optional[Dict[str, Any]]:
        """Look up by canonical_name (exact) → alias (FTS phrase match)."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM entities WHERE canonical_name=? AND deleted_at IS NULL "
                "ORDER BY importance_score DESC LIMIT 1",
                (name,),
            ).fetchone()

            if row is None:
                # FTS fallback (handles aliases / partial matches)
                # Use phrase quoting to avoid FTS5 syntax errors on user input
                escaped = name.replace('"', '""')
                row = conn.execute(
                    "SELECT e.* FROM entities e "
                    "JOIN entities_fts f ON e.entity_id=f.entity_id "
                    "WHERE entities_fts MATCH ? AND e.deleted_at IS NULL "
                    "ORDER BY e.importance_score DESC LIMIT 1",
                    (f'"{escaped}"',),
                ).fetchone()

            if row is None:
                return None

            out = dict(row)
            for k in ("aliases", "attributes"):
                if out.get(k):
                    try:
                        out[k] = json.loads(out[k])
                    except Exception:
                        pass

            if include_recent_events:
                events = conn.execute(
                    "SELECT event_id, source, ts FROM entity_event_refs "
                    "WHERE entity_id=? ORDER BY ts DESC LIMIT ?",
                    (out["entity_id"], max_recent),
                ).fetchall()
                out["recent_events"] = [dict(e) for e in events]

            return out

    def list_entities(
        self,
        type_: Optional[str] = None,
        min_importance: float = 0.0,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        clauses = ["deleted_at IS NULL"]
        args: List[Any] = []
        if type_:
            clauses.append("type=?")
            args.append(type_)
        if min_importance > 0:
            clauses.append("importance_score >= ?")
            args.append(min_importance)
        where = " AND ".join(clauses)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM entities WHERE {where} "
                "ORDER BY importance_score DESC LIMIT ?",
                tuple(args + [limit]),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- commitments ----------

    def upsert_commitment(
        self,
        text: str,
        committer: str,
        committee: Optional[str] = None,
        due_at: Optional[int] = None,
        due_type: Optional[str] = None,
        source: str = "dialog",
        source_event_id: str = "",
        importance: float = 5.0,
    ) -> str:
        cid = "com_" + uuid.uuid4().hex[:16]
        now = int(time.time() * 1000)
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO commitments(commitment_id, text, committer, committee, "
                "committed_at, due_at, due_type, status, status_changed_at, "
                "source, source_event_id, importance) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)",
                (cid, text, committer, committee, now, due_at, due_type,
                 now, source, source_event_id, importance),
            )
            conn.commit()
        return cid

    def query_commitments(
        self,
        status: Optional[str] = None,
        due_within_days: Optional[int] = None,
        committer: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        args: List[Any] = []
        if status:
            clauses.append("status=?")
            args.append(status)
        if committer:
            clauses.append("committer=?")
            args.append(committer)
        if due_within_days is not None:
            cutoff = int(time.time() * 1000) + due_within_days * 86400 * 1000
            clauses.append("due_at IS NOT NULL AND due_at <= ?")
            args.append(cutoff)
        where = " AND ".join(clauses) if clauses else "1=1"
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM commitments WHERE {where} "
                "ORDER BY COALESCE(due_at, 9999999999999) ASC, importance DESC LIMIT 50",
                tuple(args),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- digests ----------

    def query_digests(self, tier: str, from_ts: int, to_ts: int) -> List[Dict[str, Any]]:
        """Return digests whose window_start falls in [from_ts, to_ts).

        Note we filter on window_start (not strict window-containment) — a
        daily digest's window_end is tomorrow-midnight, which is otherwise
        > any reasonable to_ts the caller passes. window_start is the
        natural "when did this digest's period begin" anchor.
        """
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM digests WHERE tier=? AND window_start >= ? AND window_start < ? "
                "ORDER BY window_start DESC LIMIT 50",
                (tier, from_ts, to_ts),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- search across L2 ----------

    def search_memory(self, query: str, scope: str = "all", limit: int = 10) -> Dict[str, Any]:
        out: Dict[str, Any] = {"entities": [], "digests": []}
        # FTS5 escaping: wrap in quotes
        q = '"' + query.replace('"', '""') + '"'
        with self._conn() as conn:
            if scope in ("all", "entities"):
                rows = conn.execute(
                    "SELECT e.entity_id, e.type, e.canonical_name, e.importance_score "
                    "FROM entities e JOIN entities_fts f ON e.entity_id=f.entity_id "
                    "WHERE entities_fts MATCH ? AND e.deleted_at IS NULL "
                    "ORDER BY e.importance_score DESC LIMIT ?",
                    (q, limit),
                ).fetchall()
                out["entities"] = [dict(r) for r in rows]
            if scope in ("all", "digests"):
                rows = conn.execute(
                    "SELECT d.digest_id, d.tier, d.summary, d.window_start "
                    "FROM digests d JOIN digests_fts f ON d.digest_id=f.digest_id "
                    "WHERE digests_fts MATCH ? "
                    "ORDER BY d.window_start DESC LIMIT ?",
                    (q, limit),
                ).fetchall()
                out["digests"] = [dict(r) for r in rows]
        return out

    # ---------- audit ----------

    def audit(self, actor: str, action: str, target_table: str,
              target_id: str, detail: str = "") -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO audit_log(ts, actor, action, target_table, target_id, detail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (int(time.time() * 1000), actor, action, target_table, target_id, detail),
            )
            conn.commit()

# ============================================================
# L3 core blocks (≤10KB, always-in-context)
# ============================================================

class CoreStore:
    """Always-in-context blocks. Backed by markdown / json files for user
    editability; total size hard-capped per block.

    File layout (~/.focusguardian/memory/core/):
      persona.md                — agent identity / mission (1KB)
      user_model.md             — user picture (3KB)
      today_focus.md            — daily dream output (2KB)
      active_commitments.json   — rendered live from L2 commitments
      active_session_state.json — current work session state (1KB)
    """

    LIMITS: Dict[str, int] = {
        "persona": 1000,
        "user_model": 3000,
        "active_commitments": 3000,  # rendered, not stored
        "today_focus": 2000,
        "active_session_state": 1000,
    }

    # Compatibility seed files are retained for older local installations.
    # They are not injected into the system prompt; active memory lives in the
    # native memory files and L2 SQLite.
    DEFAULTS: Dict[str, str] = {
        "persona.md": (
            "# Focus Guardian\n\n"
            "兼容性 placeholder；agent 人格由 SOUL.md 提供，本文件不会被 "
            "system prompt 注入。\n"
        ),
        "user_model.md": (
            "# User Model\n\n"
            "（兼容性文件；当前用户记忆由 native memory 与 L2 SQLite 管理。）\n"
        ),
        "today_focus.md": (
            "# Today's Focus\n\n"
            "（兼容性文件；不会被 system prompt 注入。）\n"
        ),
    }

    def __init__(self, root: Path):
        self.dir = root / "core"
        self.dir.mkdir(parents=True, exist_ok=True)
        # Seed defaults idempotently
        for name, content in self.DEFAULTS.items():
            p = self.dir / name
            if not p.exists():
                p.write_text(content, encoding="utf-8")
        for name in ("active_commitments.json", "active_session_state.json"):
            p = self.dir / name
            if not p.exists():
                p.write_text("{}\n", encoding="utf-8")

    def read(self, name: str) -> str:
        path = self.dir / name
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    def write(self, name: str, content: str) -> None:
        """Atomic write with char-limit enforcement."""
        path = self.dir / name
        block_key = name.split(".")[0]
        limit = self.LIMITS.get(block_key)
        if limit and len(content) > limit:
            logger.warning("CoreStore.write %s: %d chars > limit %d, truncating",
                           name, len(content), limit)
            content = content[:limit]
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)

    def render_blocks(self, distilled_store: DistilledStore) -> str:
        """Render all L3 blocks for SP injection. Returns concatenated XML-tagged text.

        Hard caps each block + total size. Any single block over its limit is
        head-trimmed. The active_commitments block is rendered live from L2
        rather than read from a file.
        """
        parts: List[str] = []

        # persona
        persona = self.read("persona.md").strip()
        if persona:
            parts.append(self._wrap("persona", persona, self.LIMITS["persona"]))

        # user_model
        um = self.read("user_model.md").strip()
        if um:
            parts.append(self._wrap("user_model", um, self.LIMITS["user_model"]))

        # active_commitments — rendered live from L2
        try:
            active = (distilled_store.query_commitments(status="open") +
                      distilled_store.query_commitments(status="in_progress"))
            if active:
                ac_lines = []
                for c in active[:20]:
                    due = ""
                    if c.get("due_at"):
                        due = " (due: " + time.strftime(
                            "%Y-%m-%d %H:%M", time.localtime(c["due_at"] / 1000)) + ")"
                    ac_lines.append(f"- [{c['status']}] {c['text']}{due}")
                ac_block = "\n".join(ac_lines)
                parts.append(self._wrap("active_commitments", ac_block,
                                        self.LIMITS["active_commitments"]))
        except Exception as e:
            logger.warning("render active_commitments failed: %s", e)

        # today_focus
        tf = self.read("today_focus.md").strip()
        if tf:
            parts.append(self._wrap("today_focus", tf, self.LIMITS["today_focus"]))

        # active_session_state (json → markdown)
        try:
            ss = json.loads(self.read("active_session_state.json") or "{}")
            if ss:
                pretty = json.dumps(ss, ensure_ascii=False, indent=2)
                parts.append(self._wrap("active_session_state", pretty,
                                        self.LIMITS["active_session_state"]))
        except Exception:
            pass

        return "\n\n".join(parts)

    @staticmethod
    def _wrap(tag: str, body: str, limit: int) -> str:
        body = body.strip()
        if len(body) > limit:
            body = body[:limit]
        return f"<{tag}>\n{body}\n</{tag}>"
