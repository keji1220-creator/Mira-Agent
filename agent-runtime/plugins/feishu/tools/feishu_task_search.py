"""feishu_task_search — agent tool for searching feishu tasks by query.

Maps to ``lark-cli task +search``.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_task_search"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Search the user's feishu tasks by query string. Accepts the same "
        "query DSL lark-cli supports.\n\n"
        "PARAMETERS:\n"
        "  - query: search string (required).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {tasks: [{task_id, title, "
        "  due_date, status, ...}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
        },
        "required": ["query"],
    },
    "metadata": {
        "domain": "task",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    query = (args.get("query") or "").strip()
    if not query:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR", error="query is required",
        ))

    result = run_lark(
        ["task", "+search", "--query", query],
        fmt="json", as_identity="user", timeout_sec=20.0,
    )
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="feishu",
        schema=SCHEMA,
        handler=handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="💬",
    )
