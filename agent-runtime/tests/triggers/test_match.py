"""Tests for triggers.engine.match."""
from __future__ import annotations

from triggers.engine.match import match
from triggers.engine.rule_store import Rule


# ─────────────────────────────────────────────────────────────────────────────
# Helper builders
# ─────────────────────────────────────────────────────────────────────────────

def _rule(rid="r1", source="screen", when=None, enabled=True, deleted_at=None) -> Rule:
    return Rule(
        id=rid,
        source=source,
        when=when or {},
        enabled=enabled,
        deleted_at=deleted_at,
    )


def _event(source="screen", typ="app_activated", payload=None, **extra):
    ev = {"source": source, "type": typ, "payload": payload or {}}
    ev.update(extra)
    return ev


# ─────────────────────────────────────────────────────────────────────────────
# Trivial / negative paths
# ─────────────────────────────────────────────────────────────────────────────

def test_empty_rules_returns_empty():
    assert match(_event(), []) == []


def test_non_dict_event_returns_empty():
    assert match("not a dict", [_rule()]) == []        # type: ignore[arg-type]
    assert match(None, [_rule()]) == []                # type: ignore[arg-type]


def test_event_missing_source_returns_empty():
    """An event with no source can't match anything (defensive)."""
    ev = {"type": "app_activated", "payload": {}}
    assert match(ev, [_rule()]) == []


def test_source_mismatch():
    """Rule for feishu doesn't fire on a screen event."""
    rule = _rule(source="feishu", when={"event": "app_activated"})
    ev = _event(source="screen", typ="app_activated")
    assert match(ev, [rule]) == []


def test_disabled_rule_never_matches():
    rule = _rule(when={"event": "app_activated"}, enabled=False)
    ev = _event(typ="app_activated")
    assert match(ev, [rule]) == []


def test_soft_deleted_rule_never_matches():
    rule = _rule(
        when={"event": "app_activated"},
        deleted_at="2026-05-13T10:00:00+08:00",
    )
    ev = _event(typ="app_activated")
    assert match(ev, [rule]) == []


# ─────────────────────────────────────────────────────────────────────────────
# Positive matches — single condition
# ─────────────────────────────────────────────────────────────────────────────

def test_match_by_event_type():
    rule = _rule(when={"event": "app_activated"})
    matched = match(_event(typ="app_activated"), [rule])
    assert matched == [rule]


def test_event_type_mismatch():
    rule = _rule(when={"event": "app_activated"})
    matched = match(_event(typ="app_deactivated"), [rule])
    assert matched == []


def test_match_by_app_key_against_payload_bundle_id():
    """The legacy yaml schema uses ``when.app`` for the bundle id."""
    rule = _rule(when={"app": "com.tencent.xinWeChat"})
    ev = _event(payload={"bundle_id": "com.tencent.xinWeChat"})
    assert match(ev, [rule]) == [rule]


def test_match_by_bundle_id_key():
    """Modern shape uses ``when.bundle_id`` directly."""
    rule = _rule(when={"bundle_id": "com.tencent.xinWeChat"})
    ev = _event(payload={"bundle_id": "com.tencent.xinWeChat"})
    assert match(ev, [rule]) == [rule]


def test_app_key_mismatch():
    rule = _rule(when={"app": "com.tencent.xinWeChat"})
    ev = _event(payload={"bundle_id": "com.apple.Safari"})
    assert match(ev, [rule]) == []


# ─────────────────────────────────────────────────────────────────────────────
# Multi-clause AND
# ─────────────────────────────────────────────────────────────────────────────

def test_match_multi_condition_all_satisfied():
    """The real user rule shape: event + app must both match."""
    rule = _rule(when={
        "app": "com.tencent.xinWeChat",
        "event": "app_activated",
    })
    ev = _event(
        typ="app_activated",
        payload={"bundle_id": "com.tencent.xinWeChat"},
    )
    assert match(ev, [rule]) == [rule]


def test_partial_match_fails():
    """All when-clauses must hold — event matches but app doesn't."""
    rule = _rule(when={
        "app": "com.tencent.xinWeChat",
        "event": "app_activated",
    })
    ev = _event(
        typ="app_activated",
        payload={"bundle_id": "com.apple.Safari"},
    )
    assert match(ev, [rule]) == []


def test_partial_match_fails_other_direction():
    """App matches, event doesn't."""
    rule = _rule(when={
        "app": "com.tencent.xinWeChat",
        "event": "app_activated",
    })
    ev = _event(
        typ="app_deactivated",
        payload={"bundle_id": "com.tencent.xinWeChat"},
    )
    assert match(ev, [rule]) == []


# ─────────────────────────────────────────────────────────────────────────────
# Legacy / fallback semantics
# ─────────────────────────────────────────────────────────────────────────────

def test_when_condition_legacy_field_is_ignored():
    """The v0 ``condition`` sub-dict is ignored."""
    rule = _rule(when={
        "event": "app_activated",
        "condition": {"ax_unread_at_mention": ">0"},   # v0 only
    })
    ev = _event(typ="app_activated")                  # no AX data
    # Despite no AX field in the event, the legacy `condition` is
    # skipped, so the event-only constraint still matches.
    assert match(ev, [rule]) == [rule]


def test_generic_key_fallback_to_top_level():
    """An unknown when key K looks up event[K] before event.payload[K]."""
    rule = _rule(when={"chat_id": "oc_x"})
    ev = _event(chat_id="oc_x")          # top-level wins
    assert match(ev, [rule]) == [rule]


def test_generic_key_fallback_to_payload():
    rule = _rule(when={"chat_id": "oc_x"})
    ev = _event(payload={"chat_id": "oc_x"})
    assert match(ev, [rule]) == [rule]


def test_generic_key_value_mismatch():
    rule = _rule(when={"chat_id": "oc_x"})
    ev = _event(payload={"chat_id": "oc_OTHER"})
    assert match(ev, [rule]) == []


# ─────────────────────────────────────────────────────────────────────────────
# Multi-rule iteration
# ─────────────────────────────────────────────────────────────────────────────

def test_returns_all_matching_rules_in_order():
    """Multiple rules can match one event — order preserved."""
    r1 = _rule(rid="r1", when={"event": "app_activated"})
    r2 = _rule(rid="r2", when={"app": "com.tencent.xinWeChat"})
    r3 = _rule(rid="r3", when={"event": "totally_different"})

    ev = _event(
        typ="app_activated",
        payload={"bundle_id": "com.tencent.xinWeChat"},
    )
    matched = match(ev, [r1, r2, r3])
    assert [r.id for r in matched] == ["r1", "r2"]


def test_empty_when_matches_any_event_of_same_source():
    """Edge case: rule with empty when{} acts as a wildcard for the
    source. Caller should rarely use this but it's the natural
    semantic of the AND-loop (vacuous truth)."""
    rule = _rule(when={})
    matched = match(_event(typ="anything"), [rule])
    assert matched == [rule]
