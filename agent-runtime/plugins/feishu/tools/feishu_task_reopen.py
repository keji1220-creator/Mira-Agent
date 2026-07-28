"""feishu_task_reopen — agent tool for reopening a completed task.

Maps to ``lark-cli task +reopen``. **DANGEROUS** — flagged in
``SCHEMA["metadata"]["dangerous"]``. The framework's per-tool guard
(see ``_template.py``) refuses the call unless ``args["confirm"]`` is
truthy. The model is instructed to set ``confirm=true`` only AFTER the
user explicitly OKs.

Why dangerous: reopening a completed task can disrupt downstream
workflows — collaborators may have already moved on, follow-up tasks
may be triggered by the completion signal, and the audit trail of "this
was done" is silently invalidated. Requiring explicit confirm here
keeps the model from cheerfully "unfinishing" things on a vague hint.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_task_reopen"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Reopen a completed feishu task. DANGEROUS: disrupts downstream "
        "workflows + invalidates the 'done' audit trail. Use only when "
        "the user explicitly asks to undo a completion (e.g. 那个 task "
        "其实没完成，帮我重新打开 / 'reopen the X task — turned out it "
        "wasn't actually finished').\n\n"
        "PARAMETERS:\n"
        "  - task_id: the task id (required).\n"
        "  - confirm: MUST be true to proceed. Set ONLY after the user "
        "  explicitly OKs the reopen.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {task_id, status: 'open', ...}}\n"
        "  - On failure (no confirm): {ok: false, "
        "  error_kind: 'CONFIRMATION_REQUIRED', ...}\n"
        "  - On other failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "task_id": {"type": "string"},
            "confirm": {
                "type": "boolean",
                "description": (
                    "Must be true to proceed. Required for this "
                    "destructive operation."
                ),
            },
        },
        "required": ["task_id"],
    },
    "metadata": {
        "domain": "task",
        "dangerous": True,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    # Destructive-tool gate. See ``_template.py`` for the canonical
    # pattern; mirrored verbatim so the model gets a consistent
    # CONFIRMATION_REQUIRED kind across every dangerous=True tool.
    if SCHEMA["metadata"].get("dangerous") and not args.get("confirm"):
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="CONFIRMATION_REQUIRED",
            error=(
                "This tool reopens a completed task. Re-call with "
                "confirm=true after the user explicitly OKs."
            ),
        ))

    task_id = (args.get("task_id") or "").strip()
    if not task_id:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR", error="task_id is required",
        ))

    result = run_lark(
        ["task", "+reopen", "--task-id", task_id],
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
