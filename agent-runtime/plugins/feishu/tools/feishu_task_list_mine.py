"""feishu_task_list_mine — agent tool for listing the user's own tasks.

Maps to ``lark-cli task +get-my-tasks``.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_task_list_mine"

_ALLOWED_STATUS = {"open", "completed", "all"}

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "List the user's own feishu tasks (assigned to them). Use when "
        "the user asks 'what's on my task list / 今天我有什么 task / "
        "show my completed tasks'.\n\n"
        "PARAMETERS:\n"
        "  - status (optional, default 'open'): 'open' | 'completed' | 'all'.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {tasks: [{task_id, title, "
        "  due_date, status, ...}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "enum": ["open", "completed", "all"],
                "default": "open",
            },
        },
        "required": [],
    },
    "metadata": {
        "domain": "task",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    status = (args.get("status") or "open").strip().lower()
    if status not in _ALLOWED_STATUS:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error=f"status must be one of {sorted(_ALLOWED_STATUS)}",
        ))

    # lark-cli verb verified against `lark-cli task +get-my-tasks --help`.
    # The bool flag must be passed as --complete=false / --complete=true;
    # passing "--complete", "false" is parsed as a positional arg.
    argv: List[str] = ["task", "+get-my-tasks"]
    if status == "open":
        argv.append("--complete=false")
    elif status == "completed":
        argv.append("--complete=true")
    # "all" → no --complete flag (returns both)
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
