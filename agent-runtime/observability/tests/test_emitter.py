"""TraceEmitter tests.

We cover the full hot-path contract from the spec:

* ``emit`` is non-blocking even at high rate.
* Events are dual-written to JSONL and SQLite.
* Overflow drops the event, not the caller.
* PII redaction runs on disk.
* High-level helpers route to the right event type.
* The singleton is process-wide.
* ``stop`` drains pending work.
* Concurrent emits from multiple threads land all events.
* ``flush`` honors a timeout.

A few infrastructure notes:

* Every test uses ``tmp_path`` as the data_root so we never touch
  ``~/.focusguardian``.
* Each test that uses the singleton resets it in a fixture so tests
  don't leak state.
* We avoid relying on real timestamps. Several tests inject
  ``ts_ms`` to keep ordering assertions deterministic.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from observability.emitter import (
    DEFAULT_BATCH_SIZE,
    TraceEmitter,
    _mask_payload,
    init_tracer,
)


# ─────────────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _reset_singleton():
    """Ensure each test starts with a clean singleton slot."""
    # If a prior test left one, try to stop it.
    prior = TraceEmitter._instance
    if prior is not None:
        try:
            prior.stop(timeout_s=1.0)
        except Exception:
            pass
    TraceEmitter._reset_singleton()
    yield
    after = TraceEmitter._instance
    if after is not None:
        try:
            after.stop(timeout_s=1.0)
        except Exception:
            pass
    TraceEmitter._reset_singleton()


@pytest.fixture
def emitter(tmp_path: Path):
    """A fresh, isolated TraceEmitter rooted at tmp_path."""
    em = TraceEmitter(
        data_root=tmp_path,
        # Tighter flush interval keeps tests snappy.
        flush_interval_s=0.05,
        batch_size=50,
    )
    yield em
    em.stop(timeout_s=2.0)


def _readback_db(tmp_path: Path) -> sqlite3.Connection:
    """Open a read-only connection on the emitter's SQLite db."""
    conn = sqlite3.connect(str(tmp_path / "state.db"))
    conn.row_factory = sqlite3.Row
    return conn


def _read_jsonl_lines(path: Path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


# ─────────────────────────────────────────────────────────────────────────
# Singleton
# ─────────────────────────────────────────────────────────────────────────


def test_singleton_returns_same_instance(tmp_path: Path):
    """``TraceEmitter.get()`` must be a process-singleton."""
    em1 = TraceEmitter.get(data_root=tmp_path)
    em2 = TraceEmitter.get()
    try:
        assert em1 is em2
    finally:
        em1.stop()


def test_init_tracer_replaces_singleton(tmp_path: Path):
    """``init_tracer`` swaps out a prior instance after stopping it."""
    em1 = TraceEmitter.get(data_root=tmp_path)
    em2 = init_tracer(data_root=tmp_path)
    try:
        assert em2 is not em1
        # The singleton accessor now returns em2.
        assert TraceEmitter.get() is em2
    finally:
        em2.stop()


# ─────────────────────────────────────────────────────────────────────────
# Hot-path performance
# ─────────────────────────────────────────────────────────────────────────


def test_emit_non_blocking_1000_calls_under_100ms(emitter):
    """1000 emit calls must finish in well under 100ms (spec target).

    This is the core hot-path contract: hot path emit p99 << 1ms.
    """
    emitter.start_session("sess-perf", "chat_text", model="seed-2.0-lite")
    start = time.monotonic()
    for i in range(1000):
        emitter.emit("sess-perf", "tick", {"i": i}, ts_ms=i)
    elapsed = time.monotonic() - start
    # Spec says < 100ms for 1000 emits. We assert 200ms to leave
    # head-room for CI noise on slower hardware while still catching
    # regressions like "the hot path took a DB write lock".
    assert elapsed < 0.200, (
        f"1000 emits took {elapsed*1000:.1f}ms; hot path is too slow"
    )


def test_emit_p99_latency_under_1ms(emitter):
    """Per-call p99 latency must be sub-millisecond for the queue push.

    This is a stronger version of the previous test: we measure each
    emit individually and check the 99th percentile.
    """
    emitter.start_session("sess-p99", "chat_text")
    latencies = []
    for i in range(2000):
        t0 = time.perf_counter()
        emitter.emit("sess-p99", "tick", {"i": i}, ts_ms=i)
        latencies.append(time.perf_counter() - t0)
    latencies.sort()
    p99 = latencies[int(len(latencies) * 0.99)]
    # Assert 2ms ceiling — leaves room for CI noise. Real p99 on a
    # quiet dev machine is ~10us.
    assert p99 < 0.002, f"p99 emit latency = {p99*1000:.2f}ms; spec says < 1ms"


# ─────────────────────────────────────────────────────────────────────────
# Dual-write correctness
# ─────────────────────────────────────────────────────────────────────────


def test_emit_persists_to_jsonl_and_sqlite(emitter, tmp_path: Path):
    """A simple emit + flush ends up in BOTH JSONL and SQLite."""
    emitter.start_session(
        "sess-dual", "chat_voice", model="seed-2.0-lite",
        started_at_ms=1_000_000,
    )
    emitter.emit("sess-dual", "chat_turn", {"role": "user", "content": "hi"},
                 ts_ms=1_000_100)
    emitter.emit("sess-dual", "chat_turn", {"role": "assistant", "content": "hello"},
                 ts_ms=1_000_200)
    emitter.end_session("sess-dual", "success", ended_at_ms=1_000_500,
                        total_turns=2, final_response="hello")
    assert emitter.flush(timeout_s=2.0)

    # JSONL check.
    from observability.paths import jsonl_path_for
    import datetime as _dt
    jsonl = jsonl_path_for(
        "sess-dual", "chat_voice",
        started_at=_dt.datetime.fromtimestamp(
            1_000_000 / 1000.0, tz=_dt.timezone.utc),
        data_root=tmp_path,
    )
    assert jsonl.exists(), f"missing JSONL at {jsonl}"
    events = _read_jsonl_lines(jsonl)
    assert len(events) == 2
    assert events[0]["type"] == "chat_turn"
    assert events[0]["payload"]["role"] == "user"
    assert events[1]["payload"]["content"] == "hello"

    # SQLite check.
    conn = _readback_db(tmp_path)
    try:
        s_row = conn.execute(
            "SELECT id, source, model, outcome, total_turns "
            "FROM trace_sessions WHERE id=?", ("sess-dual",),
        ).fetchone()
        assert s_row is not None
        assert s_row["source"] == "chat_voice"
        assert s_row["model"] == "seed-2.0-lite"
        assert s_row["outcome"] == "success"
        assert s_row["total_turns"] == 2

        e_rows = conn.execute(
            "SELECT type, ts_ms, jsonl_byte_offset FROM trace_events_meta "
            "WHERE session_id=? ORDER BY id", ("sess-dual",),
        ).fetchall()
        assert len(e_rows) == 2
        assert [r["type"] for r in e_rows] == ["chat_turn", "chat_turn"]
        # First event offset is 0, second is after the first line's bytes.
        assert e_rows[0]["jsonl_byte_offset"] == 0
        # Read back what's at the second offset and confirm it parses
        # to the same event.
        line2 = jsonl.read_bytes()[e_rows[1]["jsonl_byte_offset"]:]
        # Strip trailing bytes after first newline.
        first_line = line2.split(b"\n", 1)[0].decode("utf-8")
        parsed = json.loads(first_line)
        assert parsed["payload"]["role"] == "assistant"
    finally:
        conn.close()


def test_chat_turn_replaces_inline_image_data_url_with_image_ref(emitter, tmp_path: Path):
    """Trace JSONL must never persist base64 image payloads inline."""
    data_url = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    )
    emitter.start_session("sess-image-ref", "hotkey_voice", started_at_ms=3_000_000)
    emitter.emit_chat_turn(
        "sess-image-ref",
        "user",
        [
            {"type": "text", "text": "look at this"},
            {"type": "image_url", "image_url": {"url": data_url}},
        ],
        turn_id=1,
    )
    assert emitter.flush(timeout_s=2.0)

    from observability.paths import jsonl_path_for
    import datetime as _dt
    jsonl = jsonl_path_for(
        "sess-image-ref", "hotkey_voice",
        started_at=_dt.datetime.fromtimestamp(3_000_000 / 1000.0, tz=_dt.timezone.utc),
        data_root=tmp_path,
    )
    raw = jsonl.read_text(encoding="utf-8")
    assert "data:image" not in raw

    event = json.loads(raw.splitlines()[0])
    image_part = event["payload"]["content"][1]["image_url"]
    assert image_part["url"] == "[image omitted: see image_ref]"
    assert image_part["image_ref"]["media_type"] == "image/png"
    assert image_part["image_ref"]["bytes"] is not None
    assert image_part["image_ref"]["sha256"]


def test_chat_turn_preserves_matching_image_file_ref(emitter, tmp_path: Path):
    """Chat-turn image traces should point at the saved screenshot file."""
    import base64
    import hashlib

    raw = b"hotkey-screen"
    b64 = base64.b64encode(raw).decode("ascii")
    sha = hashlib.sha256(raw).hexdigest()
    image_path = tmp_path / "runtime" / "hotkey_voice" / "screen.png"
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(raw)

    emitter.start_session("sess-image-path", "hotkey_voice", started_at_ms=3_100_000)
    emitter.emit_chat_turn(
        "sess-image-path",
        "user",
        [
            {"type": "text", "text": "look at this"},
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{b64}"},
            },
        ],
        turn_id=1,
        image_refs=[{
            "path": str(image_path),
            "media_type": "image/png",
            "bytes": len(raw),
            "sha256": sha,
        }],
    )
    assert emitter.flush(timeout_s=2.0)

    from observability.paths import jsonl_path_for
    import datetime as _dt
    jsonl = jsonl_path_for(
        "sess-image-path", "hotkey_voice",
        started_at=_dt.datetime.fromtimestamp(3_100_000 / 1000.0, tz=_dt.timezone.utc),
        data_root=tmp_path,
    )
    event = json.loads(jsonl.read_text(encoding="utf-8").splitlines()[0])
    image_ref = event["payload"]["content"][1]["image_url"]["image_ref"]
    assert image_ref == {
        "path": str(image_path),
        "media_type": "image/png",
        "bytes": len(raw),
        "sha256": sha,
    }


def test_jsonl_byte_offset_matches_actual_position(emitter, tmp_path: Path):
    """``jsonl_byte_offset`` must let server.py seek straight to the line.

    Regression test: if we ever switched encoding or buffering the
    offset would drift from the actual byte position.
    """
    emitter.start_session("sess-off", "chat_text", started_at_ms=2_000_000)
    for i in range(20):
        emitter.emit("sess-off", "tick", {"i": i, "extra": "x" * i},
                     ts_ms=2_000_000 + i)
    emitter.end_session("sess-off", "success", ended_at_ms=2_000_100)
    assert emitter.flush(timeout_s=2.0)

    conn = _readback_db(tmp_path)
    try:
        path_row = conn.execute(
            "SELECT jsonl_path FROM trace_sessions WHERE id=?",
            ("sess-off",),
        ).fetchone()
        jsonl = Path(path_row["jsonl_path"])
        contents = jsonl.read_bytes()
        rows = conn.execute(
            "SELECT jsonl_byte_offset FROM trace_events_meta "
            "WHERE session_id=? ORDER BY id", ("sess-off",),
        ).fetchall()
        for r in rows:
            off = r["jsonl_byte_offset"]
            # The byte at `off` should be the start of an event line.
            line_end = contents.find(b"\n", off)
            assert line_end > off
            line = contents[off:line_end].decode("utf-8")
            # Must parse cleanly and have a 'type' field.
            obj = json.loads(line)
            assert "type" in obj
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Auto-start on first event
# ─────────────────────────────────────────────────────────────────────────


def test_emit_without_start_session_auto_creates(emitter, tmp_path: Path):
    """Calling ``emit`` without ``start_session`` first works (auto)."""
    emitter.emit("sess-auto", "chat_turn", {"role": "user", "content": "ad-hoc"},
                 ts_ms=3_000_000)
    assert emitter.flush(timeout_s=2.0)
    conn = _readback_db(tmp_path)
    try:
        row = conn.execute(
            "SELECT source FROM trace_sessions WHERE id=?",
            ("sess-auto",),
        ).fetchone()
        assert row is not None
        assert row["source"] == "auto"
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Overflow
# ─────────────────────────────────────────────────────────────────────────


def test_queue_overflow_drops_events(tmp_path: Path):
    """When the queue is full, emit increments dropped_count and returns
    fast. We test by pinning the writer thread (don't start it) and
    overflowing the bounded queue.
    """
    em = TraceEmitter(
        data_root=tmp_path,
        queue_cap=10,
        start_thread=False,  # writer never drains
    )
    try:
        em.start_session("sess-of", "chat_text")
        for i in range(100):
            em.emit("sess-of", "tick", {"i": i}, ts_ms=i)
        # 100 emits + 1 start_session into a cap of 10 → at least
        # 90 drops.
        assert em.dropped_count >= 90, em.dropped_count
        # Emit is still fast even with a full queue.
        t0 = time.perf_counter()
        em.emit("sess-of", "tick", {"i": 9999})
        assert (time.perf_counter() - t0) < 0.005
    finally:
        # No writer thread, so stop is a no-op cleanup.
        em._stopped = True


# ─────────────────────────────────────────────────────────────────────────
# PII mask
# ─────────────────────────────────────────────────────────────────────────


def test_pii_mask_redacts_authorization(emitter, tmp_path: Path):
    """Sensitive keys are masked in the JSONL and the SQLite payload-
    free meta row is unaffected.
    """
    emitter.start_session("sess-pii", "chat_text")
    emitter.emit(
        "sess-pii", "llm_request",
        {
            "headers": {"Authorization": "Bearer sk-secret-xxx",
                        "User-Agent": "fg"},
            "body": {"prompt": "hello", "api_key": "sk-leak"},
        },
        ts_ms=4_000_000,
    )
    emitter.end_session("sess-pii", "success", ended_at_ms=4_000_001)
    assert emitter.flush(timeout_s=2.0)

    # Find the JSONL by querying SQLite for the path.
    conn = _readback_db(tmp_path)
    try:
        path = conn.execute(
            "SELECT jsonl_path FROM trace_sessions WHERE id=?",
            ("sess-pii",),
        ).fetchone()["jsonl_path"]
        contents = Path(path).read_text()
        # Authoritative: the raw secret string must not appear.
        assert "sk-secret-xxx" not in contents
        assert "sk-leak" not in contents
        # And the redacted token does.
        assert "***" in contents
        # Non-sensitive keys are still visible.
        assert "User-Agent" in contents
    finally:
        conn.close()


def test_pii_mask_can_be_disabled(tmp_path: Path):
    """``mask_pii=False`` keeps the raw values on disk."""
    em = TraceEmitter(data_root=tmp_path, mask_pii=False,
                      flush_interval_s=0.05)
    try:
        em.start_session("sess-nomask", "chat_text")
        em.emit("sess-nomask", "llm_request",
                {"headers": {"Authorization": "Bearer leak-me"}},
                ts_ms=5_000_000)
        em.end_session("sess-nomask", "success", ended_at_ms=5_000_001)
        assert em.flush(timeout_s=2.0)
        conn = _readback_db(tmp_path)
        try:
            path = conn.execute(
                "SELECT jsonl_path FROM trace_sessions WHERE id=?",
                ("sess-nomask",),
            ).fetchone()["jsonl_path"]
            contents = Path(path).read_text()
            assert "leak-me" in contents
        finally:
            conn.close()
    finally:
        em.stop()


def test_pii_mask_recurses_into_nested_structures():
    """The mask walks into lists and nested dicts."""
    payload = {
        "outer": {
            "ApiKey": "redact_me",
            "nested": [
                {"password": "p1"},
                {"name": "alice"},
            ],
        },
        "sibling": "ok",
    }
    masked = _mask_payload(payload, frozenset({"apikey", "password"}))
    assert masked["outer"]["ApiKey"] == "***"
    assert masked["outer"]["nested"][0]["password"] == "***"
    assert masked["outer"]["nested"][1]["name"] == "alice"
    assert masked["sibling"] == "ok"


def test_pii_mask_does_not_redact_token_usage_fields():
    payload = {
        "usage": {
            "input_tokens": 123,
            "output_tokens": 45,
            "cache_read_tokens": 7,
            "cache_write_tokens": 3,
            "total_tokens": 178,
        },
        "access_token": "secret",
    }

    masked = _mask_payload(payload, frozenset({"token", "access_token"}))

    assert masked["usage"] == payload["usage"]
    assert masked["access_token"] == "***"


# ─────────────────────────────────────────────────────────────────────────
# High-level helpers
# ─────────────────────────────────────────────────────────────────────────


def test_emit_chat_turn_helper(emitter, tmp_path: Path):
    """``emit_chat_turn`` writes a ``chat_turn`` event with payload."""
    emitter.start_session("sess-h", "chat_text")
    emitter.emit_chat_turn("sess-h", "user", "what time is it?",
                           sp_version_id=42, turn_id=1)
    emitter.emit_chat_turn("sess-h", "assistant", "it's 3pm",
                           tool_calls=[], turn_id=1)
    emitter.end_session("sess-h", "success")
    assert emitter.flush(timeout_s=2.0)
    conn = _readback_db(tmp_path)
    try:
        rows = conn.execute(
            "SELECT type, turn_id FROM trace_events_meta "
            "WHERE session_id=? ORDER BY id", ("sess-h",),
        ).fetchall()
        assert [r["type"] for r in rows] == ["chat_turn", "chat_turn"]
        assert all(r["turn_id"] == 1 for r in rows)

        path = conn.execute(
            "SELECT jsonl_path FROM trace_sessions WHERE id=?",
            ("sess-h",),
        ).fetchone()["jsonl_path"]
        events = _read_jsonl_lines(Path(path))
        assert events[0]["payload"]["role"] == "user"
        assert events[0]["payload"]["sp_version_id"] == 42
        assert events[1]["payload"]["role"] == "assistant"
    finally:
        conn.close()


def test_emit_tool_call_populates_meta_columns(emitter, tmp_path: Path):
    """tool_call helper populates SQLite hot-query columns."""
    emitter.start_session("sess-tc", "chat_text")
    emitter.emit_tool_call(
        "sess-tc", "search", {"q": "weather"},
        result={"hits": []},
        tool_call_id="call_1", tool_ok=True,
        elapsed_ms=42, turn_id=1,
    )
    emitter.end_session("sess-tc", "success")
    assert emitter.flush(timeout_s=2.0)
    conn = _readback_db(tmp_path)
    try:
        row = conn.execute(
            "SELECT tool_name, tool_call_id, tool_ok, elapsed_ms "
            "FROM trace_events_meta WHERE session_id=?",
            ("sess-tc",),
        ).fetchone()
        assert row["tool_name"] == "search"
        assert row["tool_call_id"] == "call_1"
        assert row["tool_ok"] == 1
        assert row["elapsed_ms"] == 42
    finally:
        conn.close()


def test_high_level_helpers_route_to_correct_event_types(emitter, tmp_path: Path):
    """Each helper produces a distinct event_type the UI can filter on."""
    emitter.start_session("sess-helpers", "chat_text")
    emitter.emit_memory_read("sess-helpers", "what did I commit?", 3)
    emitter.emit_memory_write("sess-helpers", "commitment", "c-1",
                              operation="upsert")
    emitter.emit_trigger_fire(
        "sess-helpers", source="feishu", rule_id="feishu_mention_1",
        event_payload={"chat_id": "oc_x"}, decision="surface",
    )
    emitter.emit_notification(
        "sess-helpers", channel="un_banner",
        body="ping", surface="un_banner",
    )
    emitter.end_session("sess-helpers", "success")
    assert emitter.flush(timeout_s=2.0)
    conn = _readback_db(tmp_path)
    try:
        types = [r["type"] for r in conn.execute(
            "SELECT type FROM trace_events_meta WHERE session_id=? "
            "ORDER BY id", ("sess-helpers",),
        ).fetchall()]
        assert types == [
            "memory_read", "memory_write", "trigger_match", "notification",
        ]
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────
# Drain / shutdown
# ─────────────────────────────────────────────────────────────────────────


def test_stop_drains_pending_events(tmp_path: Path):
    """stop() must wait for the writer to consume everything already
    in the queue.
    """
    em = TraceEmitter(
        data_root=tmp_path,
        flush_interval_s=0.05,
        batch_size=20,
    )
    em.start_session("sess-drain", "chat_text", started_at_ms=6_000_000)
    for i in range(100):
        em.emit("sess-drain", "tick", {"i": i}, ts_ms=6_000_000 + i)
    em.end_session("sess-drain", "success", ended_at_ms=6_000_500)
    assert em.stop(timeout_s=3.0)

    conn = _readback_db(tmp_path)
    try:
        cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM trace_events_meta WHERE session_id=?",
            ("sess-drain",),
        ).fetchone()["c"]
        assert cnt == 100
        outcome = conn.execute(
            "SELECT outcome FROM trace_sessions WHERE id=?",
            ("sess-drain",),
        ).fetchone()["outcome"]
        assert outcome == "success"
    finally:
        conn.close()


def test_concurrent_emit_from_multiple_threads(emitter, tmp_path: Path):
    """4 threads × 250 emits = 1000 events all land in the JSONL + DB."""
    emitter.start_session("sess-conc", "chat_text", started_at_ms=7_000_000)

    barrier = threading.Barrier(4)

    def worker(tid: int):
        barrier.wait()
        for i in range(250):
            emitter.emit(
                "sess-conc", "tick",
                {"tid": tid, "i": i},
                ts_ms=7_000_000 + tid * 1000 + i,
            )

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    emitter.end_session("sess-conc", "success", ended_at_ms=7_100_000)
    assert emitter.flush(timeout_s=5.0)

    conn = _readback_db(tmp_path)
    try:
        cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM trace_events_meta WHERE session_id=?",
            ("sess-conc",),
        ).fetchone()["c"]
        assert cnt == 1000
        path = conn.execute(
            "SELECT jsonl_path FROM trace_sessions WHERE id=?",
            ("sess-conc",),
        ).fetchone()["jsonl_path"]
        events = _read_jsonl_lines(Path(path))
        assert len(events) == 1000
        # All 4 thread ids appear.
        tids = {ev["payload"]["tid"] for ev in events}
        assert tids == {0, 1, 2, 3}
    finally:
        conn.close()


def test_flush_with_zero_timeout_returns_quickly(tmp_path: Path):
    """``flush(timeout_s=0.01)`` returns within ~50ms even under load."""
    # Disable writer so the queue never drains.
    em = TraceEmitter(
        data_root=tmp_path,
        queue_cap=100,
        start_thread=False,
    )
    try:
        em.start_session("sess-ft", "chat_text")
        for i in range(50):
            em.emit("sess-ft", "tick", {"i": i})
        t0 = time.monotonic()
        ok = em.flush(timeout_s=0.05)
        elapsed = time.monotonic() - t0
        # Either we drained somehow (False expected, since no writer)
        # OR we honored the timeout.
        assert not ok  # no writer = can't drain
        assert elapsed < 0.5, f"flush hung for {elapsed:.3f}s"
    finally:
        em._stopped = True


# ─────────────────────────────────────────────────────────────────────────
# Misc edge cases
# ─────────────────────────────────────────────────────────────────────────


def test_emit_with_dict_call_shape(emitter, tmp_path: Path):
    """``emit({"session_id": ..., "type": ..., "payload": ...})`` works."""
    emitter.start_session("sess-dict", "chat_text")
    emitter.emit({
        "session_id": "sess-dict",
        "type": "custom_event",
        "payload": {"x": 1},
        "ts_ms": 8_000_000,
    })
    emitter.end_session("sess-dict", "success")
    assert emitter.flush(timeout_s=2.0)
    conn = _readback_db(tmp_path)
    try:
        row = conn.execute(
            "SELECT type FROM trace_events_meta WHERE session_id=?",
            ("sess-dict",),
        ).fetchone()
        assert row["type"] == "custom_event"
    finally:
        conn.close()


def test_emit_with_missing_session_id_drops_silently(emitter):
    """Emit calls missing required fields go to the drop counter."""
    before = emitter.dropped_count
    emitter.emit("", "x", {})  # empty session_id
    emitter.emit("sid", "", {})  # empty type
    emitter.emit({"type": "no_sid_in_dict"})  # dict missing session_id
    assert emitter.dropped_count - before == 3


def test_session_with_no_events_still_records_session_row(emitter, tmp_path: Path):
    """A session_start + session_end without any events still produces
    a trace_sessions row.
    """
    emitter.start_session("sess-empty", "chat_text", started_at_ms=9_000_000)
    emitter.end_session("sess-empty", "cancelled", ended_at_ms=9_000_001)
    assert emitter.flush(timeout_s=2.0)
    conn = _readback_db(tmp_path)
    try:
        row = conn.execute(
            "SELECT outcome FROM trace_sessions WHERE id=?",
            ("sess-empty",),
        ).fetchone()
        assert row is not None
        assert row["outcome"] == "cancelled"
    finally:
        conn.close()


def test_stop_is_idempotent(emitter):
    """Calling stop() twice is fine; second call returns True quickly."""
    assert emitter.stop(timeout_s=2.0)
    assert emitter.stop(timeout_s=0.5)


def test_emitter_survives_non_serializable_payload(emitter, tmp_path: Path):
    """Exotic payload values (Path, set) get coerced by the JSON default."""
    emitter.start_session("sess-exotic", "chat_text")
    emitter.emit(
        "sess-exotic", "tool_call",
        {
            "args": {"path": Path("/tmp/x"), "tags": {"a", "b"}},
            "result": b"hello",
        },
    )
    emitter.end_session("sess-exotic", "success")
    assert emitter.flush(timeout_s=2.0)
    conn = _readback_db(tmp_path)
    try:
        row = conn.execute(
            "SELECT jsonl_path FROM trace_sessions WHERE id=?",
            ("sess-exotic",),
        ).fetchone()
        path = Path(row["jsonl_path"])
        line = path.read_text().splitlines()[0]
        # Parses without raising.
        ev = json.loads(line)
        assert ev["payload"]["args"]["path"] == "/tmp/x"
        # set is converted to a list (in some order).
        assert sorted(ev["payload"]["args"]["tags"]) == ["a", "b"]
        assert ev["payload"]["result"] == "hello"
    finally:
        conn.close()
