from __future__ import annotations

import json


def _set_roots(monkeypatch, tmp_path):
    fg_root = tmp_path / "fg"
    hermes_home = tmp_path / "hermes"
    (fg_root / "memory" / "db").mkdir(parents=True, exist_ok=True)
    (fg_root / "memory" / "distilled").mkdir(parents=True, exist_ok=True)
    (hermes_home / "memories").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FG_DATA_ROOT", str(fg_root))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    import hermes_constants

    monkeypatch.setattr(
        hermes_constants,
        "_CACHED_HERMES_HOME",
        str(hermes_home),
        raising=False,
    )
    return fg_root, hermes_home


def test_memory_search_reads_mira_l3_memory(tmp_path, monkeypatch):
    _fg_root, hermes_home = _set_roots(monkeypatch, tmp_path)
    memory_md = hermes_home / "memories" / "MEMORY.md"
    memory_md.write_text(
        "Mira runtime stabilization marker: tool recovery and memory stay stable.\n",
        encoding="utf-8",
    )

    from tools.memory_search_tool import memory_search_handler

    result = json.loads(memory_search_handler({
        "query": "runtime stabilization marker",
        "type": "full_text",
        "limit": 5,
    }))

    assert result["ok"] is True
    assert any(
        "runtime stabilization marker" in (row.get("content") or "")
        for row in result["results"]
    )


def test_semantic_memory_write_is_queryable_by_memory_search(tmp_path, monkeypatch):
    _set_roots(monkeypatch, tmp_path)

    from tools.memory_search_tool import memory_search_handler
    from tools.semantic_memory_write_tool import semantic_memory_write_handler

    written = json.loads(semantic_memory_write_handler({
        "record_type": "project_state",
        "title": "Dream writes semantic memory",
        "body": "Dream profile can write Mira semantic memory and search it back.",
        "source": "dream",
        "confidence": 0.91,
        "source_session_id": "sess_daily_dream",
        "source_message_id": "msg_dream_1",
        "subject_type": "project",
        "subject_id": "mira-runtime",
    }))

    assert written["ok"] is True

    found = json.loads(memory_search_handler({
        "query": "write Mira semantic memory",
        "type": "semantic",
        "limit": 5,
    }))

    assert found["ok"] is True
    assert any(
        row.get("id") == written["record"]["id"]
        for row in found["results"]
    )


def test_dream_profiles_keep_memory_search_and_semantic_write_tools():
    import tools.memory_search_tool  # noqa: F401
    import tools.semantic_memory_write_tool  # noqa: F401

    from agent.run_profiles import resolve_run_profile_inventory

    for session_kind in ("hourly_dream", "daily_dream"):
        inventory = resolve_run_profile_inventory(session_kind)
        names = set(inventory.tool_names)
        assert "memory_search" in names
        assert "semantic_memory_write" in names
