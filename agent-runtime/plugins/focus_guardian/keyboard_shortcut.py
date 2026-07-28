"""keyboard_shortcut — press a key chord (cmd+s, ctrl+c, etc.)."""
from __future__ import annotations

import json as _json
from typing import Any, Dict

from .stdio_bridge import call_mac_json


SCHEMA = {
    "name": "keyboard_shortcut",
    "description": (
        "Press a keyboard shortcut / chord on macOS, e.g. `cmd+s`, "
        "`cmd+shift+t`, `ctrl+c`.\n\n"
        "WHEN TO USE:\n"
        "  - You need to trigger a system / app action that has a shortcut "
        "  (save, copy, paste, switch tab, etc.) and the keyboard path is "
        "  faster or more reliable than mousing through menus.\n\n"
        "PARAMETERS:\n"
        "  - `shortcut` (required): plus-separated chord. Modifiers: `cmd`, "
        "  `shift`, `option`/`alt`, `ctrl`/`control`, `fn`. Example: `cmd+s`, "
        "  `cmd+shift+4`, `ctrl+option+space`.\n"
        "  - `target_app` (optional): bundle id / app name. Bypasses macOS "
        "  cooperative-activation gate.\n\n"
        "OUTPUT:\n"
        "  {\"ok\": true, \"sent\": \"cmd+s\"}  on success\n"
        "  {\"ok\": false, \"error\": \"unrecognized key 'foo'\"}  on failure\n\n"
        "ERROR HANDLING:\n"
        "  - On 'unrecognized key' / 'invalid shortcut', do not retry — "
        "  re-check the chord syntax."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "shortcut": {
                "type": "string",
                "description": (
                    "Plus-separated chord, e.g. `cmd+s`, `cmd+shift+t`."
                ),
            },
            "target_app": {
                "type": "string",
                "description": "Bundle id or app name.",
            },
        },
        "required": ["shortcut"],
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    shortcut = args.get("shortcut")
    if not isinstance(shortcut, str) or not shortcut.strip():
        return _json.dumps(
            {"ok": False, "error": "shortcut is required (e.g. 'cmd+s')."},
            ensure_ascii=False,
        )
    payload = {
        "shortcut": shortcut.strip(),
        "target_app": args.get("target_app"),
    }
    payload = {k: v for k, v in payload.items() if v is not None}
    return call_mac_json("keyboard_shortcut", payload)


def register(registry: Any) -> None:
    registry.register(
        name="keyboard_shortcut",
        toolset="focus_guardian",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🎹",
    )


__all__ = ["SCHEMA", "register"]
