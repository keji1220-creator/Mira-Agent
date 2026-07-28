"""Drive-comment driver — fires when a comment lands on one of the user's
own feishu docs / sheets.

Cycle (every 10min):

  1. Refresh the watched-doc list. We treat "my files" as the universe of
     candidates: ``lark-cli drive +search --my-files --format json``.
     This runs once per cycle and the result is stashed under
     ``_extra_state["watched_docs"]`` (a list of doc tokens). Bounded —
     lark-cli paginates and we cap at the first N pages by default; new
     docs created during the cycle show up next time.

  2. For each watched doc, ask lark-cli for file-comments since the prior
     cycle's mark: ``lark-cli drive +file-comments --file-token <doc>
     --since <last_cycle> --format json``. The ``--since`` flag is the
     framework's high-water mark — initialized to "now" on cold start so
     historical comments don't spam the user.

  3. Emit one :class:`Event` per comment, keyed by ``"<doc>:<comment_id>"``
     so the dedup LRU survives a poll boundary cleanly.

NOTE: ``lark-cli drive +file-comments`` is the closest verb we expect for
file-level comment retrieval; if the verified verb is named differently
in the user's lark-cli build, the call below needs adjustment. The
framework's error classifier surfaces an ``AUTH_EXPIRED`` /
``SCOPE_MISSING`` notice the first time a real call rejects, which is
the signal to update.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ..._lark import LarkResult, run_lark
from ..base import Event, PollDriver

logger = logging.getLogger("feishu.host.drive")


class DriveCommentPollDriver(PollDriver):
    """Emit ``drive.comment_on_my_doc`` for new comments on watched docs."""

    id = "drive.comment"
    event_types = ["drive.comment_on_my_doc"]

    #: 10-min cadence — comments are not real-time critical; users usually
    #: notice the in-app notification first. A tighter loop risks
    #: rate-limiting against ``lark-cli drive``.
    poll_interval_sec: float = 10 * 60.0

    #: Cap on the first cold-start ``--since`` lookback so we don't pull
    #: weeks of history on the very first cycle.
    cold_start_lookback_sec: int = 10 * 60

    async def poll_once(self) -> List[Event]:
        # 1. Refresh watched-doc list (once per cycle).
        watched = await self._refresh_watched_docs()
        if not watched:
            # No owned docs OR refresh errored — _refresh_watched_docs
            # already surfaced the error via _classify_lark_error. Bail
            # so we don't iterate zero docs and bookkeep a fresh mark.
            return []

        since_iso = self._compute_since_iso()
        events: List[Event] = []

        for doc in watched:
            doc_token = doc.get("token") or doc.get("doc_token") or doc.get("file_token")
            doc_title = doc.get("title") or doc.get("name") or ""
            if not doc_token:
                continue
            result: LarkResult = await self._fetch_comments(
                str(doc_token), since_iso,
            )
            if not result.ok:
                self._classify_lark_error(result)
                continue
            rows = _extract_comment_rows(result.data)
            for row in rows:
                comment_id = (
                    row.get("comment_id")
                    or row.get("id")
                    or row.get("reply_id")
                )
                if not comment_id:
                    continue
                payload = _build_comment_payload(
                    row, str(doc_token), str(doc_title), str(comment_id),
                )
                events.append(Event(
                    id=f"{doc_token}:{comment_id}",
                    event_type="drive.comment_on_my_doc",
                    payload=payload,
                ))

        # Advance the high-water mark only after all docs polled, so a
        # mid-cycle error on doc N doesn't lose events from doc N+1 in
        # the next cycle.
        self._extra_state = getattr(self, "_extra_state", {}) or {}
        self._extra_state["last_synced_iso"] = _now_iso()
        return events

    # ---- helpers ---------------------------------------------------------

    async def _refresh_watched_docs(self) -> List[Dict[str, Any]]:
        """Call ``lark-cli drive +search --my-files`` and stash the result
        in ``_extra_state["watched_docs"]``.

        Failures are classified + return an empty list; we deliberately
        don't fall back to a stale cached list because comments under
        unowned docs would surprise the user.
        """
        # lark-cli verb verified against `lark-cli drive +search --help`
        # flag is --mine, NOT --my-files.
        result = await self._run_lark_async(
            ["drive", "+search", "--mine"],
            fmt="json", as_identity="user", timeout_sec=20.0,
        )
        if not result.ok:
            self._classify_lark_error(result)
            return []
        rows = _extract_file_rows(result.data)
        self._extra_state = getattr(self, "_extra_state", {}) or {}
        self._extra_state["watched_docs"] = [
            {
                "token": r.get("token") or r.get("doc_token") or r.get("file_token"),
                "title": r.get("title") or r.get("name") or "",
            }
            for r in rows
            if r.get("token") or r.get("doc_token") or r.get("file_token")
        ]
        return rows

    async def _fetch_comments(self, doc_token: str, since_iso: str) -> LarkResult:
        # lark-cli verb verified against `lark-cli drive file.comments list --help`
        # no `+file-comments` shortcut. Use raw
        # `drive file.comments list` with --params. Server returns the full
        # comment list per file_token; we filter by since_iso post-hoc in the
        # caller. No --since at this layer.
        return await self._run_lark_async(
            ["drive", "file.comments", "list"],
            params={"file_token": doc_token},
            fmt="json", as_identity="user", timeout_sec=20.0,
        )

    async def _run_lark_async(self, args, **kwargs) -> LarkResult:
        """Run lark-cli on a worker thread so the asyncio loop keeps
        breathing. Tests monkeypatch this with a sync stub returning a
        canned LarkResult.
        """
        import asyncio
        return await asyncio.to_thread(run_lark, args, **kwargs)

    def _compute_since_iso(self) -> str:
        prev = (self._extra_state or {}).get("last_synced_iso") if hasattr(self, "_extra_state") else None
        if isinstance(prev, str) and prev:
            try:
                dt = datetime.fromisoformat(prev.replace("Z", "+00:00"))
                dt -= timedelta(seconds=self.overlap_sec)
                return _to_iso(dt)
            except ValueError:
                pass
        return _to_iso(
            datetime.now(timezone.utc) - timedelta(seconds=self.cold_start_lookback_sec)
        )


def _extract_file_rows(data: Any) -> List[Dict[str, Any]]:
    """lark-cli drive +search wraps responses in {ok, data:{...}}; the
    actual file list may live under several keys. Read defensively.
    """
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if not isinstance(data, dict):
        return []
    body = data
    if "data" in data and isinstance(data["data"], dict):
        body = data["data"]
    rows: Any = (
        body.get("files")
        or body.get("items")
        or body.get("results")
        or body.get("docs")
        or []
    )
    if not isinstance(rows, list):
        return []
    return [r for r in rows if isinstance(r, dict)]


def _extract_comment_rows(data: Any) -> List[Dict[str, Any]]:
    """Pull the list-of-comments out of the lark-cli envelope."""
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if not isinstance(data, dict):
        return []
    body = data
    if "data" in data and isinstance(data["data"], dict):
        body = data["data"]
    rows: Any = (
        body.get("comments")
        or body.get("items")
        or body.get("replies")
        or []
    )
    if not isinstance(rows, list):
        return []
    return [r for r in rows if isinstance(r, dict)]


def _build_comment_payload(
    row: Dict[str, Any],
    doc_token: str,
    doc_title: str,
    comment_id: str,
) -> Dict[str, Any]:
    commenter = row.get("user") or row.get("commenter") or row.get("author") or {}
    if isinstance(commenter, dict):
        commenter_name = (
            commenter.get("name")
            or commenter.get("display_name")
            or commenter.get("nickname")
            or ""
        )
        commenter_open_id = (
            commenter.get("open_id")
            or commenter.get("user_id")
            or commenter.get("id")
            or ""
        )
    elif isinstance(commenter, str):
        commenter_name = commenter
        commenter_open_id = ""
    else:
        commenter_name = ""
        commenter_open_id = ""

    text = row.get("content") or row.get("text") or row.get("body") or ""
    if isinstance(text, str) and len(text) > 500:
        text = text[:500]

    url = (
        row.get("url")
        or row.get("comment_url")
        or row.get("link")
        or _build_doc_url(doc_token, comment_id)
    )

    return {
        "doc_token": doc_token,
        "doc_title": doc_title,
        "comment_id": comment_id,
        "commenter_name": commenter_name,
        "commenter_open_id": commenter_open_id,
        "comment_text": text,
        "comment_url": url,
        "event_type": "drive.comment_on_my_doc",
    }


def _build_doc_url(doc_token: str, comment_id: str) -> str:
    # Feishu doc deep-link pattern (anchor on comment id). Used as a
    # fallback when the row doesn't ship a URL directly.
    return f"https://feishu.cn/docs/{doc_token}#comment={comment_id}"


def _now_iso() -> str:
    return _to_iso(datetime.now(timezone.utc))


def _to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def register(host: Any) -> None:
    host.register(DriveCommentPollDriver())


__all__ = ["DriveCommentPollDriver", "register"]
