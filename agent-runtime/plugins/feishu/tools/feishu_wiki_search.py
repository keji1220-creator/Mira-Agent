"""feishu_wiki_search — agent tool for searching feishu wiki pages.

Maps to ``lark-cli wiki +search``.

TODO: re-verify ``wiki +search`` against the current lark-cli build. The
closest existing verb is ``docs +search`` (covers
Docs + Wiki + spreadsheets); if ``wiki +search`` is absent in the
installed lark-cli the call will surface a GENERIC error to the model,
which can then fall back to ``feishu_search_docs``. If lark-cli ever
renames the verb (e.g. ``wiki search``, no plus), adjust the argv in
``_handler``.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_wiki_search"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Search the user's feishu Wiki spaces by keyword. Use when the "
        "user asks for a wiki page by content or title. "
        "For broader doc search across Docs + Sheets + Wiki use "
        "feishu_search_docs instead.\n\n"
        "PARAMETERS:\n"
        "  - query: the search keyword (Chinese or English).\n"
        "  - space_id (optional): restrict the search to one wiki space. "
        "Omit to search every wiki space the user can access.\n"
        "  - max_results (default 10): cap on number of hits returned.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {results: [{title, node_token, "
        "  space_id, obj_type, url, ...}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "AFTER CALLING:\n"
        "  - To read a node body, chain to feishu_wiki_read_node "
        "  with the returned node_token."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Keyword query.",
            },
            "space_id": {
                "type": "string",
                "description": (
                    "Optional wiki space ID. Omit to search across all "
                    "spaces the user can access."
                ),
            },
            "max_results": {
                "type": "integer",
                "default": 10,
                "minimum": 1,
                "maximum": 50,
            },
        },
        "required": ["query"],
    },
    "metadata": {
        "domain": "wiki",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    query = (args.get("query") or "").strip()
    space_id = (args.get("space_id") or "").strip()
    max_results = int(args.get("max_results") or 10)
    max_results = max(1, min(50, max_results))

    if not query:
        return to_tool_response(_validation_error("query non-empty"))

    # lark-cli verb verified against `lark-cli drive +search --help`
    # no `wiki +search` shortcut. The wiki domain
    # delegates search to drive +search via --space-ids (wiki-only mode) +
    # --doc-types wiki. Uses flat CLI flags, not --params.
    cli_args: List[str] = [
        "drive", "+search",
        "--query", query,
        "--doc-types", "wiki",
        "--page-size", str(max_results),
    ]
    if space_id:
        cli_args += ["--space-ids", space_id]

    result: LarkResult = run_lark(
        cli_args,
        fmt="json", as_identity="user", timeout_sec=20.0,
    )
    return to_tool_response(result)


def _validation_error(msg: str) -> LarkResult:
    return LarkResult(
        ok=False, data=None, raw_stdout="", raw_stderr="",
        code=2, error_kind="GENERIC", error=f"validation: {msg}",
    )


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="📚",
    )
