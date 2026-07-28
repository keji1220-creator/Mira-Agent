"""feishu_search_mail — agent tool for searching feishu mail.

Maps to ``lark-cli mail +search``.

TODO: re-verify ``mail +search`` flags (``--since``, ``--until``,
``--sender``) against the current lark-cli build.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_search_mail"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Search the user's feishu mailbox by keyword + optional time / "
        "sender filters. Use when the user asks for a specific mail by "
        "content or sender.\n\n"
        "PARAMETERS:\n"
        "  - query: keyword query (Chinese or English).\n"
        "  - since (optional): ISO date to limit results from (e.g. "
        "'2026-05-01').\n"
        "  - until (optional): ISO date to limit results to.\n"
        "  - sender (optional): filter by sender email address.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {messages: [{message_id, "
        "subject, from, snippet, ...}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Keyword query.",
            },
            "since": {
                "type": "string",
                "description": "Optional ISO date start of window.",
            },
            "until": {
                "type": "string",
                "description": "Optional ISO date end of window.",
            },
            "sender": {
                "type": "string",
                "description": "Optional sender email filter.",
            },
        },
        "required": ["query"],
    },
    "metadata": {
        "domain": "mail",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    query = (args.get("query") or "").strip()
    since = (args.get("since") or "").strip()
    until = (args.get("until") or "").strip()
    sender = (args.get("sender") or "").strip()

    if not query:
        return to_tool_response(_validation_error("query non-empty"))

    # lark-cli verb verified against `lark-cli mail +triage --help`
    # no `mail +search` shortcut. The triage verb
    # IS the search surface; --query is keyword, time/sender go in --filter
    # JSON.
    import json as _json
    filter_dict: Dict[str, Any] = {}
    if since:
        filter_dict["after"] = since
    if until:
        filter_dict["before"] = until
    if sender:
        filter_dict["from"] = [sender]

    cli_args: List[str] = ["mail", "+triage", "--query", query]
    if filter_dict:
        cli_args += ["--filter", _json.dumps(filter_dict, ensure_ascii=False)]

    result: LarkResult = run_lark(
        cli_args,
        fmt="json", as_identity="user", timeout_sec=30.0,
    )
    return to_tool_response(result)


def _validation_error(msg: str) -> LarkResult:
    return LarkResult(
        ok=False, data=None, raw_stdout="", raw_stderr="",
        code=2, error_kind="GENERIC", error=f"validation: {msg}",
    )


def register(registry: Any) -> None:
    try:
        registry.register(
            name=NAME,
            toolset="feishu",
            schema=SCHEMA,
            handler=_handler,
            check_fn=lambda: True,
            is_async=False,
            description=SCHEMA["description"],
            emoji="🔍",
        )
    except TypeError:
        registry.register(SCHEMA, _handler)


__all__ = ["NAME", "SCHEMA", "_handler", "register"]
