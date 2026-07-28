"""feishu_create_doc — agent tool for creating a feishu doc.

Maps to ``lark-cli markdown create-with-content`` (preferred — accepts
markdown directly) or ``lark-cli docs +create`` (fallback for empty docs).
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import run_lark, to_tool_response, LarkResult


SCHEMA = {
    "name": "feishu_create_doc",
    "description": (
        "Create a new feishu doc with the given title + markdown body. "
        "Use when the user asks to draft a doc (e.g. 帮我起草一篇飞书文档 / "
        "draft a meeting notes doc).\n\n"
        "PARAMETERS:\n"
        "  - title: doc title (≤ 200 chars).\n"
        "  - content_markdown: doc body in markdown.\n"
        "  - folder_token (optional): destination folder token. Omit for "
        "the user's drive root.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {doc_token, url, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - For drafts, ask the user to confirm before creating; "
        "creation is not idempotent."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "maxLength": 200},
            "content_markdown": {"type": "string"},
            "folder_token": {"type": "string"},
        },
        "required": ["title", "content_markdown"],
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    title = (args.get("title") or "").strip()
    body = args.get("content_markdown") or ""
    folder_token = args.get("folder_token")

    if not title or not body:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: title and content_markdown both non-empty",
        ))

    # Use markdown subcommand for one-shot create-with-content.
    cli_args = ["markdown", "create-with-content"]
    data: Dict[str, Any] = {"title": title, "content": body}
    if folder_token:
        data["folder_token"] = folder_token

    result = run_lark(cli_args, data=data)
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name="feishu_create_doc",
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📝",
    )
