"""type_text — type a string into the currently focused element."""
from __future__ import annotations

import json as _json
from typing import Any, Dict

from .stdio_bridge import call_mac_json


SCHEMA = {
    "name": "type_text",
    "description": (
        "Type text into the currently focused UI element on macOS.\n\n"
        "WHEN TO USE:\n"
        "  - You need to enter text into a search bar, input field, chat box, "
        "  etc. AFTER focusing the right element (typically by calling "
        "  `click_element` first).\n\n"
        "REQUIREMENTS:\n"
        "  - A focusable element must already be focused. If unsure, "
        "  `click_element` on the input first.\n\n"
        "PARAMETERS:\n"
        "  - `text` (required): the text to type. Unicode is supported.\n"
        "  - `target_app` (optional): bundle id / app name. Bypasses macOS "
        "  cooperative-activation gate.\n"
        "  - `clear_first` (default false): if true, the Mac side selects all "
        "  + deletes existing content before typing.\n\n"
        "OUTPUT:\n"
        "  {\"ok\": true, \"typed_chars\": N}  on success\n"
        "  {\"ok\": false, \"error\": \"no focused element\"}  if nothing is\n"
        "  focused or the system rejects keyboard input (e.g. Secure Input is\n"
        "  active in another app).\n\n"
        "ERROR HANDLING:\n"
        "  - 'no focused element' → call `take_ui_snapshot` + `click_element`\n"
        "  on the target field, then retry.\n"
        "  - Secure Input rejection → tell the user; do not loop."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "description": "Text to type. Unicode supported.",
            },
            "target_app": {
                "type": "string",
                "description": "Bundle id or app name.",
            },
            "clear_first": {
                "type": "boolean",
                "default": False,
                "description": (
                    "If true, select-all + delete existing content first."
                ),
            },
        },
        "required": ["text"],
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    text = args.get("text")
    if not isinstance(text, str):
        return _json.dumps(
            {"ok": False, "error": "text is required (string)."},
            ensure_ascii=False,
        )
    payload = {
        "text": text,
        "target_app": args.get("target_app"),
        "clear_first": bool(args.get("clear_first", False)),
    }
    payload = {k: v for k, v in payload.items() if v is not None}
    return call_mac_json("type_text", payload)


def register(registry: Any) -> None:
    registry.register(
        name="type_text",
        toolset="focus_guardian",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="⌨️",
    )


__all__ = ["SCHEMA", "register"]
