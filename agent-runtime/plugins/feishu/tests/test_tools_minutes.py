"""Tests for the feishu minutes agent tool.

Covers ``feishu_minutes_search`` — argv construction across the four
optional filters (owners / participants / since / until). lark-cli is
monkeypatched so the test doesn't shell out.
"""
from __future__ import annotations

import json
from typing import Any, List

from plugins.feishu._lark import LarkResult
from plugins.feishu.tools import feishu_minutes_search


def _fake_run_lark_capture(captured: List[List[str]], result: LarkResult):
    def _stub(args, **kwargs):
        captured.append(list(args))
        return result

    return _stub


def _ok(data: Any) -> LarkResult:
    return LarkResult(ok=True, data=data, raw_stdout="", raw_stderr="", code=0)


def test_minutes_search_passes_all_filters_to_lark(monkeypatch):
    """Owners / participants / since / until all flow through as
    repeating --owner / --participant flags plus single --since / --until.
    """
    captured: List[List[str]] = []
    monkeypatch.setattr(
        feishu_minutes_search, "run_lark",
        _fake_run_lark_capture(captured, _ok({"data": {"minutes": []}})),
    )

    response = feishu_minutes_search.handler({
        "owners": ["ou_alice", "ou_bob"],
        "participants": ["ou_carol"],
        "since": "2026-05-01T00:00:00+08:00",
        "until": "2026-05-12T23:59:59+08:00",
    })

    assert captured == [[
        "minutes", "+search",
        "--owner", "ou_alice",
        "--owner", "ou_bob",
        "--participant", "ou_carol",
        "--since", "2026-05-01T00:00:00+08:00",
        "--until", "2026-05-12T23:59:59+08:00",
    ]]
    doc = json.loads(response)
    assert doc["ok"] is True


def test_minutes_search_empty_args_still_calls_lark_with_no_flags(monkeypatch):
    """All filters optional → calling with {} produces the bare verb;
    lark-cli's default window applies upstream. Matches the schema which
    declares no required parameters."""
    captured: List[List[str]] = []
    monkeypatch.setattr(
        feishu_minutes_search, "run_lark",
        _fake_run_lark_capture(captured, _ok({"data": {"minutes": []}})),
    )

    doc = json.loads(feishu_minutes_search.handler({}))
    assert captured == [["minutes", "+search"]]
    assert doc["ok"] is True


def test_minutes_search_string_owners_coerced_to_singleton_list(monkeypatch):
    """The schema declares array-of-string but the model occasionally
    sends a bare string. Coerce gracefully into a single-element list."""
    captured: List[List[str]] = []
    monkeypatch.setattr(
        feishu_minutes_search, "run_lark",
        _fake_run_lark_capture(captured, _ok({"data": {"minutes": []}})),
    )

    json.loads(feishu_minutes_search.handler({"owners": "ou_solo"}))
    assert captured == [[
        "minutes", "+search",
        "--owner", "ou_solo",
    ]]


def test_minutes_search_not_marked_dangerous():
    """Read-only tool — locked in so a future refactor that flips the
    flag breaks loudly."""
    assert feishu_minutes_search.SCHEMA["metadata"]["dangerous"] is False
    assert feishu_minutes_search.SCHEMA["metadata"]["domain"] == "minutes"
