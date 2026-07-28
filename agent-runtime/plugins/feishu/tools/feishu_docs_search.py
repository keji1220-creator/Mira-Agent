"""feishu_docs_search — agent tool for searching feishu docs.

Maps to ``lark-cli docs +search``. Coexists with the compatibility
``feishu_search_docs`` tool (top-level ``plugins/feishu/search_docs.py``);
they have DIFFERENT names so both register cleanly. This tool uses
the canonical ``feishu_<domain>_<verb>`` naming and exposes optional
``since`` / ``until`` ISO bounds so the agent can scope by time.

Read-only; safe to call without confirmation.

The compatibility tool retains its name ``feishu_search_docs``; this tool is
``feishu_docs_search``.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_docs_search"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Search the user's feishu docs (Docs, Wiki, sheets) by keyword. "
        "Use when the user asks for a specific doc by content or title. "
        "Optional ISO time bounds narrow the search to a window when the "
        "user mentions a timeframe.\n\n"
        "PARAMETERS:\n"
        "  - query: keyword query (Chinese or English).\n"
        "  - since (optional): ISO 8601 lower bound on last-modified time "
        "(e.g. '2026-05-01T00:00:00+08:00').\n"
        "  - until (optional): ISO 8601 upper bound on last-modified time.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {results: [{title, token, type, "
        "last_modified, preview, ...}], ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "AFTER CALLING:\n"
        "  - To read a doc's body, chain to feishu_docs_fetch with the "
        "returned doc_token + format (markdown / html)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Keyword query (Chinese or English).",
            },
            "since": {
                "type": "string",
                "description": (
                    "ISO 8601 lower bound on last-modified (optional)."
                ),
            },
            "until": {
                "type": "string",
                "description": (
                    "ISO 8601 upper bound on last-modified (optional)."
                ),
            },
        },
        "required": ["query"],
    },
    "metadata": {
        "domain": "docs",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    query = (args.get("query") or "").strip()
    since = (args.get("since") or "").strip()
    until = (args.get("until") or "").strip()

    if not query:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: query is required and must be non-empty",
        ))

    cli_args: List[str] = ["docs", "+search", "--query", query]
    if since:
        cli_args += ["--since", since]
    if until:
        cli_args += ["--until", until]

    result: LarkResult = run_lark(
        cli_args,
        fmt="json", as_identity="user", timeout_sec=20.0,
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
