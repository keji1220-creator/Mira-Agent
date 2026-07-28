"""Pre-spawn filters for the Trigger path.

Applies BEFORE spawning a hermes session. Zero LLM cost. Deterministic.

Design (see ARCHITECTURE.md):

  Trigger sources (cron / event / screen) emit TriggerCandidate
       ↓
  PreSpawnFilter.evaluate(candidate) → PASS | DEFER | DROP
       ↓
  spawn hermes session iff PASS
       ↓
  bookkeeping for budget cap (sent count) on session completion

Filters (in order, cheapest first):

  ① 250ms merge window — collapse concurrent triggers to single fire
  ② skipWhenBusy       — defer if another agent session is in flight
  ③ Notification gate  — only when surface_type == 'user_notify':
       a. quiet hours (HEARTBEAT.md `## quiet hours: HH:MM-HH:MM`)
       b. budget cap   (HEARTBEAT.md `## daily budget: N messages, M per hour`)

Why these belong here instead of the agent system prompt:
  - Cheap: deterministic check vs LLM round-trip per candidate
  - Reliable: no LLM hallucination ("you said quiet hours but pinged anyway")
  - Configurable: user edits HEARTBEAT.md → effective immediately
  - Universal: same filters apply to trigger candidates that opt into
    user_notify. Heartbeat no longer uses surface_type routing; it emits the
    exact no-op token heartbeat_ok when silent, and any other output is a
    normal session result.

Filter chain is pure Python, fully unit-testable without daemon / LLM.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ============================================================
# Types
# ============================================================

class SurfaceType(str, Enum):
    """How a trigger expects to interact with the user."""
    USER_NOTIFY = "user_notify"      # quiet-hours + budget gates apply
    MEMORY_ONLY = "memory_only"      # only skipWhenBusy + merge (Dream); no notification
    SILENT_ACTION = "silent_action"  # agent does work, no user-visible output


class Decision(str, Enum):
    PASS = "pass"     # spawn session
    DEFER = "defer"   # re-queue with delay (skipWhenBusy / merge)
    DROP = "drop"     # discard with audit (quiet hours / budget exceeded)


@dataclass
class TriggerCandidate:
    """Candidate before spawn. All trigger sources produce one of these."""
    source: str                              # "cron" / "event" / "screen"
    source_id: str                           # job_id / subscription_id / rule_id
    surface_type: SurfaceType
    payload: Dict[str, Any] = field(default_factory=dict)
    # When the source emitted this candidate — used by merge window.
    emitted_at_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    # Optional priority override (1-10); merge window keeps highest.
    priority: int = 5


@dataclass
class FilterResult:
    decision: Decision
    reason: str = ""              # human-readable why
    defer_until_ms: Optional[int] = None  # only set when DEFER


# ============================================================
# Quiet hours parsing
# ============================================================

# Matches lines like:
#   "## quiet hours: 23:00-08:00"
#   "## quiet hours: 22:30-09:00"
#   "## quiet_hours: 23:00-08:00"
_QUIET_HOURS_RE = re.compile(
    r"^##\s*quiet[\s_-]*hours?\s*:\s*(\d{1,2}):(\d{2})\s*[-—–]\s*(\d{1,2}):(\d{2})\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def parse_quiet_hours(heartbeat_md_text: str) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
    """Parse quiet hours from HEARTBEAT.md content.

    Returns ((start_h, start_m), (end_h, end_m)) or None if not configured.
    """
    m = _QUIET_HOURS_RE.search(heartbeat_md_text)
    if not m:
        return None
    sh, sm, eh, em = (int(g) for g in m.groups())
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        return None
    return ((sh, sm), (eh, em))


def is_in_quiet_hours(
    quiet_hours: Tuple[Tuple[int, int], Tuple[int, int]],
    now: Optional[datetime] = None,
) -> bool:
    """Is `now` inside the (start, end) quiet hours window?

    Window can wrap midnight (start > end), in which case `inside` means
    `now >= start OR now < end`.
    """
    n = now or datetime.now()
    cur = (n.hour, n.minute)
    start, end = quiet_hours
    if start <= end:
        return start <= cur < end
    # wraps midnight
    return cur >= start or cur < end


# ============================================================
# Budget cap parsing
# ============================================================

# Matches lines like:
#   "## daily budget: 12 messages, 3 per hour"
#   "## daily budget: 12, 3 per hour"
#   "## daily budget: 12 / 3"
_BUDGET_RE = re.compile(
    r"^##\s*daily\s*budget\s*:\s*(\d+)(?:\s*messages?)?[\s,/]*(\d+)?(?:\s*(?:per\s*hour|/h|/hr))?",
    re.IGNORECASE | re.MULTILINE,
)


def parse_budget(heartbeat_md_text: str) -> Tuple[int, int]:
    """Parse `(daily_max, hourly_max)` from HEARTBEAT.md.

    Defaults: 12 messages / day, 3 per hour. These are the OpenClaw
    reference numbers (cf. ARCHITECTURE.md).
    """
    m = _BUDGET_RE.search(heartbeat_md_text)
    if not m:
        return (12, 3)
    daily = int(m.group(1))
    hourly = int(m.group(2)) if m.group(2) else max(1, daily // 4)
    return (daily, hourly)


# ============================================================
# Sent-count provider (callable)
# ============================================================

class SentCountProvider:
    """Pluggable count-of-recently-sent-messages source.

    Production: queries hermes sessions/<id>.json metadata for sessions
    that emitted user-visible output (vs [SILENT] silent).
    Tests: subclass / mock with deterministic counts.

    Deliberately small interface so we can swap impl without touching
    PreSpawnFilter logic.
    """

    def get_sent_count(self, *, surface_type: SurfaceType, since_ms: int) -> int:
        """Count of user-visible messages sent since `since_ms` for the
        given surface_type. Used to enforce daily / hourly caps."""
        raise NotImplementedError


class StubSentCountProvider(SentCountProvider):
    """Always returns 0. Useful for tests / before sessions/ is wired up."""
    def get_sent_count(self, *, surface_type: SurfaceType, since_ms: int) -> int:
        return 0


# ============================================================
# In-flight session tracker (for skipWhenBusy)
# ============================================================

class InFlightTracker:
    """Tracks currently-spawning / in-flight hermes sessions.

    Production: queries GatewayRunner._agent_cache (or active session
    registry). Tests: increment / decrement directly.

    Used by PreSpawnFilter.skipWhenBusy: if the cron path is about to
    fire heartbeat but a chat session is mid-stream, defer 250ms and try
    again — don't compete with the user.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = 0

    def increment(self) -> None:
        with self._lock:
            self._count += 1

    def decrement(self) -> None:
        with self._lock:
            self._count = max(0, self._count - 1)

    def in_flight_count(self) -> int:
        with self._lock:
            return self._count


# ============================================================
# Merge window (in-memory rolling buffer)
# ============================================================

class MergeWindow:
    """250ms collapse buffer.

    Use:
      window = MergeWindow(window_ms=250)
      window.offer(candidate)
      time.sleep(0.25)
      survivors = window.drain()  # returns winners by priority

    Multiple candidates with same source_id collapse into the highest-
    priority one. Different source_ids each get a slot.

    Why merge: cron heartbeat tick @ minute boundary + a screen rule
    fire @ same instant + a webhook event @ same instant → 3 spawns
    competing for resources. Merge picks 1 to fire, others queued.

    OpenClaw style: a 250ms "did anything else come in?" wait, then
    decide. Cf. ARCHITECTURE.md.
    """

    def __init__(self, window_ms: int = 250) -> None:
        self.window_ms = window_ms
        self._lock = threading.Lock()
        # source_id → highest-priority candidate seen so far
        self._slots: Dict[str, TriggerCandidate] = {}

    def offer(self, cand: TriggerCandidate) -> None:
        with self._lock:
            existing = self._slots.get(cand.source_id)
            if existing is None or cand.priority > existing.priority:
                self._slots[cand.source_id] = cand

    def drain(self) -> List[TriggerCandidate]:
        with self._lock:
            survivors = list(self._slots.values())
            self._slots.clear()
        return survivors

    def is_empty(self) -> bool:
        with self._lock:
            return len(self._slots) == 0


# ============================================================
# Main filter chain
# ============================================================

@dataclass
class PreSpawnConfig:
    """Snapshot of HEARTBEAT.md filter parameters."""
    quiet_hours: Optional[Tuple[Tuple[int, int], Tuple[int, int]]] = None
    daily_budget: int = 12
    hourly_budget: int = 3
    skip_when_busy: bool = True   # only false for chat path / debug


def load_config_from_heartbeat_md(path: Path) -> PreSpawnConfig:
    """Read HEARTBEAT.md, extract quiet hours + budget. Returns defaults
    if file missing / unparseable."""
    if not path.exists():
        return PreSpawnConfig()
    try:
        text = path.read_text(encoding="utf-8")
    except Exception as e:
        logger.warning("HEARTBEAT.md read failed: %s — using defaults", e)
        return PreSpawnConfig()
    qh = parse_quiet_hours(text)
    daily, hourly = parse_budget(text)
    return PreSpawnConfig(
        quiet_hours=qh, daily_budget=daily, hourly_budget=hourly,
    )


class PreSpawnFilter:
    """Apply filter chain to a TriggerCandidate.

    Stateful: holds InFlightTracker + MergeWindow + reference to
    SentCountProvider. Construct once at gateway startup; call
    `evaluate(candidate)` per-trigger.

    Thread-safe: each filter primitive has its own lock.
    """

    def __init__(
        self,
        config: PreSpawnConfig,
        *,
        sent_count_provider: SentCountProvider,
        in_flight_tracker: Optional[InFlightTracker] = None,
        merge_window: Optional[MergeWindow] = None,
        clock_ms: Optional[Callable[[], int]] = None,
    ) -> None:
        self.config = config
        self.sent_count_provider = sent_count_provider
        self.in_flight_tracker = in_flight_tracker or InFlightTracker()
        self.merge_window = merge_window or MergeWindow(window_ms=250)
        self._now_ms = clock_ms or (lambda: int(time.time() * 1000))

    def evaluate(self, cand: TriggerCandidate) -> FilterResult:
        """Filter chain in order: merge → skipWhenBusy → notification gate."""
        # ① skipWhenBusy
        if self.config.skip_when_busy and self.in_flight_tracker.in_flight_count() > 0:
            return FilterResult(
                decision=Decision.DEFER,
                reason="skipWhenBusy: another session in flight",
                defer_until_ms=self._now_ms() + self.merge_window.window_ms,
            )

        # ② notification gate (only for user_notify)
        if cand.surface_type == SurfaceType.USER_NOTIFY:
            # ②a quiet hours
            if self.config.quiet_hours and is_in_quiet_hours(self.config.quiet_hours):
                return FilterResult(
                    decision=Decision.DROP,
                    reason="quiet hours",
                )
            # ②b budget cap
            now = self._now_ms()
            day_ago_ms = now - 24 * 3600 * 1000
            hour_ago_ms = now - 3600 * 1000
            sent_today = self.sent_count_provider.get_sent_count(
                surface_type=SurfaceType.USER_NOTIFY, since_ms=day_ago_ms,
            )
            sent_hour = self.sent_count_provider.get_sent_count(
                surface_type=SurfaceType.USER_NOTIFY, since_ms=hour_ago_ms,
            )
            if sent_today >= self.config.daily_budget:
                return FilterResult(
                    decision=Decision.DROP,
                    reason=f"daily budget exceeded ({sent_today}/{self.config.daily_budget})",
                )
            if sent_hour >= self.config.hourly_budget:
                return FilterResult(
                    decision=Decision.DROP,
                    reason=f"hourly budget exceeded ({sent_hour}/{self.config.hourly_budget})",
                )

        # ③ Non-user_notify candidates skip the notification gate. They still
        # went through skipWhenBusy above.

        return FilterResult(decision=Decision.PASS, reason="all filters passed")

    def reload_config(self, config: PreSpawnConfig) -> None:
        """Hot-reload after HEARTBEAT.md edit. Tracker / merge window are
        preserved; only the policy parameters update."""
        self.config = config


# ============================================================
# Convenience: full filter pipeline for one candidate
# ============================================================

def filter_one(
    cand: TriggerCandidate,
    *,
    heartbeat_md_path: Optional[Path] = None,
    sent_count_provider: Optional[SentCountProvider] = None,
    in_flight_tracker: Optional[InFlightTracker] = None,
) -> FilterResult:
    """One-shot filter for testing / scripts.

    In production, GatewayRunner holds a single PreSpawnFilter instance
    and routes all candidates through it (so merge window + tracker work
    correctly). Don't use this in the hot path.
    """
    cfg = (
        load_config_from_heartbeat_md(heartbeat_md_path)
        if heartbeat_md_path else PreSpawnConfig()
    )
    f = PreSpawnFilter(
        cfg,
        sent_count_provider=sent_count_provider or StubSentCountProvider(),
        in_flight_tracker=in_flight_tracker,
    )
    return f.evaluate(cand)
