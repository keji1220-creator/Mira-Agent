"""feishu_im_messages_mget — fetch multiple feishu messages by id.

Maps to ``lark-cli im +messages-mget --message-ids id1,id2,...``.
Read-only; not flagged dangerous.

Common chain:

  1. Listener / trigger surfaces a message_id, OR
  2. ``feishu_im_threads_list`` returns a short list of thread reply
     message_ids that the model wants to inspect in detail.

Rather than N separate calls, the agent batches them through this
tool. lark-cli joins the ids on ``,`` for the ``--message-ids`` flag.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response

NAME = "feishu_im_messages_mget"

# lark-cli has a server-side cap; this client-side guard matches feishu's
# documented batch-get max (kept conservative — tighten if the API
# tightens further).
_MAX_BATCH = 50


SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Fetch multiple feishu messages by their message_ids in one "
        "batch. Use when the user (or an earlier tool result) "
        "references several message_ids and the model needs the bodies "
        "/ senders / timestamps (e.g. expanding a thread listing into "
        "the full text of each reply).\n\n"
        "PARAMETERS:\n"
        "  - message_ids: list of message_ids (om_...) to fetch. Max "
        f"  {_MAX_BATCH} per call; for larger batches split into multiple "
        "  calls.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {messages: [{message_id, "
        "  sender, content, create_time, chat_id, ...}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "message_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Message ids (om_...) to fetch in one batch.",
            },
        },
        "required": ["message_ids"],
    },
    "metadata": {
        "domain": "im",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}

    ids = _coerce_id_list(args.get("message_ids"))

    if not ids:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error="message_ids is required and must be a non-empty list",
        ))
    if len(ids) > _MAX_BATCH:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="PARSE_ERROR",
            error=f"message_ids exceeds max batch size of {_MAX_BATCH}",
        ))

    argv: List[str] = [
        "im", "+messages-mget",
        "--message-ids", ",".join(ids),
    ]
    result = run_lark(argv, fmt="json", as_identity="user", timeout_sec=20.0)
    return to_tool_response(result)


def _coerce_id_list(val: Any) -> List[str]:
    if val is None:
        return []
    if isinstance(val, str):
        # Defensive: model occasionally sends a comma-joined string.
        return [s.strip() for s in val.split(",") if s.strip()]
    if isinstance(val, (list, tuple)):
        return [str(x).strip() for x in val if str(x).strip()]
    return []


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
