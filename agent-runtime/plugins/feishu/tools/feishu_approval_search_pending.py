"""feishu_approval_search_pending — list approvals waiting on the user.

Maps to ``lark-cli approval tasks +query --status pending --as-approver self``.
Read-only; safe to call without confirmation.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_approval_search_pending"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "List feishu approvals waiting on ME to approve. Use when the user "
        "asks 'what's pending my approval / 我有什么待审批 / 有什么要我批的'. "
        "Returns a list of pending instances with title, initiator, and "
        "summary so the user can decide which to act on.\n\n"
        "PARAMETERS:\n"
        "  - max_results (optional, default 20): cap on number of "
        "approvals returned.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {instances: [{instance_id, "
        "title, initiator, submitted_at, urgency, summary, ...}]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "AFTER CALLING:\n"
        "  - Use feishu_approval_approve / feishu_approval_reject / "
        "feishu_approval_transfer to act on a specific instance_id "
        "after the user picks one."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "max_results": {
                "type": "integer",
                "default": 20,
                "minimum": 1,
                "maximum": 100,
                "description": "Cap on number of pending approvals returned.",
            },
        },
        "required": [],
    },
    "metadata": {
        "domain": "approval",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    max_results = int(args.get("max_results") or 20)
    max_results = max(1, min(100, max_results))

    # lark-cli verb verified against `lark-cli approval tasks query --help` +
    # `--dry-run` smoke: raw API requires `topic` in
    # --params (smoke surfaced "missing required query parameter: topic").
    # topic=1 = pending tasks per Lark Open API.
    cli_args = ["approval", "tasks", "query"]
    result: LarkResult = run_lark(
        cli_args,
        params={
            "topic": "1",
            "page_size": max_results,
            "status": "PENDING",
        },
        as_identity="user",
        fmt="json",
        timeout_sec=20.0,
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
