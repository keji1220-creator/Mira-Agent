"""feishu_docs_create — agent tool for creating a feishu doc.

Maps to ``lark-cli docs +create-document``. Coexists with the compatibility
``feishu_create_doc`` tool (top-level ``plugins/feishu/create_doc.py``);
they have DIFFERENT names so both register cleanly. This tool uses
the canonical ``docs +create-document`` verb instead of the compatibility
``markdown create-with-content`` shortcut so the path is consistent with
the rest of the docs domain (search / fetch / update / insert-media).

Creating a doc is reversible (the user can delete it), so this tool is
NOT flagged dangerous and does not require ``confirm``. Per the schema
description, the model is instructed to confirm titles with the user
before firing — creation is non-idempotent (re-running creates a second
doc).

The compatibility tool retains its name ``feishu_create_doc``; this tool is
``feishu_docs_create``.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_docs_create"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Create a new feishu doc with the given title (and optional initial "
        "body). Use when the user explicitly asks to draft a doc on feishu "
        "(e.g. 帮我起草一篇飞书文档 / 'draft a meeting notes doc'). Returns "
        "the doc token + URL so the user can open and continue editing.\n\n"
        "PARAMETERS:\n"
        "  - title: doc title (≤ 200 chars).\n"
        "  - body (optional): initial body, plain text or markdown. Omit "
        "for an empty doc; the user can fill it in interactively.\n"
        "  - folder_token (optional): destination folder token. Omit for "
        "the user's drive root.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {doc_token, url, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - Confirm title with the user if ambiguous; creation is "
        "non-idempotent (re-running creates a second doc)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "maxLength": 200,
                "description": "Doc title.",
            },
            "body": {
                "type": "string",
                "description": (
                    "Optional initial body. Plain text or markdown. Omit "
                    "to create an empty doc."
                ),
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
        "domain": "docs",
        # Creation is reversible (user can delete) — not flagged dangerous.
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    title = (args.get("title") or "").strip()
    body = args.get("body") or ""
    folder_token = args.get("folder_token")

    if not title:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: title is required and must be non-empty",
        ))

    # lark-cli verb verified against `lark-cli docs +create --help`
    # verb is `+create` (NOT +create-document); it
    # uses flat CLI flags (--title, --markdown, --folder-token), not --data.
    cli_args: List[str] = ["docs", "+create", "--title", title]
    if body:
        cli_args += ["--markdown", body]
    if folder_token:
        cli_args += ["--folder-token", folder_token]

    result: LarkResult = run_lark(
        cli_args,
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
        emoji="📝",
    )


__all__ = ["NAME", "SCHEMA", "register"]
