"""feishu_markdown_fetch_from_drive — agent tool for fetching a drive
file back as markdown text.

Maps to ``lark-cli drive +download --file-token <X> --format markdown``.
If the running lark-cli build doesn't accept ``--format`` on ``+download``
the underlying CLI surfaces an error which the handler returns as a
classified ``{ok: false, error_kind, ...}`` payload (the model can then
decide to chain to a help flow).

Fetch is read-only — never destructive — so no ``confirm`` gate.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .._lark import LarkResult, run_lark, to_tool_response


NAME = "feishu_markdown_fetch_from_drive"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Fetch a feishu drive file's contents as markdown text. Use when "
        "the user (or an upstream tool) references a drive file_token and "
        "the agent needs to read the file body — e.g. to summarize, "
        "answer questions about it, or include it in a follow-up context. "
        "Pair with feishu_markdown_create_in_drive for round-trip "
        "markdown storage.\n\n"
        "PARAMETERS:\n"
        "  - file_token: drive file token (from a prior search / upload "
        "result, or from a feishu URL).\n\n"
        "OUTPUT:\n"
        "  - On success: {ok: true, data: <markdown string>}\n"
        "  - On failure: {ok: false, error_kind, error, remediation}\n\n"
        "AFTER CALLING:\n"
        "  - The returned string is the file body verbatim — do not "
        "re-parse it; pass it through to whatever consumer (LLM "
        "summarization, memory ingest, etc.) needs it."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_token": {
                "type": "string",
                "description": "Drive file token to fetch.",
            },
        },
        "required": ["file_token"],
    },
    "metadata": {
        "domain": "markdown",
        "dangerous": False,
    },
}


def _handler(args: Dict[str, Any], **_kwargs: Any) -> str:
    if not isinstance(args, dict):
        args = {}
    file_token = (args.get("file_token") or "").strip()
    if not file_token:
        return to_tool_response(LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=2, error_kind="GENERIC",
            error="validation: file_token is required",
        ))

    # lark-cli verb verified against `lark-cli markdown +fetch --help`
    # the native `markdown +fetch` verb is
    # purpose-built for .md files in Drive and avoids the binary-download dance
    # of `drive +download --format markdown` (markdown is not a --format value
    # `drive +download` accepts). Pass --file-token; output stays on stdout
    # when --output is omitted.
    cli_args: List[str] = [
        "markdown", "+fetch",
        "--file-token", file_token,
    ]
    result: LarkResult = run_lark(
        cli_args,
        fmt="json",
        as_identity="user",
        timeout_sec=60.0,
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
        emoji="📥",
    )


__all__ = ["NAME", "SCHEMA", "register"]
