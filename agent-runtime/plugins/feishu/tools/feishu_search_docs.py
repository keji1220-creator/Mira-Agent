"""feishu_search_docs — agent tool for searching feishu docs by keyword.

Maps to ``lark-cli docs +search``.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import run_lark, to_tool_response


SCHEMA = {
    "name": "feishu_search_docs",
    "description": (
        "Search the user's feishu docs (Docs, Wiki, sheets) by keyword. "
        "Use when the user asks for a specific doc by content or title.\n\n"
        "PARAMETERS:\n"
        "  - query: the search keyword (Chinese or English).\n"
        "  - max_results (default 10): cap on number of hits returned.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {tokens: [...], "
        "  results: [{title, token, type, last_modified, "
        "  preview, ...}]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "AFTER CALLING:\n"
        "  - To read a doc body, the user can ask 'open it' / "
        "'show me the body'; chain to memory file at "
        "~/.focusguardian/memory/feishu/docs/<token>.md if it's already "
        "ingested, or run feishu-pull-docs to refresh."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Keyword query."},
            "max_results": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
        },
        "required": ["query"],
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    query = (args.get("query") or "").strip()
    max_results = int(args.get("max_results") or 10)
    max_results = max(1, min(50, max_results))

    if not query:
        from .._lark import LarkResult
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC", error="validation: query non-empty",
        ))

    params = {"search_key": query, "count": max_results}
    result = run_lark(["docs", "+search"], params=params)
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name="feishu_search_docs",
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📄",
    )
