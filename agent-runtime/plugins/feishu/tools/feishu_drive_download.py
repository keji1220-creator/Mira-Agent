"""feishu_drive_download — download a feishu drive file to local disk.

Maps to ``lark-cli drive +download``.
"""
from __future__ import annotations

import os
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


SCHEMA = {
    "name": "feishu_drive_download",
    "description": (
        "Download a file from the user's feishu drive to local disk. Use "
        "when the user asks to fetch, save locally, or grab a feishu file "
        "(e.g. 把那个文档下载到本地 / 'download the shared PDF').\n\n"
        "PARAMETERS:\n"
        "  - file_token: the file_token / doc_token to download.\n"
        "  - local_path: absolute destination path on the local machine.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {local_path, size, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - If you don't have file_token, use feishu_search_docs to "
        "resolve.\n"
        "  - Ensure the parent directory of local_path exists; the tool "
        "refuses if it doesn't."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_token": {
                "type": "string",
                "description": "The file_token / doc_token to download.",
            },
            "local_path": {
                "type": "string",
                "description": "Absolute destination path on disk.",
            },
        },
        "required": ["file_token", "local_path"],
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
    local_path = (args.get("local_path") or "").strip()

    if not file_token or not local_path:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: file_token and local_path both non-empty",
        ))
    parent = os.path.dirname(local_path) or "."
    if not os.path.isdir(parent):
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error=f"validation: parent directory does not exist: {parent}",
        ))

    cli_args = [
        "drive", "+download",
        "--file-token", file_token,
        "--output", local_path,
    ]
    result = run_lark(cli_args)
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name="feishu_drive_download",
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📥",
    )
