"""feishu_markdown_create_in_drive — agent tool for uploading a markdown
file (.md) into the user's feishu drive at a specified parent folder.

Maps to ``lark-cli drive +upload``. The handler writes the supplied
markdown content to a temp ``.md`` file, invokes ``lark-cli drive
+upload --local-path <tmp> --parent-folder-token <X> --name <name>.md``,
and cleans up the temp file.

This is a distinct primitive from ``feishu_create_doc``:

- ``feishu_create_doc`` creates a feishu-native rich doc (docx-like
  structured content) from markdown source via ``markdown
  create-with-content``. The output is a feishu doc, not an .md file in
  drive.
- ``feishu_markdown_create_in_drive`` uploads a literal .md file into
  drive. The content stays as markdown; downstream readers fetch it
  back with ``feishu_markdown_fetch_from_drive``. Useful for storing
  agent-generated notes / memory / context in a place the user can
  open, share, or sync.

Upload is reversible (the user can delete the file from drive), so
this tool is NOT flagged dangerous and does not require ``confirm``.
The model is expected to confirm intent with the user before calling.
"""
from __future__ import annotations

import os
import tempfile
from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_markdown_create_in_drive"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Upload a new markdown (.md) file into the user's feishu drive at "
        "a specified parent folder. Use when the user asks to save markdown "
        "content to feishu drive (e.g. 把这份笔记存到飞书云空间 / 'save "
        "this as an .md file in my feishu drive'). Distinct from "
        "feishu_create_doc, which creates a feishu-native rich doc — this "
        "tool stores a literal markdown file that downstream readers can "
        "fetch back with feishu_markdown_fetch_from_drive.\n\n"
        "PARAMETERS:\n"
        "  - parent_folder_token: drive folder token where the file goes.\n"
        "  - name: filename without extension (.md is appended).\n"
        "  - content: full markdown content of the file.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {file_token, url, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - Confirm the parent folder + filename with the user when "
        "ambiguous; upload is not idempotent (re-running creates a "
        "second file with the same name)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "parent_folder_token": {
                "type": "string",
                "description": (
                    "Drive folder token where the .md file will be created."
                ),
            },
            "name": {
                "type": "string",
                "description": (
                    "Filename without extension. The handler appends '.md'."
                ),
            },
            "content": {
                "type": "string",
                "description": "Full markdown content of the file.",
            },
        },
        "required": ["parent_folder_token", "name", "content"],
    },
    "metadata": {
        "domain": "markdown",
        # Upload is reversible (user can delete the file from drive) —
        # not flagged dangerous.
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    parent_folder_token = (args.get("parent_folder_token") or "").strip()
    name = (args.get("name") or "").strip()
    content = args.get("content")
    if content is None:
        content = ""

    if not parent_folder_token or not name or not isinstance(content, str):
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error=(
                "validation: parent_folder_token, name, and content "
                "(string) are all required"
            ),
        ))

    # Append .md if not already present so callers can pass either
    # "notes" or "notes.md" without surprise.
    filename = name if name.lower().endswith(".md") else f"{name}.md"

    # Write content to a temp .md file; lark-cli reads from disk.
    # delete=False + try/finally so we can guarantee cleanup even if
    # run_lark raises (it doesn't today, but cheap insurance).
    tmp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=".md", delete=False,
    )
    try:
        tmp.write(content)
        tmp.flush()
        tmp.close()

        # lark-cli verbs verified against `lark-cli drive +upload --help` and
        # `lark-cli markdown +create --help`:
        # drive +upload flags are --file (NOT --local-path) and --folder-token
        # (NOT --parent-folder-token). BETTER: use the native `markdown +create`
        # which is purpose-built for .md files in Drive and avoids a temp file
        # — we keep --content here and let lark-cli handle the upload semantics
        # for markdown content.
        cli_args: List[str] = [
            "markdown", "+create",
            "--file", tmp.name,
            "--folder-token", parent_folder_token,
            "--name", filename,
        ]
        result: LarkResult = run_lark(
            cli_args,
            fmt="json", as_identity="user", timeout_sec=60.0,
        )
        return to_tool_response(result)
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            # Temp file already gone (or never created beyond the
            # NamedTemporaryFile handle); nothing to clean up.
            pass


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📄",
    )


__all__ = ["NAME", "SCHEMA", "register"]
