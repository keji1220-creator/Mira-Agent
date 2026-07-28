"""launch_app — launch a macOS app by bundle id or name."""
from __future__ import annotations

import json as _json
from typing import Any, Dict

from .stdio_bridge import call_mac_json


SCHEMA = {
    "name": "launch_app",
    "description": (
        "Launch a macOS app by bundle id or human-readable name.\n\n"
        "WHEN TO USE:\n"
        "  - The user asks you to open an app, or you need an app to be "
        "  running before you can interact with it (snapshot/click).\n"
        "  - Confirm the app is already running first (via snapshot or by "
        "  knowledge from earlier in the conversation) to avoid spawning "
        "  duplicates.\n\n"
        "PARAMETERS — at least one of:\n"
        "  - `bundle_id` (preferred): e.g. `com.tinyspeck.slackmacgap`. More "
        "  reliable than name; avoids ambiguity between similarly-named apps.\n"
        "  - `name`: e.g. `Slack`, `Safari`. Used as fallback if `bundle_id` "
        "  is not available; resolved via Launch Services.\n\n"
        "OUTPUT:\n"
        "  {\"ok\": true, \"pid\": 12345, \"bundle_id\": \"...\"}  on success\n"
        "  {\"ok\": false, \"error\": \"app not found\"}  on failure"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "bundle_id": {
                "type": "string",
                "description": (
                    "Preferred. App bundle id, e.g. `com.tinyspeck.slackmacgap`."
                ),
            },
            "name": {
                "type": "string",
                "description": "App name fallback, e.g. `Slack`.",
            },
        },
        "required": [],
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    bundle_id = args.get("bundle_id")
    name = args.get("name")
    if not bundle_id and not name:
        return _json.dumps(
            {
                "ok": False,
                "error": "Must provide at least one of bundle_id or name.",
            },
            ensure_ascii=False,
        )
    payload: Dict[str, Any] = {}
    if bundle_id:
        payload["bundle_id"] = bundle_id
    if name:
        payload["name"] = name
    return call_mac_json("launch_app", payload)


def register(registry: Any) -> None:
    registry.register(
        name="launch_app",
        toolset="focus_guardian",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🚀",
    )


__all__ = ["SCHEMA", "register"]
