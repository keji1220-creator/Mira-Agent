"""feishu_drive_comment — leave a comment on a feishu drive file.

Maps to ``lark-cli drive +comment-add``.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


SCHEMA = {
    "name": "feishu_drive_comment",
    "description": (
        "Leave a comment on a feishu drive file. Use when the user asks "
        "to comment on, reply to, or annotate a feishu file (e.g. 在那个 "
        "文档上留言 / 'comment on the design doc — \"looks good ship "
        "it\"').\n\n"
        "PARAMETERS:\n"
        "  - file_token: the file_token / doc_token to comment on.\n"
        "  - text: the comment body (plain text).\n"
        "  - anchor (optional): in-document location to anchor the "
        "comment to (block_id / range / cell ref — format depends on "
        "doc type). Omit for a top-level comment.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {comment_id, url, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - For substantive comments, confirm wording with the user."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_token": {
                "type": "string",
                "description": "The file_token / doc_token to comment on.",
            },
            "text": {
                "type": "string",
                "description": "Comment body. Plain text. \\n for line breaks.",
            },
            "anchor": {
                "type": "string",
                "description": (
                    "Optional in-document anchor (block_id / range / cell "
                    "ref); omit for a top-level comment."
                ),
            },
        },
        "required": ["file_token", "text"],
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
    text = args.get("text") or ""
    anchor = (args.get("anchor") or "").strip()

    if not file_token or not text:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: file_token and text both non-empty",
        ))

    # lark-cli verb verified against `lark-cli drive +add-comment --help`
    # verb is `drive +add-comment` (not +comment-add);
    # flag is --doc (which accepts a URL or bare token, not --file-token);
    # comment body is --content (a reply_elements JSON string, not --text).
    # Anchor maps to --block-id (or --full-comment when no anchor).
    import json as _json
    content_json = _json.dumps(
        [[{"type": "text_run", "text_run": {"text": text}}]],
        ensure_ascii=False,
    )
    cli_args = [
        "drive", "+add-comment",
        "--doc", file_token,
        "--content", content_json,
    ]
    if anchor:
        cli_args += ["--block-id", anchor]
    else:
        cli_args += ["--full-comment"]

    result = run_lark(cli_args)
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name="feishu_drive_comment",
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="💭",
    )
