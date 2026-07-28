"""In-memory cooldown gate for trigger rules.

A module-level dict keeps the last-fire
timestamp per rule_id. Restart resets state (intentional — cooldowns are
short-horizon UX guards, not durable scheduling).

Threading note: hermes' trigger dispatch lives on the asyncio loop, so a
single-thread invariant is realistic today. We still wrap the dict in a
`threading.Lock()` so a future multi-thread caller (e.g. a launchd-driven
cron worker poking the same module) can't corrupt state.
"""

from __future__ import annotations

import threading
import time
from typing import Optional

# Module-level state: rule_id -> last fire timestamp (epoch seconds).
_last_fire: dict[str, float] = {}
_lock = threading.Lock()


def allow(rule_id: str, cooldown_seconds: int) -> bool:
    """Return True iff this rule may fire now.

    A rule fires when either:
      - it has never fired before, OR
      - more than ``cooldown_seconds`` seconds have elapsed since the last fire.

    ``cooldown_seconds <= 0`` disables the cooldown entirely (always allowed).
    """
    if cooldown_seconds <= 0:
        return True
    now = time.time()
    with _lock:
        last = _last_fire.get(rule_id)
    if last is None:
        return True
    return (now - last) > cooldown_seconds


def record_fire(rule_id: str) -> None:
    """Stamp ``rule_id`` as having fired right now."""
    now = time.time()
    with _lock:
        _last_fire[rule_id] = now


def time_until_allow(rule_id: str, cooldown_seconds: int) -> float:
    """Seconds remaining until ``rule_id`` is next allowed to fire.

    Returns 0.0 when the rule is already allowed (never fired, cooldown
    disabled, or cooldown already elapsed). Never returns a negative number.
    """
    if cooldown_seconds <= 0:
        return 0.0
    with _lock:
        last = _last_fire.get(rule_id)
    if last is None:
        return 0.0
    remaining = cooldown_seconds - (time.time() - last)
    return remaining if remaining > 0 else 0.0


def reset(rule_id: Optional[str] = None) -> None:
    """Clear cooldown state.

    ``rule_id=None`` wipes every recorded entry. Passing an unknown rule_id
    is a no-op. Intended for tests and the ``daemon reset`` admin path.
    """
    with _lock:
        if rule_id is None:
            _last_fire.clear()
        else:
            _last_fire.pop(rule_id, None)


def state_snapshot() -> dict[str, float]:
    """Return a shallow copy of the internal last-fire map.

    Useful for ``/triggers/debug`` style introspection and for tests that
    want to assert on bookkeeping without poking the private dict.
    """
    with _lock:
        return dict(_last_fire)
