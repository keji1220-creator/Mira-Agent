"""Tests for the ``take_ui_snapshot`` tool's SCHEMA description.

Lock in the wording that tells the model to skip the snapshot when the
user's message already carries the screen as an image_path /
image_url content block. Voice-path turns always embed cursor crop +
full-screen thumb at the mac-app side; calling ``take_ui_snapshot``
again costs ~5–8s of LLM round-trip + a fresh AX walk for nothing.

These tests lock the contract by asserting the SCHEMA description
contains the load-bearing strings. A future tweak to the wording
should consciously update the asserted substrings so the regression
is intentional.

See the runtime contract + ARCHITECTURE.md.
"""
from __future__ import annotations

import pytest

from plugins.focus_guardian.take_ui_snapshot import SCHEMA


def test_schema_basic_shape():
    """The schema keeps the fields required by callers."""
    assert SCHEMA["name"] == "take_ui_snapshot"
    assert "parameters" in SCHEMA
    props = SCHEMA["parameters"]["properties"]
    assert "target_app" in props
    assert "include_screenshot" in props
    assert "max_elements" in props


def test_description_warns_against_redundant_call_when_image_attached():
    """The description must explicitly tell the model to NOT call this tool
    when the user's current message already contains an image_url / image_path
    block — the screen is already in the LLM's context and a fresh snapshot is
    a wasted round-trip.
    """
    desc = SCHEMA["description"].lower()
    # Locks the canonical phrasing — calling out BOTH block-type names so
    # whichever the model thinks in terms of, the nudge applies.
    assert "image_url" in desc
    assert "image_path" in desc
    # The "answer directly" intent — not just "don't snapshot", but
    # "answer from the image". Strongest behavioral signal.
    assert "answer directly" in desc or "directly from the image" in desc


def test_description_carves_exception_for_action_tools():
    """The skip-when-image rule must NOT generalize to action tools.
    When the user asks to CLICK / TYPE / SHORTCUT something on the
    screen, the model still needs a fresh snapshot to obtain the AX
    `element_id` — vision alone can't supply that handle. The
    description must explicitly carve out this exception so the model
    doesn't refuse to snapshot when an action is requested.
    """
    desc = SCHEMA["description"].lower()
    # The exception must mention the action verbs the model would
    # otherwise want to perform.
    assert "click" in desc
    assert "type" in desc
    # And the rationale for why image-only isn't enough.
    assert "element_id" in desc.replace("_", "_") or "element id" in desc


def test_description_still_lists_when_to_use():
    """The canonical 'WHEN TO USE' / 'DO NOT USE' structure remains because
    `click_element` + `type_text` + `keyboard_shortcut` rely on the
    model reading. (Action tools say 'MUST have called take_ui_snapshot
    recently'; without a clear WHEN-TO-USE here that contract weakens.)
    """
    desc = SCHEMA["description"]
    assert "WHEN TO USE" in desc
    assert "DO NOT USE" in desc
    # The 'about to call click_element / type_text / keyboard_shortcut'
    # path must remain the headline reason TO use this tool.
    assert "click_element" in desc
    assert "type_text" in desc
    assert "keyboard_shortcut" in desc


def test_description_mentions_voice_path_concretely():
    """The wording calls out the *concrete* failure mode (right-⌘ voice
    turn with embedded screen crop) so a future code reader doesn't
    need to dig into git history to understand why this restriction
    exists. This is documentation-as-contract.
    """
    desc = SCHEMA["description"].lower()
    # Either "voice" + image, or "right-⌘" + image (some softening of
    # the exact phrase is fine).
    assert "voice" in desc or "right-⌘" in desc or "right ⌘" in desc
