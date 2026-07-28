"""Prompt builder for the unified trigger engine.

Composes an XML-structured string that conveys both the triggering event
(as machine-readable data) and the rule's instruction (as natural-language
guidance for the agent).

Wire layout::

    <event>
      <source>{event.source}</source>
      <type>{event.type}</type>
      <fired_at>{event.time}</fired_at>
      <rule_id>{rule.id}</rule_id>
      <payload>
        <{key}>{value}</{key}>
        ...
        <screenshot_path>{abs_path}</screenshot_path>   <!-- iff valid -->
      </payload>
      <screenshot_available>true</screenshot_available>  <!-- iff valid -->
    </event>
    <instruction>
      {rule.prompt rendered}
    </instruction>

Design notes
------------
* ``<event>`` is **data**: every value is XML-escaped so that user-controlled
  fields (window titles, sender names, message excerpts) cannot break the
  envelope or inject markup.
* ``<instruction>`` is **prose** authored by the rule writer: it's NOT
  XML-escaped because angle brackets / ampersands in the agent-facing
  guidance carry meaning (e.g. literal "<" characters in a code review
  prompt). Rule authors are the trust boundary here, not end users.
* Template substitution supports the two top-level namespaces:
  ``{{ payload.X }}`` and ``{{ event.X }}`` (single dot, no nesting beyond
  the namespace). Missing keys render as empty string. Nested paths like
  ``{{ payload.user.id }}`` are left as the original placeholder text
  to fail gracefully rather than crash.
* Payload keys are sanitized to ``[A-Za-z0-9_]+`` so we always emit
  well-formed XML element names regardless of upstream key shapes
  (spaces, dots, hyphens are common in API payloads).

Screenshot path handling
------------------------
``payload.screenshot_path`` is an opt-in field carrying an absolute
filesystem path to a PNG/JPG captured by mac-app's ring buffer. When
present AND the path passes every safety check, the builder:

1. Keeps the ``<screenshot_path>`` element inside ``<payload>`` (rendered
   the same as any other payload key — the marker is what flags it as a
   screen-snapshot pointer, the inner string is just for debugability).
2. Appends a sibling ``<screenshot_available>true</screenshot_available>``
   tag inside ``<event>`` but OUTSIDE ``<payload>``, so rule prompts can
   reference it as a top-level signal ("you have a screenshot available")
   without having to inspect the payload structure.

Safety rules (any failure → silent skip: drop the path field AND the
marker, never raise):

* Must be a non-empty string.
* Must resolve to an absolute path. Relative paths and traversal attempts are
  rejected after canonicalization against the home tree.
* Suffix must be ``.png`` or ``.jpg``.
* File must exist on disk at the time of build.
* The canonical resolved path must live under ``Path.home()``.

The builder emits a validated local path as event metadata. It does not read
or encode the image bytes.

This module is independent of ``rule_store.Rule`` — it only reads
``rule.id`` and ``rule.prompt`` via attribute access, so any duck-typed
object (or ``types.SimpleNamespace``) works. A ``TYPE_CHECKING`` import
documents the expected shape without creating an import-time cycle.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping
from xml.sax.saxutils import escape as xml_escape

if TYPE_CHECKING:  # pragma: no cover - type-only
    # The real Rule lives in rule_store. Anything with .id (str) and
    # .prompt (str) attributes is acceptable at runtime.
    from triggers.engine.rule_store import Rule  # noqa: F401


# Matches {{ event.foo }} or {{ payload.bar }} with arbitrary surrounding
# whitespace inside the braces. The path group captures the dotted ident
# so we can split it ourselves and gracefully handle nesting.
_TEMPLATE_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_.]*)\s*\}\}")

# Allowed characters in an XML element name (per our policy — a strict
# subset of the XML spec, deliberately conservative).
_KEY_SAFE_RE = re.compile(r"[^a-zA-Z0-9_]")

# Allowed image suffixes for screenshot_path. Lowercase comparison only.
_SCREENSHOT_ALLOWED_SUFFIXES = (".png", ".jpg")

# Reserved payload key for the opt-in screen-snapshot pointer.
_SCREENSHOT_PAYLOAD_KEY = "screenshot_path"

# AX-derived fields are not injected into trigger prompts. The model may still
# receive ocr_text / window_title / url when explicitly emitted by non-AX
# sources, but ax_* fields are stripped at the build boundary so screen
# triggers do not carry accessibility-tree state into the LLM.
_AX_PAYLOAD_KEYS_STRIPPED = frozenset({
    "focused_role",
    "focused_value",
    "ax_focused_role",
    "ax_focused_value",
    "ax_url",
})


def _sanitize_key(key: Any) -> str:
    """Coerce an arbitrary key into a safe XML element name.

    Non-string keys are stringified first. Empty results fall back to
    ``"_"`` so we never emit ``<></>``.
    """
    s = str(key)
    out = _KEY_SAFE_RE.sub("_", s)
    return out or "_"


def _stringify_value(v: Any) -> str:
    """Coerce an arbitrary payload value into a string for XML rendering.

    Rules (preserve V1 behavior for primitives; fix dict/list/None):
      * ``None`` → empty string (no quoted ``"None"`` leakage).
      * ``str`` / ``int`` / ``float`` / ``bool`` → ``str(v)`` (matches V1).
      * ``dict`` / ``list`` / ``tuple`` → compact JSON (``ensure_ascii=False``
        so CJK passes through verbatim, ``separators=(",", ":")`` for
        the tightest form). This replaces Python ``repr`` output
        (single quotes, ``True``/``False`` capitalization, escape
        irregularities) which was the bug fixed here.
      * Anything else (unhashable custom objects, sets, etc.) falls back
        to ``str(v)`` — same behavior V1 had for these edge types.
    """
    if v is None:
        return ""
    if isinstance(v, bool):
        # Must come before ``int`` because bool is a subclass of int.
        # ``str(True)`` is ``"True"``, which is what V1 emitted — keep it.
        return str(v)
    if isinstance(v, (str, int, float)):
        return str(v)
    if isinstance(v, (dict, list, tuple)):
        try:
            return json.dumps(v, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            # Non-JSON-serializable nested object — fall through to str().
            return str(v)
    return str(v)


def _validate_screenshot_path(raw: Any) -> str | None:
    """Return the canonical absolute path iff every safety check passes.

    Returns ``None`` on any failure (silent — never raises). Acceptable
    rejection reasons: non-string, empty, relative, wrong suffix, missing
    file, or canonical form escapes the user's home tree.

    This function validates metadata only. The trigger prompt can reference
    the canonical path, but this module never loads or encodes image bytes.
    """
    if not isinstance(raw, str) or not raw:
        return None

    # Quick suffix gate before any filesystem work.
    lowered = raw.lower()
    if not any(lowered.endswith(suf) for suf in _SCREENSHOT_ALLOWED_SUFFIXES):
        return None

    try:
        candidate = Path(raw)
    except (TypeError, ValueError):
        return None

    # Must be absolute. ``Path("foo").is_absolute()`` is False; this
    # rejects relative paths AND tilde-prefixed paths (we don't expand
    # ``~`` — mac-app emits absolute paths from the ring buffer).
    if not candidate.is_absolute():
        return None

    # Resolve symlinks + ``..`` segments to the canonical form. Use
    # ``strict=False`` so we can still check existence ourselves below
    # with a clear errno path. This is critical for the path-traversal
    # defense because the canonical path must still pass the home-tree check.
    try:
        canonical = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return None

    # Existence is checked on the canonical form so a symlink pointing
    # to a deleted target is rejected.
    if not canonical.exists() or not canonical.is_file():
        return None

    # Path traversal defense: even if the raw string looked benign, the
    # canonical form must live under the user's home tree. ``is_relative_to``
    # is Python 3.9+ and is the documented safe primitive for this.
    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        return None
    try:
        if not canonical.is_relative_to(home):
            return None
    except ValueError:
        # ``is_relative_to`` raises on some legacy platforms; treat as
        # rejection rather than crash.
        return None

    return str(canonical)


def _render_payload_block(payload: Any, *, screenshot_validated: str | None) -> str:
    """Render the inner ``<payload>...</payload>`` element.

    Returns the full ``<payload>...</payload>`` string, not just the inner
    children. Empty / None / non-mapping payloads collapse to
    ``<payload></payload>`` (a single self-closing-equivalent line).

    ``screenshot_validated`` is the canonical, safety-checked path or
    ``None``. If ``None`` AND the payload contains a ``screenshot_path``
    key, that key is STRIPPED from the rendered output — we never emit a
    dangling / unsafe path. If a valid canonical path is provided, it
    OVERRIDES whatever the raw payload had under ``screenshot_path`` so
    the rendered string matches exactly what passed validation.
    """
    if not payload or not isinstance(payload, Mapping):
        if screenshot_validated:
            # Edge case: payload is empty but caller provided a validated
            # path. Emit a minimal block carrying just the screenshot key
            # so the marker has something to reference.
            lines = ["  <payload>"]
            safe_val = xml_escape(screenshot_validated)
            lines.append(
                f"    <{_SCREENSHOT_PAYLOAD_KEY}>{safe_val}</{_SCREENSHOT_PAYLOAD_KEY}>"
            )
            lines.append("  </payload>")
            return "\n".join(lines)
        return "  <payload></payload>"

    lines = ["  <payload>"]
    for k, v in payload.items():
        # Screenshot key is handled specially below — skip the natural
        # render so we always emit the validated canonical form (or
        # nothing). This keeps the inner string consistent with what
        # passed the safety check rather than the raw input.
        if k == _SCREENSHOT_PAYLOAD_KEY:
            continue
        # Strip accessibility-tree fields while retaining explicit contextual
        # fields such as ocr_text, window_title and url.
        if k in _AX_PAYLOAD_KEYS_STRIPPED:
            continue
        safe_key = _sanitize_key(k)
        # Value: stringify (dict/list → compact JSON, None → empty,
        # primitives → str) then XML-escape so user-controlled bytes
        # cannot break the envelope.
        safe_val = xml_escape(_stringify_value(v))
        lines.append(f"    <{safe_key}>{safe_val}</{safe_key}>")
    # Emit the validated screenshot key last so it sits at a predictable
    # spot — useful when humans read the prompt during debugging.
    if screenshot_validated:
        safe_val = xml_escape(screenshot_validated)
        lines.append(
            f"    <{_SCREENSHOT_PAYLOAD_KEY}>{safe_val}</{_SCREENSHOT_PAYLOAD_KEY}>"
        )
    lines.append("  </payload>")
    return "\n".join(lines)


def _render_template(template: str, event: Mapping[str, Any]) -> str:
    """Substitute ``{{ event.X }}`` / ``{{ payload.X }}`` placeholders.

    Rules:
      * Top-level only — ``payload.user.id`` is not navigated; the
        placeholder is left literal so an agent reader can debug.
      * Missing top-level keys render to empty string.
      * Unknown namespaces (e.g. ``{{ rule.id }}``) are left literal so
        a malformed rule is observable rather than silently empty.
    """
    payload = event.get("payload") or {}
    if not isinstance(payload, Mapping):
        payload = {}

    def repl(m: "re.Match[str]") -> str:
        path = m.group(1)
        parts = path.split(".")
        # Single-segment paths (e.g. {{ payload }}) — not supported, leave
        # literal so it's debuggable.
        if len(parts) == 1:
            return m.group(0)
        ns, key, *rest = parts
        # Nested paths like payload.user.id are left literal.
        if rest:
            return m.group(0)
        if ns == "payload":
            if key in _AX_PAYLOAD_KEYS_STRIPPED:
                return ""
            # Same stringify policy as XML rendering — dict/list values
            # become compact JSON instead of Python repr, None becomes
            # empty string. The output is NOT XML-escaped because the
            # instruction body is prose for the agent (see module docstring).
            return "" if key not in payload else _stringify_value(payload.get(key))
        if ns == "event":
            # event.payload would be ambiguous (we already namespace via
            # payload.X) — but for consistency we go through _stringify_value
            # so dict/list event-level fields don't render as Python repr.
            return "" if key not in event else _stringify_value(event.get(key))
        # Unknown namespace — leave literal.
        return m.group(0)

    return _TEMPLATE_RE.sub(repl, template)


def build(event: Mapping[str, Any], rule: Any) -> str:
    """Build the XML prompt string from an event envelope + a rule.

    Args:
        event: A mapping with optional keys ``source``, ``type``, ``time``
            and ``payload`` (a nested mapping). Missing top-level fields
            render as empty tags rather than raising.
        rule: Any object exposing ``.id`` (str) and ``.prompt`` (str).
            ``rule.prompt`` may contain ``{{ payload.X }}`` / ``{{ event.X }}``
            placeholders, which are substituted from ``event``.

    Returns:
        A two-block XML string: ``<event>...</event>\\n<instruction>...
        </instruction>``. Values inside ``<event>`` are XML-escaped;
        the rendered ``<instruction>`` body is NOT escaped (it's prose
        for the agent, not data).
    """
    source = "" if event.get("source") is None else str(event.get("source", ""))
    etype = "" if event.get("type") is None else str(event.get("type", ""))
    fired_at = "" if event.get("time") is None else str(event.get("time", ""))
    rule_id = "" if getattr(rule, "id", None) is None else str(rule.id)
    template = "" if getattr(rule, "prompt", None) is None else str(rule.prompt)

    # Screenshot pre-flight: pull the raw value (if any), run it through
    # safety checks, and feed only the validated canonical form into the
    # payload renderer. Invalid paths are silently dropped — no marker,
    # no payload field. See ``_validate_screenshot_path`` for the rules.
    payload_obj = event.get("payload")
    raw_screenshot = (
        payload_obj.get(_SCREENSHOT_PAYLOAD_KEY)
        if isinstance(payload_obj, Mapping)
        else None
    )
    screenshot_validated = _validate_screenshot_path(raw_screenshot)

    # Each event field gets escaped because it could carry user-controlled
    # content (e.g. type strings from external integrations).
    payload_block = _render_payload_block(
        payload_obj, screenshot_validated=screenshot_validated
    )

    # The marker sits OUTSIDE <payload> but INSIDE <event> so rule prompts
    # can reference a stable top-level signal ("you have a screenshot
    # available") without inspecting nested payload structure. Only
    # emitted when a path passes every safety check.
    marker_line = (
        "  <screenshot_available>true</screenshot_available>\n"
        if screenshot_validated
        else ""
    )

    event_block = (
        "<event>\n"
        f"  <source>{xml_escape(source)}</source>\n"
        f"  <type>{xml_escape(etype)}</type>\n"
        f"  <fired_at>{xml_escape(fired_at)}</fired_at>\n"
        f"  <rule_id>{xml_escape(rule_id)}</rule_id>\n"
        f"{payload_block}\n"
        f"{marker_line}"
        "</event>"
    )

    rendered_prompt = _render_template(template, event)
    instruction_block = "<instruction>\n" f"{rendered_prompt}\n" "</instruction>"

    return f"{event_block}\n{instruction_block}"


__all__ = ["build"]
