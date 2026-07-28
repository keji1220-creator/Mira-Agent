"""page_change_poll — 周期 poll Notion 的 page created / updated 事件。

driver id: ``notion.page_change.poll``
event types:
  - ``notion.page_created``  (新 page 在 user-visible workspace 里出现)
  - ``notion.page_updated``  (existing page 被 update; 不同 page_id 用)

Default polling interval: 60 seconds.

All API calls use ``run_ntn("api", ..., body=...)`` through the ntn CLI
subprocess.

Strategy (不变)
================

和 mention_poll 不同, 这个 driver 关心**所有** integration 可见的 page
变化, 用 ``last_edited_time`` 滑动窗口区分:

  - 第一次见 page_id (state ``known_ids`` 里没有) → page_created
  - 见过 + last_edited_time > 上次 cycle (state ``last_edited_by_id``) → page_updated

state shape::

    {
      "extra": {
        "last_full_scan_ts_unix": 1715600000.0,
        "known_ids": {"<page_id>": "<last_edited_iso>", ...},
      },
      "seen_ids": [...]    # framework 自动维护 (event dedup)
    }

framework ``_seen_ids`` LRU 是 event 级 (event_id = page_change:<page>:<ts>);
``known_ids`` 是 page 级 (区分 created vs updated)。两套独立。

"known_ids" 上限 cap 在 5000, 超过用 ts 排序 LRU 截断 (避免 state file
无限增长)。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from connectors._base import Event, PollDriver

from ..._ntn import (
    NOTION_ACTIONABLE_KINDS,
    NtnResult,
    _user_message_for,
    run_ntn,
)

logger = logging.getLogger("notion.host.page_change")

DEFAULT_POLL_INTERVAL_SEC = 60.0
DEFAULT_PAGES_PER_CYCLE = 50
DEFAULT_NTN_TIMEOUT_SEC = 15.0
KNOWN_IDS_CAP = 5000


class NotionPageChangePollDriver(PollDriver):
    """周期 poll page change driver。

    继承 :class:`PollDriver`; 实现 ``poll_once`` + 自定义
    error message + 自定义 cap 配置。
    """

    connector_name = "notion"
    id = "notion.page_change.poll"
    event_types = ["notion.page_created", "notion.page_updated"]

    def __init__(self) -> None:
        self.poll_interval_sec = self._resolve_poll_interval()
        # 测试 hook — 默认走真 ``run_ntn``; 测试 monkeypatch 注入 stub
        self._request_fn = run_ntn
        self._pages_per_cycle = self._resolve_pages_per_cycle()

    async def setup(self, **kwargs: Any) -> None:
        await super().setup(**kwargs)
        if not hasattr(self, "_extra_state"):
            self._extra_state = {}
        # 兜底初始化 known_ids dict
        if "known_ids" not in self._extra_state or not isinstance(
            self._extra_state.get("known_ids"), dict,
        ):
            self._extra_state["known_ids"] = {}

    def _actionable_error_kinds(self):
        return NOTION_ACTIONABLE_KINDS

    def _user_message_for(self, kind: str, raw: str) -> str:  # type: ignore[override]
        return _user_message_for(kind, raw)

    def _subprocess_extra_namespace_vars(self):  # type: ignore[override]
        from ..._ntn import _NTN_NAMESPACE_VARS
        return _NTN_NAMESPACE_VARS

    # ---- poll loop -----------------------------------------------------

    async def poll_once(self) -> List[Event]:
        """One cycle: 拉最近 last_edited_time desc 的 page, 跟 known_ids
        对比 → emit page_created / page_updated events。
        """
        try:
            result: NtnResult = await asyncio.to_thread(
                self._request_fn,
                "api", "v1/search", "-X", "POST",
                body={
                    "filter": {"value": "page", "property": "object"},
                    "sort": {"direction": "descending", "timestamp": "last_edited_time"},
                    "page_size": self._pages_per_cycle,
                },
                timeout_sec=DEFAULT_NTN_TIMEOUT_SEC,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("notion page_change.poll: search crashed: %s", exc)
            return []

        if not result.ok:
            self._classify_error(result)
            return []

        body = result.data or {}
        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list):
            return []

        events: List[Event] = []
        known_ids: Dict[str, str] = self._extra_state.get("known_ids", {})
        if not isinstance(known_ids, dict):
            known_ids = {}

        cold_start = not known_ids  # 第一次跑, 全部当 known, 不 fire page_created
        for page in results:
            if not isinstance(page, dict):
                continue
            page_id = page.get("id")
            if not isinstance(page_id, str) or not page_id:
                continue
            last_edited = page.get("last_edited_time")
            if not isinstance(last_edited, str) or not last_edited:
                continue
            last_edited_ms = self._parse_iso_to_ms(last_edited)
            page_url = str(page.get("url") or "")
            title = self._extract_title(page)

            event: Optional[Event] = None
            if page_id not in known_ids:
                if cold_start:
                    # 第一次见 page 但是冷启动 — 不要把 workspace 里所有现有 page
                    # 都当作 created event 涌出来
                    pass
                else:
                    event = Event(
                        id=f"page_created:{page_id}",
                        event_type="notion.page_created",
                        payload={
                            "page_id": page_id,
                            "page_url": page_url,
                            "page_title": title,
                            "created_at": str(page.get("created_time") or last_edited),
                            "last_edited_time": last_edited,
                            "created_by": str(
                                (page.get("created_by") or {}).get("id", "")
                            ),
                            "parent_type": (
                                (page.get("parent") or {}).get("type", "")
                                if isinstance(page.get("parent"), dict) else ""
                            ),
                        },
                        fired_at_ms=last_edited_ms,
                    )
            else:
                prev_edited = known_ids.get(page_id)
                if isinstance(prev_edited, str) and prev_edited != last_edited:
                    # 只在 last_edited_time 真变才 emit updated
                    event = Event(
                        id=f"page_updated:{page_id}:{last_edited_ms or 0}",
                        event_type="notion.page_updated",
                        payload={
                            "page_id": page_id,
                            "page_url": page_url,
                            "page_title": title,
                            "previous_edited_time": prev_edited,
                            "last_edited_time": last_edited,
                            "last_edited_by": str(
                                (page.get("last_edited_by") or {}).get("id", "")
                            ),
                            "parent_type": (
                                (page.get("parent") or {}).get("type", "")
                                if isinstance(page.get("parent"), dict) else ""
                            ),
                        },
                        fired_at_ms=last_edited_ms,
                    )
            if event is not None:
                events.append(event)
            known_ids[page_id] = last_edited

        # LRU 截断 known_ids 防止无限增长
        if len(known_ids) > KNOWN_IDS_CAP:
            items = sorted(known_ids.items(), key=lambda kv: kv[1] or "", reverse=True)
            known_ids = dict(items[:KNOWN_IDS_CAP])
        self._extra_state["known_ids"] = known_ids
        self._extra_state["last_full_scan_ts_unix"] = time.time()
        return events

    # ---- helpers -------------------------------------------------------

    @staticmethod
    def _extract_title(page: Dict[str, Any]) -> str:
        props = page.get("properties")
        if not isinstance(props, dict):
            return ""
        for k, v in props.items():
            if not isinstance(v, dict):
                continue
            if v.get("type") != "title":
                continue
            arr = v.get("title")
            if isinstance(arr, list):
                texts = [
                    (rt.get("plain_text") or "") if isinstance(rt, dict) else ""
                    for rt in arr
                ]
                joined = "".join(texts).strip()
                if joined:
                    return joined[:200]
        url = page.get("url") or ""
        return str(url).rsplit("/", 1)[-1].replace("-", " ")[:80]

    @staticmethod
    def _parse_iso_to_ms(iso: Any) -> Optional[int]:
        if not isinstance(iso, str) or not iso:
            return None
        try:
            dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None

    @staticmethod
    def _resolve_poll_interval() -> float:
        env = os.environ.get("FG_NOTION_POLL_INTERVAL_SEC")
        if env:
            try:
                return float(env)
            except ValueError:
                pass
        return DEFAULT_POLL_INTERVAL_SEC

    @staticmethod
    def _resolve_pages_per_cycle() -> int:
        env = os.environ.get("FG_NOTION_PAGES_PER_CYCLE")
        if env:
            try:
                v = int(env)
                if 1 <= v <= 100:
                    return v
            except ValueError:
                pass
        return DEFAULT_PAGES_PER_CYCLE


def register(host: Any) -> None:
    host.register(NotionPageChangePollDriver())


__all__ = ["NotionPageChangePollDriver", "register"]
