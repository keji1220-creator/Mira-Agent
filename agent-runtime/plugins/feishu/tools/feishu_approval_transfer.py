"""feishu_approval_transfer — forward an approval to another user.

Maps to ``lark-cli approval +transfer``.

Not dangerous — transferring an approval doesn't destroy state, it
just hands it off. The initiator's workflow keeps moving; the new
approver gets the task in their pending queue. If the user typos
the target user_id, the worst case is a transfer to the wrong
person, who can themselves re-transfer or reject. Confirm-gate
would over-protect.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_approval_transfer"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Transfer a feishu approval instance to another user (delegate "
        "the approval decision to someone else). Use when the user says "
        "'forward this approval to / 转交给 / 让 X 来批 / X 来处理'.\n\n"
        "PARAMETERS:\n"
        "  - instance_id: the approval instance code (PA-... / "
        "instance_code from search_pending output).\n"
        "  - to_user_id: the open_id of the user to transfer to "
        "(ou_... format).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {instance_id, new_approver, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - If you don't have to_user_id, resolve via feishu memory "
        "people files (~/.focusguardian/memory/feishu/people/) or ask "
        "the user."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "instance_id": {
                "type": "string",
                "description": "Approval instance code (PA-... format).",
            },
            "to_user_id": {
                "type": "string",
                "description": "open_id of the recipient (ou_... format).",
            },
        },
        "required": ["instance_id", "to_user_id"],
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
    to_user_id = (args.get("to_user_id") or "").strip()

    if not instance_id or not to_user_id:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=22, error_kind="PARSE_ERROR",
            error="validation: instance_id and to_user_id both required",
        ))

    # lark-cli verb verified against `lark-cli approval tasks transfer --help`
    # no `approval +transfer` shortcut. Use raw
    # `approval tasks transfer` with --data.
    data: Dict[str, Any] = {
        "instance_code": instance_id,
        "to_user_id": to_user_id,
    }

    result = run_lark(
        ["approval", "tasks", "transfer"],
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
