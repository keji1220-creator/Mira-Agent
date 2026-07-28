"""Tests for the feishu contact agent tools.

Covers ``feishu_contact_search_user`` + ``feishu_contact_get_user``:
argv construction, validation, and response shape. lark-cli is
monkeypatched so the tests don't shell out.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

from plugins.feishu._lark import LarkResult
from plugins.feishu.tools import (
    feishu_contact_get_user,
    feishu_contact_search_user,
)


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
# feishu_contact_search_user
# ---------------------------------------------------------------------------

def test_contact_search_user_schema_metadata():
    """Schema must declare domain=contact, dangerous=False, and require query."""
    schema = feishu_contact_search_user.SCHEMA
    assert schema["name"] == "feishu_contact_search_user"
    assert feishu_contact_search_user.NAME == "feishu_contact_search_user"
    assert schema["metadata"]["domain"] == "contact"
    assert schema["metadata"]["dangerous"] is False
    assert schema["parameters"]["required"] == ["query"]
    assert "query" in schema["parameters"]["properties"]


def test_contact_search_user_passes_query_to_lark(monkeypatch):
    """Happy path: handler builds the correct argv + returns the parsed result."""
    captured: List[List[str]] = []
    canned = LarkResult(
        ok=True,
        data={
            "data": {
                "users": [
                    {"open_id": "ou_alice", "user_id": "u_alice", "name": "Alice"},
                    {"open_id": "ou_alice2", "user_id": "u_alice2", "name": "Alice Wong"},
                ],
            },
        },
        raw_stdout="",
        raw_stderr="",
        code=0,
    )
    monkeypatch.setattr(
        feishu_contact_search_user,
        "run_lark",
        _fake_run_lark_capture(captured, canned),
    )

    response = feishu_contact_search_user._handler({"query": "Alice"})

    assert captured == [[
        "contact", "+search-user", "--query", "Alice",
    ]]
    doc = json.loads(response)
    assert doc["ok"] is True
    assert doc["data"]["data"]["users"][0]["open_id"] == "ou_alice"
    assert doc["data"]["data"]["users"][1]["name"] == "Alice Wong"


def test_contact_search_user_strips_query_whitespace(monkeypatch):
    """Leading/trailing whitespace must not leak into the lark-cli argv."""
    captured: List[List[str]] = []
    monkeypatch.setattr(
        feishu_contact_search_user,
        "run_lark",
        _fake_run_lark_capture(captured, LarkResult(
            ok=True, data={}, raw_stdout="", raw_stderr="", code=0,
        )),
    )

    feishu_contact_search_user._handler({"query": "  Bob  "})

    assert captured == [[
        "contact", "+search-user", "--query", "Bob",
    ]]


def test_contact_search_user_rejects_missing_query(monkeypatch):
    """Empty/missing query short-circuits before lark-cli is called."""
    sentinel: List[List[str]] = []
    monkeypatch.setattr(
        feishu_contact_search_user,
        "run_lark",
        _fake_run_lark_capture(sentinel, LarkResult(
            ok=True, data={}, raw_stdout="", raw_stderr="", code=0,
        )),
    )

    err_doc = json.loads(feishu_contact_search_user._handler({}))
    assert err_doc["ok"] is False
    assert "query" in err_doc["error"].lower()
    assert sentinel == []

    # Whitespace-only also rejected.
    err_doc2 = json.loads(feishu_contact_search_user._handler({"query": "   "}))
    assert err_doc2["ok"] is False
    assert sentinel == []


def test_contact_search_user_surfaces_auth_expired(monkeypatch):
    """Failure pass-through: AUTH_EXPIRED keeps its kind + gets a remediation."""
    fail = LarkResult(
        ok=False, data=None, raw_stdout="", raw_stderr="token expired",
        code=1, error_kind="AUTH_EXPIRED", error="token expired",
    )
    monkeypatch.setattr(
        feishu_contact_search_user, "run_lark", lambda *a, **kw: fail,
    )
    payload = json.loads(feishu_contact_search_user._handler({"query": "Carol"}))
    assert payload["ok"] is False
    assert payload["error_kind"] == "AUTH_EXPIRED"
    assert "auth login --recommend" in payload["remediation"]


def test_contact_search_user_handles_non_dict_args(monkeypatch):
    """Defensive: model may occasionally send None / list. Handler must not crash."""
    monkeypatch.setattr(
        feishu_contact_search_user, "run_lark",
        lambda *a, **kw: LarkResult(
            ok=True, data={}, raw_stdout="", raw_stderr="", code=0,
        ),
    )
    out = feishu_contact_search_user._handler(None)  # type: ignore[arg-type]
    payload = json.loads(out)
    assert payload["ok"] is False
    assert "query" in payload["error"].lower()


# ---------------------------------------------------------------------------
# feishu_contact_get_user
# ---------------------------------------------------------------------------

def test_contact_get_user_schema_metadata():
    """Schema must declare domain=contact, dangerous=False, and require user_id."""
    schema = feishu_contact_get_user.SCHEMA
    assert schema["name"] == "feishu_contact_get_user"
    assert feishu_contact_get_user.NAME == "feishu_contact_get_user"
    assert schema["metadata"]["domain"] == "contact"
    assert schema["metadata"]["dangerous"] is False
    assert schema["parameters"]["required"] == ["user_id"]
    assert "user_id" in schema["parameters"]["properties"]


def test_contact_get_user_passes_user_id_to_lark(monkeypatch):
    """Happy path: handler forwards user_id via --user-id and parses result."""
    captured: List[List[str]] = []
    canned = LarkResult(
        ok=True,
        data={
            "data": {
                "user": {
                    "open_id": "ou_alice",
                    "user_id": "u_alice",
                    "name": "Alice",
                    "email": "alice@example.com",
                    "department": "Eng",
                },
            },
        },
        raw_stdout="", raw_stderr="", code=0,
    )
    monkeypatch.setattr(
        feishu_contact_get_user,
        "run_lark",
        _fake_run_lark_capture(captured, canned),
    )

    response = feishu_contact_get_user._handler({"user_id": "ou_alice"})

    # verb is `contact +get-user`.
    assert captured == [[
        "contact", "+get-user", "--user-id", "ou_alice",
    ]]
    doc = json.loads(response)
    assert doc["ok"] is True
    assert doc["data"]["data"]["user"]["name"] == "Alice"
    assert doc["data"]["data"]["user"]["email"] == "alice@example.com"


def test_contact_get_user_accepts_self_sentinel(monkeypatch):
    """The literal string 'self' must be forwarded verbatim (means: the current user)."""
    captured: List[List[str]] = []
    canned = LarkResult(
        ok=True,
        data={"data": {"user": {"open_id": "ou_me", "name": "Me"}}},
        raw_stdout="", raw_stderr="", code=0,
    )
    monkeypatch.setattr(
        feishu_contact_get_user,
        "run_lark",
        _fake_run_lark_capture(captured, canned),
    )

    feishu_contact_get_user._handler({"user_id": "self"})

    # "self" → omit --user-id (verb default-selfs).
    assert captured == [["contact", "+get-user"]]


def test_contact_get_user_strips_user_id_whitespace(monkeypatch):
    """Leading/trailing whitespace must not leak into the lark-cli argv."""
    captured: List[List[str]] = []
    monkeypatch.setattr(
        feishu_contact_get_user,
        "run_lark",
        _fake_run_lark_capture(captured, LarkResult(
            ok=True, data={}, raw_stdout="", raw_stderr="", code=0,
        )),
    )

    feishu_contact_get_user._handler({"user_id": "  ou_bob  "})

    # verb is `+get-user`.
    assert captured == [[
        "contact", "+get-user", "--user-id", "ou_bob",
    ]]


def test_contact_get_user_rejects_missing_user_id(monkeypatch):
    """Empty/missing user_id short-circuits before lark-cli is called."""
    sentinel: List[List[str]] = []
    monkeypatch.setattr(
        feishu_contact_get_user,
        "run_lark",
        _fake_run_lark_capture(sentinel, LarkResult(
            ok=True, data={}, raw_stdout="", raw_stderr="", code=0,
        )),
    )

    err_doc = json.loads(feishu_contact_get_user._handler({}))
    assert err_doc["ok"] is False
    assert "user_id" in err_doc["error"].lower()
    assert sentinel == []

    # Whitespace-only also rejected.
    err_doc2 = json.loads(feishu_contact_get_user._handler({"user_id": "   "}))
    assert err_doc2["ok"] is False
    assert sentinel == []


def test_contact_get_user_surfaces_scope_missing(monkeypatch):
    """Failure pass-through: SCOPE_MISSING gets the right remediation."""
    fail = LarkResult(
        ok=False, data=None, raw_stdout="", raw_stderr="scope missing",
        code=1, error_kind="SCOPE_MISSING", error="scope missing",
    )
    monkeypatch.setattr(
        feishu_contact_get_user, "run_lark", lambda *a, **kw: fail,
    )
    payload = json.loads(feishu_contact_get_user._handler({"user_id": "ou_x"}))
    assert payload["ok"] is False
    assert payload["error_kind"] == "SCOPE_MISSING"
    assert "scope" in payload["remediation"].lower()


# ---------------------------------------------------------------------------
# register() — both tools
# ---------------------------------------------------------------------------

def test_register_dispatches_search_user_to_registry():
    """register() forwards SCHEMA + handler to the registry with the
    keyword-argument shape sibling tools use (name, toolset, schema, ...)."""

    class FakeRegistry:
        def __init__(self) -> None:
            self.calls: List[Dict[str, Any]] = []

        def register(self, *args: Any, **kwargs: Any) -> None:
            self.calls.append({"args": args, "kwargs": kwargs})

    reg = FakeRegistry()
    feishu_contact_search_user.register(reg)
    assert len(reg.calls) == 1
    kw = reg.calls[0]["kwargs"]
    assert kw["name"] == "feishu_contact_search_user"
    assert kw["toolset"] == "feishu"
    assert kw["schema"] is feishu_contact_search_user.SCHEMA
    assert kw["handler"] is feishu_contact_search_user._handler


def test_register_dispatches_get_user_to_registry():
    class FakeRegistry:
        def __init__(self) -> None:
            self.calls: List[Dict[str, Any]] = []

        def register(self, *args: Any, **kwargs: Any) -> None:
            self.calls.append({"args": args, "kwargs": kwargs})

    reg = FakeRegistry()
    feishu_contact_get_user.register(reg)
    assert len(reg.calls) == 1
    kw = reg.calls[0]["kwargs"]
    assert kw["name"] == "feishu_contact_get_user"
    assert kw["toolset"] == "feishu"
    assert kw["schema"] is feishu_contact_get_user.SCHEMA
    assert kw["handler"] is feishu_contact_get_user._handler
