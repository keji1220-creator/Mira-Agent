"""feishu_okr_progress_update — update progress on a feishu OKR Key Result.

Maps to ``lark-cli okr +update-kr-progress``. Not flagged dangerous: an
OKR progress update is reversible (call again with a corrected value) and
the model is expected to confirm intent with the user before calling.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_okr_progress_update"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Update the progress / status note on a feishu OKR Key Result. "
        "Use when the user asks to log progress against a KR. "
        "The KR must already exist; this tool "
        "writes a progress entry to it.\n\n"
        "PARAMETERS:\n"
        "  - kr_id: the Key Result id (required).\n"
        "  - content: progress note / update body (required). Plain text. "
        "  Typically includes a status word (on-track / at-risk / blocked) "
        "  and any quantitative update.\n\n"
        "BEFORE CALLING:\n"
        "  - If you don't have kr_id, ask the user or look it up; do NOT "
        "  guess.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {kr_id, progress_record_id, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "kr_id": {
                "type": "string",
                "description": "Identifier of the Key Result to update.",
            },
            "content": {
                "type": "string",
                "description": "Progress note body. Plain text; describe the update.",
            },
        },
        "required": ["kr_id", "content"],
    },
    "metadata": {
        "domain": "okr",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    kr_id = (args.get("kr_id") or "").strip()
    content = args.get("content") or ""
    if isinstance(content, str):
        content = content.strip()

    if not kr_id:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR", error="kr_id is required",
        ))
    if not content:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR", error="content is required",
        ))

    # lark-cli verb verified against `lark-cli okr +progress-update --help`
    # verb is `+progress-update` (NOT
    # +update-kr-progress); the identifier flag is --progress-id (not --kr-id).
    # The "kr_id" callers pass us is conceptually the progress_id of that KR's
    # progress entry; pass through unchanged.
    argv: List[str] = [
        "okr", "+progress-update",
        "--progress-id", kr_id,
        "--content", content,
    ]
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
