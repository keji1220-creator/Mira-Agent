"""feishu_minutes_search — agent tool for searching feishu meeting minutes.

Maps to ``lark-cli minutes +search``. Read-only — not flagged dangerous.

Lets the model fetch past meeting minutes by owner, participant, or
time window.

TODO: re-verify ``minutes +search`` is the correct lark-cli verb against
the current build. If the actual verb is ``minutes search`` (no plus)
or ``minute +list``, adjust the argv. Same caveat as
``host/drivers/minutes_new.py`` — both call sites should be updated
together.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_minutes_search"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Search the user's feishu meeting minutes (会议纪要). Use when "
        "the user asks for past meeting notes or minutes.\n\n"
        "PARAMETERS:\n"
        "  - owners (optional): list of owner open_ids OR emails — "
        "filter to minutes the user(s) hosted.\n"
        "  - participants (optional): list of participant open_ids OR "
        "emails — filter to minutes that include these people.\n"
        "  - since (optional): ISO 8601 lower bound (inclusive), e.g. "
        "  '2026-05-01T00:00:00+08:00'.\n"
        "  - until (optional): ISO 8601 upper bound (inclusive).\n\n"
        "AT LEAST ONE of owners / participants / since / until SHOULD be "
        "set to keep the result set bounded; the tool will still run "
        "with none provided, in which case lark-cli's default window "
        "applies.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {minutes: [{minute_token, "
        "  title, meeting_id, duration_min, owner, participants, "
        "  ...}, ...]}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "AFTER CALLING:\n"
        "  - To read a minute body, chain to the memory file at "
        "~/.focusguardian/memory/feishu/minutes/<minute_token>.md if "
        "already ingested, or run feishu-pull-minutes to refresh."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "owners": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Owner open_ids or emails.",
            },
            "participants": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Participant open_ids or emails.",
            },
            "since": {
                "type": "string",
                "description": "ISO 8601 lower-bound timestamp.",
            },
            "until": {
                "type": "string",
                "description": "ISO 8601 upper-bound timestamp.",
            },
        },
        "required": [],
    },
    "metadata": {
        "domain": "minutes",
        "dangerous": False,
    },
}


def handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    owners = _coerce_list(args.get("owners"))
    participants = _coerce_list(args.get("participants"))
    since = (args.get("since") or "").strip()
    until = (args.get("until") or "").strip()

    argv: List[str] = ["minutes", "+search"]
    for o in owners:
        argv += ["--owner", o]
    for p in participants:
        argv += ["--participant", p]
    if since:
        argv += ["--since", since]
    if until:
        argv += ["--until", until]

    result: LarkResult = run_lark(
        argv, fmt="json", as_identity="user", timeout_sec=20.0,
    )
    return to_tool_response(result)


def _coerce_list(val: Any) -> List[str]:
    if val is None:
        return []
    if isinstance(val, str):
        v = val.strip()
        return [v] if v else []
    if isinstance(val, (list, tuple)):
        return [str(x) for x in val if str(x).strip()]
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


__all__ = ["NAME", "SCHEMA", "handler", "register"]
