"""feishu_task_assign — agent tool for assigning (or unassigning) a feishu task.

Maps to ``lark-cli task +assign``. Not flagged dangerous: reassignment
is reversible by calling this again with a different ``user_id`` or with
``remove=true``.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_task_assign"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Assign a feishu task to a user (or unassign with remove=true). "
        "Use when the user asks to delegate or reassign a task. "
        "Reassignment overwrites the existing assignee; pass "
        "remove=true to detach without replacing.\n\n"
        "PARAMETERS:\n"
        "  - task_id: the task id (required).\n"
        "  - user_id: open_id (ou_...) or email of the new assignee "
        "  (required unless remove=true).\n"
        "  - remove (optional, default false): set true to remove the "
        "  assignee without replacing.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {task_id, assignee, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "task_id": {"type": "string"},
            "user_id": {"type": "string"},
            "remove": {"type": "boolean", "default": False},
        },
        "required": ["task_id"],
    },
    "metadata": {
        "domain": "task",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    task_id = (args.get("task_id") or "").strip()
    user_id = (args.get("user_id") or "").strip()
    remove = bool(args.get("remove"))

    if not task_id:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR", error="task_id is required",
        ))
    if not remove and not user_id:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error="user_id is required unless remove=true",
        ))

    # lark-cli verb verified against `lark-cli task +assign --help`
    # --remove expects assignee IDs as its value, NOT
    # a bare flag; same for --add. Both take comma-separated open_id lists.
    argv: List[str] = ["task", "+assign", "--task-id", task_id]
    if remove:
        argv += ["--remove", user_id]
    else:
        argv += ["--add", user_id]

    result = run_lark(argv, fmt="json", as_identity="user", timeout_sec=20.0)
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
