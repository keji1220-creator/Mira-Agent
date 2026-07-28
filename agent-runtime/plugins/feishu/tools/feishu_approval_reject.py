"""feishu_approval_reject — reject a feishu approval instance.

Maps to ``lark-cli approval +reject``.

This tool is **DANGEROUS** — rejecting an approval blocks the
downstream workflow (the initiator's request fails; they may need to
re-file, requiring rework). Unlike ``feishu_approval_approve`` where
the user always wants the action, rejection is high-stakes and
fat-finger-prone: a user who said "approve the budget" should never
have it parsed as a reject.

Therefore ``metadata.dangerous = True`` and the handler refuses
unless ``confirm=True`` is present. The model is instructed to set
``confirm=True`` only after the user has explicitly OK'd the reject
in plain language.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_approval_reject"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Reject a feishu approval instance. Use when the user explicitly "
        "says 'reject / 驳回 / 拒绝 / 不同意' a specific approval.\n\n"
        "DANGEROUS — rejection blocks downstream workflows. You MUST "
        "set confirm=true and you MAY ONLY do so after the user has "
        "explicitly OK'd this exact reject in plain language. If unsure, "
        "ask before calling.\n\n"
        "PARAMETERS:\n"
        "  - instance_id: the approval instance code (PA-... / "
        "instance_code from search_pending output).\n"
        "  - comment (optional but strongly preferred): a brief reason "
        "for rejection so the initiator knows why.\n"
        "  - confirm: must be true. If missing/false the call refuses "
        "with error_kind=CONFIRMATION_REQUIRED.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {instance_id, new_state, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "instance_id": {
                "type": "string",
                "description": "Approval instance code (PA-... format).",
            },
            "comment": {
                "type": "string",
                "description": "Brief reason for rejection.",
            },
            "confirm": {
                "type": "boolean",
                "description": (
                    "Must be true to proceed. Only set after explicit "
                    "user OK; rejection is irreversible and blocks "
                    "downstream workflows."
                ),
            },
        },
        "required": ["instance_id"],
    },
    "metadata": {
        "domain": "approval",
        "dangerous": True,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}

    # Dangerous-gate FIRST so the model can't bypass via empty args.
    if not args.get("confirm"):
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="CONFIRMATION_REQUIRED",
            error=(
                "This tool rejects an approval, which blocks downstream "
                "workflows and is hard to undo. Re-call with "
                "confirm=true ONLY after the user has explicitly OK'd "
                "this specific reject."
            ),
        ))

    instance_id = (args.get("instance_id") or "").strip()
    comment = args.get("comment") or ""

    if not instance_id:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=22, error_kind="PARSE_ERROR",
            error="validation: instance_id non-empty",
        ))

    # lark-cli verb verified against `lark-cli approval tasks reject --help`
    # no `approval +reject` shortcut. Use raw
    # `approval tasks reject` with --data. --yes acknowledges the high-risk
    # operation; agent has already confirmed with user.
    data: Dict[str, Any] = {"instance_code": instance_id}
    if comment:
        data["comment"] = comment

    result = run_lark(
        ["approval", "tasks", "reject", "--yes"],
        data=data,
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
