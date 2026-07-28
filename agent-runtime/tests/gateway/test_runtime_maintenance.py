from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path


def _touch(path: Path, *, days_old: int = 0, content: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    ts = time.time() - days_old * 24 * 60 * 60
    os.utime(path, (ts, ts))


def test_startup_maintenance_prunes_ephemeral_traces_and_rotates_logs(tmp_path):
    from gateway.runtime_maintenance import RuntimeMaintenanceConfig, run_startup_maintenance

    old_trace = tmp_path / "traces/live/hotkey_voice/old.jsonl"
    new_trace = tmp_path / "traces/live/hotkey_voice/new.jsonl"
    old_hotkey_png = tmp_path / "runtime/hotkey_voice/old.png"
    new_hotkey_png = tmp_path / "runtime/hotkey_voice/new.png"
    old_failure = tmp_path / "logs/llm_failures/old.json"
    new_failure = tmp_path / "logs/llm_failures/new.json"
    app_log = tmp_path / "logs/app.log"
    _touch(old_trace, days_old=9)
    _touch(new_trace, days_old=1)
    _touch(old_hotkey_png, days_old=9)
    _touch(new_hotkey_png, days_old=1)
    _touch(old_failure, days_old=9)
    _touch(new_failure, days_old=1)
    _touch(app_log, content=b"a" * 128)

    result = run_startup_maintenance(
        data_root=tmp_path,
        config=RuntimeMaintenanceConfig(
            retention_days=7,
            max_files_per_pattern=100,
            max_log_bytes=64,
            log_backups=2,
        ),
    )

    assert result["ok"] is True
    assert not old_trace.exists()
    assert new_trace.exists()
    assert not old_hotkey_png.exists()
    assert new_hotkey_png.exists()
    assert not old_failure.exists()
    assert new_failure.exists()
    assert app_log.exists()
    assert (tmp_path / "logs/app.log.1").exists()
    assert app_log.stat().st_size == 0


def test_startup_maintenance_repairs_seconds_semantic_observed_at(tmp_path):
    from gateway.runtime_maintenance import RuntimeMaintenanceConfig, run_startup_maintenance
    from plugins.memory.focus_guardian.memory.schema import initialize_schema

    db_path = tmp_path / "memory/db/memory.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    initialize_schema(conn)
    conn.execute(
        """
        INSERT INTO semantic_records
          (id, record_type, title, body, source, writer_type, confidence, status,
           observed_at, created_at, updated_at)
        VALUES
          ('sem_bad_seconds', 'hourly_digest', 'bad', 'bad', 'dream', 'agent', 0.9,
           'active', 1779818880, 1779819999000, 1779819999000)
        """
    )
    conn.commit()
    conn.close()

    result = run_startup_maintenance(
        data_root=tmp_path,
        config=RuntimeMaintenanceConfig(retention_days=7),
    )

    assert result["ok"] is True
    conn = sqlite3.connect(str(db_path))
    observed_at = conn.execute(
        "SELECT observed_at FROM semantic_records WHERE id = 'sem_bad_seconds'"
    ).fetchone()[0]
    conn.close()
    assert observed_at == 1779818880000
