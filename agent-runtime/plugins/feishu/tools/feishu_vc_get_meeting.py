"""feishu_vc_get_meeting — fetch a single feishu video-conference meeting.

Maps to ``lark-cli vc +get-meeting``. Returns the full meeting record
including recording URL, participants, and a transcript pointer when
available — the level of detail the agent needs to summarize a meeting
or surface follow-ups.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_vc_get_meeting"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Fetch detailed information for one feishu video-conference "
        "meeting by id. Use when the user references a specific meeting "
        "and needs its recording URL, full participants list, or "
        "transcript pointer (e.g. 把那个会议的录像给我 / 'give me the "
        "recording from the standup').\n\n"
        "PARAMETERS:\n"
        "  - meeting_id: feishu vc meeting id (from feishu_vc_search or "
        "from a vc.meeting_recorded trigger payload).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {meeting_id, title, start, end, "
        "recording_url?, participants, transcript_url?, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - If you only know a meeting topic / time, call "
        "feishu_vc_search first to resolve meeting_id."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "meeting_id": {
                "type": "string",
                "description": "Feishu vc meeting id.",
            },
        },
        "required": ["meeting_id"],
    },
    "metadata": {
        "domain": "vc",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    meeting_id = (args.get("meeting_id") or "").strip()

    if not meeting_id:
        return to_tool_response(LarkResult(
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            code=2,
            error_kind="GENERIC",
            error="validation: meeting_id non-empty",
        ))

    # lark-cli verb verified against `lark-cli vc meeting get --help`
    # no `+get-meeting` shortcut. Use raw
    # `vc meeting get` with --params for meeting_id.
    result: LarkResult = run_lark(
        ["vc", "meeting", "get"],
        params={"meeting_id": meeting_id},
        fmt="json",
        as_identity="user",
        timeout_sec=20.0,
    )
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🎥",
    )


__all__ = ["NAME", "SCHEMA", "register"]
