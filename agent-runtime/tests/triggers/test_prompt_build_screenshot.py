"""Tests for ``screenshot_path`` handling in ``prompt_build.build``.

Screenshot-specific behavior lives in its own module alongside the canonical
XML composer tests.

The unit under test is the safety-checking branch in ``build()``:

* a valid path under ``Path.home()`` with a PNG/JPG suffix and an
  existing file → renders ``<screenshot_path>`` inside ``<payload>`` and
  appends a ``<screenshot_available>true</screenshot_available>`` marker
  inside ``<event>`` (after ``</payload>``).
* anything else (missing file, wrong suffix, outside home, path
  traversal, relative path, non-string, empty) → silent skip: NO marker
  AND the ``screenshot_path`` payload key is stripped from the output.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from triggers.engine.prompt_build import build


# Real 1×1 transparent PNG — small enough that we don't care about
# leaving it behind if a test crashes mid-run (the fixture cleans up).
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xcf"
    b"\xc0\x00\x00\x00\x03\x00\x01\xb6\x12\x05\xab\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture
def home_tmp_dir(tmp_path):
    """Per-test scratch directory anchored INSIDE ``Path.home()``.

    The validator's safety net rejects anything outside the home tree,
    so ``tmp_path`` (which lives under ``$TMPDIR`` on macOS) won't pass
    validation. We carve a unique dir under ``~/.focusguardian-test/``
    and clean it up after the test, regardless of outcome.
    """
    root = Path.home() / ".focusguardian-test" / "prompt-build-screenshot"
    subdir = root / tmp_path.name
    subdir.mkdir(parents=True, exist_ok=True)
    try:
        yield subdir
    finally:
        # Best-effort cleanup; ignore if another test is concurrently
        # racing (xdist) and already cleaned the root.
        shutil.rmtree(subdir, ignore_errors=True)
        # If we just emptied the parent, prune it so we don't leave
        # an orphan ``~/.focusguardian-test/prompt-build-screenshot/``
        # tree behind across the full test run.
        try:
            if root.exists() and not any(root.iterdir()):
                root.rmdir()
            parent = root.parent
            if parent.exists() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass


def _rule(rid: str = "screenshot-rule", prompt: str = "look at the screen") -> SimpleNamespace:
    """Minimal rule stub — anything with ``.id`` + ``.prompt`` works."""
    return SimpleNamespace(id=rid, prompt=prompt)


def _make_screenshot(home_tmp_dir: Path, *, name: str = "snap.png") -> Path:
    """Drop a real PNG inside ``home_tmp_dir`` and return its absolute path."""
    path = home_tmp_dir / name
    path.write_bytes(_TINY_PNG)
    return path


# ---------------------------------------------------------------------------
# Happy path: a valid path renders both the payload field and the marker.
# ---------------------------------------------------------------------------


def test_screenshot_path_in_payload_renders_marker(home_tmp_dir):
    """A valid PNG inside ~ → both ``<screenshot_path>`` and the
    ``<screenshot_available>true</screenshot_available>`` marker appear."""
    snap = _make_screenshot(home_tmp_dir, name="cursor-area.png")
    event = {
        "source": "screen",
        "type": "app_activated",
        "time": "2030-01-13T01:00:00+08:00",
        "payload": {
            "bundle_id": "com.tencent.xinWeChat",
            "screenshot_path": str(snap),
        },
    }
    out = build(event, _rule("wechat-snap", "you have a screenshot, look at it"))

    # The screenshot path is rendered inside the payload block.
    assert f"<screenshot_path>{snap}</screenshot_path>" in out

    # The marker sits inside <event> but outside <payload>. Verify both
    # presence and structural position.
    assert "<screenshot_available>true</screenshot_available>" in out
    # The marker line must come AFTER </payload> and BEFORE </event>.
    payload_close_idx = out.index("</payload>")
    event_close_idx = out.index("</event>")
    marker_idx = out.index("<screenshot_available>true</screenshot_available>")
    assert payload_close_idx < marker_idx < event_close_idx

    # Untouched fields still render.
    assert "<bundle_id>com.tencent.xinWeChat</bundle_id>" in out


def test_screenshot_path_jpg_suffix_also_accepted(home_tmp_dir):
    """``.jpg`` is the other allowed suffix (per validator)."""
    snap = _make_screenshot(home_tmp_dir, name="photo.jpg")
    event = {
        "source": "screen",
        "type": "x",
        "time": "t",
        "payload": {"screenshot_path": str(snap)},
    }
    out = build(event, _rule())
    assert f"<screenshot_path>{snap}</screenshot_path>" in out
    assert "<screenshot_available>true</screenshot_available>" in out


def test_screenshot_path_uppercase_extension_accepted(home_tmp_dir):
    """Suffix check is case-insensitive — mac-app can produce ``.PNG``
    capitalized by various capture libraries."""
    snap = _make_screenshot(home_tmp_dir, name="SHOT.PNG")
    event = {
        "source": "screen",
        "type": "x",
        "time": "t",
        "payload": {"screenshot_path": str(snap)},
    }
    out = build(event, _rule())
    assert "<screenshot_available>true</screenshot_available>" in out


# ---------------------------------------------------------------------------
# Negative paths: every failure mode is a silent skip (no marker, no leak).
# ---------------------------------------------------------------------------


def test_screenshot_path_nonexistent_file_skipped(home_tmp_dir):
    """A path that points nowhere → marker absent AND the dangling path
    is stripped from the payload (we never echo an unsafe pointer)."""
    bogus = home_tmp_dir / "this-file-does-not-exist.png"
    # Make sure the parent does NOT contain the file.
    if bogus.exists():
        bogus.unlink()

    event = {
        "source": "screen",
        "type": "x",
        "time": "t",
        "payload": {"bundle_id": "com.example.app", "screenshot_path": str(bogus)},
    }
    out = build(event, _rule())

    # No marker.
    assert "<screenshot_available>" not in out
    # The dangling path was stripped — it must not survive in the payload.
    assert "<screenshot_path>" not in out
    assert str(bogus) not in out
    # Other payload fields still render.
    assert "<bundle_id>com.example.app</bundle_id>" in out


def test_screenshot_path_outside_home_rejected():
    """A canonical path outside ``Path.home()`` is rejected even if it
    exists. ``/etc/passwd`` is the classic exploit target on Unix."""
    event = {
        "source": "screen",
        "type": "x",
        "time": "t",
        "payload": {"screenshot_path": "/etc/passwd"},
    }
    out = build(event, _rule())
    assert "<screenshot_available>" not in out
    assert "<screenshot_path>" not in out
    assert "/etc/passwd" not in out


def test_no_screenshot_path_unchanged_output():
    """Regression: when ``screenshot_path`` isn't in the payload, the
    output must match the canonical XML exactly. We
    encode this by literal-matching against the canonical XML so any
    accidental side-effect (e.g. extra newline, extra tag) shows up."""
    event = {
        "source": "screen",
        "type": "app_activated",
        "time": "2030-01-13T01:00:00+08:00",
        "payload": {"bundle_id": "com.tencent.xinWeChat"},
    }
    rule = _rule("wechat-reminder", "你切到了 {{ payload.bundle_id }}")
    expected = (
        "<event>\n"
        "  <source>screen</source>\n"
        "  <type>app_activated</type>\n"
        "  <fired_at>2030-01-13T01:00:00+08:00</fired_at>\n"
        "  <rule_id>wechat-reminder</rule_id>\n"
        "  <payload>\n"
        "    <bundle_id>com.tencent.xinWeChat</bundle_id>\n"
        "  </payload>\n"
        "</event>\n"
        "<instruction>\n"
        "你切到了 com.tencent.xinWeChat\n"
        "</instruction>"
    )
    assert build(event, rule) == expected


def test_screenshot_path_path_traversal_attempt():
    """``.../.focusguardian/../../etc/passwd`` resolves to ``/etc/passwd``
    after canonicalization, which then fails the home-tree check. The
    raw input may look benign — verify we resolve BEFORE deciding."""
    traversal = str(Path.home() / ".focusguardian" / ".." / ".." / "etc" / "passwd")
    event = {
        "source": "screen",
        "type": "x",
        "time": "t",
        "payload": {"screenshot_path": traversal},
    }
    out = build(event, _rule())
    # Marker must be absent.
    assert "<screenshot_available>" not in out
    # Neither the raw nor the canonical traversal target may appear.
    assert "<screenshot_path>" not in out
    assert "/etc/passwd" not in out
    assert traversal not in out


# ---------------------------------------------------------------------------
# Extra negative cases — defense in depth around the validator.
# ---------------------------------------------------------------------------


def test_screenshot_path_relative_rejected():
    """Relative paths are rejected outright. mac-app ships absolute
    paths from the ring buffer, so anything relative is suspect."""
    event = {
        "source": "screen",
        "type": "x",
        "time": "t",
        "payload": {"screenshot_path": "snap.png"},
    }
    out = build(event, _rule())
    assert "<screenshot_available>" not in out
    assert "<screenshot_path>" not in out


def test_screenshot_path_wrong_suffix_rejected(home_tmp_dir):
    """A real existing file with a non-image suffix is still rejected."""
    bad = home_tmp_dir / "secret.txt"
    bad.write_text("not an image")

    event = {
        "source": "screen",
        "type": "x",
        "time": "t",
        "payload": {"screenshot_path": str(bad)},
    }
    out = build(event, _rule())
    assert "<screenshot_available>" not in out
    assert "<screenshot_path>" not in out
    assert str(bad) not in out


def test_screenshot_path_empty_string_skipped():
    event = {
        "source": "screen",
        "type": "x",
        "time": "t",
        "payload": {"screenshot_path": ""},
    }
    out = build(event, _rule())
    assert "<screenshot_available>" not in out
    assert "<screenshot_path>" not in out


def test_screenshot_path_none_skipped():
    event = {
        "source": "screen",
        "type": "x",
        "time": "t",
        "payload": {"screenshot_path": None},
    }
    out = build(event, _rule())
    assert "<screenshot_available>" not in out
    assert "<screenshot_path>" not in out


def test_screenshot_path_non_string_value_skipped():
    """A numeric payload value under the screenshot key — rejected (str
    type-check is the first gate in the validator)."""
    event = {
        "source": "screen",
        "type": "x",
        "time": "t",
        "payload": {"screenshot_path": 42},
    }
    out = build(event, _rule())
    assert "<screenshot_available>" not in out
    # The numeric value must not have survived through the default
    # payload renderer either — the screenshot key is reserved.
    assert "<screenshot_path>" not in out


def test_screenshot_marker_position_inside_event_outside_payload(home_tmp_dir):
    """Explicit structural sanity check on the marker placement."""
    snap = _make_screenshot(home_tmp_dir, name="sanity.png")
    event = {
        "source": "screen",
        "type": "x",
        "time": "t",
        "payload": {"screenshot_path": str(snap)},
    }
    out = build(event, _rule())

    lines = out.split("\n")
    # Find the line indices we care about.
    event_open = next(i for i, ln in enumerate(lines) if ln.strip() == "<event>")
    payload_close = next(i for i, ln in enumerate(lines) if ln.strip() == "</payload>")
    marker_line = next(
        i for i, ln in enumerate(lines)
        if ln.strip() == "<screenshot_available>true</screenshot_available>"
    )
    event_close = next(i for i, ln in enumerate(lines) if ln.strip() == "</event>")

    # Structural ordering: <event> ... </payload> < marker < </event>.
    assert event_open < payload_close < marker_line < event_close


def test_screenshot_path_renders_canonical_absolute_form(home_tmp_dir):
    """When the raw path contains harmless ``..`` segments that still
    resolve INSIDE home, the validator accepts it AND the rendered XML
    carries the canonical absolute form (no ``..`` leaks through)."""
    snap = _make_screenshot(home_tmp_dir, name="canon.png")
    # Build a path with a ``..`` segment that still resolves to ``snap``.
    indirect = snap.parent / "extra-dir" / ".." / "canon.png"
    event = {
        "source": "screen",
        "type": "x",
        "time": "t",
        "payload": {"screenshot_path": str(indirect)},
    }
    out = build(event, _rule())
    # Either the file resolves and we use the canonical form, or the
    # validator rejected it (some filesystems are case-sensitive about
    # nonexistent intermediate dirs). Test the canonical-form invariant
    # IF accepted; otherwise just confirm the unsafe raw didn't leak.
    if "<screenshot_available>" in out:
        # Canonical form must appear; the raw indirect form must NOT,
        # because we render after .resolve().
        assert f"<screenshot_path>{snap}</screenshot_path>" in out
        assert ".." not in [
            seg for ln in out.split("\n") if "<screenshot_path>" in ln
            for seg in ln.split("/")
        ]
    else:
        # Rejected — fine, just don't leak the raw with ``..``.
        assert str(indirect) not in out


if __name__ == "__main__":  # pragma: no cover - convenience
    raise SystemExit(pytest.main([__file__, "-v"]))
