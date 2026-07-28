"""Feishu/Lark Agent-tool plugin.

Feishu is the most extensive Mira-specific connector code path in this
Developer Preview. It includes a broad ``lark-cli``-backed Agent tool set,
event-driver code, and deterministic ingest workers elsewhere in this package.
That breadth is a code-surface statement, not a claim that every Feishu API has
been live-tested in every tenant.

This module is the tool-registration entry point. Each non-underscore module
under ``plugins/feishu/tools/`` may register one tool; ``register_all`` performs
that auto-discovery.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def register_all(registry) -> int:
    """Register all feishu tools with a hermes ``ToolRegistry``.

    Called once at AIAgent build time. Idempotent (registry-side).

    Auto-discovers every non-underscore module under
    ``plugins/feishu/tools/`` and calls its ``register(registry)``.
    Returns the count of tools registered.
    """
    try:
        from . import tools as _tools
        count = _tools.register_all(registry)
    except Exception as exc:  # noqa: BLE001
        logger.warning("feishu plugin: tools/ auto-discovery failed: %s", exc)
        count = 0

    logger.info("feishu plugin: registered %d tool(s)", count)
    return count
