"""feishu_drive_move — move a feishu drive file to a different folder.

Maps to ``lark-cli drive +move``.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


SCHEMA = {
    "name": "feishu_drive_move",
    "description": (
        "Move a feishu drive file into a different folder. Use when the "
        "user asks to relocate, organize, or move a file.\n\n"
        "PARAMETERS:\n"
        "  - file_token: the file_token / doc_token to move.\n"
        "  - target_folder_token: destination folder token.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_token": {
                "type": "string",
                "description": "The file_token / doc_token to move.",
            },
            "target_folder_token": {
                "type": "string",
                "description": "Destination folder token.",
            },
        },
        "required": ["file_token", "target_folder_token"],
    },
    "metadata": {
        "domain": "drive",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    file_token = (args.get("file_token") or "").strip()
    target_folder_token = (args.get("target_folder_token") or "").strip()

    if not file_token or not target_folder_token:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: file_token and target_folder_token both non-empty",
        ))

    cli_args = [
        "drive", "+move",
        "--file-token", file_token,
        "--target-folder", target_folder_token,
    ]
    result = run_lark(cli_args)
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name="feishu_drive_move",
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📦",
    )
