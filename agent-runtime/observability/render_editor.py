"""HTML templates for the SP/Tool editor UI.

Single-file f-string templates. We deliberately keep zero external
template-engine dependency (no jinja2) because the editor is a local-only
admin surface — fewer moving parts == fewer drift surfaces. Every render
function returns a complete ``<html>`` document.

CSS is inlined for the same reason and styled to match the existing
``trace_server`` page chrome when possible: same body font stack,
same accent color, same border-radius. The editor is meant to feel like
one tool, not two.
"""

from __future__ import annotations

import html
import json
import time
from typing import Any, Dict, List, Optional

_COMMON_STYLE = """
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  max-width: 1100px;
  margin: 24px auto;
  padding: 0 16px;
  color: #1f2328;
  background: #ffffff;
}
a { color: #0969da; text-decoration: none; }
a:hover { text-decoration: underline; }
h1 { font-size: 22px; margin: 0 0 12px; }
h2 { font-size: 16px; margin: 24px 0 8px; color: #656d76; }
.nav { margin-bottom: 16px; font-size: 14px; color: #656d76; }
.nav a { margin-right: 12px; }
table { border-collapse: collapse; width: 100%; font-size: 14px; }
th, td {
  padding: 8px 10px; text-align: left;
  border-bottom: 1px solid #d8dee4;
}
th { color: #57606a; font-weight: 600; }
tr:hover { background: #f6f8fa; }
.muted { color: #6e7781; font-size: 12px; }
textarea {
  width: 100%; min-height: 360px;
  font-family: ui-monospace, SFMono-Regular, Consolas, "Liberation Mono", monospace;
  font-size: 13px; line-height: 1.5;
  padding: 12px;
  border: 1px solid #d0d7de;
  border-radius: 6px;
  resize: vertical;
  box-sizing: border-box;
}
input[type="text"], input[type="number"] {
  padding: 6px 8px; border: 1px solid #d0d7de; border-radius: 6px;
  font-family: inherit; font-size: 14px;
}
button {
  padding: 8px 14px; border: 1px solid #d0d7de; border-radius: 6px;
  background: #f6f8fa; color: #1f2328; font: inherit; cursor: pointer;
  margin-right: 8px;
}
button.primary { background: #1f883d; color: #ffffff; border-color: #1f883d; }
button.primary:hover { background: #1a7f37; }
button.danger  { background: #cf222e; color: #ffffff; border-color: #cf222e; }
button.danger:hover  { background: #a40e26; }
.row { display: flex; gap: 24px; align-items: flex-start; }
.col-main { flex: 1 1 0%; min-width: 0; }
.col-side { flex: 0 0 320px; max-width: 320px; }
.version-row {
  padding: 8px 0; border-bottom: 1px solid #eaeef2;
  font-size: 13px;
}
.status-pill {
  display: inline-block; padding: 1px 8px; border-radius: 99px;
  font-size: 11px; font-weight: 600;
  text-transform: uppercase; letter-spacing: 0.04em;
}
.status-draft    { background: #fff8c5; color: #9a6700; }
.status-active   { background: #dafbe1; color: #1a7f37; }
.status-archived { background: #d0d7de; color: #57606a; }
.msg-area { min-height: 24px; margin: 12px 0; color: #1f883d; font-size: 13px; }
.msg-area.err { color: #cf222e; }
.kbd {
  font-family: ui-monospace, monospace; background: #f6f8fa;
  padding: 1px 5px; border-radius: 4px; border: 1px solid #d0d7de;
  font-size: 12px;
}
""".strip()


def _layout(*, title: str, body: str, breadcrumb_html: str = "") -> str:
    """Wrap a body fragment in the standard editor page chrome."""
    safe_title = html.escape(title)
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<title>{safe_title}</title>"
        f"<style>{_COMMON_STYLE}</style>"
        "</head><body>"
        f'<div class="nav">{breadcrumb_html}</div>'
        f"<h1>{safe_title}</h1>"
        f"{body}"
        "</body></html>"
    )


def _fmt_ts(ms: Optional[int]) -> str:
    if ms is None:
        return "(never)"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ms / 1000))


def _status_pill(status: str) -> str:
    cls = f"status-{html.escape(status)}"
    return f'<span class="status-pill {cls}">{html.escape(status)}</span>'


def render_editor_index() -> str:
    """GET /editor — top-level index showing the 4 kinds.

    All four kinds share the same draft/activate/archive contract; only the
    input shape (textarea count + UI affordances) differs per kind.
    """
    body = (
        "<p>Edit agent-editable components. Each row links to a list view"
        " where you can browse versions, save drafts, and promote the"
        " active pointer.</p>"
        "<table><thead><tr>"
        "<th>Kind</th><th>What it controls</th><th>Status</th>"
        "</tr></thead><tbody>"
        "<tr><td><a href=\"/editor/sp\">SP layers</a></td>"
        "<td>System-prompt building blocks injected into every agent run.</td>"
        "<td>live</td></tr>"
        "<tr><td><a href=\"/editor/tool\">Tool descriptions</a></td>"
        "<td>How each tool advertises itself to the LLM.</td>"
        "<td>live</td></tr>"
        "<tr><td><a href=\"/editor/memory\">Memory</a></td>"
        "<td>MEMORY.md / USER.md / SOUL.md persistent context.</td>"
        "<td>live</td></tr>"
        "<tr><td><a href=\"/editor/trigger\">Triggers</a></td>"
        "<td>Proactive surface rules (triggers.yaml).</td>"
        "<td>live</td></tr>"
        "</tbody></table>"
    )
    return _layout(
        title="Trace editor",
        body=body,
        breadcrumb_html='<a href="/">trace</a> / editor',
    )


def render_sp_list(layers: List[Dict[str, Any]]) -> str:
    """GET /editor/sp — list all SP layers."""
    if not layers:
        body = (
            "<p>No SP layers in the database. The bootstrap should have"
            " imported in-tree constants on daemon start —"
            " check daemon logs for "
            "<span class=\"kbd\">sync_in_tree_constants_to_sp_versions</span>"
            " output.</p>"
        )
        return _layout(
            title="SP layers",
            body=body,
            breadcrumb_html='<a href="/">trace</a> / <a href="/editor">editor</a> / sp',
        )
    rows: List[str] = []
    for layer in layers:
        name = layer["layer_name"]
        active_id = layer.get("active_version_id")
        author = layer.get("active_author") or "-"
        note = layer.get("active_note") or ""
        when = _fmt_ts(layer.get("active_created_at_ms"))
        cnt = layer.get("version_count", 0)
        active_cell = (
            f"v.{active_id} by {html.escape(str(author))}"
            if active_id is not None else "<span class=\"muted\">(none)</span>"
        )
        rows.append(
            "<tr>"
            f"<td><a href=\"/editor/sp/{html.escape(name)}\">"
            f"{html.escape(name)}</a></td>"
            f"<td>{active_cell}</td>"
            f"<td>{html.escape(when)}</td>"
            f"<td>{html.escape(note[:80])}</td>"
            f"<td>{cnt}</td>"
            "</tr>"
        )
    body = (
        "<table><thead><tr>"
        "<th>Layer</th><th>Active</th><th>Activated</th>"
        "<th>Note</th><th>Versions</th>"
        "</tr></thead><tbody>"
        + "".join(rows) +
        "</tbody></table>"
    )
    return _layout(
        title="SP layers",
        body=body,
        breadcrumb_html=(
            '<a href="/">trace</a> / <a href="/editor">editor</a> / sp'
        ),
    )


def _render_history_sidebar(
    *, history: List[Dict[str, Any]], compare_url_prefix: str,
    current_active_id: Optional[int],
) -> str:
    """Render the right-rail history list shared by SP/Tool detail pages."""
    if not history:
        return "<p class=\"muted\">No history.</p>"
    items: List[str] = []
    for v in history:
        vid = v["id"]
        status = v.get("status", "")
        author = v.get("author") or "-"
        note = v.get("note") or ""
        when = _fmt_ts(v.get("created_at_ms"))
        is_active = (current_active_id == vid)
        marker = " (active)" if is_active else ""
        compare_link = ""
        if current_active_id is not None and vid != current_active_id:
            compare_link = (
                f' <a href="{compare_url_prefix}/{current_active_id}..{vid}">diff</a>'
            )
        items.append(
            '<div class="version-row">'
            f'<strong>v.{vid}</strong>{html.escape(marker)} '
            f'{_status_pill(status)}<br>'
            f'<span class="muted">{html.escape(when)} '
            f'&middot; by {html.escape(author)}</span>{compare_link}'
            + (f'<br><span>{html.escape(note[:120])}</span>' if note else '')
            + '</div>'
        )
    return "".join(items)


_POST_JS = """
function _post(url, body) {
  return fetch(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Requested-With': 'trace-platform',
    },
    body: JSON.stringify(body || {}),
  }).then(function(r){ return r.json().then(function(j){ return [r.status, j]; }); });
}
function _setMsg(text, isErr) {
  var el = document.getElementById('msg');
  el.textContent = text;
  el.className = isErr ? 'msg-area err' : 'msg-area';
}
""".strip()


_ROLLOUT_FIELDS_HTML = """
<p class="muted" style="margin-bottom:4px;">Rollout (advanced):</p>
<p>
  <label>Source filter:
    <input type="text" id="source_filter" value="*"
           style="width:160px;"
           placeholder="* (default)" />
  </label>
  &nbsp;
  <label>Rollout %:
    <input type="number" id="rollout_pct" value="100" min="0" max="100"
           style="width:80px;" />
  </label>
</p>
<p class="muted" style="font-size:12px;">
  Source filter scopes the activation to a single trace source
  (e.g. <span class="kbd">chat_voice</span>); leave as
  <span class="kbd">*</span> for cluster-wide. Rollout % is reserved
  for future per-session sampling (currently honored as on/off ≥1).
</p>
""".strip()


_ROLLOUT_JS_READ = """
function _readRollout() {
  var sf = document.getElementById('source_filter');
  var rp = document.getElementById('rollout_pct');
  var out = {};
  var sfv = sf ? (sf.value || '').trim() : '*';
  if (!sfv) sfv = '*';
  out.source_filter = sfv;
  if (rp) {
    var n = parseInt(rp.value, 10);
    if (!isNaN(n) && n >= 0 && n <= 100) { out.rollout_pct = n; }
  }
  return out;
}
""".strip()


def render_sp_editor(
    *,
    layer_name: str,
    current_content: str,
    current_active_id: Optional[int],
    current_active_note: Optional[str],
    history: List[Dict[str, Any]],
) -> str:
    """GET /editor/sp/<name> — editor textarea + history sidebar.

    The activate form now exposes two extra inputs (``source_filter`` +
    ``rollout_pct``) that flow through to the active_versions row. The
    handler accepts both as optional with safe defaults (`*` / `100`)
    so existing fetch() calls that omit them continue to work.
    """
    safe_layer = html.escape(layer_name)
    safe_layer_url = html.escape(layer_name)
    sidebar = _render_history_sidebar(
        history=history,
        compare_url_prefix="/diff/sp",
        current_active_id=current_active_id,
    )
    active_blurb = (
        f"Active: v.{current_active_id}"
        f" &mdash; {html.escape(current_active_note or '')}"
        if current_active_id is not None else
        "<span class=\"muted\">No active version (will fall back to in-tree)</span>"
    )
    js_layer = json.dumps(layer_name)
    body = f"""
<div class="muted">{active_blurb}</div>
<div id="msg" class="msg-area"></div>
<div class="row">
  <div class="col-main">
    <textarea id="content">{html.escape(current_content)}</textarea>
    <p>
      <label>Note (commit message):
        <input type="text" id="note" style="width:60%;" placeholder="e.g. tightened wording on memory rule">
      </label>
    </p>
    {_ROLLOUT_FIELDS_HTML}
    <p>
      <button class="primary" onclick="saveDraft()">Save Draft</button>
      <button onclick="saveAndPromote()">Save &amp; Promote to Active</button>
    </p>
    <p class="muted">
      Saving creates a new <span class="kbd">draft</span> row.
      Promoting flips the <span class="kbd">active_versions</span> pointer
      so the next agent run uses this version. The previous active version
      stays in the table; you can compare or revert from the history list.
    </p>
  </div>
  <div class="col-side">
    <h2>History (last {len(history)})</h2>
    {sidebar}
  </div>
</div>
<script>
{_POST_JS}
{_ROLLOUT_JS_READ}
var LAYER = {js_layer};
function saveDraft() {{
  var c = document.getElementById('content').value;
  var n = document.getElementById('note').value;
  _post('/api/sp/' + encodeURIComponent(LAYER) + '/draft', {{content: c, note: n}})
    .then(function(pair){{
      var status = pair[0], j = pair[1];
      if (status !== 200) {{ _setMsg('Error ' + status + ': ' + (j.error||''), true); return; }}
      _setMsg('Saved as v.' + j.version_id + (j.existing ? ' (existing, no new row)' : ' (new draft)'));
    }}).catch(function(e){{ _setMsg('Network error: ' + e, true); }});
}}
function saveAndPromote() {{
  var c = document.getElementById('content').value;
  var n = document.getElementById('note').value;
  _post('/api/sp/' + encodeURIComponent(LAYER) + '/draft', {{content: c, note: n}})
    .then(function(pair){{
      var status = pair[0], j = pair[1];
      if (status !== 200) {{ _setMsg('Save error ' + status + ': ' + (j.error||''), true); return null; }}
      var promoteBody = _readRollout();
      promoteBody.version_id = j.version_id;
      return _post('/api/sp/' + encodeURIComponent(LAYER) + '/activate', promoteBody);
    }}).then(function(pair){{
      if (!pair) return;
      var status = pair[0], j = pair[1];
      if (status !== 200) {{ _setMsg('Promote error ' + status + ': ' + (j.error||''), true); return; }}
      _setMsg('Promoted to active. Reloading...');
      setTimeout(function(){{ location.reload(); }}, 600);
    }}).catch(function(e){{ _setMsg('Network error: ' + e, true); }});
}}
</script>
""".strip()
    return _layout(
        title=f"SP: {safe_layer}",
        body=body,
        breadcrumb_html=(
            '<a href="/">trace</a> / <a href="/editor">editor</a> / '
            f'<a href="/editor/sp">sp</a> / {safe_layer}'
        ),
    )


def render_tool_list(tools: List[Dict[str, Any]]) -> str:
    """GET /editor/tool — list all tools."""
    if not tools:
        body = (
            "<p>No tool descriptions in the database. The bootstrap"
            " imports them on daemon start —"
            " check daemon logs.</p>"
        )
        return _layout(
            title="Tool descriptions",
            body=body,
            breadcrumb_html=(
                '<a href="/">trace</a> / <a href="/editor">editor</a> / tool'
            ),
        )
    rows: List[str] = []
    for tool in tools:
        name = tool["tool_name"]
        active_id = tool.get("active_version_id")
        author = tool.get("active_author") or "-"
        note = tool.get("active_note") or ""
        when = _fmt_ts(tool.get("active_created_at_ms"))
        cnt = tool.get("version_count", 0)
        active_cell = (
            f"v.{active_id} by {html.escape(str(author))}"
            if active_id is not None else "<span class=\"muted\">(none)</span>"
        )
        rows.append(
            "<tr>"
            f"<td><a href=\"/editor/tool/{html.escape(name)}\">"
            f"{html.escape(name)}</a></td>"
            f"<td>{active_cell}</td>"
            f"<td>{html.escape(when)}</td>"
            f"<td>{html.escape(note[:80])}</td>"
            f"<td>{cnt}</td>"
            "</tr>"
        )
    body = (
        "<table><thead><tr>"
        "<th>Tool</th><th>Active</th><th>Activated</th>"
        "<th>Note</th><th>Versions</th>"
        "</tr></thead><tbody>"
        + "".join(rows) +
        "</tbody></table>"
    )
    return _layout(
        title="Tool descriptions",
        body=body,
        breadcrumb_html=(
            '<a href="/">trace</a> / <a href="/editor">editor</a> / tool'
        ),
    )


def render_tool_editor(
    *,
    tool_name: str,
    current_description: str,
    current_schema_json: str,
    current_active_id: Optional[int],
    current_active_note: Optional[str],
    history: List[Dict[str, Any]],
) -> str:
    """GET /editor/tool/<name> — tool description editor."""
    safe_tool = html.escape(tool_name)
    sidebar = _render_history_sidebar(
        history=history,
        compare_url_prefix="/diff/tool",
        current_active_id=current_active_id,
    )
    active_blurb = (
        f"Active: v.{current_active_id}"
        f" &mdash; {html.escape(current_active_note or '')}"
        if current_active_id is not None else
        "<span class=\"muted\">No active version (will fall back to in-tree)</span>"
    )
    js_tool = json.dumps(tool_name)
    body = f"""
<div class="muted">{active_blurb}</div>
<div id="msg" class="msg-area"></div>
<div class="row">
  <div class="col-main">
    <h2>Description (advertised to the LLM)</h2>
    <textarea id="content">{html.escape(current_description)}</textarea>
    <h2>Schema JSON (read-only; bumps create a new version)</h2>
    <textarea id="schema" style="min-height:200px;" readonly>{html.escape(current_schema_json)}</textarea>
    <p>
      <label>Note (commit message):
        <input type="text" id="note" style="width:60%;" placeholder="e.g. clarify when to use this tool">
      </label>
    </p>
    {_ROLLOUT_FIELDS_HTML}
    <p>
      <button class="primary" onclick="saveDraft()">Save Draft</button>
      <button onclick="saveAndPromote()">Save &amp; Promote to Active</button>
    </p>
    <p class="muted">
      Editing the description creates a new <span class="kbd">tool_sp_versions</span>
      row. The schema is captured verbatim from the registered tool
      definition; structural edits require a code change.
    </p>
  </div>
  <div class="col-side">
    <h2>History (last {len(history)})</h2>
    {sidebar}
  </div>
</div>
<script>
{_POST_JS}
{_ROLLOUT_JS_READ}
var TOOL = {js_tool};
function saveDraft() {{
  var c = document.getElementById('content').value;
  var n = document.getElementById('note').value;
  _post('/api/tool/' + encodeURIComponent(TOOL) + '/draft', {{content: c, note: n}})
    .then(function(pair){{
      var status = pair[0], j = pair[1];
      if (status !== 200) {{ _setMsg('Error ' + status + ': ' + (j.error||''), true); return; }}
      _setMsg('Saved as v.' + j.version_id + (j.existing ? ' (existing, no new row)' : ' (new draft)'));
    }}).catch(function(e){{ _setMsg('Network error: ' + e, true); }});
}}
function saveAndPromote() {{
  var c = document.getElementById('content').value;
  var n = document.getElementById('note').value;
  _post('/api/tool/' + encodeURIComponent(TOOL) + '/draft', {{content: c, note: n}})
    .then(function(pair){{
      var status = pair[0], j = pair[1];
      if (status !== 200) {{ _setMsg('Save error ' + status + ': ' + (j.error||''), true); return null; }}
      var promoteBody = _readRollout();
      promoteBody.version_id = j.version_id;
      return _post('/api/tool/' + encodeURIComponent(TOOL) + '/activate', promoteBody);
    }}).then(function(pair){{
      if (!pair) return;
      var status = pair[0], j = pair[1];
      if (status !== 200) {{ _setMsg('Promote error ' + status + ': ' + (j.error||''), true); return; }}
      _setMsg('Promoted to active. Reloading...');
      setTimeout(function(){{ location.reload(); }}, 600);
    }}).catch(function(e){{ _setMsg('Network error: ' + e, true); }});
}}
</script>
""".strip()
    return _layout(
        title=f"Tool: {safe_tool}",
        body=body,
        breadcrumb_html=(
            '<a href="/">trace</a> / <a href="/editor">editor</a> / '
            f'<a href="/editor/tool">tool</a> / {safe_tool}'
        ),
    )


def render_error_page(*, status: int, title: str, detail: str) -> str:
    """Generic error page rendered by editor handlers on 4xx/5xx GETs."""
    safe_detail = html.escape(detail)
    body = (
        f"<p><strong>HTTP {status}</strong></p>"
        f"<p>{safe_detail}</p>"
        '<p><a href="/editor">Back to editor</a></p>'
    )
    return _layout(title=title, body=body)


# ─────────────────────────────────────────────────────────────────────────
# Memory + Trigger editors
#
# Both follow the SP editor template:
#   - Active version blurb at top
#   - msg-area for fetch() feedback
#   - Main column: textarea(s) + note + rollout + buttons
#   - Side column: history sidebar with diff links
#
# Differences:
#   - Memory editor has THREE textareas (MEMORY/USER/SOUL) and POSTs an
#     object with `memory_md` / `user_md` / `soul_md` fields.
#   - Trigger editor has ONE big yaml textarea; POSTs `yaml_content`.
# ─────────────────────────────────────────────────────────────────────────


def _render_memory_history_sidebar(
    *, history: List[Dict[str, Any]], current_active_id: Optional[int],
) -> str:
    """Sidebar for memory_snapshots history.

    Memory diff URL shape: ``/diff/memory?from=<a>&to=<b>`` (query-string,
    not path-segment). We render it manually instead of reusing
    ``_render_history_sidebar`` because that helper hard-codes the
    ``/diff/<kind>/<a>..<b>`` shape that doesn't match the singleton-kind
    query API.
    """
    if not history:
        return "<p class=\"muted\">No history.</p>"
    items: List[str] = []
    for v in history:
        vid = v["id"]
        status = v.get("status", "")
        author = v.get("author") or "-"
        note = v.get("note") or ""
        when = _fmt_ts(v.get("created_at_ms"))
        is_active = (current_active_id == vid)
        marker = " (active)" if is_active else ""
        compare_link = ""
        if current_active_id is not None and vid != current_active_id:
            compare_link = (
                f' <a href="/diff/memory?from={current_active_id}&to={vid}">diff</a>'
            )
        items.append(
            '<div class="version-row">'
            f'<strong>v.{vid}</strong>{html.escape(marker)} '
            f'{_status_pill(status)}<br>'
            f'<span class="muted">{html.escape(when)} '
            f'&middot; by {html.escape(author)}</span>{compare_link}'
            + (f'<br><span>{html.escape(note[:120])}</span>' if note else '')
            + '</div>'
        )
    return "".join(items)


def _render_trigger_history_sidebar(
    *, history: List[Dict[str, Any]], current_active_id: Optional[int],
) -> str:
    """Same shape as memory sidebar but diff URL = /diff/trigger?from=&to=."""
    if not history:
        return "<p class=\"muted\">No history.</p>"
    items: List[str] = []
    for v in history:
        vid = v["id"]
        status = v.get("status", "")
        author = v.get("author") or "-"
        note = v.get("note") or ""
        when = _fmt_ts(v.get("created_at_ms"))
        is_active = (current_active_id == vid)
        marker = " (active)" if is_active else ""
        compare_link = ""
        if current_active_id is not None and vid != current_active_id:
            compare_link = (
                f' <a href="/diff/trigger?from={current_active_id}&to={vid}">diff</a>'
            )
        items.append(
            '<div class="version-row">'
            f'<strong>v.{vid}</strong>{html.escape(marker)} '
            f'{_status_pill(status)}<br>'
            f'<span class="muted">{html.escape(when)} '
            f'&middot; by {html.escape(author)}</span>{compare_link}'
            + (f'<br><span>{html.escape(note[:120])}</span>' if note else '')
            + '</div>'
        )
    return "".join(items)


def render_memory_editor(
    *,
    current_memory_md: str,
    current_user_md: str,
    current_soul_md: str,
    current_active_id: Optional[int],
    current_active_note: Optional[str],
    history: List[Dict[str, Any]],
) -> str:
    """GET /editor/memory — 3-blob memory pack editor.

    Three independent textareas (MEMORY.md / USER.md / SOUL.md) plus the
    standard note + rollout + draft/promote buttons. POSTs go to
    ``/api/memory/draft`` and ``/api/memory/activate``.

    A single submit creates one ``memory_snapshots`` row (composite hash
    over all 3 blobs), matching the storage contract. The user can edit
    only one blob and leave the others untouched; the unchanged blobs
    are passed through from the active version's content.
    """
    sidebar = _render_memory_history_sidebar(
        history=history,
        current_active_id=current_active_id,
    )
    active_blurb = (
        f"Active: v.{current_active_id}"
        f" &mdash; {html.escape(current_active_note or '')}"
        if current_active_id is not None else
        "<span class=\"muted\">No active memory snapshot (the agent has no "
        "persistent memory pack until you save one)</span>"
    )
    body = f"""
<div class="muted">{active_blurb}</div>
<div id="msg" class="msg-area"></div>
<div class="row">
  <div class="col-main">
    <h2>MEMORY.md (long-term knowledge graph)</h2>
    <textarea id="memory_md" style="min-height:200px;">{html.escape(current_memory_md)}</textarea>
    <h2>USER.md (who the user is + their preferences)</h2>
    <textarea id="user_md" style="min-height:200px;">{html.escape(current_user_md)}</textarea>
    <h2>SOUL.md (agent identity / persona)</h2>
    <textarea id="soul_md" style="min-height:200px;">{html.escape(current_soul_md)}</textarea>
    <p>
      <label>Note (commit message):
        <input type="text" id="note" style="width:60%;"
               placeholder="e.g. added project_x summary to MEMORY">
      </label>
    </p>
    {_ROLLOUT_FIELDS_HTML}
    <p>
      <button class="primary" onclick="saveDraft()">Save Draft</button>
      <button onclick="saveAndPromote()">Save &amp; Promote to Active</button>
    </p>
    <p class="muted">
      Saving creates one new <span class="kbd">memory_snapshots</span>
      row covering all three blobs (composite hash; identical content
      across all three is deduped). Promote flips the
      <span class="kbd">active_versions</span> pointer so the next agent
      run reads from this snapshot.
    </p>
  </div>
  <div class="col-side">
    <h2>History (last {len(history)})</h2>
    {sidebar}
  </div>
</div>
<script>
{_POST_JS}
{_ROLLOUT_JS_READ}
function _readMemoryPack() {{
  return {{
    memory_md: document.getElementById('memory_md').value,
    user_md: document.getElementById('user_md').value,
    soul_md: document.getElementById('soul_md').value,
    note: document.getElementById('note').value,
  }};
}}
function saveDraft() {{
  _post('/api/memory/draft', _readMemoryPack())
    .then(function(pair){{
      var status = pair[0], j = pair[1];
      if (status !== 200) {{ _setMsg('Error ' + status + ': ' + (j.error||''), true); return; }}
      _setMsg('Saved as v.' + j.version_id + (j.existing ? ' (existing, no new row)' : ' (new draft)'));
    }}).catch(function(e){{ _setMsg('Network error: ' + e, true); }});
}}
function saveAndPromote() {{
  _post('/api/memory/draft', _readMemoryPack())
    .then(function(pair){{
      var status = pair[0], j = pair[1];
      if (status !== 200) {{ _setMsg('Save error ' + status + ': ' + (j.error||''), true); return null; }}
      var promoteBody = _readRollout();
      promoteBody.version_id = j.version_id;
      return _post('/api/memory/activate', promoteBody);
    }}).then(function(pair){{
      if (!pair) return;
      var status = pair[0], j = pair[1];
      if (status !== 200) {{ _setMsg('Promote error ' + status + ': ' + (j.error||''), true); return; }}
      _setMsg('Promoted to active. Reloading...');
      setTimeout(function(){{ location.reload(); }}, 600);
    }}).catch(function(e){{ _setMsg('Network error: ' + e, true); }});
}}
</script>
""".strip()
    return _layout(
        title="Memory: MEMORY.md / USER.md / SOUL.md",
        body=body,
        breadcrumb_html=(
            '<a href="/">trace</a> / <a href="/editor">editor</a> / memory'
        ),
    )


def render_trigger_editor(
    *,
    current_yaml: str,
    current_active_id: Optional[int],
    current_active_note: Optional[str],
    history: List[Dict[str, Any]],
    yaml_disk_path: Optional[str] = None,
) -> str:
    """GET /editor/trigger — single big yaml textarea for triggers.yaml.

    Activate writes the yaml to disk (the source-of-truth the trigger
    engine actually reads from) on top of stamping ``active_versions``.
    The DB row remains the version-history source-of-truth; the on-disk
    file is the runtime source-of-truth. The rule store loads
    ``~/.focusguardian/triggers.yaml`` directly, while the DB provides the
    snapshot and rollback layer.
    """
    sidebar = _render_trigger_history_sidebar(
        history=history,
        current_active_id=current_active_id,
    )
    active_blurb = (
        f"Active: v.{current_active_id}"
        f" &mdash; {html.escape(current_active_note or '')}"
        if current_active_id is not None else
        "<span class=\"muted\">No active trigger rule set (rule engine "
        "reads ~/.focusguardian/triggers.yaml directly)</span>"
    )
    yaml_path_blurb = (
        f"<p class=\"muted\" style=\"font-size:12px;\">Promote writes to "
        f"<span class=\"kbd\">{html.escape(yaml_disk_path)}</span> "
        f"atomically (tmp + rename).</p>"
        if yaml_disk_path else ""
    )
    body = f"""
<div class="muted">{active_blurb}</div>
<div id="msg" class="msg-area"></div>
<div class="row">
  <div class="col-main">
    <h2>triggers.yaml</h2>
    <textarea id="yaml_content" style="min-height:520px;">{html.escape(current_yaml)}</textarea>
    {yaml_path_blurb}
    <p>
      <label>Note (commit message):
        <input type="text" id="note" style="width:60%;"
               placeholder="e.g. add wechat mention rule">
      </label>
    </p>
    {_ROLLOUT_FIELDS_HTML}
    <p>
      <button class="primary" onclick="saveDraft()">Save Draft</button>
      <button onclick="saveAndPromote()">Save &amp; Promote to Active</button>
    </p>
    <p class="muted">
      The on-disk <span class="kbd">triggers.yaml</span> is the runtime
      source-of-truth (the engine reads it directly).
      <span class="kbd">trigger_rule_sets</span> is the history /
      rollback ledger — every save creates a new row, promote writes to
      disk + stamps the active pointer.
    </p>
  </div>
  <div class="col-side">
    <h2>History (last {len(history)})</h2>
    {sidebar}
  </div>
</div>
<script>
{_POST_JS}
{_ROLLOUT_JS_READ}
function _readTriggerPack() {{
  return {{
    yaml_content: document.getElementById('yaml_content').value,
    note: document.getElementById('note').value,
  }};
}}
function saveDraft() {{
  _post('/api/trigger/draft', _readTriggerPack())
    .then(function(pair){{
      var status = pair[0], j = pair[1];
      if (status !== 200) {{ _setMsg('Error ' + status + ': ' + (j.error||''), true); return; }}
      _setMsg('Saved as v.' + j.version_id + (j.existing ? ' (existing, no new row)' : ' (new draft)'));
    }}).catch(function(e){{ _setMsg('Network error: ' + e, true); }});
}}
function saveAndPromote() {{
  _post('/api/trigger/draft', _readTriggerPack())
    .then(function(pair){{
      var status = pair[0], j = pair[1];
      if (status !== 200) {{ _setMsg('Save error ' + status + ': ' + (j.error||''), true); return null; }}
      var promoteBody = _readRollout();
      promoteBody.version_id = j.version_id;
      return _post('/api/trigger/activate', promoteBody);
    }}).then(function(pair){{
      if (!pair) return;
      var status = pair[0], j = pair[1];
      if (status !== 200) {{ _setMsg('Promote error ' + status + ': ' + (j.error||''), true); return; }}
      _setMsg('Promoted to active + wrote to disk. Reloading...');
      setTimeout(function(){{ location.reload(); }}, 600);
    }}).catch(function(e){{ _setMsg('Network error: ' + e, true); }});
}}
</script>
""".strip()
    return _layout(
        title="Triggers: triggers.yaml",
        body=body,
        breadcrumb_html=(
            '<a href="/">trace</a> / <a href="/editor">editor</a> / trigger'
        ),
    )
