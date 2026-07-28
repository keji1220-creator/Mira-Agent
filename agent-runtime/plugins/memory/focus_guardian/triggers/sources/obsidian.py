"""Obsidian source matcher (legacy router compat shim).

Obsidian 规则使用 ``triggers/engine/match.py`` 的 generic suffix-operator
机制 (e.g. ``vault_id_in: [...]`` / ``path_contains: "/daily/"``)，不再
依赖这里的 per-source matcher. 但 legacy router (``plugins/memory/
focus_guardian/triggers/router.py``) 还会按 source 名找 matcher 注册, 没
注册就会 warn log + skip. 留个最简 matcher 保住 back-compat, 不影响新
engine 的行为。

新 engine 已经覆盖的 obsidian 规则字段 (rule.when):

  - ``event``: 必须 ``payload["event_type"]`` 或 envelope.type 严格相等
  - ``vault_id`` / ``vault_id_in``
  - ``path_contains`` / ``rel_path_contains``
  - ``file_name_contains``
  - ``tag_in``: ``payload.tags`` 中含至少一个
  - ``checkbox_state`` (``open`` / ``done``)
  - ``has_commitments`` (boolean - cron skill 抽出过 ≥1 commitment 时
    payload 里塞 ``has_commitments: true``)
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from ..rule import TriggerRule
from ..router import register_source

logger = logging.getLogger(__name__)


# Event types our mac-app emitter can produce.
SUPPORTED_EVENTS = {
    "obsidian.note_created": "A new .md file appeared in the vault.",
    "obsidian.note_modified": "An existing .md file was modified (mtime change).",
    "obsidian.note_deleted": "An .md file was removed from the vault.",
    "obsidian.note_renamed": "An .md file was renamed / moved.",
    "obsidian.checkbox_toggled": (
        "A checkbox in a note flipped between [ ] and [x]. Payload carries "
        "checkbox_state ∈ {open, done}."
    ),
}


class _ObsidianMatcher:
    """Trivial matcher — defers all matching to the unified engine's
    ``match.py`` generic operator path.

    The legacy router (``plugins/memory/focus_guardian/triggers/router.py``)
    still wants a per-source matcher object for ``register_source``; we
    register a tolerant one so an obsidian rule landing in the legacy
    path doesn't get auto-rejected on missing-source-handler. New-path
    (``triggers/engine/match.py``) bypasses this entirely.

    Match semantics: rule.source == "obsidian" + event_type equality only.
    """

    def match(self, rule: TriggerRule, payload: Dict[str, Any]) -> bool:
        if rule.source != "obsidian":
            return False
        when = rule.when or {}
        expected_event = when.get("event")
        if expected_event and payload.get("event_type") != expected_event:
            return False
        # 其他 when key 在 legacy path 这层不评估; 新 engine 已 cover。
        # 不主动拒绝其他 key — 走 best-effort allow。
        return True


_INSTANCE = _ObsidianMatcher()
register_source("obsidian", _INSTANCE)


__all__ = ["SUPPORTED_EVENTS"]
