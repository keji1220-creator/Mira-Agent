"""Tests for session storage unification.

Verifies:
- ``_migrate_legacy_chat_sessions_dir()`` moves chat_sessions/*.json into
  sessions/chat_*.json idempotently.
- Legacy directory is removed when empty after migration.
- Conflicts (file already exists at target) are skipped, not overwritten.
- Function is a no-op when legacy directory doesn't exist.

The full session-storage test (chat persist/load round-trip after migration)
requires a running adapter + AIAgent which is heavier; covered by the
integration suite. These tests cover the migration helper specifically.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from gateway.platforms.macapp_stdio import _migrate_legacy_chat_sessions_dir

LOGGER_NAME = "gateway.platforms.macapp_stdio"


@pytest.fixture
def tmp_home(tmp_path, monkeypatch):
    """Override Path.home() to a tmp dir so the migration touches our scratch."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    return fake_home


# ---------------------------------------------------------------------------
# Migration moves files
# ---------------------------------------------------------------------------


def test_migration_moves_chat_session_files(tmp_home, caplog):
    legacy = tmp_home / ".focusguardian" / "chat_sessions"
    legacy.mkdir(parents=True)
    new_dir = tmp_home / ".focusguardian" / "sessions"

    a = legacy / "default.json"
    b = legacy / "user_abc123.json"
    a.write_text(json.dumps({"session_id": "default", "messages_history": [{"role": "user", "content": "hi"}]}))
    b.write_text(json.dumps({"session_id": "user_abc123", "messages_history": []}))

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _migrate_legacy_chat_sessions_dir()

    # Files moved into sessions/chat_*.json
    assert (new_dir / "chat_default.json").exists()
    assert (new_dir / "chat_user_abc123.json").exists()
    # Schema is preserved without transformation.
    moved_a = json.loads((new_dir / "chat_default.json").read_text())
    assert moved_a["session_id"] == "default"
    assert moved_a["messages_history"] == [{"role": "user", "content": "hi"}]
    # Legacy files gone
    assert not a.exists()
    assert not b.exists()
    # Legacy directory removed
    assert not legacy.exists()
    # Log emitted
    log_text = " ".join(r.message for r in caplog.records)
    assert "moved=2" in log_text


def test_migration_idempotent_when_legacy_missing(tmp_home, caplog):
    """No legacy dir → silent no-op."""
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _migrate_legacy_chat_sessions_dir()

    # No log emitted (nothing to do)
    assert not (tmp_home / ".focusguardian" / "chat_sessions").exists()
    assert not (tmp_home / ".focusguardian" / "sessions").exists()
    assert not any("chat_sessions migration" in r.message for r in caplog.records)


def test_migration_skips_when_target_exists(tmp_home, caplog):
    """Conflict (target file already exists) → skip, don't overwrite."""
    legacy = tmp_home / ".focusguardian" / "chat_sessions"
    new_dir = tmp_home / ".focusguardian" / "sessions"
    legacy.mkdir(parents=True)
    new_dir.mkdir(parents=True)

    legacy_file = legacy / "default.json"
    legacy_file.write_text(json.dumps({"messages_history": [{"role": "user", "content": "OLD"}]}))
    target_file = new_dir / "chat_default.json"
    target_file.write_text(json.dumps({"messages_history": [{"role": "user", "content": "NEW"}]}))

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _migrate_legacy_chat_sessions_dir()

    # Target unchanged
    assert json.loads(target_file.read_text())["messages_history"][0]["content"] == "NEW"
    # Legacy file kept (not overwritten target → also not removed)
    assert legacy_file.exists()
    assert json.loads(legacy_file.read_text())["messages_history"][0]["content"] == "OLD"
    # Legacy dir kept (it's not empty)
    assert legacy.exists()

    log_text = " ".join(r.message for r in caplog.records)
    assert "skipped=1" in log_text
    assert "moved=0" in log_text


def test_migration_repeated_call_is_noop(tmp_home, caplog):
    """Running migration twice in a row does nothing the second time."""
    legacy = tmp_home / ".focusguardian" / "chat_sessions"
    legacy.mkdir(parents=True)
    (legacy / "default.json").write_text(json.dumps({"session_id": "default"}))

    _migrate_legacy_chat_sessions_dir()
    assert (tmp_home / ".focusguardian" / "sessions" / "chat_default.json").exists()
    assert not legacy.exists()

    # Second call: legacy dir gone, function returns early
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _migrate_legacy_chat_sessions_dir()
    assert not any("chat_sessions migration" in r.message for r in caplog.records)


def test_migration_handles_empty_legacy_dir(tmp_home):
    """Empty legacy dir is removed even though no files moved."""
    legacy = tmp_home / ".focusguardian" / "chat_sessions"
    legacy.mkdir(parents=True)
    assert legacy.exists()

    _migrate_legacy_chat_sessions_dir()

    # Empty dir removed
    assert not legacy.exists()


def test_migration_preserves_non_json_files(tmp_home):
    """Only *.json files are moved. Other files (.bak, etc.) keep legacy dir alive."""
    legacy = tmp_home / ".focusguardian" / "chat_sessions"
    legacy.mkdir(parents=True)
    (legacy / "default.json").write_text("{}")
    (legacy / "default.json.bak").write_text("backup")

    _migrate_legacy_chat_sessions_dir()

    # JSON migrated, .bak kept in legacy
    assert (tmp_home / ".focusguardian" / "sessions" / "chat_default.json").exists()
    assert (legacy / "default.json.bak").exists()
    # Legacy dir kept (not empty)
    assert legacy.exists()
