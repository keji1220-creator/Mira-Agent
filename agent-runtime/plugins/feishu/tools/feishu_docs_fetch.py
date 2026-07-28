"""feishu_docs_fetch — agent tool for fetching a feishu doc's body.

Maps to ``lark-cli docs +export``. Returns the doc body in markdown or
html so the agent can reason over it (summarize, extract action items,
quote a passage, etc.).

Read-only; safe to call without confirmation.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_docs_fetch"

_SUPPORTED_FORMATS = ("markdown", "html")

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Fetch the body of a feishu doc by token, exported as markdown or "
        "html. Use when the user references a specific doc and needs its "
        "contents (e.g. 把那篇文档的内容总结一下 / 'summarize the doc you "
        "just found'), OR when chaining after feishu_docs_search.\n\n"
        "PARAMETERS:\n"
        "  - doc_token: feishu doc token (from feishu_docs_search results "
        "or a docs.* trigger payload).\n"
        "  - format: 'markdown' (default for agent reasoning) or 'html' "
        "(for richer structure preservation).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {doc_token, format, content, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - If you only know a doc title / topic, call feishu_docs_search "
        "first to resolve doc_token."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "doc_token": {
                "type": "string",
                "description": "Feishu doc token (e.g. 'doxc...' / 'doccn...').",
            },
            "format": {
                "type": "string",
                "enum": list(_SUPPORTED_FORMATS),
                "default": "markdown",
                "description": (
                    "Export format. 'markdown' is preferred for agent "
                    "reasoning; 'html' preserves richer structure."
                ),
            },
        },
        "required": ["doc_token", "format"],
    },
    "metadata": {
        "domain": "docs",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    doc_token = (args.get("doc_token") or "").strip()
    fmt_arg = (args.get("format") or "").strip().lower()

    if not doc_token:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: doc_token is required and must be non-empty",
        ))
    if fmt_arg not in _SUPPORTED_FORMATS:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error=(
                "validation: format must be one of "
                f"{', '.join(_SUPPORTED_FORMATS)}"
            ),
        ))

    # lark-cli verb verified against `lark-cli docs +fetch --help`
    # the "fetch doc content" verb is `docs +fetch`
    # (NOT `+export`); flag is --doc (accepts URL or bare token, not
    # --doc-token). `docs +export` doesn't exist as a verb — drive has +export
    # for converting docs to local files, but that's a different operation.
    cli_args: List[str] = [
        "docs", "+fetch",
        "--doc", doc_token,
    ]

    result: LarkResult = run_lark(
        cli_args,
        fmt=fmt_arg if fmt_arg in ("json", "ndjson") else "json",
        as_identity="user", timeout_sec=30.0,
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
        emoji="📄",
    )


__all__ = ["NAME", "SCHEMA", "register"]
