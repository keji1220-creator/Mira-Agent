"""Tests for ``gateway.platforms.macapp_stdio`` SessionStore integration.

Covers:
  - ``_ChatSession._resolve_session`` happy path (SessionStore wired)
  - ``_resolve_session`` with ``resume_session_id`` → switch_session
  - ``_resolve_session`` fallback when no SessionStore (degraded test mode)
  - ``_migrate_legacy_chat_files_to_session_store`` reads chat_<sid>.json
    files, registers them in SessionStore, appends messages to SessionDB,
    renames to .json.migrated, is idempotent across re-runs

See ARCHITECTURE.md.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.platforms.macapp_stdio import (
    _ChatSession,
    _migrate_legacy_chat_files_to_session_store,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def real_store(tmp_path):
    """Construct a real SessionStore against a tmp sessions dir."""
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore

    cfg = GatewayConfig()
    return SessionStore(sessions_dir=tmp_path / "sessions", config=cfg)


@pytest.fixture
def fake_chat_session(real_store):
    """Build a _ChatSession-like stub that just has self.adapter._session_store
    set. _resolve_session is the only method we need to test here.
    """
    fake_adapter = SimpleNamespace(_session_store=real_store)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    return sess


@pytest.fixture
def fake_legacy_dir(tmp_path, monkeypatch):
    """Redirect Path.home() so ``~/.focusguardian/sessions/`` becomes
    ``<tmp>/.focusguardian/sessions/``. Returns the sessions dir.
    """
    fake_home = tmp_path / "homedir"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    sessions = fake_home / ".focusguardian" / "sessions"
    sessions.mkdir(parents=True)
    return sessions


# ---------------------------------------------------------------------------
# _resolve_session
# ---------------------------------------------------------------------------

def test_resolve_session_happy_path_creates_macapp_entry(fake_chat_session, real_store):
    """First call for chat_id="default" allocates a Platform.MACAPP_STDIO
    entry in SessionStore. resolved_session_id == entry.session_id.
    """
    from gateway.config import Platform

    entry, sid = fake_chat_session._resolve_session("default", "")
    assert entry is not None
    assert sid == entry.session_id
    assert entry.platform == Platform.MACAPP_STDIO

    # Second call with same chat_id, no resume → same entry (SessionStore
    # returns the existing one for that session_key).
    entry2, sid2 = fake_chat_session._resolve_session("default", "")
    assert sid2 == sid
    assert entry2.session_key == entry.session_key


def test_resolve_session_preserves_macapp_uuid_session_id(fake_chat_session, real_store):
    """mac-app owns its visible chat session UUID.

    The Swift client writes the same UUID to its local appendable JSONL store
    before calling the gateway.  The gateway must persist the daemon JSON under
    that UUID too; otherwise the sidebar sees one local UUID session plus one
    backend timestamp session for the same logical conversation.
    """
    client_session_id = "DCEA2FB3-8CA1-4858-9C07-49E7CFEF4C89"

    entry, sid = fake_chat_session._resolve_session(client_session_id, "")

    assert sid == client_session_id
    assert entry is not None
    assert entry.session_id == client_session_id
    assert entry.session_key.endswith(f":dm:{client_session_id}")
    assert real_store._db.get_session(client_session_id) is not None

    entry2, sid2 = fake_chat_session._resolve_session(client_session_id, "")
    assert sid2 == client_session_id
    assert entry2.session_key == entry.session_key


def test_resolve_session_switches_on_resume_session_id(fake_chat_session, real_store):
    """Passing a different ``resume_session_id`` triggers ``switch_session``
    so the mac-app's session_key is re-keyed to point at the target
    session_id. This is the mechanism for "user continues cron-spawned
    session" — the cron session's session_id is what mac-app passes here.
    """
    from gateway.config import Platform
    from gateway.session import SessionSource

    # Simulate a pre-existing cron session in SessionStore
    cron_src = SessionSource(
        platform=Platform.CRON,
        chat_id="fg.heartbeat",
        user_id="system",
        chat_name="fg.heartbeat",
        chat_type="cron",
    )
    cron_entry = real_store.get_or_create_session(cron_src, force_new=True)
    cron_session_id = cron_entry.session_id

    # First call: mac-app's default session created
    _entry, sid_before = fake_chat_session._resolve_session("default", "")
    assert sid_before != cron_session_id

    # Second call: user taps notification → resume_session_id = cron's id.
    # _resolve_session should switch_session and return cron's id.
    entry_after, sid_after = fake_chat_session._resolve_session(
        "default", resume_session_id=cron_session_id,
    )
    assert sid_after == cron_session_id
    assert entry_after.session_id == cron_session_id
    # session_key is preserved — same mac-app namespace, different transcript
    assert entry_after.session_key.endswith(":dm:default")


def test_resolve_session_no_store_returns_fallback():
    """When the adapter has no SessionStore wired (test harness pre-boot),
    _resolve_session must still return a usable ``(None, session_id)``
    pair so the rest of the chat path can degrade gracefully (empty
    history, no persistence).
    """
    fake_adapter = SimpleNamespace(_session_store=None)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter

    entry, sid = sess._resolve_session("default", "")
    assert entry is None
    assert sid == "default"

    # custom chat_id namespace honored
    _, sid2 = sess._resolve_session("tab2", "")
    assert sid2 == "tab2"


def test_resolve_session_resume_equals_current_is_noop(real_store):
    """Passing the mac-app's own session_id as ``resume_session_id`` is
    a no-op — SessionStore.switch_session short-circuits when target ==
    current. No spurious DB churn.
    """
    fake_adapter = SimpleNamespace(_session_store=real_store)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter

    entry_before, sid_before = sess._resolve_session("default", "")
    # User passes back the same id they just received
    entry_after, sid_after = sess._resolve_session(
        "default", resume_session_id=sid_before,
    )
    assert sid_after == sid_before
    assert entry_after.session_id == entry_before.session_id


def test_resolve_session_resume_unknown_target_still_switches(real_store):
    """SessionStore.switch_session blindly accepts any target_session_id
    (it doesn't validate against SessionDB) — this is by design: ``/resume``
    semantics let the caller name any session_id. _resolve_session
    surfaces that, so requesting an unknown id results in the mac-app's
    session_key now pointing at it. History will be empty for that id;
    the chat runs fresh under that name. Caller (mac-app UI) is
    responsible for only requesting ids it knows about.
    """
    fake_adapter = SimpleNamespace(_session_store=real_store)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter

    _entry_before, _sid_before = sess._resolve_session("default", "")
    unknown_target = "20260101_000000_deadbeef"
    entry_after, sid_after = sess._resolve_session(
        "default", resume_session_id=unknown_target,
    )
    # switch is blindly accepted
    assert sid_after == unknown_target
    assert entry_after.session_id == unknown_target


# ---------------------------------------------------------------------------
# _migrate_legacy_chat_files_to_session_store
# ---------------------------------------------------------------------------

def _write_legacy(dir_path: Path, sid: str, messages: list) -> Path:
    """Write a legacy chat_<sid>.json file."""
    payload = {
        "session_id": sid,
        "session_type": "user_dialog",
        "messages_history": messages,
        "last_active_at": 1700000000000,
    }
    fp = dir_path / f"chat_{sid}.json"
    fp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return fp


def test_migrate_legacy_default_session_to_session_store(real_store, fake_legacy_dir):
    """A chat_default.json with 3 turns migrates to SessionStore with a
    Platform.MACAPP_STDIO entry; messages appended into SessionDB;
    file renamed to .json.migrated.
    """
    from gateway.config import Platform

    legacy = _write_legacy(fake_legacy_dir, "default", [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi there"},
        {"role": "user", "content": "how's the weather"},
    ])
    assert legacy.exists()

    _migrate_legacy_chat_files_to_session_store(real_store)

    # File renamed
    assert not legacy.exists()
    assert (fake_legacy_dir / "chat_default.json.migrated").exists()

    # SessionStore has an entry
    sessions = real_store.list_sessions()
    macapp_entries = [e for e in sessions if e.platform == Platform.MACAPP_STDIO]
    assert len(macapp_entries) == 1
    entry = macapp_entries[0]
    assert entry.origin.chat_id == "default"

    # SessionDB has the 3 messages
    msgs = real_store._db.get_messages_as_conversation(entry.session_id)
    assert len(msgs) == 3
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"] == "hello"
    assert msgs[1]["role"] == "assistant"
    assert msgs[2]["content"] == "how's the weather"


def test_migrate_is_idempotent_on_second_run(real_store, fake_legacy_dir):
    """Running migration twice doesn't double-append messages — the
    .json.migrated rename is the success marker, so the second run
    finds nothing to migrate.
    """
    from gateway.config import Platform

    _write_legacy(fake_legacy_dir, "default", [
        {"role": "user", "content": "ping"},
    ])

    _migrate_legacy_chat_files_to_session_store(real_store)
    _migrate_legacy_chat_files_to_session_store(real_store)  # second run, no-op

    macapp_entries = [e for e in real_store.list_sessions() if e.platform == Platform.MACAPP_STDIO]
    assert len(macapp_entries) == 1
    msgs = real_store._db.get_messages_as_conversation(macapp_entries[0].session_id)
    assert len(msgs) == 1


def test_migrate_handles_missing_session_id_field(real_store, fake_legacy_dir):
    """A malformed chat_<sid>.json with no session_id field falls back to
    recovering it from the filename so the migration still proceeds.
    """
    # Write a file with no session_id field
    payload = {"messages_history": [{"role": "user", "content": "x"}]}
    fp = fake_legacy_dir / "chat_orphan.json"
    fp.write_text(json.dumps(payload), encoding="utf-8")

    _migrate_legacy_chat_files_to_session_store(real_store)

    # Migrated under chat_id="orphan" (filename-derived)
    from gateway.config import Platform
    macapp_entries = [
        e for e in real_store.list_sessions() if e.platform == Platform.MACAPP_STDIO
    ]
    assert len(macapp_entries) == 1
    assert macapp_entries[0].origin.chat_id == "orphan"


def test_migrate_noop_when_no_session_store():
    """Migration is a no-op when no SessionStore is wired — won't crash
    even if legacy files exist (they just stay in place).
    """
    # No legacy_dir setup, no real_store; just make sure the function doesn't
    # raise.
    _migrate_legacy_chat_files_to_session_store(None)


# ---------------------------------------------------------------------------
# _run_chat_blocking — the behavioral core of agent rebinding
# ---------------------------------------------------------------------------

def test_run_chat_blocking_hydrates_and_rebinds_agent(real_store):
    """``_run_chat_blocking`` must:
      (a) hydrate ``agent.messages`` from SessionDB for the resolved session,
      (b) rebind ``agent.session_id`` so the agent's own
          ``_flush_messages_to_session_db`` writes to the right session,
      (c) rebind ``agent._session_db`` to SessionStore's shared DB so cron
          + trigger + chat all write to the same transcript store, and
      (d) set ``agent._session_db_created = True`` so AIAgent doesn't
          double-create the session row (SessionStore already did).

    Together these are the path that makes "user continues cron-spawned
    session" actually carry the cron turn's context into the next chat.
    Untested → silent regressions land conversation messages in the
    wrong session_id.
    """
    from gateway.config import Platform
    from gateway.session import SessionSource

    # Pre-seed an entry + 2 history messages for chat_id="default"
    src = SessionSource(
        platform=Platform.MACAPP_STDIO,
        chat_id="default",
        user_id="user",
        chat_name="FG mac-app chat",
        chat_type="dm",
    )
    entry = real_store.get_or_create_session(src)
    real_store._db.append_message(
        session_id=entry.session_id, role="user", content="hello",
    )
    real_store._db.append_message(
        session_id=entry.session_id, role="assistant", content="hi there",
    )

    # Build mock AIAgent — only the attributes _run_chat_blocking touches
    mock_agent = MagicMock()
    mock_agent.messages = []
    mock_agent.session_id = "wrong_initial_id"
    mock_agent._session_db = None
    mock_agent._session_db_created = False
    mock_agent.run_conversation = MagicMock(
        return_value={"final_response": "world"}
    )

    fake_adapter = SimpleNamespace(_session_store=real_store, agent=mock_agent)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    # emit_event is called for session_updated — stub it to capture
    emitted = []
    sess.emit_event = lambda event_type, **fields: emitted.append((event_type, fields))

    final_text, resolved_sid = sess._run_chat_blocking(
        system_prompt="sys",
        message="next user turn",
        req_id=1,
        chat_id_param="default",
        resume_session_id="",
    )

    # (a) history hydrated
    assert len(mock_agent.messages) == 2
    assert mock_agent.messages[0]["role"] == "user"
    assert mock_agent.messages[0]["content"] == "hello"
    assert mock_agent.messages[1]["role"] == "assistant"
    # (b) session_id rebound
    assert mock_agent.session_id == resolved_sid
    assert resolved_sid == entry.session_id
    # (c) session_db rebound to shared instance
    assert mock_agent._session_db is real_store._db
    # (d) session_db_created flag set
    assert mock_agent._session_db_created is True

    # run_conversation was called with the next user turn AND the hydrated
    # history passed as the conversation_history kwarg. Passing through this
    # kwarg (not just agent.messages =) is required for AIAgent to actually
    # see prior turns — run_conversation builds its working messages list
    # from the kwarg, ignoring self.messages. (See B1 fix.)
    #
    # The voice path also passes skip_review=True to suppress the
    # per-turn self-improvement fork (memory_nudge + skill_nudge). Voice
    # turns are latency- and cost-sensitive; cron / trigger / chat-pane
    # paths keep the default (False).
    mock_agent.run_conversation.assert_called_once_with(
        "next user turn",
        conversation_history=mock_agent.messages,
        skip_review=True,
    )
    # _last_flushed_db_idx is reset to len(history) so the per-turn flush
    # cursor starts correctly after the hydrated prefix (B2 fix). Without
    # this reset, a session_id rotation across turns silently drops new
    # messages from SessionDB.
    assert mock_agent._last_flushed_db_idx == 2
    # return value
    assert final_text == "world"

    # session_updated event was emitted with the resolved id
    session_updated = [e for e in emitted if e[0] == "session_updated"]
    assert len(session_updated) == 1
    assert session_updated[0][1]["session_id"] == resolved_sid
    assert session_updated[0][1]["session_type"] == "user_dialog"


def test_run_chat_blocking_resets_cached_prompt_on_session_rotation(real_store):
    """The long-lived macapp AIAgent must not carry one session's prompt into another."""
    from gateway.config import Platform
    from gateway.session import SessionSource

    src = SessionSource(
        platform=Platform.MACAPP_STDIO,
        chat_id="target",
        user_id="user",
        chat_name="FG mac-app chat",
        chat_type="dm",
    )
    entry = real_store.get_or_create_session(src)
    real_store._db.append_message(
        session_id=entry.session_id,
        role="user",
        content="old target turn",
    )

    mock_agent = MagicMock()
    mock_agent.messages = []
    mock_agent.session_id = "other-session"
    mock_agent._cached_system_prompt = "cached prompt from another session"
    mock_agent._cached_system_prompt_session_id = "other-session"
    mock_agent._session_db = None
    mock_agent._session_db_created = False
    mock_agent._last_flushed_db_idx = 0

    def run_conversation(message, *, conversation_history, skip_review):
        assert mock_agent._cached_system_prompt is None
        assert mock_agent._cached_system_prompt_session_id == entry.session_id
        return {"final_response": "fresh identity path"}

    mock_agent.run_conversation = MagicMock(side_effect=run_conversation)

    fake_adapter = SimpleNamespace(_session_store=real_store, agent=mock_agent)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    sess.emit_event = lambda event_type, **fields: None

    final_text, resolved_sid = sess._run_chat_blocking(
        system_prompt="",
        message="continue target",
        req_id=1,
        chat_id_param="target",
        resume_session_id="",
    )

    assert resolved_sid == entry.session_id
    assert final_text == "fresh identity path"


def test_run_chat_blocking_applies_turn_system_prompt_as_ephemeral(real_store):
    """Swift's ``system_prompt_extra`` must reach the model for this turn only."""

    mock_agent = MagicMock()
    mock_agent.messages = []
    mock_agent.session_id = None
    mock_agent.model = "test-model"
    mock_agent.base_url = "https://example.invalid/v1"
    mock_agent.ephemeral_system_prompt = "existing transient guard"
    mock_agent._session_db = None
    mock_agent._session_db_created = False
    mock_agent._last_flushed_db_idx = 0

    def run_conversation(message, *, conversation_history, skip_review):
        assert "existing transient guard" in mock_agent.ephemeral_system_prompt
        assert "turn-only Mira instruction" in mock_agent.ephemeral_system_prompt
        return {"final_response": "used transient instruction"}

    mock_agent.run_conversation = MagicMock(side_effect=run_conversation)

    fake_adapter = SimpleNamespace(_session_store=real_store, agent=mock_agent)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    sess.emit_event = lambda event_type, **fields: None

    final_text, _resolved_sid = sess._run_chat_blocking(
        system_prompt="turn-only Mira instruction",
        message="hello",
        req_id=1,
        chat_id_param="default",
        resume_session_id="",
    )

    assert final_text == "used transient instruction"
    assert mock_agent.ephemeral_system_prompt == "existing transient guard"


def test_run_chat_blocking_persists_failed_turn_and_emits_update(real_store):
    """Provider exceptions should still leave a visible session row.

    The mac app recent-conversation list refreshes from ``session_updated``.
    If quota/auth errors happen before AIAgent flushes messages, the user sees
    an error in the open chat but the session never appears in the sidebar
    after restart. Persisting the failed turn closes that gap.
    """
    mock_agent = MagicMock()
    mock_agent.messages = []
    mock_agent.session_id = None
    mock_agent._session_db = None
    mock_agent._session_db_created = False
    mock_agent._last_flushed_db_idx = 0
    mock_agent.run_conversation = MagicMock(
        side_effect=RuntimeError("429 quota exhausted for key sk-secret")
    )

    fake_adapter = SimpleNamespace(_session_store=real_store, agent=mock_agent)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    emitted = []
    sess.emit_event = lambda event_type, **fields: emitted.append((event_type, fields))

    with pytest.raises(RuntimeError):
        sess._run_chat_blocking(
            system_prompt="sys",
            message="will this show up?",
            req_id=1,
            chat_id_param="default",
            resume_session_id="",
        )

    session_updated = [e for e in emitted if e[0] == "session_updated"]
    assert len(session_updated) == 1
    resolved_sid = session_updated[0][1]["session_id"]
    messages = real_store._db.get_messages_as_conversation(resolved_sid)
    assert messages[0]["role"] == "user"
    assert messages[0]["content"] == "will this show up?"
    assert messages[1]["role"] == "assistant"
    assert "模型调用失败" in messages[1]["content"]
    assert "sk-secret" not in messages[1]["content"]

    # The mac app sidebar does not read SQLite directly; it scans
    # session_<id>.json files.  Failed provider turns therefore need the
    # same product-facing JSON materialization as successful AIAgent runs.
    product_session_path = real_store.sessions_dir / f"session_{resolved_sid}.json"
    assert product_session_path.exists()
    product_payload = json.loads(product_session_path.read_text(encoding="utf-8"))
    assert product_payload["session_id"] == resolved_sid
    assert product_payload["platform"] == "macapp_stdio"
    assert product_payload["session_kind"] == "chat"
    assert product_payload["message_count"] == 2
    assert product_payload["messages"][0]["role"] == "user"
    assert product_payload["messages"][0]["content"] == "will this show up?"
    assert product_payload["messages"][1]["role"] == "assistant"
    assert "模型调用失败" in product_payload["messages"][1]["content"]
    assert "sk-secret" not in product_payload["messages"][1]["content"]


def test_run_chat_blocking_materializes_successful_turn_for_sidebar(real_store):
    """Successful chat turns must also write the product-facing JSON file.

    The mac app's recent conversation list does not read SessionDB directly.
    It scans ``session_<id>.json`` files.  A successful provider response can
    therefore be visible in the open chat but missing from the sidebar unless
    the macapp gateway materializes the same JSON shape after the run.
    """

    mock_agent = MagicMock()
    mock_agent.messages = []
    mock_agent.session_id = None
    mock_agent.model = "test-model"
    mock_agent.base_url = "https://example.invalid/v1"
    mock_agent._session_db = None
    mock_agent._session_db_created = False
    mock_agent._last_flushed_db_idx = 0

    def run_conversation(message, *, conversation_history, skip_review):
        mock_agent._session_db.append_message(
            session_id=mock_agent.session_id,
            role="user",
            content=message,
        )
        mock_agent._session_db.append_message(
            session_id=mock_agent.session_id,
            role="assistant",
            content="assistant reply",
        )
        return {"final_response": "assistant reply"}

    mock_agent.run_conversation = MagicMock(side_effect=run_conversation)

    fake_adapter = SimpleNamespace(_session_store=real_store, agent=mock_agent)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    emitted = []
    sess.emit_event = lambda event_type, **fields: emitted.append((event_type, fields))

    final_text, resolved_sid = sess._run_chat_blocking(
        system_prompt="sys",
        message="new successful chat",
        req_id=1,
        chat_id_param="default",
        resume_session_id="",
    )

    assert final_text == "assistant reply"
    product_session_path = real_store.sessions_dir / f"session_{resolved_sid}.json"
    assert product_session_path.exists()
    product_payload = json.loads(product_session_path.read_text(encoding="utf-8"))
    assert product_payload["session_id"] == resolved_sid
    assert product_payload["platform"] == "macapp_stdio"
    assert product_payload["session_kind"] == "chat"
    assert product_payload["message_count"] == 2
    assert product_payload["messages"][0]["role"] == "user"
    assert product_payload["messages"][0]["content"] == "new successful chat"
    assert product_payload["messages"][1]["role"] == "assistant"
    assert product_payload["messages"][1]["content"] == "assistant reply"

    session_updated = [e for e in emitted if e[0] == "session_updated"]
    assert len(session_updated) == 1
    assert session_updated[0][1]["session_id"] == resolved_sid


def test_run_chat_blocking_backfills_successful_turn_when_agent_does_not_flush(real_store):
    """A successful visible answer must become durable chat history.

    The real desktop UI only sends the latest user turn over the socket; the
    next model call depends on the daemon's SessionDB replay for context.  If
    AIAgent returns a successful response but fails to flush this turn itself,
    the gateway must backfill user + assistant messages before materializing
    the session.  Otherwise the UI transcript looks continuous while the model
    sees every follow-up as a fresh session.
    """

    mock_agent = MagicMock()
    mock_agent.messages = []
    mock_agent.session_id = None
    mock_agent.model = "test-model"
    mock_agent.base_url = "https://example.invalid/v1"
    mock_agent._session_db = None
    mock_agent._session_db_created = False
    mock_agent._last_flushed_db_idx = 0
    mock_agent.run_conversation = MagicMock(
        return_value={"final_response": "assistant fallback reply"}
    )

    fake_adapter = SimpleNamespace(_session_store=real_store, agent=mock_agent)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    sess.emit_event = lambda event_type, **fields: None

    final_text, resolved_sid = sess._run_chat_blocking(
        system_prompt="sys",
        message="first turn that agent forgets to flush",
        req_id=1,
        chat_id_param="31C698E6-F1A6-490B-A6B6-336553E657EA",
        resume_session_id="",
    )

    assert final_text == "assistant fallback reply"
    assert resolved_sid == "31C698E6-F1A6-490B-A6B6-336553E657EA"
    assert real_store._db.get_session(resolved_sid) is not None
    messages = real_store._db.get_messages_as_conversation(resolved_sid)
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[0]["content"] == "first turn that agent forgets to flush"
    assert messages[1]["content"] == "assistant fallback reply"

    product_session_path = real_store.sessions_dir / f"session_{resolved_sid}.json"
    product_payload = json.loads(product_session_path.read_text(encoding="utf-8"))
    assert product_payload["message_count"] == 2
    assert product_payload["messages"][0]["content"] == "first turn that agent forgets to flush"
    assert product_payload["messages"][1]["content"] == "assistant fallback reply"


def test_run_chat_blocking_traces_effective_tools_and_first_delta(
    real_store, monkeypatch
):
    """Gateway traces should expose the actual live agent tools and latency.

    RunProfile inventory alone is not enough for debugging: mac-app chat uses a
    long-lived AIAgent whose loaded registry can differ from the theoretical
    profile.  The trace must record both, plus a first-delta marker for
    latency analysis.
    """

    trace_events = []

    def fake_safe_emit_event(session_id, event_type, payload, **kwargs):
        trace_events.append((session_id, event_type, payload, kwargs))

    monkeypatch.setattr(
        "observability.hot_path.safe_emit_event",
        fake_safe_emit_event,
    )

    mock_agent = MagicMock()
    mock_agent.messages = []
    mock_agent.session_id = None
    mock_agent.model = "test-model"
    mock_agent.base_url = "https://example.invalid/v1"
    mock_agent.valid_tool_names = {"memory", "memory_search", "feishu_search"}
    mock_agent._session_db = None
    mock_agent._session_db_created = False
    mock_agent._last_flushed_db_idx = 0

    def run_conversation(message, *, conversation_history, skip_review):
        mock_agent._session_db.append_message(
            session_id=mock_agent.session_id,
            role="user",
            content=message,
        )
        mock_agent.stream_delta_callback("first token")
        mock_agent._session_db.append_message(
            session_id=mock_agent.session_id,
            role="assistant",
            content="first token and more",
        )
        return {"final_response": "first token and more"}

    mock_agent.run_conversation = MagicMock(side_effect=run_conversation)

    fake_adapter = SimpleNamespace(_session_store=real_store, agent=mock_agent)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    sess.emit_event = lambda event_type, **fields: None

    _final_text, resolved_sid = sess._run_chat_blocking(
        system_prompt="sys",
        message="trace this run",
        req_id=42,
        chat_id_param="default",
        resume_session_id="",
    )

    event_types = [event_type for _sid, event_type, _payload, _kw in trace_events]
    assert "gateway_session_resolved" in event_types
    assert "run_profile_resolved" in event_types
    assert "agent_run_start" in event_types
    assert "agent_first_delta" in event_types
    assert "agent_run_end" in event_types
    assert all(session_id == resolved_sid for session_id, *_ in trace_events)

    profile_payload = next(
        payload
        for _sid, event_type, payload, _kw in trace_events
        if event_type == "run_profile_resolved"
    )
    assert profile_payload["session_kind"] == "chat"
    assert profile_payload["actual_agent_tool_names"] == [
        "feishu_search",
        "memory",
        "memory_search",
    ]
    assert profile_payload["actual_agent_tool_count"] == 3
    assert profile_payload["profile_tool_count"] >= 1

    first_delta_kwargs = next(
        kwargs
        for _sid, event_type, _payload, kwargs in trace_events
        if event_type == "agent_first_delta"
    )
    assert isinstance(first_delta_kwargs.get("elapsed_ms"), int)


def test_run_chat_blocking_with_resume_session_id_continues_cron(real_store):
    """End-to-end resume story: cron creates a session, user taps
    notification, mac-app sends chat with ``resume_session_id=<cron's id>``.
    ``_run_chat_blocking`` should:
      1. switch the mac-app's session_key to cron's session_id,
      2. hydrate cron's prior turn as history,
      3. resolved_session_id = cron's session_id (mac-app should pass back
         as resume_session_id next turn too).
    """
    from gateway.config import Platform
    from gateway.session import SessionSource

    # 1. Cron creates a session and writes one assistant turn
    cron_src = SessionSource(
        platform=Platform.CRON,
        chat_id="fg.heartbeat",
        user_id="system",
        chat_name="fg.heartbeat",
        chat_type="cron",
    )
    cron_entry = real_store.get_or_create_session(cron_src, force_new=True)
    real_store._db.append_message(
        session_id=cron_entry.session_id,
        role="assistant",
        content="I noticed you've been switching tabs for 30 min.",
    )

    # 2. Build mock AIAgent + _ChatSession
    mock_agent = MagicMock()
    mock_agent.messages = []
    mock_agent.run_conversation = MagicMock(
        return_value={"final_response": "let's refocus."}
    )
    fake_adapter = SimpleNamespace(_session_store=real_store, agent=mock_agent)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    sess.emit_event = lambda event_type, **fields: None

    # 3. User taps notification → mac-app sends chat with resume_session_id
    final_text, resolved_sid = sess._run_chat_blocking(
        system_prompt="sys",
        message="say more",
        req_id=1,
        chat_id_param="default",
        resume_session_id=cron_entry.session_id,
    )

    # Resolved session_id == cron's (switched)
    assert resolved_sid == cron_entry.session_id
    # Cron's prior turn is in agent.messages so the model sees it
    assert any(
        m.get("role") == "assistant"
        and "switching tabs" in (m.get("content") or "")
        for m in mock_agent.messages
    )
    # And it was passed via conversation_history kwarg (the only path
    # AIAgent.run_conversation actually consumes).
    call_kwargs = mock_agent.run_conversation.call_args.kwargs
    assert "conversation_history" in call_kwargs
    assert any(
        m.get("role") == "assistant"
        and "switching tabs" in (m.get("content") or "")
        for m in call_kwargs["conversation_history"]
    )


def test_run_chat_blocking_resets_flush_cursor_on_session_rotation(real_store):
    """B2 regression — when the long-lived AIAgent serves two turns under
    DIFFERENT session_ids (e.g. turn 1 = mac-app chat, turn 2 = resumed
    cron session), ``_last_flushed_db_idx`` must reset to len(history) on
    each turn. Otherwise the carried-over cursor from turn 1 makes turn
    2's flush skip everything new, silently dropping messages from
    SessionDB.

    This test verifies the reset directly by simulating two sequential
    _run_chat_blocking calls with different session_ids.
    """
    from gateway.config import Platform
    from gateway.session import SessionSource

    # Turn 1 — mac-app's own default session, no prior history.
    mock_agent = MagicMock()
    mock_agent.messages = []
    mock_agent.session_id = ""
    mock_agent._session_db = None
    mock_agent._session_db_created = False
    mock_agent._last_flushed_db_idx = 0
    mock_agent.run_conversation = MagicMock(
        return_value={"final_response": "ok"}
    )

    fake_adapter = SimpleNamespace(_session_store=real_store, agent=mock_agent)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    sess.emit_event = lambda event_type, **fields: None

    _final1, sid1 = sess._run_chat_blocking(
        "sys", "first message", 1, "default", "",
    )
    # No prior history → cursor reset to 0
    assert mock_agent._last_flushed_db_idx == 0

    # Simulate AIAgent advancing the cursor as it flushes its own messages
    # during run_conversation (user turn + assistant turn). The runtime
    # accumulates this across turns when the agent is long-lived.
    mock_agent._last_flushed_db_idx = 2

    # Turn 2 — user taps cron notification, resume to cron's session_id.
    # Seed cron's session with 1 historical message.
    cron_src = SessionSource(
        platform=Platform.CRON,
        chat_id="fg.heartbeat",
        user_id="system",
        chat_name="fg.heartbeat",
        chat_type="cron",
    )
    cron_entry = real_store.get_or_create_session(cron_src, force_new=True)
    real_store._db.append_message(
        session_id=cron_entry.session_id,
        role="assistant",
        content="Heads up.",
    )

    _final2, sid2 = sess._run_chat_blocking(
        "sys", "follow up", 2, "default",
        resume_session_id=cron_entry.session_id,
    )
    # The fix: _last_flushed_db_idx is reset to len(history) (1) so the
    # next flush starts AFTER the hydrated prefix, not from the stale
    # turn-1 cursor (2) which would skip everything new.
    assert mock_agent._last_flushed_db_idx == 1
    assert sid2 == cron_entry.session_id
    assert sid2 != sid1


def test_run_chat_blocking_resolves_explicit_hotkey_voice_profile(real_store):
    """Global voice wake is an explicit run profile, not inferred chat voice."""
    mock_agent = MagicMock()
    mock_agent.messages = []
    mock_agent.session_id = ""
    mock_agent._session_db = None
    mock_agent._session_db_created = False
    mock_agent._last_flushed_db_idx = 0
    mock_agent.run_conversation = MagicMock(
        return_value={"final_response": "ok"}
    )

    fake_adapter = SimpleNamespace(_session_store=real_store, agent=mock_agent)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    sess.emit_event = lambda event_type, **fields: None

    _final, _sid = sess._run_chat_blocking(
        "sys",
        [
            {"type": "text", "text": "please look"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}},
        ],
        1,
        "default",
        "",
        session_kind="hotkey_voice",
        input_modality="voice",
    )

    assert mock_agent._run_profile_session_kind == "hotkey_voice"
    assert mock_agent._trace_source_override == "hotkey_voice"


def test_run_chat_blocking_keeps_chat_voice_as_chat_profile(real_store):
    """Composer voice input can be traced without becoming a new session kind."""
    mock_agent = MagicMock()
    mock_agent.messages = []
    mock_agent.session_id = ""
    mock_agent._session_db = None
    mock_agent._session_db_created = False
    mock_agent._last_flushed_db_idx = 0
    mock_agent.run_conversation = MagicMock(
        return_value={"final_response": "ok"}
    )

    fake_adapter = SimpleNamespace(_session_store=real_store, agent=mock_agent)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    sess.emit_event = lambda event_type, **fields: None

    _final, _sid = sess._run_chat_blocking(
        "sys",
        "transcribed chat input",
        1,
        "default",
        "",
        session_kind="chat",
        input_modality="voice",
    )

    assert mock_agent._run_profile_session_kind == "chat"
    assert mock_agent._trace_source_override == "chat_voice"


# ---------------------------------------------------------------------------
# Reset path — handle_message with method="reset"
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_handle_message_reset_via_session_store(real_store):
    """The ``reset`` method routes through ``SessionStore.reset_session`` so
    the mac-app's session_key gets a fresh session_id. Old transcript is
    preserved in SessionDB (different session_id) but no longer
    addressable via the chat path's session_key.
    """
    # Pre-create the mac-app's default session
    from gateway.config import Platform
    from gateway.session import SessionSource

    fake_adapter = SimpleNamespace(_session_store=real_store)
    sess = _ChatSession.__new__(_ChatSession)
    sess.adapter = fake_adapter
    # Capture emit_response payloads
    responses = []
    sess.emit_response = lambda req_id, result=None, error=None: responses.append(
        (req_id, result, error)
    )

    # Establish a session via _resolve_session, capture its id
    entry, original_sid = sess._resolve_session("default", "")
    session_key = entry.session_key

    # Dispatch a reset message
    msg = {
        "id": 7,
        "direction": "request",
        "method": "reset",
        "params": {"session_id": "default"},
    }
    await sess.handle_message(msg)

    # Response was emitted with a new session_id
    assert len(responses) == 1
    rid, result, error = responses[0]
    assert rid == 7
    assert error is None
    assert result["ok"] is True
    new_sid = result["session_id"]
    assert new_sid != original_sid

    # SessionStore's entry for the same session_key now points at the new id
    real_store._ensure_loaded()
    re_entry = real_store._entries.get(session_key)
    assert re_entry is not None
    assert re_entry.session_id == new_sid
    assert re_entry.is_fresh_reset is True
