"""click_element — click an AX element identified by id from a recent snapshot."""
from __future__ import annotations

from typing import Any, Dict

from .stdio_bridge import call_mac_json


SCHEMA = {
    "name": "click_element",
    "description": (
        "Click a UI element identified by its `element_id` from a recent "
        "`take_ui_snapshot` call.\n\n"
        "WHEN TO USE:\n"
        "  - You need to operate on a specific UI element (button, menu item, "
        "  link) and you have its id from a recent snapshot.\n\n"
        "REQUIREMENTS:\n"
        "  - You MUST have called `take_ui_snapshot` recently and use an "
        "  `element_id` from its output. Do not invent ids.\n"
        "  - If the snapshot is stale (UI changed since), call "
        "  `take_ui_snapshot` again first.\n\n"
        "PARAMETERS:\n"
        "  - `element_id` (required): id from a recent snapshot's `elements` "
        "  list.\n"
        "  - `target_app` (optional): bundle id / app name. Bypasses macOS "
        "  cooperative-activation. Should match the snapshot's app.\n"
        "  - `button` (default 'left'): mouse button — 'left' or 'right'.\n\n"
        "OUTPUT:\n"
        "  {\"ok\": true, \"clicked_at\": [x, y]}  on success\n"
        "  {\"ok\": false, \"error\": \"element not found\"}  on failure\n\n"
        "ERROR HANDLING:\n"
        "  - If the element is not found, DO NOT retry blindly. Either "
        "  re-snapshot, or ask the user to clarify what they meant."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "element_id": {
                "type": "string",
                "description": (
                    "Element id from `take_ui_snapshot`'s elements list."
                ),
            },
            "target_app": {
                "type": "string",
                "description": "Bundle id or app name. Should match the snapshot.",
            },
            "button": {
                "type": "string",
                "enum": ["left", "right"],
                "default": "left",
                "description": "Mouse button to use. Default 'left'.",
            },
        },
        "required": ["element_id"],
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    element_id = args.get("element_id")
    if not element_id or not isinstance(element_id, str):
        # Mirror tool_error format from hermes — return JSON string on error.
        import json as _json
        return _json.dumps(
            {"ok": False, "error": "element_id is required (string)."},
            ensure_ascii=False,
        )
    payload = {
        "element_id": element_id,
        "target_app": args.get("target_app"),
        "button": args.get("button", "left"),
    }
    payload = {k: v for k, v in payload.items() if v is not None}
    return call_mac_json("click_element", payload)


def register(registry: Any) -> None:
    registry.register(
        name="click_element",
        toolset="focus_guardian",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🖱️",
    )


__all__ = ["SCHEMA", "register"]
