"""feishu_task_create — agent tool for creating a feishu task.

Maps to ``lark-cli task +create``. Not flagged dangerous: creation is
straightforwardly additive, easy to undo (complete + delete), and the
model is expected to confirm intent verbally with the user before
calling this.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_task_create"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Create a feishu task with a title (and optional assignee, due "
        "date, tasklist). Use when the user asks to capture a TODO, "
        "delegate work, or remember to do something.\n\n"
        "PARAMETERS:\n"
        "  - title: task summary (required).\n"
        "  - assignee (optional): open_id (ou_...) or email; omit to "
        "  default to the current user.\n"
        "  - due_date (optional): ISO 8601 date or datetime, e.g. "
        "  '2030-01-15' or '2030-01-15T17:00:00+08:00'.\n"
        "  - tasklist_id (optional): destination tasklist; omit for the "
        "  user's default list.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {task_id, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "assignee": {"type": "string"},
            "due_date": {"type": "string"},
            "tasklist_id": {"type": "string"},
        },
        "required": ["title"],
    },
    "metadata": {
        "domain": "task",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    title = (args.get("title") or "").strip()
    if not title:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR", error="title is required",
        ))

    # lark-cli verb verified against `lark-cli task +create --help`
    # the task title flag is --summary (NOT --title);
    # tasklist flag is --tasklist-id (not --tasklist).
    argv: List[str] = ["task", "+create", "--summary", title]
    if args.get("assignee"):
        argv += ["--assignee", str(args["assignee"])]
    if args.get("due_date"):
        argv += ["--due", str(args["due_date"])]
    if args.get("tasklist_id"):
        argv += ["--tasklist-id", str(args["tasklist_id"])]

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
