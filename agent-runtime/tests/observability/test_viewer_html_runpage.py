"""viewer.html run-detail page must render full SP / memory / tools content.

``GET /api/sessions/<sid>`` returns the full JOINed payload
(``sp_content``, ``memory_md``, ``user_md``, ``soul_md``,
``tool_versions[{description, schema_json}]``, full
``final_response_preview``). The run-detail SPA page in ``viewer.html``
must render those fields rather than showing only ID pointers.

This file pins the contract by reading the static viewer.html and
asserting both the field references and the collapsible-panel markup
are present.  It doesn't render the SPA — that's covered separately
by the live tests in test_viewer_server_editor_routes.py for editor
routes and by end-to-end manual smoke for the SPA itself.
"""

from __future__ import annotations

from pathlib import Path


_VIEWER_HTML = (
    Path(__file__).resolve().parents[2]
    / "observability"
    / "viewer.html"
)


def _read_viewer() -> str:
    return _VIEWER_HTML.read_text(encoding="utf-8")


# ─────────────────────────────────────────────────────────────────────────
# Run-detail page references the new JOINed fields
# ─────────────────────────────────────────────────────────────────────────


def test_run_detail_renders_full_final_response() -> None:
    """Full final_response shown in its own collapsible panel.

    The viewer reads ``session.final_response_preview``; the API keeps
    this field name for compatibility while storing the full value.
    """
    src = _read_viewer()
    # Panel title literal
    assert "Final response" in src
    # Field accessor must still point at the API field
    assert "session.final_response_preview" in src


def test_run_detail_renders_sp_content_panel() -> None:
    """SP layer text shown in its own panel."""
    src = _read_viewer()
    assert "System prompt" in src
    assert "session.sp_content" in src


def test_run_detail_renders_three_memory_panels() -> None:
    """MEMORY.md / USER.md / SOUL.md — three independent panels."""
    src = _read_viewer()
    # Panel titles
    assert "Memory · MEMORY.md" in src
    assert "Memory · USER.md" in src
    assert "Memory · SOUL.md" in src
    # Field accessors
    assert "session.memory_md" in src
    assert "session.user_md" in src
    assert "session.soul_md" in src


def test_run_detail_renders_tools_panel_with_description_and_schema() -> None:
    """Tools panel iterates session.tool_versions and shows description + schema_json."""
    src = _read_viewer()
    # Field accessors per tool entry
    assert "session.tool_versions" in src
    assert "tv.description" in src
    assert "tv.schema_json" in src
    assert "tv.tool_name" in src
    # Tool-row labels for the two sub-blocks
    assert "description" in src
    assert "schema_json" in src


# ─────────────────────────────────────────────────────────────────────────
# Collapsible panel markup wired in
# ─────────────────────────────────────────────────────────────────────────


def test_panels_use_collapsible_details_summary_markup() -> None:
    """Panels are <details>/<summary> so they default collapsed.

    The renderer calls el("details", ...) and el("summary", ...). Both
    must appear in the source.
    """
    src = _read_viewer()
    assert 'el("details"' in src
    assert 'el("summary"' in src
    # Run-panel CSS class is the styling hook
    assert "run-panel" in src
    assert "run-panels" in src
    # CSS rule for the collapsible block has to be present too — proves
    # the styles ship with the page, not in some external file.
    assert ".run-panel" in src
    assert ".panel-pre" in src


def test_panels_show_char_count_in_summary() -> None:
    """Panel header shows the field's char count (or 'not recorded')."""
    src = _read_viewer()
    # Helper name
    assert "_fmtCharCount" in src
    # CSS class for the meta span next to the title
    assert "panel-meta" in src
    # Empty-state literal so a NULL field renders gracefully
    assert "not recorded" in src.lower()


def test_renderRunPanels_function_defined_and_invoked() -> None:
    """The wiring point: renderRunPanels(session, sid, events) is defined + called from renderRunDetail.

    The sid and events arguments let the Conversation panel lazy-load
    body_inline.
    """
    src = _read_viewer()
    assert "function renderRunPanels(session, sid, events)" in src
    assert "renderRunPanels(session, sid, events)" in src


# ─────────────────────────────────────────────────────────────────────────
# Conversation panel — chronological chat_turn + tool_call rendering
# ─────────────────────────────────────────────────────────────────────────


def test_conversation_panel_function_defined() -> None:
    """_renderMessagesPanel must be defined to render the conversation thread."""
    src = _read_viewer()
    assert "function _renderMessagesPanel" in src


def test_conversation_panel_handles_chat_turn_and_tool_call() -> None:
    """The panel must render both chat_turn and tool_call event types."""
    src = _read_viewer()
    # Row-renderer helpers
    assert "function _renderChatTurnRow" in src
    assert "function _renderToolCallRow" in src
    # The filter must accept both event types
    assert '"chat_turn"' in src
    assert '"tool_call"' in src


def test_conversation_panel_lazy_loads_body_inline() -> None:
    """First expand triggers listEvents with bodyInline:true (not on initial page load)."""
    src = _read_viewer()
    # The lazy fetch happens inside a toggle handler
    assert "panel.addEventListener(\"toggle\"" in src
    # And it requests body_inline so the bodies arrive in one batch
    assert "bodyInline: true" in src


def test_conversation_panel_has_css_classes() -> None:
    """Chat-style coloring per role (user / assistant / tool)."""
    src = _read_viewer()
    # Container + row classes
    assert ".msg-thread" in src
    assert ".msg-row" in src
    # Per-role variants
    assert ".msg-row.msg-user" in src
    assert ".msg-row.msg-assistant" in src
    assert ".msg-row.msg-tool" in src
    # Header + content sub-elements
    assert ".msg-role" in src
    assert ".msg-content" in src


def test_conversation_panel_handles_oai_content_blocks() -> None:
    """OpenAI-style content blocks (text / image_url / image_path) must be flattened.

    chat_turn.content can be either a plain string OR an array of content
    blocks (multimodal LLM input shape). The renderer must handle both.
    """
    src = _read_viewer()
    assert "function _msgContentString" in src
    # Block-type literals the flatten function recognizes
    assert '"text"' in src
    assert '"image_url"' in src
    assert '"image_path"' in src


def test_conversation_panel_shown_in_panel_lineup() -> None:
    """renderRunPanels prepends the Conversation panel above Final response."""
    src = _read_viewer()
    # The panel is registered at position 0 inside renderRunPanels
    assert "_renderMessagesPanel(sid, events)" in src
    # Title literal in the summary
    assert '"Conversation"' in src


def test_conversation_panel_collapsible_content_helper() -> None:
    """Long messages collapse to an excerpt with a "Show full content" toggle."""
    src = _read_viewer()
    assert "function _renderCollapsibleContent" in src
    assert "msg-content-collapsed" in src
    assert "Show full content" in src
