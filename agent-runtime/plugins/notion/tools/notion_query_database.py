"""notion_query_database — 高频 use case 的便捷 wrapper (在 notion_api_call 之上)。

理论上 ``notion_api_call`` 就能处理所有 Notion API 调用, 包括 database query
(``method=POST path=v1/databases/<id>/query body={...}``)。但 database query 是
agent 的最高频写场景之一:

  - "在我的 Tasks 库里找所有 status=Doing 的 row"
  - "看看 Q2 Goals database 里 due_date<明天 的有哪些"

给 agent 一个**显式**的 ``notion_query_database`` tool, signal 比让它从 generic
``notion_api_call`` 自己拼 path 强 — model 在 tool catalog 里更容易找到正确入口。

这个 tool 就是 ``notion_api_call`` 的薄壳, 不重复实现网络逻辑。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from .._ntn import NtnResult, run_ntn, to_tool_response

logger = logging.getLogger(__name__)


NAME = "notion_query_database"


SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Query rows in a Notion database with optional filters and sorts. "
        "Use when the user wants to find specific rows in a known database "
        "(e.g. '在我的 Tasks 库里找 status=进行中 的' / 'list open issues "
        "from my project DB'). Wraps `ntn api POST v1/databases/<id>/query`.\n\n"
        "Get the database_id first by calling notion_api_call with "
        "method=POST path=v1/search body={\"filter\":{\"value\":\"database\","
        "\"property\":\"object\"}}.\n\n"
        "PARAMETERS:\n"
        "  - database_id: Notion database UUID (with or without dashes).\n"
        "  - filter (optional): raw Notion filter object. Examples:\n"
        "      {\"property\": \"Status\", \"select\": {\"equals\": \"Doing\"}}\n"
        "      {\"and\": [filter1, filter2]}\n"
        "    See https://developers.notion.com/reference/post-database-query-filter\n"
        "  - sorts (optional): raw sorts list, e.g. "
        "    [{\"property\": \"Due\", \"direction\": \"ascending\"}].\n"
        "  - page_size (optional, default 50, max 100).\n"
        "  - start_cursor (optional): paginate from a cursor returned by a "
        "previous call.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {results: [...row pages...], "
        "has_more, next_cursor}}.\n"
        "  - Each result is a page object — its ``properties`` dict has the "
        "column values.\n"
        "  - On failure: {ok: false, error_kind, error, remediation}."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "database_id": {"type": "string", "description": "Notion database UUID."},
            "filter": {
                "type": "object",
                "description": "Notion filter object (passed through verbatim).",
            },
            "sorts": {
                "type": "array",
                "description": "Notion sorts list.",
                "items": {"type": "object"},
            },
            "page_size": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": "Result count (default 50, max 100).",
            },
            "start_cursor": {
                "type": "string",
                "description": "Pagination cursor from previous response.",
            },
        },
        "required": ["database_id"],
    },
    "metadata": {"domain": "database", "dangerous": False},
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}

    db_id = (args.get("database_id") or "").strip()
    if not db_id:
        return to_tool_response(NtnResult(
            ok=False,
            error_kind="GENERIC",
            error="validation: database_id is required",
        ))

    body: Dict[str, Any] = {}

    f = args.get("filter")
    if isinstance(f, dict) and f:
        body["filter"] = f

    sorts = args.get("sorts")
    if isinstance(sorts, list) and sorts:
        body["sorts"] = [s for s in sorts if isinstance(s, dict)]

    page_size = args.get("page_size")
    if isinstance(page_size, int) and 1 <= page_size <= 100:
        body["page_size"] = page_size
    else:
        body["page_size"] = 50

    start_cursor = args.get("start_cursor")
    if isinstance(start_cursor, str) and start_cursor.strip():
        body["start_cursor"] = start_cursor.strip()

    path = f"v1/databases/{db_id}/query"
    result: NtnResult = run_ntn(
        "api", path, "-X", "POST",
        body=body,
    )
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="notion",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🗂️",
    )


__all__ = ["NAME", "SCHEMA", "register"]
