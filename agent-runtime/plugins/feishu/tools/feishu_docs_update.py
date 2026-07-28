"""feishu_docs_update — agent tool for appending content to a feishu doc.

Maps to ``lark-cli docs +append-content``. Appends ``content`` (text or
markdown) to the end of an existing doc, leaving prior content
untouched.

We intentionally implement APPEND rather than full block replacement:
teaching the model the feishu docs block DSL (block ids, text-run
formatting, layout placeholders, etc.) inflates context cost beyond the
value of a single editing primitive. Append is the 80% case (meeting
follow-ups, status updates, running notes); a future tool can expose
``+update-block`` once a concrete user task demands surgical edits.

Append is reversible (the user can delete the appended content), so this
tool is NOT flagged dangerous. We still encourage the model to confirm
material edits with the user via the schema description.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_docs_update"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Append content to an existing feishu doc. Use when the user asks "
        "to add notes / follow-ups / status to a doc they've already "
        "created (e.g. 把今天的会议记录追加到那篇文档 / 'append the action "
        "items to the planning doc'). The append leaves prior content "
        "untouched.\n\n"
        "PARAMETERS:\n"
        "  - doc_token: feishu doc token to update.\n"
        "  - content: text or markdown to append to the end of the doc.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {doc_token, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - For material edits, confirm the content with the user "
        "first — the doc owner may not want unattended changes.\n"
        "  - This tool only APPENDS. For surgical edits (replace a block, "
        "change formatting in place), tell the user the current tool can "
        "only append; do not fabricate edits."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "doc_token": {
                "type": "string",
                "description": "Feishu doc token to update.",
            },
            "content": {
                "type": "string",
                "description": (
                    "Text or markdown to append to the end of the doc."
                ),
            },
        },
        "required": ["doc_token", "content"],
    },
    "metadata": {
        "domain": "docs",
        # Append is reversible (the user can delete). Not flagged dangerous;
        # the schema description steers the model toward confirming first.
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    doc_token = (args.get("doc_token") or "").strip()
    content = args.get("content") or ""

    if not doc_token:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: doc_token is required and must be non-empty",
        ))
    if not content:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: content is required and must be non-empty",
        ))

    # lark-cli verb verified against `lark-cli docs +update --help`
    # no `+append-content` shortcut. Use `docs +update
    # --mode append` with flat CLI flags (--doc, --markdown).
    cli_args: List[str] = [
        "docs", "+update",
        "--doc", doc_token,
        "--mode", "append",
        "--markdown", content,
    ]

    result: LarkResult = run_lark(
        cli_args,
        fmt="json", as_identity="user", timeout_sec=30.0,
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
        emoji="📝",
    )


__all__ = ["NAME", "SCHEMA", "register"]
