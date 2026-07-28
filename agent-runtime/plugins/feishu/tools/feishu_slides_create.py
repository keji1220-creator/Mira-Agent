"""feishu_slides_create — agent tool for creating a new feishu slides deck.

Maps to ``lark-cli slides +create``.

The ``slides +replace-slide`` DSL operation is intentionally not exposed.
Teaching the model the slide-edit DSL grammar (block ids,
text-run formatting, layout placeholders, etc.) inflates context cost
beyond the value of a single editing primitive.

Creating a deck is reversible (the user can delete or move it), so this
tool is NOT flagged dangerous and does not require ``confirm``.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_slides_create"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Create a new (empty) feishu slides deck with the given title. "
        "Use when the user asks to start a new deck / presentation on "
        "feishu. Returns the slides token + URL so the "
        "user can open and edit it.\n\n"
        "PARAMETERS:\n"
        "  - title: deck title (≤ 200 chars).\n"
        "  - folder_token (optional): destination folder token. Omit for "
        "the user's drive root.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {slides_token, url, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - Confirm the title with the user if ambiguous; creation is "
        "not idempotent (re-running creates a second empty deck)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "maxLength": 200,
                "description": "Deck title.",
            },
            "folder_token": {
                "type": "string",
                "description": (
                    "Optional destination folder token. Omit for the "
                    "user's drive root."
                ),
            },
        },
        "required": ["title"],
    },
    "metadata": {
        "domain": "slides",
        # Creation is reversible (user can delete) — not flagged dangerous.
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    title = (args.get("title") or "").strip()
    folder_token = args.get("folder_token")

    if not title:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: title is required and must be non-empty",
        ))

    cli_args: List[str] = ["slides", "+create"]
    data: Dict[str, Any] = {"title": title}
    if folder_token:
        data["folder_token"] = folder_token

    result: LarkResult = run_lark(
        cli_args,
        data=data,
        fmt="json", as_identity="user", timeout_sec=30.0,
    )
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🎞️",
    )
