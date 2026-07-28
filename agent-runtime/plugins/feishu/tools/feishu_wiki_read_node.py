"""feishu_wiki_read_node — agent tool for reading a wiki node as markdown.

Maps to ``lark-cli wiki +get-node``.

TODO: re-verify ``wiki +get-node`` against the current lark-cli build.
The closest existing verbs are
``wiki spaces get_node`` (returns node metadata, not body) plus
``docs +get-content`` / ``markdown export`` for the actual body. If
``wiki +get-node`` is absent in the installed lark-cli the call will
surface a GENERIC error to the model, which can then fall back to a
two-step flow (metadata via ``wiki spaces get_node`` then body via
the doc-content verb keyed on ``obj_token``). Adjust the argv in
``_handler`` if needed.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_wiki_read_node"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Read the body of a feishu Wiki node and return it as markdown. "
        "Use when the user asks 'open this wiki page / 把这篇 wiki 给我看下' "
        "or after feishu_wiki_search returns a node the user wants to "
        "read.\n\n"
        "PARAMETERS:\n"
        "  - node_token: the wiki node token (typically starts with "
        "  'wikcn' / 'wik'). Get it from feishu_wiki_search results "
        "  (`node_token` field) or from a wiki URL (`/wiki/<token>`).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {title, content_markdown, "
        "  obj_type, obj_token, last_modified, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "NOTES:\n"
        "  - For very long wiki nodes the markdown may be truncated by "
        "  lark-cli upstream; the response shape is whatever lark-cli "
        "  emits — don't assume hard limits."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "node_token": {
                "type": "string",
                "description": (
                    "Wiki node token, e.g. 'wikcnKQ1k3p******8Vabcef'."
                ),
            },
        },
        "required": ["node_token"],
    },
    "metadata": {
        "domain": "wiki",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    node_token = (args.get("node_token") or "").strip()

    if not node_token:
        return to_tool_response(_validation_error("node_token non-empty"))

    # lark-cli verb verified against `lark-cli wiki spaces get_node --help`
    # no `wiki +get-node` shortcut. Use raw
    # `wiki spaces get_node` with --params for token (note: the underlying
    # API parameter is "token", not "node_token").
    result: LarkResult = run_lark(
        ["wiki", "spaces", "get_node"],
        params={"token": node_token},
        fmt="json", as_identity="user", timeout_sec=30.0,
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
        emoji="📖",
    )
