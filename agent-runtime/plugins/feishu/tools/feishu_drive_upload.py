"""feishu_drive_upload — upload a local file into the user's feishu drive.

Maps to ``lark-cli drive +upload``.
"""
from __future__ import annotations

import os
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


SCHEMA = {
    "name": "feishu_drive_upload",
    "description": (
        "Upload a local file into the user's feishu drive. Use when the "
        "user asks to upload, attach, or save something to feishu "
        "(e.g. 把这个 PDF 传到飞书 / 'upload the slides to my Feishu "
        "drive').\n\n"
        "PARAMETERS:\n"
        "  - local_path: absolute path of the file on the local machine.\n"
        "  - parent_folder_token (optional): destination folder token; "
        "omit to upload into the drive root.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {file_token, url, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - Verify local_path exists; the tool refuses if missing.\n"
        "  - For sensitive files, confirm with the user before uploading."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "local_path": {
                "type": "string",
                "description": "Absolute path of the local file to upload.",
            },
            "parent_folder_token": {
                "type": "string",
                "description": "Optional destination folder token. Omit for drive root.",
            },
        },
        "required": ["local_path"],
    },
    "metadata": {
        "domain": "drive",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    local_path = (args.get("local_path") or "").strip()
    parent_folder_token = (args.get("parent_folder_token") or "").strip()

    if not local_path:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: local_path non-empty",
        ))
    if not os.path.isfile(local_path):
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error=f"validation: local_path does not exist: {local_path}",
        ))

    cli_args = ["drive", "+upload", "--file", local_path]
    if parent_folder_token:
        cli_args += ["--parent-folder", parent_folder_token]

    result = run_lark(cli_args)
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name="feishu_drive_upload",
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📤",
    )
