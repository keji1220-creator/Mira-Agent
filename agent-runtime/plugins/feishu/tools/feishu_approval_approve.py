"""feishu_approval_approve — approve a feishu approval instance.

Maps to ``lark-cli approval +approve``.

NOTE on dangerousness: this tool modifies state (an approval gets
APPROVED) and is semantically irreversible. We intentionally do NOT
set ``metadata.dangerous = True``: when the user says "approve it",
the user ALWAYS wants this — interposing a "are you sure?" confirm
gate destroys the UX for the most common case. The "DANGEROUS"
treatment is reserved for ``feishu_approval_reject``, which blocks
workflows downstream and should never be done by accident.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_approval_approve"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Approve a feishu approval instance. Use when the user explicitly "
        "says 'approve it / 同意 / 批准 / 通过'. The user must have "
        "already seen / discussed the instance — call "
        "feishu_approval_search_pending first if you don't know "
        "which one.\n\n"
        "PARAMETERS:\n"
        "  - instance_id: the approval instance code (PA-... / "
        "instance_code from search_pending output).\n"
        "  - comment (optional): a brief approval note / remark.\n\n"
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
                "description": "Optional approval comment / note.",
            },
        },
        "required": ["instance_id"],
    },
    "metadata": {
        "domain": "approval",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    instance_id = (args.get("instance_id") or "").strip()
    comment = args.get("comment") or ""

    if not instance_id:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=22, error_kind="PARSE_ERROR",
            error="validation: instance_id non-empty",
        ))

    # lark-cli verb verified against `lark-cli approval tasks approve --help`
    # no `approval +approve` shortcut. Use raw
    # `approval tasks approve` with --data. The raw API also requires --yes
    # (high-risk write); we set it explicitly since the agent already
    # confirmed with the user.
    data: Dict[str, Any] = {"instance_code": instance_id}
    if comment:
        data["comment"] = comment

    result = run_lark(
        ["approval", "tasks", "approve", "--yes"],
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
