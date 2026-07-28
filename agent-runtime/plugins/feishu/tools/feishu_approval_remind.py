"""feishu_approval_remind — nudge the current approver on an instance
I initiated.

Maps to ``lark-cli approval +remind``.

Not dangerous — sending a reminder is a no-op for the approval state;
the worst case is a slightly annoyed approver. Confirm-gate would
over-protect a common, low-stakes action.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_approval_remind"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Send a reminder nudge to the current approver of an approval "
        "instance the user initiated. Use when the user says 'nudge / "
        "催一下 / 提醒 X 批一下 / 还没批呢'.\n\n"
        "PARAMETERS:\n"
        "  - instance_id: the approval instance code (PA-... format).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {instance_id, reminded_at, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "instance_id": {
                "type": "string",
                "description": "Approval instance code (PA-... format).",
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

    if not instance_id:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=22, error_kind="PARSE_ERROR",
            error="validation: instance_id non-empty",
        ))

    # lark-cli verb verified against `lark-cli approval tasks remind --help`
    # no `approval +remind` shortcut. Use raw
    # `approval tasks remind` with --data.
    data: Dict[str, Any] = {"instance_code": instance_id}

    result = run_lark(
        ["approval", "tasks", "remind"],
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
