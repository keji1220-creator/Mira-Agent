"""feishu_task_comment — agent tool for posting a comment on a feishu task.

Maps to ``lark-cli task +comment``. Not dangerous: comments are additive
and visible to all task collaborators.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_task_comment"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Post a comment on a feishu task. Use when the user asks to "
        "leave a note or status update on a task.\n\n"
        "PARAMETERS:\n"
        "  - task_id: the task id (required).\n"
        "  - text: the comment body (required).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {comment_id, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "task_id": {"type": "string"},
            "text": {"type": "string"},
        },
        "required": ["task_id", "text"],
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
    text = args.get("text") or ""
    if not task_id or not text:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error="task_id and text are required",
        ))

    # lark-cli verb verified against `lark-cli task +comment --help`
    # comment body flag is --content (NOT --text).
    result = run_lark(
        ["task", "+comment", "--task-id", task_id, "--content", text],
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
