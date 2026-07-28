"""feishu_docs_insert_media — agent tool for inserting local media into a feishu doc.

Combines two ``lark-cli`` calls:

  1. ``docs +upload-media --path <local_path>`` → returns a media token.
  2. ``docs +insert-block --doc-token <doc> --media-token <tok>``
     → inserts an inline media block at the end of the doc.

The two-step shape mirrors the underlying open-platform API: media must
be uploaded as a separate object before it can be referenced from inside
a doc. Combining both into one tool keeps the model's prompt simpler
(one tool, one local path → one inline image / video in the doc).

Insertion is reversible (the user can delete the appended block), so
this tool is NOT flagged dangerous.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


NAME = "feishu_docs_insert_media"


SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Upload a local image / video / file and insert it inline at the "
        "end of a feishu doc. Use when the user asks to add a screenshot "
        "/ chart / photo to a doc they've created (e.g. 把这张截图贴到那篇 "
        "文档 / 'add this chart to the budget doc').\n\n"
        "PARAMETERS:\n"
        "  - doc_token: feishu doc token to insert into.\n"
        "  - local_path: absolute path on the user's machine to the media "
        "file (PNG / JPG / MP4 / etc.).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: {doc_token, media_token, "
        "block_id, ...}}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "BEFORE CALLING:\n"
        "  - Verify the file exists and is the right one before firing — "
        "this tool will upload whatever path the user gives.\n"
        "  - Media size limits apply server-side; large videos may fail "
        "with a NETWORK / RATE_LIMITED error_kind."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "doc_token": {
                "type": "string",
                "description": "Feishu doc token to insert media into.",
            },
            "local_path": {
                "type": "string",
                "description": (
                    "Absolute path to the local media file (PNG / JPG / "
                    "MP4 / etc.) to upload + insert."
                ),
            },
        },
        "required": ["doc_token", "local_path"],
    },
    "metadata": {
        "domain": "docs",
        # Insertion is reversible (user can delete the block) — not dangerous.
        "dangerous": False,
    },
}


def _validation_error(msg: str) -> LarkResult:
    return LarkResult(
        ok=False, data=None, raw_stdout="", raw_stderr="",
        code=2, error_kind="GENERIC", error=f"validation: {msg}",
    )


def _extract_media_token(data: Any) -> Optional[str]:
    """Pull the media_token out of the upload-media result.

    lark-cli output shapes we've seen across feishu surfaces:
      {"data": {"media_token": "..."}}
      {"data": {"file_token": "..."}}
      {"media_token": "..."}
      {"file_token": "..."}
    """
    if not isinstance(data, dict):
        return None
    for key in ("media_token", "file_token"):
        v = data.get(key)
        if isinstance(v, str) and v:
            return v
    inner = data.get("data")
    if isinstance(inner, dict):
        for key in ("media_token", "file_token"):
            v = inner.get(key)
            if isinstance(v, str) and v:
                return v
    return None


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    doc_token = (args.get("doc_token") or "").strip()
    local_path = (args.get("local_path") or "").strip()

    if not doc_token:
        return to_tool_response(_validation_error(
            "doc_token is required and must be non-empty"
        ))
    if not local_path:
        return to_tool_response(_validation_error(
            "local_path is required and must be non-empty"
        ))
    if not os.path.isabs(local_path):
        return to_tool_response(_validation_error(
            "local_path must be an absolute path"
        ))
    if not os.path.exists(local_path):
        return to_tool_response(_validation_error(
            f"local_path does not exist on disk: {local_path}"
        ))

    # lark-cli verbs verified against `lark-cli docs +media-insert --help` and
    # `lark-cli docs +media-upload --help`:
    # +upload-media → +media-upload (flag --file, not --path), but BETTER: use
    # `+media-insert` which does the 4-step upload+insert orchestration in one
    # call with auto-rollback. We collapse to that single verb.
    insert_args: List[str] = [
        "docs", "+media-insert",
        "--doc", doc_token,
        "--file", local_path,
        "--type", "image",
    ]
    insert_result: LarkResult = run_lark(
        insert_args,
        fmt="json", as_identity="user", timeout_sec=60.0,
    )
    media_token = _extract_media_token(insert_result.data) if insert_result.ok else None
    if not insert_result.ok:
        # Surface the insert failure; the upload still succeeded server-side,
        # so the user can retry insertion with the media_token from the data.
        return to_tool_response(LarkResult(
            ok=False, data={"media_token": media_token},
            raw_stdout=insert_result.raw_stdout,
            raw_stderr=insert_result.raw_stderr,
            code=insert_result.code,
            error_kind=insert_result.error_kind,
            error=insert_result.error,
        ))

    # Merge media_token into the response so the caller can chain.
    merged: Dict[str, Any] = {"media_token": media_token}
    if isinstance(insert_result.data, dict):
        merged.update(insert_result.data)
    return to_tool_response(LarkResult(
        ok=True, data=merged,
        raw_stdout=insert_result.raw_stdout,
        raw_stderr=insert_result.raw_stderr,
        code=0,
    ))


def register(registry: Any) -> None:
    registry.register(
        name=NAME,
        toolset="feishu",
        schema=SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        is_async=False,
        description=SCHEMA["description"],
        emoji="🖼️",
    )


__all__ = ["NAME", "SCHEMA", "register"]
