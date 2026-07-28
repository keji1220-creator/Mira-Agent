"""mention_poll — 周期 poll Notion 搜索, 检测 mention + comment。

driver id: ``notion.mention.poll``
event types:
  - ``notion.page_mentioned``    用户在 page 中被 @
  - ``notion.comment_received``  用户 own 的 page 收到新评论 (comment.created)

Default polling interval: 60 seconds.

All API calls use ``run_ntn("api", "GET"/"POST", path, body=...)``
(ntn CLI subprocess)。
  - Auth 由 ntn 自己管 (Keychain), 我们不读 token 文件
  - rate limit 由 ntn 自己 throttle, 不需要 TokenBucket
  - NtnResult exposes the shared connector result shape

Strategy (不变)
================

Notion REST 没有直接的 "我被 mention" 端点。两条路径:

  1. **Search-based**: ``POST /v1/search`` 按 ``last_edited_time`` 排序 (desc),
     窗口内的 page 抓回来, 对每页**只读 title + first 500 chars** (不递归,
     省 API quota), 用 regex 检测 ``@<我的名字>`` 或 ``@user.id``。
  2. **Comments endpoint**: ``GET /v1/comments?block_id=...`` 列每个 active
     page 的最新 comment, 找 ``mentions`` 数组里包含本人 id 的。

state 持久化:
  - ``last_search_ts``: 上次 cycle 的 unix ts (秒), 控制 search 窗口
  - ``seen_ids``: framework 自动维护 (LRU 500), 用于跨 cycle 去重

graceful network
=================

Network failures are classified by the shared listener base and enter its
service-notice/backoff path. Per-call timeouts and a page cap keep one cycle
bounded so it does not block the other drivers.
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

logger = logging.getLogger("notion.host.mention")


DEFAULT_POLL_INTERVAL_SEC = 60.0
DEFAULT_LOOKBACK_OVERLAP_SEC = 120  # 比 cycle 长一点, 兜底边界 mention
COLD_START_LOOKBACK_SEC = 5 * 60
DEFAULT_PAGES_PER_CYCLE = 20
DEFAULT_NTN_TIMEOUT_SEC = 15.0


class NotionMentionPollDriver(PollDriver):
    """Search-based mention + comment poll driver。

    Driver id ``notion.mention.poll``。继承 :class:`PollDriver`,
    其 ``run()`` loop / dedup / state / backoff / dispatch 全部 inherited;
    本子类只 implement ``poll_once``。
    """

    connector_name = "notion"
    id = "notion.mention.poll"
    event_types = ["notion.page_mentioned", "notion.comment_received"]

    def __init__(self) -> None:
        self.poll_interval_sec = self._resolve_poll_interval()
        # 测试 hook — 默认走真 ``run_ntn``; 测试 monkeypatch 注入 stub。
        # 签名: callable(*ntn_args, body=..., timeout_sec=..., parse_json=...) -> NtnResult
        self._request_fn = run_ntn
        # 解析后的 user_id, setup 时一次性 fetch
        self._user_id: Optional[str] = None
        # cap pages per cycle (env override 用)
        self._pages_per_cycle = self._resolve_pages_per_cycle()

    # ---- framework hooks ----------------------------------------------

    async def setup(self, **kwargs: Any) -> None:
        await super().setup(**kwargs)
        if not hasattr(self, "_extra_state"):
            self._extra_state = {}
        # 一次性 fetch own user_id, 用于 mention 检测
        await self._refresh_user_id()

    def _actionable_error_kinds(self):
        return NOTION_ACTIONABLE_KINDS

    def _user_message_for(self, kind: str, raw: str) -> str:  # type: ignore[override]
        return _user_message_for(kind, raw)

    def _subprocess_extra_namespace_vars(self):  # type: ignore[override]
        # 让 base 框架也 strip Notion namespace var,
        # 跟 ``_ntn.run_ntn`` 内部 strip 一致。这条路径仅用于 :class:`EventPusher`
        # 子类。
        from ..._ntn import _NTN_NAMESPACE_VARS
        return _NTN_NAMESPACE_VARS

    # ---- poll loop -----------------------------------------------------

    async def poll_once(self) -> List[Event]:
        """One cycle: search recent edited pages → 检测 page 内 mention +
        per-page 抓 comments → 返回 Event list。

        framework 在 outer loop 自己处理 dedup / dispatch / state 落盘;
        我们只负责返回去 list。
        """
        rules = self._load_rules_for_source()
        # 即便没 rule 也 poll — 这样 cron warm-up / observability 一致 (跟
        # feishu im.poll 行为相同)。
        _ = rules

        now = time.time()
        last_search_ts = float(self._extra_state.get("last_search_ts_unix", 0.0) or 0.0)
        if last_search_ts <= 0:
            window_start = now - COLD_START_LOOKBACK_SEC
        else:
            window_start = last_search_ts - DEFAULT_LOOKBACK_OVERLAP_SEC

        events: List[Event] = []

        # ---- search 最近 edited pages ----
        # ``ntn api v1/search -X POST`` + stdin JSON body
        search_result: NtnResult = await asyncio.to_thread(
            self._request_fn,
            "api", "v1/search", "-X", "POST",
            body={
                "filter": {"value": "page", "property": "object"},
                "sort": {"direction": "descending", "timestamp": "last_edited_time"},
                "page_size": self._pages_per_cycle,
            },
            timeout_sec=DEFAULT_NTN_TIMEOUT_SEC,
        )
        if not search_result.ok:
            self._classify_error(search_result)
            return []

        body = search_result.data or {}
        pages: List[Dict[str, Any]] = []
        results = body.get("results") if isinstance(body, dict) else None
        if isinstance(results, list):
            for p in results:
                if not isinstance(p, dict):
                    continue
                last_edited = self._parse_iso_to_unix(p.get("last_edited_time"))
                if last_edited is None or last_edited < window_start:
                    continue
                pages.append(p)

        # ---- per page: mention detection + comments fetch ----
        for page in pages:
            page_id = page.get("id") or ""
            if not page_id:
                continue
            # mention 检测: 我们 check page title + 第一层 block (cheap)
            try:
                title = self._extract_page_title(page)
                first_chars = await self._fetch_page_first_text(page_id)
                if self._text_mentions_user(title) or self._text_mentions_user(first_chars):
                    last_edited_ms = self._parse_iso_to_ms(page.get("last_edited_time"))
                    page_url = str(page.get("url") or "")
                    mention_id = f"mention:{page_id}:{last_edited_ms or 0}"
                    events.append(Event(
                        id=mention_id,
                        event_type="notion.page_mentioned",
                        payload={
                            "page_id": page_id,
                            "page_url": page_url,
                            "page_title": title,
                            "mentioning_user_id": str(
                                (page.get("last_edited_by") or {}).get("id", "")
                            ),
                            "mentioning_user_name": "",
                            "context_snippet": first_chars[:200],
                            "first_500_chars": first_chars[:500],
                        },
                        fired_at_ms=last_edited_ms,
                    ))
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "notion mention.poll: page %s mention check failed: %s",
                    page_id, exc,
                )

            # comments: 每个 page 拉 first page of comments (page_size=20)
            try:
                comm_events = await self._fetch_page_comments(page_id, page)
                events.extend(comm_events)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "notion mention.poll: page %s comments fetch failed: %s",
                    page_id, exc,
                )

        # 更新 state — 即便部分 page 失败, last_search_ts 仍前进 (window
        # overlap 兜底)
        self._extra_state["last_search_ts_unix"] = now
        return events

    # ---- helpers -------------------------------------------------------

    async def _refresh_user_id(self) -> None:
        try:
            result = await asyncio.to_thread(
                self._request_fn,
                "api", "v1/users/me",
                timeout_sec=DEFAULT_NTN_TIMEOUT_SEC,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("notion mention.poll: /users/me crashed: %s", exc)
            return
        if not result.ok:
            self._classify_error(result)
            return
        data = result.data or {}
        if isinstance(data, dict):
            uid = data.get("id")
            if isinstance(uid, str) and uid:
                self._user_id = uid
                self._extra_state["user_id"] = uid
                # 也存 name 供 mention 匹配
                bot = data.get("bot") if isinstance(data.get("bot"), dict) else {}
                owner = (bot.get("owner") if isinstance(bot, dict) else None) or {}
                user_obj = owner.get("user") if isinstance(owner, dict) else None
                if isinstance(user_obj, dict):
                    name = user_obj.get("name")
                    if isinstance(name, str) and name:
                        self._extra_state["user_name"] = name
                # ntn login 后 /users/me 直接返回 person user, 不是 bot wrapper
                # — fallback 读顶层 name
                top_name = data.get("name")
                if isinstance(top_name, str) and top_name and "user_name" not in self._extra_state:
                    self._extra_state["user_name"] = top_name

    async def _fetch_page_first_text(self, page_id: str) -> str:
        """抓 page 头几个 block 的纯文本 (cheap, 单次 children list)。"""
        try:
            result = await asyncio.to_thread(
                self._request_fn,
                "api", f"v1/blocks/{page_id}/children?page_size=10",
                timeout_sec=DEFAULT_NTN_TIMEOUT_SEC,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("notion mention.poll: block list crashed for %s: %s",
                         page_id, exc)
            return ""
        if not result.ok:
            return ""
        body = result.data or {}
        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list):
            return ""
        chunks: List[str] = []
        for b in results:
            if not isinstance(b, dict):
                continue
            btype = b.get("type", "")
            inner = b.get(btype) if isinstance(b.get(btype), dict) else {}
            rich = inner.get("rich_text") if isinstance(inner, dict) else None
            if isinstance(rich, list):
                for rt in rich:
                    if not isinstance(rt, dict):
                        continue
                    pt = rt.get("plain_text")
                    if isinstance(pt, str):
                        chunks.append(pt)
        return " ".join(chunks)[:500]

    async def _fetch_page_comments(
        self, page_id: str, page_obj: Dict[str, Any],
    ) -> List[Event]:
        """对 page 拉首页 comments, 转 comment_received Event。

        Notion API: ``GET /v1/comments?block_id=<page_id>``。可能 403
        (integration 没 share — 走 classify); 失败一律返 []。
        """
        try:
            result = await asyncio.to_thread(
                self._request_fn,
                "api", f"v1/comments?block_id={page_id}&page_size=20",
                timeout_sec=DEFAULT_NTN_TIMEOUT_SEC,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("notion comments crashed for %s: %s", page_id, exc)
            return []
        if not result.ok:
            # comment 403 是常态 (integration 可能没装 read_comments
            # capability); 不强 surface, 跑一遍 classify 让 base 决定
            self._classify_error(result)
            return []

        events: List[Event] = []
        body = result.data or {}
        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list):
            return []
        page_url = str(page_obj.get("url") or "")
        page_title = self._extract_page_title(page_obj)
        for c in results:
            if not isinstance(c, dict):
                continue
            cid = c.get("id")
            if not isinstance(cid, str) or not cid:
                continue
            ctime_ms = self._parse_iso_to_ms(c.get("created_time"))
            author = c.get("created_by") if isinstance(c.get("created_by"), dict) else {}
            author_id = author.get("id") if isinstance(author, dict) else ""
            # self comment skip
            if self._user_id and author_id == self._user_id:
                continue
            text = self._extract_comment_text(c)
            events.append(Event(
                id=f"comment:{cid}",
                event_type="notion.comment_received",
                payload={
                    "comment_id": cid,
                    "page_id": page_id,
                    "page_url": page_url,
                    "page_title": page_title,
                    "author_user_id": author_id or "",
                    "context_snippet": text[:200],
                    "first_500_chars": text[:500],
                },
                fired_at_ms=ctime_ms,
            ))
        return events

    @staticmethod
    def _extract_page_title(page: Dict[str, Any]) -> str:
        """从 Notion page 对象抽 title 文本 (适配 root page + database row)。"""
        props = page.get("properties") if isinstance(page.get("properties"), dict) else {}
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
    def _extract_comment_text(comment: Dict[str, Any]) -> str:
        arr = comment.get("rich_text")
        if not isinstance(arr, list):
            return ""
        out: List[str] = []
        for rt in arr:
            if not isinstance(rt, dict):
                continue
            pt = rt.get("plain_text")
            if isinstance(pt, str):
                out.append(pt)
        return " ".join(out).strip()

    def _text_mentions_user(self, text: str) -> bool:
        """检测 text 是否 @ 自己。

        简化路径: 用 username (state.user_name) 或 user_id 做 substring match。
        Notion 的 @ 在文本里展开通常是 "@<Name>" 形式, mention block
        的 rich_text item 类型 = "mention" 又是另一种检测 (我们没有展开到 block
        粒度, 因此使用 substring 检测)。
        """
        if not text:
            return False
        name = (self._extra_state.get("user_name") or "").strip()
        if name and (f"@{name}" in text or name in text):
            return True
        uid = self._user_id or ""
        if uid and uid in text:
            return True
        return False

    @staticmethod
    def _parse_iso_to_unix(iso: Any) -> Optional[float]:
        if not isinstance(iso, str) or not iso:
            return None
        try:
            dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
            return dt.timestamp()
        except ValueError:
            return None

    @staticmethod
    def _parse_iso_to_ms(iso: Any) -> Optional[int]:
        ts = NotionMentionPollDriver._parse_iso_to_unix(iso)
        if ts is None:
            return None
        return int(ts * 1000)

    @staticmethod
    def _resolve_poll_interval() -> float:
        env = os.environ.get("FG_NOTION_POLL_INTERVAL_SEC")
        if env:
            try:
                return float(env)
            except ValueError:
                logger.warning(
                    "notion mention.poll: FG_NOTION_POLL_INTERVAL_SEC=%r unparseable; "
                    "fallback %.0fs", env, DEFAULT_POLL_INTERVAL_SEC,
                )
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
    host.register(NotionMentionPollDriver())


__all__ = ["NotionMentionPollDriver", "register"]
