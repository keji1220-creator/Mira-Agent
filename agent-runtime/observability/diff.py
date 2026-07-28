"""Unified-diff HTML rendering.

Used by the editor's ``Compare with v.N`` link. We render a unified diff
between two version contents using ``difflib.unified_diff``, then wrap
each line in a ``<span>`` colored by hunk role:

* ``+`` (added)         → green
* ``-`` (removed)       → red
* ``@@`` (hunk header)  → muted blue
* anything else (ctx)   → default text color

No external CSS dependency: the styles are inlined so the diff renders
correctly even if the editor's stylesheet doesn't load.

The output is a single ``<pre>`` block with inlined styles. The caller
is responsible for the surrounding page chrome.

Adds memory-pack (3-blob) + trigger-yaml diff helpers. Both reuse
``unified_diff_lines`` / ``render_unified_diff_html`` so the visual
treatment stays identical to SP / tool description diffs — only the
input shape changes.
"""

from __future__ import annotations

import difflib
import html
from typing import Dict, Iterable, List, Mapping, Optional

# Inlined per-line styles. Background colors are deliberately light so
# the diff is readable in both light and dark editor themes.
_STYLE_ADD = "background:#e6ffec;color:#1a7f37;display:block;"
_STYLE_DEL = "background:#ffebe9;color:#cf222e;display:block;"
_STYLE_HDR = "color:#0969da;display:block;"
_STYLE_CTX = "display:block;"
_PRE_STYLE = (
    "font-family:ui-monospace,SFMono-Regular,Consolas,Liberation Mono,"
    "monospace;font-size:13px;line-height:1.5;"
    "background:#f6f8fa;padding:12px;border:1px solid #d0d7de;"
    "border-radius:6px;overflow-x:auto;white-space:pre;margin:0;"
)


def unified_diff_lines(
    a: str,
    b: str,
    *,
    fromfile: str = "a",
    tofile: str = "b",
    n: int = 3,
) -> List[str]:
    """Return ``difflib.unified_diff`` output as a list of strings (no newlines).

    Split on the canonical ``splitlines()`` boundary so a trailing ``\\n``
    in *a* or *b* doesn't produce a spurious empty-tail context line.
    Pure helper — separated from HTML rendering so tests can assert on
    the textual diff without parsing markup.
    """
    a_lines = a.splitlines()
    b_lines = b.splitlines()
    gen = difflib.unified_diff(
        a_lines, b_lines,
        fromfile=fromfile, tofile=tofile,
        n=n, lineterm="",
    )
    return list(gen)


def _classify(line: str) -> str:
    """Return the inline style for a single diff line."""
    if line.startswith("+++") or line.startswith("---"):
        # file header — style as muted blue
        return _STYLE_HDR
    if line.startswith("@@"):
        return _STYLE_HDR
    if line.startswith("+"):
        return _STYLE_ADD
    if line.startswith("-"):
        return _STYLE_DEL
    return _STYLE_CTX


def render_unified_diff_html(
    a: str,
    b: str,
    *,
    fromfile: str = "a",
    tofile: str = "b",
    n: int = 3,
) -> str:
    """Render *a* → *b* as a unified-diff HTML block.

    Returns a self-contained ``<pre>...</pre>`` element with inlined
    styles. Embedder is responsible for the rest of the page.

    Empty diff (identical content) renders the textual marker
    ``"(no changes)"`` inside the pre block — that's friendlier than an
    empty block that looks like a render failure.
    """
    raw = unified_diff_lines(a, b, fromfile=fromfile, tofile=tofile, n=n)
    if not raw:
        return (
            f'<pre style="{_PRE_STYLE}">'
            '<span style="color:#6e7781;">(no changes)</span></pre>'
        )
    rendered: List[str] = [f'<pre style="{_PRE_STYLE}">']
    for line in raw:
        style = _classify(line)
        # html.escape covers <, >, &, " — we keep \n out of the input
        # via splitlines() above.
        rendered.append(
            f'<span style="{style}">{html.escape(line)}</span>'
        )
    rendered.append("</pre>")
    return "".join(rendered)


def render_diff_page(
    a: str,
    b: str,
    *,
    title: str,
    fromfile: str,
    tofile: str,
    back_url: str,
) -> str:
    """Render a full diff page (chrome + diff block).

    Used by ``/diff/sp/<a>..<b>`` and ``/diff/tool/<a>..<b>`` GET handlers.
    """
    body = render_unified_diff_html(a, b, fromfile=fromfile, tofile=tofile)
    safe_title = html.escape(title)
    safe_back = html.escape(back_url)
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<title>{safe_title}</title>"
        "<style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
        "max-width:1100px;margin:24px auto;padding:0 16px;color:#1f2328;}"
        "a{color:#0969da;text-decoration:none;}"
        "a:hover{text-decoration:underline;}"
        "h1{font-size:20px;margin:0 0 16px;}"
        "h2{font-size:15px;margin:24px 0 8px;color:#656d76;}"
        ".nav{margin-bottom:16px;font-size:14px;color:#656d76;}"
        "</style></head><body>"
        f'<div class="nav"><a href="{safe_back}">&larr; back</a></div>'
        f"<h1>{safe_title}</h1>"
        f"{body}"
        "</body></html>"
    )


# ─────────────────────────────────────────────────────────────────────────
# Memory-pack (3-blob) + trigger-yaml diff helpers
# ─────────────────────────────────────────────────────────────────────────

# Canonical blob order for memory pack diffs. Kept in this module (not in
# storage) because the editor / diff UI is the only consumer that cares
# about visual ordering — storage doesn't have an opinion on field order.
MEMORY_PACK_BLOBS = ("memory_md", "user_md", "soul_md")


def diff_memory_pack(
    snapshot_a: Mapping[str, str],
    snapshot_b: Mapping[str, str],
) -> Dict[str, str]:
    """Return a per-blob unified diff for a memory_snapshots pair.

    Inputs are dicts shaped like the rows returned by
    ``storage.get_active_version(kind='memory_snapshot')`` — they should
    expose ``memory_md`` / ``user_md`` / ``soul_md`` keys. Missing keys
    are treated as the empty string (so a snapshot that omits one blob
    diffs cleanly against one that includes it).

    The return value is a dict ``{blob_name: unified_diff_text}`` —
    callers (``render_diff_memory_page`` below or test code) own the
    presentation. Each diff is the textual unified diff (newline-joined),
    not HTML, so tests can assert on raw markers without parsing.
    """
    out: Dict[str, str] = {}
    for blob in MEMORY_PACK_BLOBS:
        a = str(snapshot_a.get(blob, "") or "")
        b = str(snapshot_b.get(blob, "") or "")
        lines = unified_diff_lines(
            a, b,
            fromfile=f"a/{blob}",
            tofile=f"b/{blob}",
        )
        out[blob] = "\n".join(lines)
    return out


def diff_trigger_yaml(a: str, b: str) -> str:
    """Return the textual unified diff between two ``triggers.yaml`` blobs.

    Thin wrapper around :func:`unified_diff_lines` with fixed
    ``a/triggers.yaml`` / ``b/triggers.yaml`` file headers. Kept separate
    from ``unified_diff_lines`` so the editor / API callers don't need to
    remember the canonical filename labels.
    """
    lines = unified_diff_lines(
        a, b,
        fromfile="a/triggers.yaml",
        tofile="b/triggers.yaml",
    )
    return "\n".join(lines)


def render_memory_pack_diff_html(
    snapshot_a: Mapping[str, str],
    snapshot_b: Mapping[str, str],
    *,
    labels: Optional[Mapping[str, str]] = None,
) -> str:
    """Render the 3-blob memory pack diff as stacked ``<h2>+<pre>`` blocks.

    Each blob (MEMORY.md / USER.md / SOUL.md) gets its own labeled
    unified-diff block. Blobs with no changes render the friendly
    ``(no changes)`` marker so the operator can see *which* parts of the
    pack changed at a glance.

    ``labels`` overrides the displayed name per blob (default uppercase
    ``.md`` form: ``MEMORY.md`` / ``USER.md`` / ``SOUL.md``).
    """
    label_map: Dict[str, str] = {
        "memory_md": "MEMORY.md",
        "user_md": "USER.md",
        "soul_md": "SOUL.md",
    }
    if labels:
        label_map.update(labels)
    parts: List[str] = []
    for blob in MEMORY_PACK_BLOBS:
        a = str(snapshot_a.get(blob, "") or "")
        b = str(snapshot_b.get(blob, "") or "")
        safe_label = html.escape(label_map.get(blob, blob))
        parts.append(f"<h2>{safe_label}</h2>")
        parts.append(render_unified_diff_html(
            a, b,
            fromfile=f"a/{label_map.get(blob, blob)}",
            tofile=f"b/{label_map.get(blob, blob)}",
        ))
    return "".join(parts)


def render_memory_diff_page(
    snapshot_a: Mapping[str, str],
    snapshot_b: Mapping[str, str],
    *,
    title: str,
    back_url: str,
) -> str:
    """Full-page memory pack diff (chrome + 3 stacked diff blocks)."""
    body = render_memory_pack_diff_html(snapshot_a, snapshot_b)
    safe_title = html.escape(title)
    safe_back = html.escape(back_url)
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<title>{safe_title}</title>"
        "<style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
        "max-width:1100px;margin:24px auto;padding:0 16px;color:#1f2328;}"
        "a{color:#0969da;text-decoration:none;}"
        "a:hover{text-decoration:underline;}"
        "h1{font-size:20px;margin:0 0 16px;}"
        "h2{font-size:15px;margin:24px 0 8px;color:#656d76;}"
        ".nav{margin-bottom:16px;font-size:14px;color:#656d76;}"
        "</style></head><body>"
        f'<div class="nav"><a href="{safe_back}">&larr; back</a></div>'
        f"<h1>{safe_title}</h1>"
        f"{body}"
        "</body></html>"
    )


def render_trigger_diff_page(
    a: str,
    b: str,
    *,
    title: str,
    back_url: str,
) -> str:
    """Full-page trigger yaml diff (chrome + one unified-diff block)."""
    return render_diff_page(
        a, b,
        title=title,
        fromfile="a/triggers.yaml",
        tofile="b/triggers.yaml",
        back_url=back_url,
    )
