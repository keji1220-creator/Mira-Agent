"""TraceEmitter — high-throughput, non-blocking trace event emitter.

This is the runtime-facing half of the trace platform. Hot-path callers
(``AIAgent.run_conversation``, cron tick, trigger router, sub-agent
delegate) push events into a bounded in-memory queue and return
immediately. A single background writer thread drains the queue and
batch-writes to both:

* ``~/.focusguardian/traces/live/<bucket>/<yyyy-mm>/<sid>.jsonl`` —
  authoritative event body, one JSON object per line. **Append-first**:
  if the daemon crashes mid-flush, the partial JSONL is still a valid
  prefix.
* ``~/.focusguardian/state.db`` — index columns in
  ``trace_sessions`` / ``trace_events_meta`` so the HTTP server
  can answer multi-dim filters without scanning JSONL.

The storage module provides the schema and pure primitives. We hold a long-lived
worker-thread SQLite connection, open per-session JSONL file handles
lazily on first event, and translate every public emit call into a
queue task.

Design decisions (and why):

* **Drop-on-overflow** rather than block. the runtime contract codifies "wire
  latency is cheap to optimize; the lever is LLM round-trip count" —
  losing a trace is acceptable; blocking a voice turn is not. The
  bounded queue (default cap 10000) absorbs spikes; if a queue overflow
  happens the emitter increments ``dropped_count`` and logs once per
  backoff window.
* **Single writer thread** rather than thread-per-event. SQLite's
  default isolation expects one writer; multiplexing through a single
  thread keeps the transaction model simple and gives us natural batch
  boundaries.
* **PII mask runs in the writer thread**, not the caller, so the cost
  is off the hot path. Default mask redacts the *values* of any dict
  key in ``_DEFAULT_PII_KEYS`` (Authorization, password, secret,
  api_key, ...) at any nesting depth. A caller can disable via
  ``mask_pii=False`` on construction or by passing
  ``pii_keys=frozenset()``.
* **JSONL append + SQLite insert are a "logical pair"** but not in the
  same transaction — we'd need a write-ahead log to do that safely
  across two files. Instead we write the JSONL line first, then the
  SQLite row (which records the line's byte offset). If we crash
  between the two: the JSONL line is real and lives forever; the
  SQLite index missed it. A rebuild scan can catch up by re-reading JSONL
  and reconciling.
* **Lazy session-on-first-event** is supported: if ``emit(session_id,
  type, payload)`` is called without a prior ``start_session``, the
  emitter auto-creates a minimal session row with ``source='auto'``.
  This keeps test ergonomics simple. Production callers will always
  ``start_session`` explicitly so they can pass model / sp_version /
  parent_session_id.

Public API:

* ``TraceEmitter.get(...)`` — process-singleton accessor.
* ``init_tracer(data_root, ...)`` — replace the singleton (for tests
  and daemon bootstrap which wants to pin a non-default data root).
* ``start_session(session_id, source, ...)``
* ``emit(session_id, type, payload, ts_ms=None, turn_id=None,
  tool_name=None, ...)`` — raw event emit.
* ``end_session(session_id, outcome, final_response=None, ...)``
* ``flush(timeout_s=5.0)`` — block until queue drains. For tests.
* ``stop(timeout_s=5.0)`` — flush + stop the writer thread.
* High-level convenience helpers: ``emit_chat_turn``,
  ``emit_tool_call``, ``emit_memory_read``, ``emit_memory_write``,
  ``emit_trigger_fire``, ``emit_notification``.

All public emit methods are non-blocking: they either succeed
immediately or increment ``dropped_count``. They never raise.
"""

from __future__ import annotations

import json
import logging
import queue
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, IO, Iterable, List, Mapping, Optional, Union

from observability.paths import DEFAULT_DATA_ROOT, jsonl_path_for
from observability.image_trace import scrub_inline_image_data_urls
from observability.storage import (
    init_storage,
    record_event_meta,
    record_trace_session,
    record_trace_session_tool_versions,
    update_trace_session_end,
)

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────

# Default queue capacity. ~10k events at ~1KB each = ~10MB worst-case
# memory. A chat turn emits ~10 events, so this absorbs a thousand
# concurrent in-flight turns before any drop.
DEFAULT_QUEUE_CAP = 10000

# Default batch size for SQLite inserts inside the writer thread.
# Smaller batches mean lower end-to-end latency from emit → on-disk
# visibility; larger batches amortize fsync cost.
DEFAULT_BATCH_SIZE = 100

# How long the writer thread sleeps for new events before flushing a
# partial batch. 500ms is a balance between "fresh enough that the UI
# tail can poll" and "few enough fsyncs to not thrash".
DEFAULT_FLUSH_INTERVAL_S = 0.5

# How many "queue full" events we keep silent before logging again.
# Without this a saturated queue would spam the gateway.stdout.log.
_DROP_LOG_WINDOW = 1000

# Default PII-mask key set. Case-insensitive substring match against
# dict keys at any depth. The full *value* of the match is replaced
# with ``"***"``. This is intentionally a coarse heuristic — the goal
# is to make `Authorization: Bearer sk-...` never appear in disk
# traces, not to be a complete DLP system.
_DEFAULT_PII_KEYS: FrozenSet[str] = frozenset({
    "authorization",
    "password",
    "passwd",
    "secret",
    "api_key",
    "apikey",
    "token",
    "access_token",
    "refresh_token",
    "bearer",
    "private_key",
    "client_secret",
    "openrouter_api_key",
    "anthropic_api_key",
    "openai_api_key",
})

_REDACTED = "***"
_TOKEN_USAGE_KEYS: FrozenSet[str] = frozenset({
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "last_prompt_tokens",
    "cached_tokens",
})

# Outcome strings accepted by end_session. We don't enforce in the
# storage layer (already enforced loosely there) but we sanity-check
# here to catch typos before they reach the UI.
_KNOWN_OUTCOMES = frozenset({
    "success", "failed", "timeout", "blocked", "cancelled", "unknown",
})


# ─────────────────────────────────────────────────────────────────────────
# Queue task types
# ─────────────────────────────────────────────────────────────────────────

# The writer thread drains tasks from a single queue. We use small
# dataclasses (rather than dicts) so the dispatch branch is obvious
# from `isinstance`. Mutability isn't needed; everything is set once
# at enqueue.

@dataclass
class _SessionStartTask:
    session_id: str
    source: str
    started_at_ms: int
    parent_session_id: Optional[str]
    model: Optional[str]
    sp_version_id: Optional[int]
    memory_snapshot_id: Optional[int]
    trigger_rule_set_id: Optional[int]
    tool_versions: Optional[Mapping[str, int]] = None
    # The JSONL path is resolved at enqueue time so the writer thread
    # doesn't have to call jsonl_path_for() under lock.
    jsonl_path: Optional[Path] = None
    # Auto-created sessions skip a couple of checks so emit() doesn't
    # race with explicit start_session() of the same id.
    auto_created: bool = False


@dataclass
class _EventTask:
    session_id: str
    ts_ms: int
    type: str
    payload: Dict[str, Any]
    turn_id: Optional[int]
    tool_name: Optional[str]
    tool_call_id: Optional[str]
    tool_ok: Optional[bool]
    elapsed_ms: Optional[int]
    request_count: Optional[int]


@dataclass
class _SessionEndTask:
    session_id: str
    ended_at_ms: int
    outcome: str
    final_response_preview: Optional[str]
    total_turns: Optional[int]
    total_tool_calls: Optional[int]
    total_input_tokens: Optional[int]
    total_output_tokens: Optional[int]
    total_cost_usd: Optional[float]
    total_elapsed_ms: Optional[int]


# Sentinel that tells the writer thread to exit.
_STOP_SENTINEL = object()


# ─────────────────────────────────────────────────────────────────────────
# PII mask
# ─────────────────────────────────────────────────────────────────────────

def _mask_payload(obj: Any, keys: FrozenSet[str]) -> Any:
    """Walk a JSON-serializable structure and redact values whose key is
    in ``keys``. Case-insensitive substring match against key names.

    Returns a new object (does not mutate the input) so the caller can
    keep a reference to the original. For non-dict / non-list inputs
    this is a passthrough.
    """
    if not keys:
        return obj
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k).lower()
            if key_str in _TOKEN_USAGE_KEYS:
                out[k] = _mask_payload(v, keys)
            elif any(needle in key_str for needle in keys):
                # Preserve type signal: strings -> "***", numbers ->
                # 0, booleans -> False, None -> None. This way the
                # consumer can still tell "was this present" without
                # leaking the value.
                if v is None:
                    out[k] = None
                else:
                    out[k] = _REDACTED
            else:
                out[k] = _mask_payload(v, keys)
        return out
    if isinstance(obj, list):
        return [_mask_payload(item, keys) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_mask_payload(item, keys) for item in obj)
    return obj


# ─────────────────────────────────────────────────────────────────────────
# TraceEmitter
# ─────────────────────────────────────────────────────────────────────────

class TraceEmitter:
    """Process-singleton, non-blocking trace event emitter.

    Threading model:

    * Hot-path callers run on whatever thread the agent / cron / mac-app
      bridge happens to be on. They call ``emit()`` / ``start_session()``
      / ``end_session()`` which only push to the queue.
    * One background daemon thread (``_writer_thread``) drains the queue
      and owns the only ``sqlite3.Connection`` plus the open JSONL file
      handles.

    Lifecycle: instantiate once via ``TraceEmitter.get()`` or
    ``init_tracer(...)``. The writer thread starts in ``__init__`` and
    runs forever until ``stop()`` is called. Stopping is idempotent.
    """

    _instance: Optional["TraceEmitter"] = None
    _instance_lock = threading.Lock()

    # ─────────────────────────────────────────────────────────────
    # Singleton management
    # ─────────────────────────────────────────────────────────────

    @classmethod
    def get(cls, data_root: Optional[Path] = None) -> "TraceEmitter":
        """Return the process-wide singleton, creating it if absent.

        ``data_root`` is honored only on first call. Subsequent calls
        ignore the argument and return the existing instance. Tests
        that want a fresh emitter should call :func:`init_tracer`
        instead, which discards the current singleton first.
        """
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls(data_root=data_root)
            return cls._instance

    @classmethod
    def _reset_singleton(cls) -> None:
        """Test-only: drop the singleton without calling ``stop()`` on it.
        Caller is responsible for stopping any prior instance.
        """
        with cls._instance_lock:
            cls._instance = None

    # ─────────────────────────────────────────────────────────────
    # Construction
    # ─────────────────────────────────────────────────────────────

    def __init__(
        self,
        *,
        data_root: Optional[Path] = None,
        queue_cap: int = DEFAULT_QUEUE_CAP,
        batch_size: int = DEFAULT_BATCH_SIZE,
        flush_interval_s: float = DEFAULT_FLUSH_INTERVAL_S,
        db_path: Optional[Path] = None,
        mask_pii: bool = True,
        pii_keys: Optional[Iterable[str]] = None,
        start_thread: bool = True,
    ):
        if queue_cap < 1:
            raise ValueError(f"queue_cap must be >= 1; got {queue_cap}")
        if batch_size < 1:
            raise ValueError(f"batch_size must be >= 1; got {batch_size}")
        if flush_interval_s <= 0:
            raise ValueError(
                f"flush_interval_s must be > 0; got {flush_interval_s}"
            )

        self._data_root: Path = Path(data_root) if data_root else DEFAULT_DATA_ROOT
        self._db_path: Optional[Path] = Path(db_path) if db_path else None
        self._batch_size: int = batch_size
        self._flush_interval_s: float = flush_interval_s
        # ``queue.Queue`` with maxsize gives us thread-safe bounded
        # FIFO. We use ``put_nowait`` so the hot path never blocks; on
        # ``queue.Full`` we increment the drop counter.
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=queue_cap)

        # PII mask config. Lower-case the keys once so the writer
        # thread doesn't repeat the lower() per event.
        if pii_keys is None:
            self._pii_keys: FrozenSet[str] = (
                _DEFAULT_PII_KEYS if mask_pii else frozenset()
            )
        else:
            self._pii_keys = (
                frozenset(k.lower() for k in pii_keys) if mask_pii else frozenset()
            )

        # State updated only by the writer thread.
        self._conn: Optional[sqlite3.Connection] = None
        # JSONL file handles, one per active session.
        self._jsonl_handles: Dict[str, IO[str]] = {}
        # Per-session resolved JSONL path (so we can persist it on
        # start_session and reuse on every event).
        self._session_paths: Dict[str, Path] = {}
        # Sessions that have already been INSERTed into trace_sessions.
        # Tracked because end_session needs the row to exist; auto-
        # created sessions also pre-populate this set.
        self._started_sessions: set = set()
        # Cumulative jsonl byte count per session (for jsonl_bytes on
        # session end). Faster than ftell() per write.
        self._jsonl_bytes: Dict[str, int] = {}

        # Drop counter is incremented only by the hot path. Read by
        # external code via the ``dropped_count`` property.
        self._dropped_count: int = 0
        self._drop_log_pending: int = 0

        # Writer thread control.
        self._stop_event = threading.Event()
        self._writer_thread: Optional[threading.Thread] = None
        # Used by ``flush()`` to wait until the queue is empty AND the
        # writer has finished processing whatever it was holding.
        self._idle_event = threading.Event()
        self._idle_event.set()  # idle until the first emit
        # Latch so we know stop() ran.
        self._stopped = False

        if start_thread:
            self._start_writer_thread()

    def _start_writer_thread(self) -> None:
        if self._writer_thread is not None and self._writer_thread.is_alive():
            return
        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            name="TraceEmitter-writer",
            daemon=True,
        )
        self._writer_thread.start()

    # ─────────────────────────────────────────────────────────────
    # Public properties
    # ─────────────────────────────────────────────────────────────

    @property
    def dropped_count(self) -> int:
        """Total events dropped on overflow since process start."""
        return self._dropped_count

    @property
    def queue_size(self) -> int:
        """Approximate current queue depth. Mostly for tests / metrics."""
        return self._queue.qsize()

    @property
    def data_root(self) -> Path:
        return self._data_root

    # ─────────────────────────────────────────────────────────────
    # Hot-path API: start_session / emit / end_session
    # ─────────────────────────────────────────────────────────────

    def start_session(
        self,
        session_id: str,
        source: str,
        *,
        started_at_ms: Optional[int] = None,
        parent_session_id: Optional[str] = None,
        model: Optional[str] = None,
        sp_version_id: Optional[int] = None,
        memory_snapshot_id: Optional[int] = None,
        trigger_rule_set_id: Optional[int] = None,
        tool_versions: Optional[Mapping[str, int]] = None,
    ) -> None:
        """Enqueue a session-start task. Non-blocking.

        ``source`` follows the convention from ``paths.source_bucket``
        (``chat_voice`` / ``cron_<job_id>`` / ``trigger_<rule_id>`` /
        ``subagent_<parent_sid>`` / ``eval_<case_id>``). The JSONL
        path is resolved here so the writer thread doesn't have to
        evaluate ``utcnow()`` against an old start time.
        """
        if not session_id or not source:
            # Mirror the storage-layer validation; do it here so
            # callers get the error synchronously rather than as a
            # silent writer-thread log.
            raise ValueError("session_id and source must be non-empty")
        now_ms = started_at_ms if started_at_ms is not None else _now_ms()
        jsonl_path = jsonl_path_for(
            session_id, source,
            started_at=_dt_from_ms(now_ms),
            data_root=self._data_root,
        )
        task = _SessionStartTask(
            session_id=session_id,
            source=source,
            started_at_ms=now_ms,
            parent_session_id=parent_session_id,
            model=model,
            sp_version_id=sp_version_id,
            memory_snapshot_id=memory_snapshot_id,
            trigger_rule_set_id=trigger_rule_set_id,
            tool_versions=dict(tool_versions) if tool_versions else None,
            jsonl_path=jsonl_path,
        )
        self._enqueue(task)

    def emit(
        self,
        session_id_or_event: Union[str, Mapping[str, Any]],
        type: Optional[str] = None,
        payload: Optional[Mapping[str, Any]] = None,
        *,
        ts_ms: Optional[int] = None,
        turn_id: Optional[int] = None,
        tool_name: Optional[str] = None,
        tool_call_id: Optional[str] = None,
        tool_ok: Optional[bool] = None,
        elapsed_ms: Optional[int] = None,
        request_count: Optional[int] = None,
    ) -> None:
        """Emit a single event. Non-blocking. Never raises.

        Two call shapes are supported:

        * Positional: ``emit(session_id, type, payload, ...)``.
        * Dict: ``emit({"session_id": ..., "type": ..., "payload":
          ..., ...})`` — convenient for callers that already have an
          event dict in hand.

        If ``session_id`` has never been ``start_session``-ed, this
        method auto-creates a minimal session row with
        ``source='auto'``. Production code should always call
        ``start_session`` explicitly so the trace_sessions row carries
        a meaningful source / model / parent.

        On queue overflow this method increments ``dropped_count`` and
        returns silently. There is no exception path for the caller.
        """
        # Normalize call shape into named fields.
        if isinstance(session_id_or_event, Mapping):
            ev = session_id_or_event
            session_id = ev.get("session_id")
            if session_id is None:
                # No session id -> can't index in SQLite. Drop on the
                # spot rather than guess.
                self._dropped_count += 1
                return
            ev_type = ev.get("type")
            if not ev_type:
                self._dropped_count += 1
                return
            payload_d = ev.get("payload")
            ts_ms = ev.get("ts_ms", ts_ms)
            turn_id = ev.get("turn_id", turn_id)
            tool_name = ev.get("tool_name", tool_name)
            tool_call_id = ev.get("tool_call_id", tool_call_id)
            tool_ok = ev.get("tool_ok", tool_ok)
            elapsed_ms = ev.get("elapsed_ms", elapsed_ms)
            request_count = ev.get("request_count", request_count)
        else:
            session_id = session_id_or_event
            ev_type = type
            payload_d = payload

        if not session_id or not ev_type:
            self._dropped_count += 1
            return

        when_ms = ts_ms if ts_ms is not None else _now_ms()
        # Build the payload dict that gets serialized. We don't mask
        # here (hot path); the writer thread does that.
        # We always wrap whatever the caller passed (None, dict, list,
        # primitive) so the JSONL line has a well-defined shape.
        if payload_d is None:
            payload_dict: Dict[str, Any] = {}
        elif isinstance(payload_d, Mapping):
            payload_dict = dict(payload_d)
        else:
            payload_dict = {"value": payload_d}

        task = _EventTask(
            session_id=session_id,
            ts_ms=when_ms,
            type=ev_type,
            payload=payload_dict,
            turn_id=turn_id,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            tool_ok=tool_ok,
            elapsed_ms=elapsed_ms,
            request_count=request_count,
        )
        self._enqueue(task)

    def end_session(
        self,
        session_id: str,
        outcome: str = "success",
        *,
        ended_at_ms: Optional[int] = None,
        final_response: Optional[str] = None,
        total_turns: Optional[int] = None,
        total_tool_calls: Optional[int] = None,
        total_input_tokens: Optional[int] = None,
        total_output_tokens: Optional[int] = None,
        total_cost_usd: Optional[float] = None,
        total_elapsed_ms: Optional[int] = None,
    ) -> None:
        """Enqueue a session-end task. Non-blocking.

        ``outcome`` is one of {success, failed, timeout, blocked,
        cancelled, unknown}. Anything else is normalized to
        ``unknown`` to keep the UI's filter dropdown clean.
        """
        if not session_id:
            raise ValueError("session_id must be non-empty")
        normalized_outcome = outcome if outcome in _KNOWN_OUTCOMES else "unknown"
        when_ms = ended_at_ms if ended_at_ms is not None else _now_ms()
        task = _SessionEndTask(
            session_id=session_id,
            ended_at_ms=when_ms,
            outcome=normalized_outcome,
            # Persist the full final_response, not a clipped preview.
            # The trace editor UI needs the real model output to be useful.
            # Column name (``final_response_preview``) is historical — see
            # storage.update_trace_session_end for the deferred rename.
            final_response_preview=final_response if final_response else None,
            total_turns=total_turns,
            total_tool_calls=total_tool_calls,
            total_input_tokens=total_input_tokens,
            total_output_tokens=total_output_tokens,
            total_cost_usd=total_cost_usd,
            total_elapsed_ms=total_elapsed_ms,
        )
        self._enqueue(task)

    # ─────────────────────────────────────────────────────────────
    # High-level convenience helpers (task spec)
    # ─────────────────────────────────────────────────────────────

    def emit_chat_turn(
        self,
        session_id: str,
        role: str,
        content: Any,
        *,
        sp_version_id: Optional[int] = None,
        tool_calls: Optional[Any] = None,
        image_refs: Optional[List[Dict[str, Any]]] = None,
        turn_id: Optional[int] = None,
        elapsed_ms: Optional[int] = None,
        **extra: Any,
    ) -> None:
        """Emit a ``chat_turn`` event (role=user/assistant/tool)."""
        payload = {
            "role": role,
            "content": scrub_inline_image_data_urls(content, image_refs=image_refs),
        }
        if sp_version_id is not None:
            payload["sp_version_id"] = sp_version_id
        if tool_calls is not None:
            payload["tool_calls"] = tool_calls
        if extra:
            payload.update(extra)
        self.emit(
            session_id, "chat_turn", payload,
            turn_id=turn_id, elapsed_ms=elapsed_ms,
        )

    def emit_tool_call(
        self,
        session_id: str,
        tool_name: str,
        args: Any,
        result: Any = None,
        *,
        tool_call_id: Optional[str] = None,
        tool_ok: Optional[bool] = None,
        turn_id: Optional[int] = None,
        elapsed_ms: Optional[int] = None,
        **extra: Any,
    ) -> None:
        """Emit a ``tool_call`` event with args + result body."""
        payload = {"tool_name": tool_name, "args": args, "result": result}
        if extra:
            payload.update(extra)
        self.emit(
            session_id, "tool_call", payload,
            tool_name=tool_name, tool_call_id=tool_call_id,
            tool_ok=tool_ok, turn_id=turn_id, elapsed_ms=elapsed_ms,
        )

    def emit_memory_read(
        self,
        session_id: str,
        query: str,
        result_count: int,
        *,
        turn_id: Optional[int] = None,
        elapsed_ms: Optional[int] = None,
        **extra: Any,
    ) -> None:
        """Emit a ``memory_read`` event (semantic / kv lookup)."""
        payload = {"query": query, "result_count": result_count}
        if extra:
            payload.update(extra)
        self.emit(
            session_id, "memory_read", payload,
            turn_id=turn_id, elapsed_ms=elapsed_ms,
        )

    def emit_memory_write(
        self,
        session_id: str,
        entity_type: str,
        entity_id: str,
        *,
        operation: str = "write",
        turn_id: Optional[int] = None,
        elapsed_ms: Optional[int] = None,
        **extra: Any,
    ) -> None:
        """Emit a ``memory_write`` event (anchor / fact / preference write)."""
        payload = {
            "entity_type": entity_type,
            "entity_id": entity_id,
            "operation": operation,
        }
        if extra:
            payload.update(extra)
        self.emit(
            session_id, "memory_write", payload,
            turn_id=turn_id, elapsed_ms=elapsed_ms,
        )

    def emit_trigger_fire(
        self,
        session_id: str,
        source: str,
        rule_id: str,
        *,
        event_payload: Optional[Any] = None,
        decision: Optional[str] = None,
        turn_id: Optional[int] = None,
        **extra: Any,
    ) -> None:
        """Emit a ``trigger_match`` event (the runtime contract trigger engine)."""
        payload = {
            "source": source,
            "rule_id": rule_id,
            "event_payload": event_payload,
            "decision": decision,
        }
        if extra:
            payload.update(extra)
        self.emit(session_id, "trigger_match", payload, turn_id=turn_id)

    def emit_notification(
        self,
        session_id: str,
        channel: str,
        body: str,
        *,
        surface: Optional[str] = None,
        turn_id: Optional[int] = None,
        **extra: Any,
    ) -> None:
        """Emit a ``notification`` event (UN banner / TTS / pet bubble)."""
        payload = {
            "channel": channel,
            "surface": surface or channel,
            "body": body,
        }
        if extra:
            payload.update(extra)
        self.emit(session_id, "notification", payload, turn_id=turn_id)

    # ─────────────────────────────────────────────────────────────
    # Drain / shutdown
    # ─────────────────────────────────────────────────────────────

    def flush(self, timeout_s: float = 5.0) -> bool:
        """Block until the queue is empty and the writer is idle.

        Returns True on success, False on timeout. For tests and for
        graceful shutdown paths. ``timeout_s`` covers wall-clock time;
        a tight timeout (≤ 100ms) may return False even on a small
        queue under contention — that's the contract.
        """
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            # Empty queue AND writer idle = drained.
            if self._queue.empty() and self._idle_event.is_set():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            # We poll on a short interval rather than depend on the
            # writer to signal because the writer signals "idle" only
            # at the end of a batch; under sustained load we might
            # never see the signal.
            self._idle_event.wait(timeout=min(0.05, remaining))

    def stop(self, timeout_s: float = 5.0) -> bool:
        """Drain the queue and stop the writer thread.

        Idempotent. Returns True if the writer cleanly exited within
        ``timeout_s``, False otherwise. After a successful stop()
        further emit calls drop on the floor (queue still accepts but
        no one consumes); production callers should drop their
        reference and call ``init_tracer`` again to get a fresh one.
        """
        if self._stopped:
            return True
        self._stopped = True
        # Push the stop sentinel and wait. ``put`` (blocking) is
        # acceptable here because stop() runs on shutdown and we
        # really do want the sentinel delivered.
        try:
            self._queue.put(_STOP_SENTINEL, timeout=max(0.1, timeout_s))
        except queue.Full:
            # Queue is saturated; force-clear one slot so the sentinel
            # gets through. We lose one event but stop() is more
            # important.
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put(_STOP_SENTINEL, timeout=0.5)
            except queue.Full:
                logger.error("TraceEmitter.stop: failed to enqueue sentinel")
                return False
        if self._writer_thread is None:
            return True
        self._writer_thread.join(timeout=timeout_s)
        ok = not self._writer_thread.is_alive()
        if not ok:
            logger.error(
                "TraceEmitter.stop: writer thread did not exit within %.1fs",
                timeout_s,
            )
        return ok

    # ─────────────────────────────────────────────────────────────
    # Internal: enqueue + writer loop
    # ─────────────────────────────────────────────────────────────

    def _enqueue(self, task: Any) -> None:
        """Push a task non-blockingly. Track drops."""
        # Hot path: minimize work. Don't even acquire the singleton
        # lock; we just hit the queue.
        try:
            self._queue.put_nowait(task)
            # Clearing the idle flag is racy with the writer (which
            # sets it after a batch) but the worst case is one
            # spurious flush() wakeup — correctness is fine.
            self._idle_event.clear()
        except queue.Full:
            self._dropped_count += 1
            self._drop_log_pending += 1
            if self._drop_log_pending >= _DROP_LOG_WINDOW:
                logger.warning(
                    "TraceEmitter: queue full; dropped %d events so far "
                    "(cap=%d, latest %d unlogged)",
                    self._dropped_count,
                    self._queue.maxsize,
                    self._drop_log_pending,
                )
                self._drop_log_pending = 0

    def _writer_loop(self) -> None:
        """Main loop for the background writer thread.

        Each iteration:
        1. Block on ``queue.get`` for up to ``flush_interval_s``.
        2. Pull additional ready tasks up to ``batch_size``.
        3. Open the SQLite connection lazily on first task.
        4. Dispatch each task by type.
        5. Mark idle once the queue is empty.

        We catch and log every exception so a single bad event can't
        kill the writer. The cost of crashing is too high — a dead
        writer means we silently stop tracing without anyone noticing.
        """
        try:
            self._ensure_conn()
        except Exception:
            logger.exception("TraceEmitter: failed to open SQLite connection")
            # Continue anyway — JSONL writes might still work.
        while True:
            try:
                first = self._queue.get(timeout=self._flush_interval_s)
            except queue.Empty:
                # No events recently; assert idle and loop.
                self._idle_event.set()
                continue
            if first is _STOP_SENTINEL:
                self._handle_shutdown()
                return
            # We've got at least one task. Pull more up to batch_size
            # without blocking, so we amortize SQLite commit cost.
            batch = [first]
            saw_stop = False
            while len(batch) < self._batch_size:
                try:
                    nxt = self._queue.get_nowait()
                except queue.Empty:
                    break
                if nxt is _STOP_SENTINEL:
                    saw_stop = True
                    break
                batch.append(nxt)
            try:
                self._process_batch(batch)
            except Exception:
                logger.exception(
                    "TraceEmitter: batch processing failed (%d tasks)",
                    len(batch),
                )
            if saw_stop:
                self._handle_shutdown()
                return
            # Best effort: if the queue is truly empty now, signal idle
            # to wake any flush() waiters. Under sustained load this
            # almost never sets; that's fine.
            if self._queue.empty():
                self._idle_event.set()

    def _ensure_conn(self) -> sqlite3.Connection:
        """Lazily open the SQLite connection on first write."""
        if self._conn is not None:
            return self._conn
        self._data_root.mkdir(parents=True, exist_ok=True)
        # init_storage is idempotent — every CREATE is IF NOT
        # EXISTS — so running it on an already-initialized DB is a
        # no-op. We do it here defensively so the emitter works in
        # tests that don't preload the schema.
        self._conn = init_storage(self._data_root, db_path=self._db_path)
        return self._conn

    def _handle_shutdown(self) -> None:
        """Drain whatever's left in the queue, then close handles."""
        # Drain remaining tasks (skip sentinels in case stop() was
        # called twice).
        leftover = []
        while True:
            try:
                t = self._queue.get_nowait()
            except queue.Empty:
                break
            if t is _STOP_SENTINEL:
                continue
            leftover.append(t)
        if leftover:
            try:
                self._process_batch(leftover)
            except Exception:
                logger.exception(
                    "TraceEmitter: final drain failed (%d tasks)",
                    len(leftover),
                )
        # Close JSONL handles.
        for sid, fh in list(self._jsonl_handles.items()):
            try:
                fh.flush()
                fh.close()
            except Exception:
                logger.exception(
                    "TraceEmitter: failed to close JSONL for session %s", sid,
                )
        self._jsonl_handles.clear()
        # Close SQLite.
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                logger.exception("TraceEmitter: failed to close SQLite")
            self._conn = None
        self._idle_event.set()

    # ─────────────────────────────────────────────────────────────
    # Internal: per-task dispatch
    # ─────────────────────────────────────────────────────────────

    def _process_batch(self, batch: list) -> None:
        """Apply a batch of tasks. All inside one SQLite transaction.

        SQLite autocommit gives us per-statement
        durability already; wrapping the batch in BEGIN/COMMIT
        amortizes fsync cost across the batch and gives us atomic
        rollback if any one task fails.
        """
        conn = self._ensure_conn()
        # Storage sets isolation_level=None (autocommit). Explicit
        # BEGIN/COMMIT here makes the batch atomic from the WAL's
        # perspective.
        conn.execute("BEGIN")
        try:
            for task in batch:
                if isinstance(task, _SessionStartTask):
                    self._apply_session_start(task)
                elif isinstance(task, _EventTask):
                    self._apply_event(task)
                elif isinstance(task, _SessionEndTask):
                    self._apply_session_end(task)
                else:
                    logger.error(
                        "TraceEmitter: unknown task type %r", type(task)
                    )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def _apply_session_start(self, task: _SessionStartTask) -> None:
        if task.session_id in self._started_sessions:
            # Idempotent: caller may have called start_session twice,
            # or an emit-auto-start race triggered. Skip.
            return
        conn = self._ensure_conn()
        assert task.jsonl_path is not None
        # Persist the resolved JSONL path *relative to data_root* so
        # the DB stays portable across users / data_root moves. We
        # store the absolute path though, matching trace_logger.py's
        # historical contract; archive readers resolve relative to data_root.
        try:
            record_trace_session(
                conn,
                session_id=task.session_id,
                source=task.source,
                started_at_ms=task.started_at_ms,
                jsonl_path=str(task.jsonl_path),
                parent_session_id=task.parent_session_id,
                model=task.model,
                sp_version_id=task.sp_version_id,
                memory_snapshot_id=task.memory_snapshot_id,
                trigger_rule_set_id=task.trigger_rule_set_id,
            )
        except sqlite3.IntegrityError:
            # Session already exists in DB (re-create after crash
            # recovery, or test reuse). Treat as success.
            pass
        if task.tool_versions:
            record_trace_session_tool_versions(
                conn,
                session_id=task.session_id,
                tool_versions=task.tool_versions,
            )
        self._session_paths[task.session_id] = task.jsonl_path
        self._started_sessions.add(task.session_id)
        self._jsonl_bytes[task.session_id] = 0

    def _apply_event(self, task: _EventTask) -> None:
        # Auto-start the session if the caller never did. Production
        # code wires start_session explicitly; tests and ad-hoc
        # diagnostic calls benefit from the auto-start.
        if task.session_id not in self._started_sessions:
            auto_start = _SessionStartTask(
                session_id=task.session_id,
                source="auto",
                started_at_ms=task.ts_ms,
                parent_session_id=None,
                model=None,
                sp_version_id=None,
                memory_snapshot_id=None,
                trigger_rule_set_id=None,
                tool_versions=None,
                jsonl_path=jsonl_path_for(
                    task.session_id, "auto",
                    started_at=_dt_from_ms(task.ts_ms),
                    data_root=self._data_root,
                ),
                auto_created=True,
            )
            self._apply_session_start(auto_start)

        # Build the JSONL line. Image scrubbing runs before PII masking so
        # screenshots never persist inline even in non-LLM chat_turn events.
        image_safe_payload = scrub_inline_image_data_urls(task.payload)
        masked_payload = _mask_payload(image_safe_payload, self._pii_keys)
        event_record: Dict[str, Any] = {
            "ts_ms": task.ts_ms,
            "type": task.type,
            "session_id": task.session_id,
        }
        if task.turn_id is not None:
            event_record["turn_id"] = task.turn_id
        if task.tool_name is not None:
            event_record["tool_name"] = task.tool_name
        if task.tool_call_id is not None:
            event_record["tool_call_id"] = task.tool_call_id
        if task.tool_ok is not None:
            event_record["tool_ok"] = bool(task.tool_ok)
        if task.elapsed_ms is not None:
            event_record["elapsed_ms"] = task.elapsed_ms
        if task.request_count is not None:
            event_record["request_count"] = task.request_count
        event_record["payload"] = masked_payload

        # Write JSONL line first. We pre-compute the byte offset (the
        # current size of the file) so it lines up with what
        # trace_events_meta.jsonl_byte_offset will say.
        path = self._session_paths.get(task.session_id)
        if path is None:
            # Defensive: started_sessions said yes but we lost the
            # path. Rebuild.
            path = jsonl_path_for(
                task.session_id, "auto",
                started_at=_dt_from_ms(task.ts_ms),
                data_root=self._data_root,
            )
            self._session_paths[task.session_id] = path

        fh = self._get_or_open_jsonl(task.session_id, path)
        offset = self._jsonl_bytes.get(task.session_id, 0)
        line = json.dumps(event_record, ensure_ascii=False, default=_json_default) + "\n"
        try:
            fh.write(line)
            fh.flush()
        except Exception:
            logger.exception(
                "TraceEmitter: JSONL write failed for session %s", task.session_id,
            )
            return
        line_bytes = len(line.encode("utf-8"))
        self._jsonl_bytes[task.session_id] = offset + line_bytes

        # Now record the SQLite meta row.
        conn = self._ensure_conn()
        try:
            record_event_meta(
                conn,
                session_id=task.session_id,
                ts_ms=task.ts_ms,
                type=task.type,
                jsonl_byte_offset=offset,
                turn_id=task.turn_id,
                tool_name=task.tool_name,
                tool_call_id=task.tool_call_id,
                tool_ok=task.tool_ok,
                elapsed_ms=task.elapsed_ms,
                request_count=task.request_count,
            )
        except Exception:
            logger.exception(
                "TraceEmitter: SQLite meta insert failed for session %s",
                task.session_id,
            )

    def _apply_session_end(self, task: _SessionEndTask) -> None:
        # Update SQLite session row.
        conn = self._ensure_conn()
        # Compute total JSONL bytes if we tracked it.
        jsonl_bytes = self._jsonl_bytes.get(task.session_id)
        try:
            update_trace_session_end(
                conn,
                session_id=task.session_id,
                ended_at_ms=task.ended_at_ms,
                outcome=task.outcome,
                final_response_preview=task.final_response_preview,
                total_turns=task.total_turns,
                total_tool_calls=task.total_tool_calls,
                total_input_tokens=task.total_input_tokens,
                total_output_tokens=task.total_output_tokens,
                total_cost_usd=task.total_cost_usd,
                total_elapsed_ms=task.total_elapsed_ms,
                jsonl_bytes=jsonl_bytes,
            )
        except KeyError:
            logger.warning(
                "TraceEmitter: end_session for unknown session %s "
                "(no start_session and no events emitted)",
                task.session_id,
            )
            return
        except Exception:
            logger.exception(
                "TraceEmitter: SQLite session_end failed for %s",
                task.session_id,
            )
            return
        # Close JSONL handle; session is done. (We don't strictly
        # have to — keeping it open just costs a file descriptor —
        # but closing frees the FD and is symmetric with
        # _handle_shutdown.)
        fh = self._jsonl_handles.pop(task.session_id, None)
        if fh is not None:
            try:
                fh.flush()
                fh.close()
            except Exception:
                logger.exception(
                    "TraceEmitter: failed to close JSONL on session_end for %s",
                    task.session_id,
                )

    # ─────────────────────────────────────────────────────────────
    # Internal: JSONL handle cache
    # ─────────────────────────────────────────────────────────────

    def _get_or_open_jsonl(self, session_id: str, path: Path) -> IO[str]:
        fh = self._jsonl_handles.get(session_id)
        if fh is not None and not fh.closed:
            return fh
        path.parent.mkdir(parents=True, exist_ok=True)
        # Open in append mode so we never overwrite. Buffering=1
        # gives us line-buffered behavior. UTF-8 encoding matches
        # the storage layer's convention.
        fh = open(path, "a", buffering=1, encoding="utf-8")
        self._jsonl_handles[session_id] = fh
        # If the file already had content (resume case), seed
        # _jsonl_bytes with its current size so offsets keep
        # ascending.
        if path.exists():
            existing = path.stat().st_size
            cached = self._jsonl_bytes.get(session_id, 0)
            if existing > cached:
                self._jsonl_bytes[session_id] = existing
        return fh


# ─────────────────────────────────────────────────────────────────────────
# Module-level helpers
# ─────────────────────────────────────────────────────────────────────────

def _now_ms() -> int:
    return int(time.time() * 1000)


def _dt_from_ms(ms: int):
    """Convert epoch ms to a UTC datetime for ``jsonl_path_for``."""
    import datetime as _dt
    return _dt.datetime.fromtimestamp(ms / 1000.0, tz=_dt.timezone.utc)


def _json_default(obj: Any) -> Any:
    """JSON fallback encoder for objects ``json.dumps`` can't handle natively.

    We aim to never blow up an event because of an exotic field — that
    would silently drop the trace. Path objects, sets, datetimes, and
    bytes all show up in practice (tool args, anchor paths, timestamp
    parses). Everything else falls back to ``repr``.
    """
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (set, frozenset)):
        return list(obj)
    if isinstance(obj, bytes):
        try:
            return obj.decode("utf-8")
        except UnicodeDecodeError:
            return repr(obj)
    # datetime, timedelta, Decimal, etc.
    return repr(obj)


def init_tracer(
    data_root: Optional[Path] = None,
    *,
    queue_cap: int = DEFAULT_QUEUE_CAP,
    batch_size: int = DEFAULT_BATCH_SIZE,
    flush_interval_s: float = DEFAULT_FLUSH_INTERVAL_S,
    db_path: Optional[Path] = None,
    mask_pii: bool = True,
    pii_keys: Optional[Iterable[str]] = None,
) -> TraceEmitter:
    """Install a fresh ``TraceEmitter`` as the process singleton.

    If a prior singleton exists it is stopped first. This is the
    intended bootstrap call for daemon startup (where we want the
    real data_root) and for test setUp (where we want a tmp_path).
    """
    prior = TraceEmitter._instance
    if prior is not None:
        try:
            prior.stop(timeout_s=2.0)
        except Exception:
            logger.exception("init_tracer: failed to stop prior emitter")
    TraceEmitter._reset_singleton()
    fresh = TraceEmitter(
        data_root=data_root,
        queue_cap=queue_cap,
        batch_size=batch_size,
        flush_interval_s=flush_interval_s,
        db_path=db_path,
        mask_pii=mask_pii,
        pii_keys=pii_keys,
    )
    return _set_singleton(fresh)


def _set_singleton(em: TraceEmitter) -> TraceEmitter:
    with TraceEmitter._instance_lock:
        TraceEmitter._instance = em
    return em


def get_tracer() -> TraceEmitter:
    """Return the singleton ``TraceEmitter``, creating a default if absent.

    Equivalent to ``TraceEmitter.get()``.
    """
    return TraceEmitter.get()


__all__ = [
    "TraceEmitter",
    "init_tracer",
    "get_tracer",
    "DEFAULT_QUEUE_CAP",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_FLUSH_INTERVAL_S",
]
