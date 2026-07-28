"""Template file for feishu agent tools.

Copy this to ``plugins/feishu/tools/<tool_name>.py`` and edit. The tools
package's ``__init__.py`` auto-discovers every non-underscore module
under this directory and calls its ``register(registry)`` function.

DESIGN NOTES (see ``ARCHITECTURE.md`` for the
full rationale):

  - **Manual handlers, not codegen**: lark-cli's --help is uneven, and
    the model's primary signal for "should I call this tool" is the
    SCHEMA["description"] string. Hand-writing a tight description per
    tool beats uniformly OK codegen output. Use the top-level compatibility tools
    (send_message / search_docs / create_doc / calendar_create_event /
    calendar_search) as reference for description style.

  - **One file per tool**: keeps each tool reviewable in isolation, and
    each tool's tests can live next to it (or under tests/test_<name>.py).
    Helpers live in ``plugins.feishu._lark`` (``run_lark``, ``LarkResult``,
    ``to_tool_response``) — DON'T re-implement classification or argv
    building from scratch.

  - **Destructive tools require ``confirm`` arg**: any tool whose
    ``SCHEMA["metadata"]["dangerous"] = True``
    must check ``args.get("confirm")`` and refuse with
    ``error_kind=CONFIRMATION_REQUIRED`` when absent. The model is
    instructed to set confirm=true only after explicit user OK.

  - **Idempotent register**: ``register(registry)`` is called once at
    agent build time. registry handles re-registration; don't fail loudly
    on dup.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .._lark import LarkResult, run_lark, to_tool_response

logger = logging.getLogger(__name__)


# ============================================================================
# 1. SCHEMA: what the model sees
# ============================================================================
#
# - "name":         "feishu_<verb>_<object>"  (snake_case, prefixed feishu_)
# - "description":  ONE concise sentence telling the model WHEN to invoke
#                   this tool. The model only sees this; spend time here.
# - "parameters":   JSON Schema. Mark required fields. Keep optional
#                   fields truly optional (don't bury required-ness in
#                   description; the model occasionally drops fields).
# - "metadata":
#     - "domain":     The feishu domain ("mail" / "calendar" / "task" /
#                     "approval" / "drive" / "docs" / "wiki" / "vc" /
#                     "minutes" / "contact" / "base" / "sheets" / "slides"
#                     / "okr" / "im" / "markdown") — used for grouping
#                     in the system prompt's tool catalog.
#     - "dangerous":  True for ops that modify or destroy data. Tools
#                     with dangerous=True MUST refuse without confirm.
#                     See _lark.to_tool_response error_kind options.

NAME = "feishu_template_action"

SCHEMA: Dict[str, Any] = {
    "name": NAME,
    "description": (
        "Replace this sentence with a concise one-liner describing WHEN "
        "the agent should invoke this tool (e.g. 'Send a Feishu IM "
        "message to a chat or person; use when the user explicitly asks "
        "to message someone on Feishu')."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "to": {
                "type": "string",
                "description": "Recipient identifier (open_id / chat_id / email).",
            },
            "body": {
                "type": "string",
                "description": "Message body text.",
            },
            # For dangerous tools, add an explicit confirm field:
            # "confirm": {
            #     "type": "boolean",
            #     "description": "Must be true to proceed; required for "
            #                    "destructive operations.",
            # },
        },
        "required": ["to", "body"],
    },
    "metadata": {
        "domain": "TEMPLATE_DOMAIN",
        "dangerous": False,
    },
}


# ============================================================================
# 2. handler: translate args → lark-cli → response
# ============================================================================
#
# Pattern:
#   1. Validate args (especially `confirm` for dangerous tools)
#   2. Build the lark-cli argv list
#   3. Call run_lark(...) to execute; it returns LarkResult with
#      error_kind classification done
#   4. to_tool_response(result) packages it into the JSON string the
#      agent receives.
#
# Handlers MUST NOT raise — return an error LarkResult instead so the
# model can read it.


def handler(args: Dict[str, Any]) -> str:
    """Convert args → lark-cli call → tool response."""
    # If dangerous, gate on confirm:
    if SCHEMA["metadata"].get("dangerous") and not args.get("confirm"):
        return to_tool_response(
            LarkResult(
                ok=False,
                data=None,
                raw_stdout="",
                raw_stderr="",
                code=2,
                error_kind="CONFIRMATION_REQUIRED",
                error=(
                    "This tool modifies or destroys data. Re-call with "
                    "confirm=true after the user explicitly OKs."
                ),
            )
        )

    to = args.get("to") or ""
    body = args.get("body") or ""
    if not to or not body:
        return to_tool_response(
            LarkResult(
                ok=False,
                data=None,
                raw_stdout="",
                raw_stderr="",
                code=22,
                error_kind="PARSE_ERROR",
                error="both `to` and `body` are required",
            )
        )

    result: LarkResult = run_lark(
        ["TEMPLATE_DOMAIN", "+TEMPLATE_VERB", "--to", to, "--body", body],
        fmt="json", as_identity="user", timeout_sec=20.0,
    )
    return to_tool_response(result)


# ============================================================================
# 3. register: idempotent registration with the tool registry
# ============================================================================


def register(registry: Any) -> None:
    """Register the SCHEMA + handler with a hermes ``ToolRegistry``."""
    # NOTE: this template module name starts with `_` so the auto-discovery
    # in ``plugins.feishu.tools.__init__::register_all`` skips it. New
    # tools should NOT prefix their filename with `_`.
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
