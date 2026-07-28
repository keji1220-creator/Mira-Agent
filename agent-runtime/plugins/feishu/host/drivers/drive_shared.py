"""Drive-shared driver — fires when someone shares a file with the user.

Periodically runs ``lark-cli drive +search --recent-shared-with-me
--since <last_cycle> --format json`` and emits a generic
``Event(event_type="drive.shared_with_me")`` for every file token we
haven't already seen.

The framework :class:`PollDriver` handles dedup (by file_token), state
persistence, and dispatch — this module is just the lark-cli boundary
+ payload normalization.

NOTE: the canonical verb for "files recently shared with me" is not
independently confirmed against the current lark-cli build. If the verb
is named differently in the user's environment, the framework's error
classifier will surface the failure on first call. The 10-min cadence
is intentionally relaxed: file shares are not real-time critical.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ..._lark import LarkResult, run_lark
from ..base import Event, PollDriver

logger = logging.getLogger("feishu.host.drive")


class DriveSharedPollDriver(PollDriver):
    """Emit ``drive.shared_with_me`` for newly-shared-with-me files."""

    id = "drive.shared"
    event_types = ["drive.shared_with_me"]

    #: 10-min cadence — see module docstring.
    poll_interval_sec: float = 10 * 60.0

    #: Cold-start lookback. Avoid spamming the user with weeks of
    #: historical shares on first cycle.
    cold_start_lookback_sec: int = 10 * 60

    async def poll_once(self) -> List[Event]:
        since_iso = self._compute_since_iso()
        # lark-cli verb verified against `lark-cli drive +search --help`
        # no --recent-shared-with-me / --since flags.
        # Closest fit: --opened-since (start of "my opened" time window) which
        # fires for docs others recently shared and you opened. For strict
        # shared-with-me semantics use --sharer-ids ou_xxx, but we don't know
        # peers a priori; --opened-since is the broad-net approximation.
        result: LarkResult = await self._run_lark_async(
            ["drive", "+search", "--opened-since", since_iso],
            fmt="json", as_identity="user", timeout_sec=20.0,
        )
        if not result.ok:
            self._classify_lark_error(result)
            return []

        rows = _extract_file_rows(result.data)
        events: List[Event] = []
        for row in rows:
            file_token = (
                row.get("file_token")
                or row.get("token")
                or row.get("doc_token")
                or row.get("id")
            )
            if not file_token:
                continue
            payload = _build_share_payload(row, str(file_token))
            events.append(Event(
                id=str(file_token),
                event_type="drive.shared_with_me",
                payload=payload,
            ))

        self._extra_state = getattr(self, "_extra_state", {}) or {}
        self._extra_state["last_synced_iso"] = _now_iso()
        return events

    async def _run_lark_async(self, args, **kwargs) -> LarkResult:
        """Run lark-cli on a worker thread; tests stub by replacing this."""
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
    """Drive search wraps responses in {ok, data:{files: [...]}}; read
    defensively across the few synonymous shapes we've seen.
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


def _build_share_payload(row: Dict[str, Any], file_token: str) -> Dict[str, Any]:
    shared_by = row.get("shared_by") or row.get("owner") or row.get("from") or {}
    if isinstance(shared_by, dict):
        sharer_name = (
            shared_by.get("name")
            or shared_by.get("display_name")
            or shared_by.get("nickname")
            or ""
        )
        sharer_open_id = (
            shared_by.get("open_id")
            or shared_by.get("user_id")
            or shared_by.get("id")
            or ""
        )
    elif isinstance(shared_by, str):
        sharer_name = shared_by
        sharer_open_id = ""
    else:
        sharer_name = ""
        sharer_open_id = ""

    file_title = (
        row.get("title")
        or row.get("name")
        or row.get("file_name")
        or ""
    )
    file_type = (
        row.get("type")
        or row.get("file_type")
        or row.get("obj_type")
        or ""
    )
    url = (
        row.get("url")
        or row.get("file_url")
        or row.get("link")
        or _build_file_url(file_token, file_type)
    )

    return {
        "file_token": file_token,
        "file_title": file_title,
        "file_type": file_type,
        "shared_by": sharer_name,
        "shared_by_open_id": sharer_open_id,
        "url": url,
        "event_type": "drive.shared_with_me",
    }


def _build_file_url(file_token: str, file_type: str) -> str:
    # Feishu file URLs vary by type; this is a best-effort fallback for
    # generic doc-style tokens. The matcher rule can override with
    # `{{url}}` directly from payload when lark-cli ships one.
    if file_type in ("docx", "doc", "docs"):
        return f"https://feishu.cn/docs/{file_token}"
    if file_type == "sheet":
        return f"https://feishu.cn/sheets/{file_token}"
    if file_type == "slides":
        return f"https://feishu.cn/slides/{file_token}"
    return f"https://feishu.cn/file/{file_token}"


def _now_iso() -> str:
    return _to_iso(datetime.now(timezone.utc))


def _to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def register(host: Any) -> None:
    host.register(DriveSharedPollDriver())


__all__ = ["DriveSharedPollDriver", "register"]
