"""
Focus Guardian episodic writer.

Producers (Mac Swift / cognition layer) call write_screen_event /
write_energy_event many times per second. We absorb these via an in-process
asyncio queue and a single writer task that flushes either every
``FLUSH_INTERVAL_SECONDS`` (30s) or once ``FLUSH_BATCH_SIZE`` events
(10) have queued up -- whichever comes first.

A synchronous fallback (``write_screen_event_sync``) bypasses the queue and
writes immediately. Tests use it; runtime callbacks should prefer the async
path so they don't block the Mac fg_tool callback.

The DB lives at ``~/.focusguardian/episodic.db`` -- intentionally a separate
file from the hermes agent's own DB so that hermes upstream schema bumps
don't perturb us.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Paths / constants
# ---------------------------------------------------------------------------

DEFAULT_DB_PATH = Path.home() / ".focusguardian" / "episodic.db"
# migrations/ lives next to this file inside the FG plugin pack.
# Pre-refactor it was ../../../migrations (proactive-engine layout); now it's
# co-located with the plugin code in agent-runtime/plugins/focus_guardian/.
MIGRATION_PATH = (
    Path(__file__).resolve().parent
    / "migrations"
    / "001_screen_events.sql"
)

# Batch flush trade-offs: smaller batch -> lower latency, more fsync IO.
# 10 events / 30s is roughly aligned with a 1 Hz screen poll: at most
# ~10s worst-case latency between an event happening and being queryable.
FLUSH_BATCH_SIZE = 10
FLUSH_INTERVAL_SECONDS = 30.0

# How many times to retry a single write on transient DB errors before
# giving up and dropping the batch (at most one retry per spec).
MAX_WRITE_RETRIES = 1

# Allowed source / type values -- enforced at write time so we catch
# typos before they enter the index.
_ALLOWED_SOURCES = {"ax", "screenshot", "app_switch", "window_focus"}
_ALLOWED_ENERGY_TYPES = {
    "flow_start",
    "flow_break",
    "distraction",
    "app_switch_burst",
}


# ---------------------------------------------------------------------------
# DB lifecycle helpers
# ---------------------------------------------------------------------------

def get_db_path() -> Path:
    """Resolve the active DB path, honouring FG_EPISODIC_DB_PATH override.

    Tests set this env var to point at a temp file; production uses the
    default in ``~/.focusguardian/``.
    """
    override = os.environ.get("FG_EPISODIC_DB_PATH")
    if override:
        return Path(override)
    return DEFAULT_DB_PATH


def _ensure_parent_dir(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _read_migration() -> str:
    if not MIGRATION_PATH.exists():
        raise FileNotFoundError(
            f"Migration file not found at {MIGRATION_PATH}. "
            "The repository may be partially checked out."
        )
    return MIGRATION_PATH.read_text()


def init_db(path: Optional[Path] = None) -> Path:
    """Apply the migration to the target DB, creating it if missing.

    Idempotent: every CREATE statement uses ``IF NOT EXISTS``. Returns the
    resolved path so callers don't have to re-do env-var resolution.
    """
    path = Path(path) if path else get_db_path()
    _ensure_parent_dir(path)
    sql = _read_migration()
    conn = sqlite3.connect(str(path))
    try:
        # WAL gives us readers-don't-block-writers semantics, which matters
        # when the cron skill is scanning events while the writer thread
        # is still appending.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()
    return path


@contextmanager
def _connect(path: Optional[Path] = None) -> Iterator[sqlite3.Connection]:
    """Open a short-lived connection. Each call opens its own handle so the
    connection stays inside the calling thread (sqlite3 is per-thread by
    default). The migration is applied lazily on first use.
    """
    path = Path(path) if path else get_db_path()
    _ensure_parent_dir(path)
    conn = sqlite3.connect(str(path), timeout=10.0)
    try:
        # Always enable WAL on each connection (cheap, idempotent).
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # Lazy migration on first use -- avoids forcing every caller to
        # call init_db() up front. This is a no-op after the first run.
        if not _schema_present(conn):
            conn.executescript(_read_migration())
            conn.commit()
        yield conn
    finally:
        conn.close()


def _schema_present(conn: sqlite3.Connection) -> bool:
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='screen_events'"
    )
    return cur.fetchone() is not None


# ---------------------------------------------------------------------------
# Event payloads
# ---------------------------------------------------------------------------

@dataclass
class _ScreenEvent:
    ts: float
    source: str
    frontmost_app: Optional[str] = None
    bundle_id: Optional[str] = None
    window_title: Optional[str] = None
    ax_summary: Optional[dict] = None
    screenshot_path: Optional[str] = None
    additional_meta: Optional[dict] = None

    def as_row(self) -> tuple:
        return (
            self.ts,
            self.source,
            self.frontmost_app,
            self.bundle_id,
            self.window_title,
            json.dumps(self.ax_summary, ensure_ascii=False) if self.ax_summary else None,
            self.screenshot_path,
            json.dumps(self.additional_meta, ensure_ascii=False) if self.additional_meta else None,
        )


@dataclass
class _EnergyEvent:
    ts: float
    type: str
    confidence: Optional[float] = None
    duration_seconds: Optional[float] = None
    payload: Optional[dict] = None
    parent_event_id: Optional[int] = None

    def as_row(self) -> tuple:
        return (
            self.ts,
            self.type,
            self.confidence,
            self.duration_seconds,
            json.dumps(self.payload, ensure_ascii=False) if self.payload else None,
            self.parent_event_id,
        )


# ---------------------------------------------------------------------------
# Synchronous writes (used by tests and by the sync API)
# ---------------------------------------------------------------------------

def _validate_screen_event(ev: _ScreenEvent) -> None:
    if ev.source not in _ALLOWED_SOURCES:
        raise ValueError(
            f"Unknown screen-event source '{ev.source}'. Allowed: {sorted(_ALLOWED_SOURCES)}"
        )
    if not isinstance(ev.ts, (int, float)):
        raise ValueError(f"ts must be numeric (unix seconds), got {type(ev.ts).__name__}")


def _validate_energy_event(ev: _EnergyEvent) -> None:
    if ev.type not in _ALLOWED_ENERGY_TYPES:
        raise ValueError(
            f"Unknown energy-event type '{ev.type}'. Allowed: {sorted(_ALLOWED_ENERGY_TYPES)}"
        )


def write_screen_event_sync(
    ts: float,
    source: str,
    frontmost_app: Optional[str] = None,
    bundle_id: Optional[str] = None,
    window_title: Optional[str] = None,
    ax_summary: Optional[dict] = None,
    screenshot_path: Optional[str] = None,
    additional_meta: Optional[dict] = None,
    db_path: Optional[Path] = None,
) -> dict:
    """Insert one screen_event synchronously. Returns ``{"id": int, "ok": True}``.

    Used directly by tests and as a fallback when the writer task isn't
    running. The async path (``write_screen_event``) is preferred for
    high-frequency producers.
    """
    ev = _ScreenEvent(
        ts=ts,
        source=source,
        frontmost_app=frontmost_app,
        bundle_id=bundle_id,
        window_title=window_title,
        ax_summary=ax_summary,
        screenshot_path=screenshot_path,
        additional_meta=additional_meta,
    )
    _validate_screen_event(ev)
    return _write_screen_events_batch([ev], db_path=db_path)[0]


def write_energy_event_sync(
    ts: float,
    type: str,
    confidence: Optional[float] = None,
    duration_seconds: Optional[float] = None,
    payload: Optional[dict] = None,
    parent_event_id: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> dict:
    ev = _EnergyEvent(
        ts=ts,
        type=type,
        confidence=confidence,
        duration_seconds=duration_seconds,
        payload=payload,
        parent_event_id=parent_event_id,
    )
    _validate_energy_event(ev)
    return _write_energy_events_batch([ev], db_path=db_path)[0]


_SCREEN_INSERT_SQL = """
INSERT INTO screen_events
    (ts, source, frontmost_app, bundle_id, window_title,
     ax_summary, screenshot_path, additional_meta)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
RETURNING id
"""

_ENERGY_INSERT_SQL = """
INSERT INTO energy_events
    (ts, type, confidence, duration_seconds,
     payload_json, parent_event_id)
VALUES (?, ?, ?, ?, ?, ?)
RETURNING id
"""


def _write_screen_events_batch(
    events: List[_ScreenEvent],
    db_path: Optional[Path] = None,
) -> List[dict]:
    """Write a batch atomically. One transaction; one retry on OperationalError.

    We loop one row at a time inside a single transaction so that each row's
    auto-assigned id can be recovered via ``RETURNING id``. ``executemany``
    on its own returns ``None`` for ``lastrowid`` on modern SQLite, which
    is why we don't use it here.
    """
    if not events:
        return []
    last_err: Optional[Exception] = None
    for attempt in range(MAX_WRITE_RETRIES + 1):
        try:
            with _connect(db_path) as conn:
                ids: List[int] = []
                with conn:  # implicit BEGIN/COMMIT
                    for ev in events:
                        cur = conn.execute(_SCREEN_INSERT_SQL, ev.as_row())
                        row = cur.fetchone()
                        ids.append(int(row[0]))
                return [{"id": i, "ok": True} for i in ids]
        except sqlite3.OperationalError as e:
            last_err = e
            logger.warning(
                "screen_events batch write failed (attempt %d/%d): %s",
                attempt + 1, MAX_WRITE_RETRIES + 1, e,
            )
    raise RuntimeError(
        f"Failed to write {len(events)} screen_events after "
        f"{MAX_WRITE_RETRIES + 1} attempts: {last_err}"
    )


def _write_energy_events_batch(
    events: List[_EnergyEvent],
    db_path: Optional[Path] = None,
) -> List[dict]:
    if not events:
        return []
    last_err: Optional[Exception] = None
    for attempt in range(MAX_WRITE_RETRIES + 1):
        try:
            with _connect(db_path) as conn:
                ids: List[int] = []
                with conn:
                    for ev in events:
                        cur = conn.execute(_ENERGY_INSERT_SQL, ev.as_row())
                        row = cur.fetchone()
                        ids.append(int(row[0]))
                return [{"id": i, "ok": True} for i in ids]
        except sqlite3.OperationalError as e:
            last_err = e
            logger.warning(
                "energy_events batch write failed (attempt %d/%d): %s",
                attempt + 1, MAX_WRITE_RETRIES + 1, e,
            )
    raise RuntimeError(
        f"Failed to write {len(events)} energy_events after "
        f"{MAX_WRITE_RETRIES + 1} attempts: {last_err}"
    )


# ---------------------------------------------------------------------------
# Asynchronous batched writer
# ---------------------------------------------------------------------------

@dataclass
class _Pending:
    """One event waiting in the queue, paired with a future that resolves
    once it's been flushed to disk. Producers can ``await`` the future to
    learn the assigned id (or get a write failure)."""
    kind: str  # "screen" | "energy"
    event: Any
    future: "asyncio.Future[dict]" = field(repr=False)


class _BatchedWriter:
    """One per process. Owns the asyncio Queue + writer task.

    Producers call ``submit_screen_event`` / ``submit_energy_event``;
    the consumer task drains the queue, batches up to FLUSH_BATCH_SIZE
    events, and flushes either when full or after FLUSH_INTERVAL_SECONDS.

    All DB writes happen inside ``run_in_executor`` so the asyncio event
    loop never blocks on IO.
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._db_path = db_path
        self._queue: "asyncio.Queue[_Pending]" = asyncio.Queue()
        self._task: Optional[asyncio.Task] = None
        self._stopped = False
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        async with self._lock:
            if self._task is None or self._task.done():
                self._stopped = False
                self._task = asyncio.create_task(
                    self._run(), name="fg-episodic-writer",
                )

    async def stop(self) -> None:
        """Drain the queue, flush remaining events, and stop the task."""
        async with self._lock:
            self._stopped = True
            # Push a poison-pill to wake the writer; it will see _stopped
            # and exit after a final flush.
            await self._queue.put(_Pending(kind="__stop__", event=None,
                                           future=asyncio.get_event_loop().create_future()))
        task = self._task
        if task is not None:
            await task
        self._task = None

    async def submit_screen_event(self, ev: _ScreenEvent) -> dict:
        _validate_screen_event(ev)
        await self.start()
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[dict] = loop.create_future()
        await self._queue.put(_Pending(kind="screen", event=ev, future=fut))
        return await fut

    async def submit_energy_event(self, ev: _EnergyEvent) -> dict:
        _validate_energy_event(ev)
        await self.start()
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[dict] = loop.create_future()
        await self._queue.put(_Pending(kind="energy", event=ev, future=fut))
        return await fut

    async def _run(self) -> None:
        loop = asyncio.get_event_loop()
        pending_screen: List[_Pending] = []
        pending_energy: List[_Pending] = []
        flush_deadline = loop.time() + FLUSH_INTERVAL_SECONDS

        async def flush() -> None:
            nonlocal flush_deadline
            if pending_screen:
                await loop.run_in_executor(
                    None, self._flush_screen, list(pending_screen),
                )
                pending_screen.clear()
            if pending_energy:
                await loop.run_in_executor(
                    None, self._flush_energy, list(pending_energy),
                )
                pending_energy.clear()
            flush_deadline = loop.time() + FLUSH_INTERVAL_SECONDS

        while True:
            timeout = max(0.0, flush_deadline - loop.time())
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=timeout)
            except asyncio.TimeoutError:
                await flush()
                continue

            if item.kind == "__stop__":
                # Drain anything still queued without blocking forever.
                while not self._queue.empty():
                    extra = self._queue.get_nowait()
                    if extra.kind == "screen":
                        pending_screen.append(extra)
                    elif extra.kind == "energy":
                        pending_energy.append(extra)
                await flush()
                # Resolve the stop future itself.
                if not item.future.done():
                    item.future.set_result({"ok": True})
                return

            if item.kind == "screen":
                pending_screen.append(item)
            elif item.kind == "energy":
                pending_energy.append(item)

            if (len(pending_screen) + len(pending_energy)) >= FLUSH_BATCH_SIZE:
                await flush()

    def _flush_screen(self, batch: List[_Pending]) -> None:
        try:
            results = _write_screen_events_batch(
                [p.event for p in batch], db_path=self._db_path,
            )
            for p, r in zip(batch, results):
                if not p.future.done():
                    p.future.set_result(r)
        except Exception as e:  # noqa: BLE001
            logger.exception("Screen event batch flush failed; dropping %d events", len(batch))
            for p in batch:
                if not p.future.done():
                    p.future.set_exception(e)

    def _flush_energy(self, batch: List[_Pending]) -> None:
        try:
            results = _write_energy_events_batch(
                [p.event for p in batch], db_path=self._db_path,
            )
            for p, r in zip(batch, results):
                if not p.future.done():
                    p.future.set_result(r)
        except Exception as e:  # noqa: BLE001
            logger.exception("Energy event batch flush failed; dropping %d events", len(batch))
            for p in batch:
                if not p.future.done():
                    p.future.set_exception(e)


# ---------------------------------------------------------------------------
# Process-wide singleton (lazy init)
# ---------------------------------------------------------------------------

_writer_lock = threading.Lock()
_writer_singleton: Optional[_BatchedWriter] = None


def _get_writer() -> _BatchedWriter:
    global _writer_singleton
    with _writer_lock:
        if _writer_singleton is None:
            _writer_singleton = _BatchedWriter()
        return _writer_singleton


async def write_screen_event(
    ts: float,
    source: str,
    frontmost_app: Optional[str] = None,
    bundle_id: Optional[str] = None,
    window_title: Optional[str] = None,
    ax_summary: Optional[dict] = None,
    screenshot_path: Optional[str] = None,
    additional_meta: Optional[dict] = None,
) -> dict:
    """Async, batched insert. Use this from runtime callbacks. Each call
    awaits its row's id (so producers can correlate). The actual DB write
    happens once the batch fills or 30s elapse."""
    ev = _ScreenEvent(
        ts=ts,
        source=source,
        frontmost_app=frontmost_app,
        bundle_id=bundle_id,
        window_title=window_title,
        ax_summary=ax_summary,
        screenshot_path=screenshot_path,
        additional_meta=additional_meta,
    )
    return await _get_writer().submit_screen_event(ev)


async def write_energy_event(
    ts: float,
    type: str,
    confidence: Optional[float] = None,
    duration_seconds: Optional[float] = None,
    payload: Optional[dict] = None,
    parent_event_id: Optional[int] = None,
) -> dict:
    ev = _EnergyEvent(
        ts=ts,
        type=type,
        confidence=confidence,
        duration_seconds=duration_seconds,
        payload=payload,
        parent_event_id=parent_event_id,
    )
    return await _get_writer().submit_energy_event(ev)


async def shutdown() -> None:
    """Flush remaining events and stop the writer task. Idempotent."""
    global _writer_singleton
    with _writer_lock:
        writer = _writer_singleton
    if writer is not None:
        await writer.stop()
    with _writer_lock:
        _writer_singleton = None


# ---------------------------------------------------------------------------
# Read helpers (used by both the search tool and the consolidation skill)
# ---------------------------------------------------------------------------

def fetch_events_in_window(
    since_ts: float,
    until_ts: Optional[float] = None,
    db_path: Optional[Path] = None,
) -> List[dict]:
    """Return all screen_events with since_ts <= ts <= until_ts (inclusive)."""
    with _connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        if until_ts is None:
            cur = conn.execute(
                "SELECT * FROM screen_events WHERE ts >= ? ORDER BY ts ASC",
                (since_ts,),
            )
        else:
            cur = conn.execute(
                "SELECT * FROM screen_events WHERE ts >= ? AND ts <= ? ORDER BY ts ASC",
                (since_ts, until_ts),
            )
        return [dict(r) for r in cur.fetchall()]


def fetch_energy_events_in_window(
    since_ts: float,
    until_ts: Optional[float] = None,
    db_path: Optional[Path] = None,
) -> List[dict]:
    with _connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        if until_ts is None:
            cur = conn.execute(
                "SELECT * FROM energy_events WHERE ts >= ? ORDER BY ts ASC",
                (since_ts,),
            )
        else:
            cur = conn.execute(
                "SELECT * FROM energy_events WHERE ts >= ? AND ts <= ? ORDER BY ts ASC",
                (since_ts, until_ts),
            )
        return [dict(r) for r in cur.fetchall()]


def get_consolidation_state(db_path: Optional[Path] = None) -> dict:
    with _connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT last_run_ts, last_run_summary FROM consolidation_state WHERE id=1"
        ).fetchone()
        if row is None:
            return {"last_run_ts": None, "last_run_summary": None}
        return dict(row)


def set_consolidation_state(
    last_run_ts: float,
    last_run_summary: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> None:
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO consolidation_state (id, last_run_ts, last_run_summary)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                last_run_ts = excluded.last_run_ts,
                last_run_summary = excluded.last_run_summary
            """,
            (last_run_ts, last_run_summary),
        )
        conn.commit()
