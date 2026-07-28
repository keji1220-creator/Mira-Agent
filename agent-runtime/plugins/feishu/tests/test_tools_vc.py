"""Tests for the feishu vc agent tools.

Covers feishu_vc_search + feishu_vc_get_meeting: argv construction,
validation, and response shape. lark-cli is monkeypatched so the tests
don't shell out.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from plugins.feishu._lark import LarkResult
from plugins.feishu.tools import feishu_vc_get_meeting, feishu_vc_search


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fake_run_lark_capture(captured: List[List[str]], result: LarkResult):
    """Build a stand-in for ``run_lark`` that records argv + returns canned."""

    def _stub(args, **kwargs):
        captured.append(list(args))
        return result

    return _stub


# ---------------------------------------------------------------------------
# feishu_vc_search
# ---------------------------------------------------------------------------

def test_vc_search_passes_query_and_window_to_lark(monkeypatch):
    captured: List[List[str]] = []
    canned = LarkResult(
        ok=True,
        data={"data": {"meetings": [{"meeting_id": "m1", "title": "Weekly"}]}},
        raw_stdout="",
        raw_stderr="",
        code=0,
    )
    monkeypatch.setattr(
        feishu_vc_search, "run_lark", _fake_run_lark_capture(captured, canned),
    )

    response = feishu_vc_search._handler({
        "query": "weekly sync",
        "since": "2026-05-01T00:00:00+08:00",
        "until": "2026-05-10T00:00:00+08:00",
    })

    # argv contains vc +search plus user-supplied filters.
    assert captured == [[
        "vc", "+search",
        "--query", "weekly sync",
        "--since", "2026-05-01T00:00:00+08:00",
        "--until", "2026-05-10T00:00:00+08:00",
    ]]

    doc = json.loads(response)
    assert doc["ok"] is True
    assert doc["data"]["data"]["meetings"][0]["meeting_id"] == "m1"


# ---------------------------------------------------------------------------
# feishu_vc_get_meeting
# ---------------------------------------------------------------------------

def test_vc_get_meeting_requires_meeting_id_and_calls_lark(monkeypatch):
    # Missing meeting_id → validation error, lark-cli NOT called.
    sentinel_calls: List[List[str]] = []
    monkeypatch.setattr(
        feishu_vc_get_meeting, "run_lark",
        _fake_run_lark_capture(sentinel_calls, LarkResult(
            ok=True, data={}, raw_stdout="", raw_stderr="", code=0,
        )),
    )
    err_doc = json.loads(feishu_vc_get_meeting._handler({}))
    assert err_doc["ok"] is False
    assert err_doc["error_kind"] == "GENERIC"
    assert "meeting_id" in err_doc["error"]
    assert sentinel_calls == []

    # no `+get-meeting`; use raw `vc meeting get` with --params.
    captured_full: List[Dict[str, Any]] = []
    canned = LarkResult(
        ok=True,
        data={
            "data": {
                "meeting_id": "vc_meeting_abc",
                "title": "Standup",
                "recording_url": "https://meetings.feishu.cn/recording/abc",
                "participants": [{"open_id": "ou_alice"}],
                "transcript_url": "https://docs.feishu.cn/doc/transcript_abc",
            },
        },
        raw_stdout="", raw_stderr="", code=0,
    )

    def _capture_full(args, **kwargs):
        captured_full.append({"args": list(args), **kwargs})
        return canned

    monkeypatch.setattr(feishu_vc_get_meeting, "run_lark", _capture_full)

    response = feishu_vc_get_meeting._handler({"meeting_id": "vc_meeting_abc"})
    assert captured_full[0]["args"] == ["vc", "meeting", "get"]
    assert captured_full[0]["params"] == {"meeting_id": "vc_meeting_abc"}
    doc = json.loads(response)
    assert doc["ok"] is True
    assert doc["data"]["data"]["recording_url"].endswith("/abc")
    assert doc["data"]["data"]["transcript_url"].endswith("transcript_abc")
