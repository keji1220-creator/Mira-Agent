"""notion_api_call — 通用 Notion REST API 调用 tool。

The agent uses ``ntn api <method> <path>`` to call supported Notion endpoints
through one authenticated interface.

设计理由 (跟 lark-cli 的设计原则一致):

  1. **Coverage 完整**: Notion REST 有 ~30 个 endpoint, 一个个 wrap 维护
     成本高。通用 tool + Notion REST docs 让 agent 任意拼调用, 不要 wrap。
  2. **降低维护**: Notion 升 API 版本时, 不需要改 wrapper。
  3. **lark-cli 同形态**: 用户 agent 已经熟悉 ``lark-cli api ...`` 调任意
     Feishu endpoint 的 pattern, ntn 走同套 ergonomic 减少 agent 困惑。
  4. **写场景仍 confirm-gate**: 通过 ``method ∈ {POST, PATCH, DELETE}`` +
     ``confirm`` 字段, agent 误调写操作时被拦下。

agent 用法示例 (system prompt 里告诉 agent 这些 path 就行):

  - 搜索 page:
    ``method="POST" path="v1/search" body={"query": "release notes", "filter": {"value": "page", "property": "object"}}``
  - 读 page 元数据:
    ``method="GET" path="v1/pages/<page_id>"``
  - 拉 page 的 block tree:
    ``method="GET" path="v1/blocks/<page_id>/children"``
  - 列 databases:
    ``method="POST" path="v1/search" body={"filter": {"value": "database", "property": "object"}}``
  - 查询 database rows:
    ``method="POST" path="v1/databases/<db_id>/query" body={"filter": {...}, "sorts": [...]}``
  - 创建 page (写):
    ``method="POST" path="v1/pages" body={"parent": {...}, "properties": {...}} confirm=true``
  - 追加 blocks 到 page (写):
    ``method="PATCH" path="v1/blocks/<page_id>/children" body={"children": [...]} confirm=true``

完整 endpoint 列表见 https://developers.notion.com/reference 。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from .._ntn import NtnResult, run_ntn, to_tool_response

logger = logging.getLogger(__name__)


NAME = "notion_api_call"


_WRITE_METHODS = {"POST", "PATCH", "PUT", "DELETE"}


SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Make an authenticated call to ANY Notion REST API endpoint via the "
        "`ntn api` CLI. Use this for everything the user wants done in Notion: "
        "searching pages/databases, reading page content, listing block trees, "
        "querying databases, creating pages, appending blocks, etc.\n\n"
        "ROUTING GUIDE (most common endpoints):\n"
        "  - Search pages: method=POST path=v1/search "
        "body={\"query\":\"<q>\",\"filter\":{\"value\":\"page\",\"property\":\"object\"}}\n"
        "  - List databases: method=POST path=v1/search "
        "body={\"filter\":{\"value\":\"database\",\"property\":\"object\"}}\n"
        "  - Read page meta: method=GET path=v1/pages/<page_id>\n"
        "  - Read page blocks: method=GET path=v1/blocks/<page_id>/children\n"
        "  - Query database: method=POST path=v1/databases/<db_id>/query "
        "body={\"filter\":{...},\"sorts\":[...]}\n"
        "  - Create page: method=POST path=v1/pages "
        "body={\"parent\":{\"page_id\":\"<id>\"},\"properties\":{\"title\":[...]}} confirm=true\n"
        "  - Append blocks: method=PATCH path=v1/blocks/<page_id>/children "
        "body={\"children\":[...]} confirm=true\n"
        "  - Get current user: method=GET path=v1/users/me\n"
        "  - List users: method=GET path=v1/users\n\n"
        "SAFETY:\n"
        "  - POST/PATCH/PUT/DELETE methods are WRITES — must set confirm=true.\n"
        "  - GET methods are READS — no confirm needed.\n"
        "  - Path must start with `v1/` (do NOT prepend the host).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: <parsed JSON from Notion>}.\n"
        "  - On failure: {ok: false, error_kind, error, remediation}.\n"
        "  - error_kind ∈ {NOT_INSTALLED, AUTH_EXPIRED, SCOPE_MISSING, "
        "RATE_LIMITED, NETWORK, PARSE_ERROR, GENERIC}.\n"
        "  - AUTH_EXPIRED → user should reconnect Notion in Settings.\n"
        "  - SCOPE_MISSING → integration not shared with the target page; "
        "user must add Focus Guardian via Notion ‘…’ → Connections."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "method": {
                "type": "string",
                "enum": ["GET", "POST", "PATCH", "PUT", "DELETE"],
                "description": "HTTP method.",
            },
            "path": {
                "type": "string",
                "description": (
                    "Notion API path, e.g. 'v1/search', 'v1/pages/<id>', "
                    "'v1/databases/<id>/query'. MUST start with 'v1/'."
                ),
            },
            "body": {
                "type": "object",
                "description": (
                    "JSON body dict for POST/PATCH/PUT. Passed as stdin to ntn. "
                    "Omit for GET/DELETE."
                ),
            },
            "confirm": {
                "type": "boolean",
                "description": (
                    "REQUIRED for POST/PATCH/PUT/DELETE (writes). Must be true."
                ),
            },
        },
        "required": ["method", "path"],
    },
    "metadata": {"domain": "api", "dangerous": True},
}


def _validation_error(msg: str) -> str:
    return to_tool_response(NtnResult(
        ok=False,
        error_kind="GENERIC",
        error=f"validation: {msg}",
    ))


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}

    method = (args.get("method") or "").strip().upper()
    if method not in {"GET", "POST", "PATCH", "PUT", "DELETE"}:
        return _validation_error(
            f"method must be one of GET/POST/PATCH/PUT/DELETE; got {method!r}"
        )

    path = (args.get("path") or "").strip()
    if not path:
        return _validation_error("path is required")
    # 规范化 path: 用户可能传 "/v1/..." 或 "v1/..."; ntn 都接受, 但 strip 前置 "/"。
    if path.startswith("/"):
        path = path[1:]
    if not path.startswith("v1/"):
        return _validation_error(
            f"path must start with 'v1/' (got {path!r}); "
            "do not include the host"
        )

    body_arg = args.get("body")
    body: Optional[Dict[str, Any]] = None
    if body_arg is not None:
        if not isinstance(body_arg, dict):
            return _validation_error(
                f"body must be an object/dict; got {type(body_arg).__name__}"
            )
        body = body_arg

    # 写操作必须 confirm
    if method in _WRITE_METHODS:
        if not args.get("confirm"):
            return to_tool_response(NtnResult(
                ok=False,
                error_kind="GENERIC",
                error=(
                    f"notion_api_call with method={method} is a write op. "
                    "Re-call with confirm=true."
                ),
            ))

    # 调 ntn api <method> <path>
    # Notion ntn CLI syntax: ``ntn api <path> [-X METHOD]``。GET 是默认 method,
    # 不需要 -X; 其他 method 用 -X。Body 通过 stdin。
    cmd_args: list[str] = ["api", path]
    if method != "GET":
        cmd_args.extend(["-X", method])

    result: NtnResult = run_ntn(*cmd_args, body=body)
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
        emoji="📓",
    )


__all__ = ["NAME", "SCHEMA", "register"]
