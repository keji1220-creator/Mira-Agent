"""feishu_drive_share — grant a user access to a feishu drive file.

Maps to ``lark-cli drive +share``.
"""
from __future__ import annotations

from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response


_PERMISSIONS = ("view", "comment", "edit")


SCHEMA = {
    "name": "feishu_drive_share",
    "description": (
        "Share a feishu drive file with a user at a specific permission "
        "level. Use when the user asks to grant access.\n\n"
        "PARAMETERS:\n"
        "  - file_token: the file_token / doc_token to share.\n"
        "  - user_id: recipient identifier (open_id ou_... or email).\n"
        "  - permission: 'view' | 'comment' | 'edit'.\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - Confirm with the user before granting edit access to "
        "sensitive docs.\n"
        "  - Resolve user_id via feishu memory if you only have a name."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_token": {
                "type": "string",
                "description": "The file_token / doc_token to share.",
            },
            "user_id": {
                "type": "string",
                "description": "Recipient open_id or email.",
            },
            "permission": {
                "type": "string",
                "enum": list(_PERMISSIONS),
                "description": "Permission level granted.",
            },
        },
        "required": ["file_token", "user_id", "permission"],
    },
    "metadata": {
        "domain": "drive",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    file_token = (args.get("file_token") or "").strip()
    user_id = (args.get("user_id") or "").strip()
    permission = (args.get("permission") or "").strip()

    if not file_token or not user_id or permission not in _PERMISSIONS:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error=(
                "validation: file_token + user_id non-empty, permission "
                f"∈ {{{', '.join(_PERMISSIONS)}}}"
            ),
        ))

    # lark-cli verb verified against
    # `lark-cli drive permission.members create --help` and
    # `lark-cli drive +apply-permission --help`:
    # no `drive +share` shortcut exists. Two real options:
    #   1. `drive +apply-permission` REQUESTS view/edit from the owner; not a
    #      direct grant.
    #   2. `drive permission.members create` directly grants permission to a
    #      member when the caller has owner/admin rights.
    # We pick option 2 since the schema implies a direct grant operation. The
    # type field (doc/sheet/file/etc.) is required for the underlying API; we
    # default to "docx" — callers passing other types should set --type
    # explicitly through a future schema bump.
    cli_args = [
        "drive", "permission.members", "create",
    ]
    result = run_lark(
        cli_args,
        params={"token": file_token, "type": "docx"},
        data={
            "member_type": "openid",
            "member_id": user_id,
            "perm": permission,
        },
    )
    return to_tool_response(result)


def register(registry: Any) -> None:
    registry.register(
        name="feishu_drive_share",
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🔗",
    )
