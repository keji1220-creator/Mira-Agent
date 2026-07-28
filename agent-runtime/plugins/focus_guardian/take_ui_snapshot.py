"""take_ui_snapshot — capture the current UI state for the agent.

Returns the focused app's accessibility (AX) tree as a flat list of clickable
elements with stable ``id`` strings, plus an optional screenshot path.  The
agent uses element ids returned here as input to ``click_element`` and the
other UI tools.

The actual AX scan + screenshot grab runs on the Mac Swift host.  This handler
just routes the request over the stdio bridge.
"""
from __future__ import annotations

from typing import Any, Dict

from .stdio_bridge import call_mac_json


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
#
# Description prose covers WHEN TO USE / DO NOT USE / output shape / hard
# limits / boundaries with sibling tools, per project tool-doc convention.
# Kept compact-but-explicit so the model has enough context to plan calls
# without wasting screenshots every turn.

SCHEMA = {
    "name": "take_ui_snapshot",
    "description": (
        "Capture a snapshot of the current macOS UI: accessibility (AX) tree "
        "of the foreground (or `target_app`) window, plus an optional "
        "screenshot.\n\n"
        "WHEN TO USE:\n"
        "  - You are about to call `click_element`, `type_text`, or "
        "`keyboard_shortcut` and you do not yet have an element id from a "
        "recent snapshot. (Action tools require an `element_id`; "
        "this is the canonical source.)\n"
        "  - The UI changed (e.g. you launched an app, clicked something) and "
        "you need fresh element ids before the next action.\n"
        "  - The user asked what is on the screen AND the current message "
        "contains NO image block (text-only chat).\n\n"
        "DO NOT USE:\n"
        "  - **The current user message already contains an image_url / "
        "image_path content block. The screen is in your context — answer "
        "directly from the image without snapshotting.** This is the most "
        "common voice-path waste: right-⌘ voice turns ALWAYS embed the cursor "
        "crop + full-screen thumb as image blocks; calling `take_ui_snapshot` "
        "in that case is a redundant ~5–8 s LLM round-trip. EXCEPTION: when "
        "the user asks you to CLICK / TYPE / SHORTCUT on something, you DO "
        "need a fresh snapshot to obtain a current `element_id` even if the "
        "screen is also pixel-visible — vision alone can't give the agent "
        "the AX node id.\n"
        "  - Every turn — snapshots are expensive (full AX walk + screenshot).\n"
        "  - When the previous snapshot is still valid (no UI change since).\n"
        "  - For pure read-only chat ('summarize my schedule') with no UI\n"
        "    interaction needed.\n\n"
        "PARAMETERS:\n"
        "  - `target_app` (optional): bundle id or app name (e.g. `com.tinyspeck.slackmacgap` "
        "or `Slack`). Bypasses the macOS 14+ cooperative-activation gate that "
        "otherwise prevents `NSRunningApplication.activate` from focusing apps "
        "we do not own. Omit to use the current frontmost app.\n"
        "  - `include_screenshot` (default true): if false, only the AX tree "
        "is returned (faster, smaller).\n"
        "  - `max_elements` (default 100): cap on number of AX elements "
        "returned. Mac side culls leaf-only / off-screen / duplicate nodes "
        "first.\n\n"
        "HARD LIMITS:\n"
        "  - Total response (incl. base64 PNG if Mac inlines it) is capped at "
        "200,000 chars; oversized screenshots are dropped or downsampled "
        "by the Mac side.\n\n"
        "BOUNDARIES:\n"
        "  - `click_element`, `type_text`, `keyboard_shortcut` REQUIRE an "
        "`element_id` produced by this tool. Always snapshot first."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "target_app": {
                "type": "string",
                "description": (
                    "Bundle id (preferred) or app name to scan. Omit to use "
                    "the current frontmost app."
                ),
            },
            "include_screenshot": {
                "type": "boolean",
                "default": True,
                "description": (
                    "If true (default), include a PNG screenshot path / inline "
                    "image alongside the AX tree."
                ),
            },
            "max_elements": {
                "type": "integer",
                "default": 100,
                "minimum": 1,
                "maximum": 500,
                "description": "Cap on number of AX elements returned.",
            },
        },
        "required": [],
    },
}


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------

def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    """Sync handler — runs in a hermes tool worker thread."""
    if not isinstance(args, dict):
        args = {}
    payload = {
        "target_app": args.get("target_app"),
        "include_screenshot": args.get("include_screenshot", True),
        "max_elements": args.get("max_elements", 100),
    }
    # Drop None values so the Mac side can rely on key-presence checks.
    payload = {k: v for k, v in payload.items() if v is not None}
    return call_mac_json("take_ui_snapshot", payload)


def register(registry: Any) -> None:
    """Register the tool with a hermes ToolRegistry."""
    registry.register(
        name="take_ui_snapshot",
        toolset="focus_guardian",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📷",
        # 200K-char cap per spec — matches the hard limit documented in the
        # description so the registry truncates oversized PNG payloads
        # before they reach the model.
        max_result_size_chars=200_000,
    )


__all__ = ["SCHEMA", "register"]
