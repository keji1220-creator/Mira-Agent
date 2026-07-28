"""feishu_drive_create_folder — create a new folder in feishu drive.

Maps to ``lark-cli drive +mkdir``.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


SCHEMA = {
    "name": "feishu_drive_create_folder",
    "description": (
        "Create a new folder in the user's feishu drive. Use when the "
        "user asks to make a new folder.\n\n"
        "PARAMETERS:\n"
        "  - name: folder name.\n"
        "  - parent_folder_token (optional): destination parent folder "
        "token; omit for the drive root.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {folder_token, url, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Folder name.",
            },
            "parent_folder_token": {
                "type": "string",
                "description": "Optional parent folder token. Omit for drive root.",
            },
        },
        "required": ["name"],
    },
    "metadata": {
        "domain": "drive",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    name = (args.get("name") or "").strip()
    parent_folder_token = (args.get("parent_folder_token") or "").strip()

    if not name:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: name non-empty",
        ))

    # lark-cli verb verified against `lark-cli drive +create-folder --help`
    # verb is `+create-folder` (not +mkdir); parent
    # flag is --folder-token (not --parent-folder).
    cli_args = ["drive", "+create-folder", "--name", name]
    if parent_folder_token:
        cli_args += ["--folder-token", parent_folder_token]

    result = run_lark(cli_args)
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name="feishu_drive_create_folder",
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📁",
    )
