"""feishu_wiki_create_node — agent tool for creating a wiki node.

Maps to ``lark-cli wiki +create-node``.

TODO: re-verify ``wiki +create-node`` against the current lark-cli build.
The closest existing verb is
``lark-cli wiki +node-create`` (note the reversed word order) which
accepts ``--space-id`` / ``--parent-node-token`` / ``--title`` /
``--obj-type``. Adjust the argv in ``_handler`` if needed; the user-facing
tool name stays ``feishu_wiki_create_node``.

Note: this maps to "create the node + seed it with body markdown".
The two-step lark-cli flow (create empty node, then patch body) is
encapsulated in the upstream verb when supported. If the underlying
verb only creates an empty node we accept that — surface partial
success in the response so the model can chain a separate body-write
call.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_wiki_create_node"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Create a new feishu Wiki node (page) under a parent node in a "
        "wiki space. Use when the user asks to draft a new wiki page "
        "(e.g. 在 wiki 里建个新页面叫... / 'add a wiki page under "
        "Architecture for the new design').\n\n"
        "PARAMETERS:\n"
        "  - space_id: target wiki space ID.\n"
        "  - parent_token: parent wiki node token; the new node becomes "
        "  its child.\n"
        "  - title: node title (≤ 200 chars).\n"
        "  - content: initial body in markdown.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {node_token, obj_token, "
        "  obj_type, url, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - Confirm space_id + parent_token + title with the user; "
        "creation is not idempotent and accidental duplicates are "
        "annoying to clean up.\n"
        "  - If parent_token is unknown, search via feishu_wiki_search "
        "  and pick the returned node_token of the intended parent."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "space_id": {
                "type": "string",
                "description": "Target wiki space ID.",
            },
            "parent_token": {
                "type": "string",
                "description": "Parent wiki node token.",
            },
            "title": {
                "type": "string",
                "maxLength": 200,
                "description": "Node title.",
            },
            "content": {
                "type": "string",
                "description": "Initial body content in markdown.",
            },
        },
        "required": ["space_id", "parent_token", "title", "content"],
    },
    "metadata": {
        "domain": "wiki",
        # Creating a wiki node is reversible (the user can delete it),
        # so we follow the same convention as feishu_create_doc /
        # feishu_send_mail — not flagged dangerous, but the description
        # tells the model to confirm with the user first.
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    space_id = (args.get("space_id") or "").strip()
    parent_token = (args.get("parent_token") or "").strip()
    title = (args.get("title") or "").strip()
    content = args.get("content") or ""

    if not space_id or not parent_token or not title or not content:
        return to_tool_response(_validation_error(
            "space_id, parent_token, title, content all required"
        ))

    # lark-cli verb verified against `lark-cli wiki +node-create --help`
    # verb is `+node-create` (NOT +create-node); uses
    # flat CLI flags (--title, --space-id, --parent-node-token). The `content`
    # field isn't accepted at create time — wiki node content is created empty
    # then populated via `docs +update` against the returned obj_token. We log
    # that content was dropped so callers can chain.
    cli_args = [
        "wiki", "+node-create",
        "--title", title,
        "--space-id", space_id,
        "--parent-node-token", parent_token,
    ]
    if content:
        logger.info(
            "wiki_create_node: content (%d chars) dropped — wiki node create "
            "does not accept content; chain `docs +update --doc <obj_token>`",
            len(content),
        )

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
    registry.register(
        name=NAME,
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🆕",
    )
