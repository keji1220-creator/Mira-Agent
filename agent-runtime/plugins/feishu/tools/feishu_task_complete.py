"""feishu_task_complete — agent tool for marking a feishu task complete.

Maps to ``lark-cli task +complete``. Not flagged dangerous: marking
complete is reversible via :mod:`feishu_task_reopen`.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_task_complete"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Mark a feishu task as completed. Use when the user says a task "
        "is done (e.g. 把那个 task 标记完成 / 'mark X done'). Reversible "
        "via feishu_task_reopen.\n\n"
        "PARAMETERS:\n"
        "  - task_id: the task id (required).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {task_id, status: 'completed', ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "task_id": {"type": "string"},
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
    if not task_id:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR", error="task_id is required",
        ))

    result = run_lark(
        ["task", "+complete", "--task-id", task_id],
        fmt="json", as_identity="user", timeout_sec=20.0,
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
