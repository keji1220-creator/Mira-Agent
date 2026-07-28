"""Diff helper contract tests for memory and trigger content.

Covers:

* ``diff_memory_pack`` returns one unified-diff string per blob,
  with the expected file headers.
* ``diff_memory_pack`` handles missing keys (treats as empty string).
* ``diff_trigger_yaml`` returns a single unified-diff text.
* ``render_memory_pack_diff_html`` renders three labeled sections,
  with the (no changes) marker for unchanged blobs.
* The full-page renderers (``render_memory_diff_page`` /
  ``render_trigger_diff_page``) emit `<html>` chrome with the title +
  back link.
* Empty diff (identical input) renders the (no changes) marker, not
  an empty `<pre>` block.
"""

from __future__ import annotations

import pytest

from observability.diff import (
    MEMORY_PACK_BLOBS,
    diff_memory_pack,
    diff_trigger_yaml,
    render_memory_diff_page,
    render_memory_pack_diff_html,
    render_trigger_diff_page,
    render_unified_diff_html,
    unified_diff_lines,
)


# ─────────────────────────────────────────────────────────────────────────
# diff_memory_pack
# ─────────────────────────────────────────────────────────────────────────


def test_diff_memory_pack_returns_three_blobs() -> None:
    a = {
        "memory_md": "memory v1\n",
        "user_md": "user same\n",
        "soul_md": "soul v1\n",
    }
    b = {
        "memory_md": "memory v2\n",
        "user_md": "user same\n",
        "soul_md": "soul v2 changed\n",
    }
    out = diff_memory_pack(a, b)
    assert set(out.keys()) == set(MEMORY_PACK_BLOBS)
    # Each value is a text (string) unified diff.
    for blob in MEMORY_PACK_BLOBS:
        assert isinstance(out[blob], str)
    # MEMORY + SOUL diffs include the file header + changed lines.
    assert "a/memory_md" in out["memory_md"]
    assert "b/memory_md" in out["memory_md"]
    assert "memory v1" in out["memory_md"]
    assert "memory v2" in out["memory_md"]
    assert "soul v1" in out["soul_md"]
    assert "soul v2 changed" in out["soul_md"]
    # USER unchanged → diff is empty.
    assert out["user_md"] == ""


def test_diff_memory_pack_treats_missing_keys_as_empty() -> None:
    out = diff_memory_pack(
        {"memory_md": "content\n"},
        {"memory_md": "content\n", "user_md": "appeared\n"},
    )
    assert out["memory_md"] == ""  # unchanged
    assert "appeared" in out["user_md"]
    assert out["soul_md"] == ""  # both empty


def test_diff_memory_pack_identical_returns_empty_diffs() -> None:
    snap = {"memory_md": "x", "user_md": "y", "soul_md": "z"}
    out = diff_memory_pack(snap, snap)
    for blob in MEMORY_PACK_BLOBS:
        assert out[blob] == ""


# ─────────────────────────────────────────────────────────────────────────
# diff_trigger_yaml
# ─────────────────────────────────────────────────────────────────────────


def test_diff_trigger_yaml_renders_changes() -> None:
    a = "- id: x\n  cooldown_seconds: 60\n"
    b = "- id: x\n  cooldown_seconds: 120\n"
    text = diff_trigger_yaml(a, b)
    assert isinstance(text, str)
    assert "a/triggers.yaml" in text
    assert "b/triggers.yaml" in text
    assert "cooldown_seconds: 60" in text
    assert "cooldown_seconds: 120" in text


def test_diff_trigger_yaml_identical_returns_empty() -> None:
    yaml = "- id: x\n"
    assert diff_trigger_yaml(yaml, yaml) == ""


# ─────────────────────────────────────────────────────────────────────────
# render_memory_pack_diff_html
# ─────────────────────────────────────────────────────────────────────────


def test_render_memory_pack_diff_html_has_three_sections() -> None:
    a = {"memory_md": "m1\n", "user_md": "u\n", "soul_md": "s1\n"}
    b = {"memory_md": "m2\n", "user_md": "u\n", "soul_md": "s2\n"}
    html = render_memory_pack_diff_html(a, b)
    # All three labels present as section headers.
    assert "MEMORY.md" in html
    assert "USER.md" in html
    assert "SOUL.md" in html
    # Two sections have +/- diff markers; USER (unchanged) renders the
    # (no changes) marker.
    assert "(no changes)" in html


def test_render_memory_pack_diff_html_label_override() -> None:
    a = {"memory_md": "x", "user_md": "x", "soul_md": "x"}
    b = {"memory_md": "y", "user_md": "x", "soul_md": "x"}
    html = render_memory_pack_diff_html(
        a, b, labels={"memory_md": "BRAIN.md"},
    )
    assert "BRAIN.md" in html
    # Defaults preserved for the others.
    assert "USER.md" in html
    assert "SOUL.md" in html


# ─────────────────────────────────────────────────────────────────────────
# Full-page renderers
# ─────────────────────────────────────────────────────────────────────────


def test_render_memory_diff_page_chrome() -> None:
    a = {"memory_md": "a", "user_md": "a", "soul_md": "a"}
    b = {"memory_md": "b", "user_md": "a", "soul_md": "a"}
    html = render_memory_diff_page(
        a, b,
        title="Memory diff: v.1 → v.2",
        back_url="/editor/memory",
    )
    assert "<!doctype html>" in html
    assert "Memory diff: v.1" in html
    assert "/editor/memory" in html
    # Section headers carry over.
    assert "MEMORY.md" in html


def test_render_trigger_diff_page_chrome() -> None:
    html = render_trigger_diff_page(
        "- id: a\n", "- id: b\n",
        title="Trigger diff: v.1 → v.2",
        back_url="/editor/trigger",
    )
    assert "<!doctype html>" in html
    assert "Trigger diff: v.1" in html
    assert "/editor/trigger" in html
    # Diff content present.
    assert "id: a" in html
    assert "id: b" in html


# ─────────────────────────────────────────────────────────────────────────
# Shared unified-diff primitives remain compatible with full-page renderers.
# ─────────────────────────────────────────────────────────────────────────


def test_unified_diff_lines_preserves_existing_contract() -> None:
    lines = unified_diff_lines("a\nb\n", "a\nB\n",
                                fromfile="x", tofile="y")
    joined = "\n".join(lines)
    assert "--- x" in joined
    assert "+++ y" in joined
    assert "-b" in joined
    assert "+B" in joined


def test_render_unified_diff_html_empty_marker() -> None:
    """Identical content renders '(no changes)' marker (not an empty pre)."""
    html = render_unified_diff_html("same\n", "same\n")
    assert "(no changes)" in html
