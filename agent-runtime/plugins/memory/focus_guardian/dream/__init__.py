"""Dream pipelines — distill from L1 raw → L2 distilled → L3 core.

Implemented tiers:
  hourly  — 1h     — cheap LLM call summarizing screen + dialog window
  daily   — 24h    — main LLM call for durable consolidation

Each tier reads from the lower tier (or L1 raw for hourly), writes a row
to the digests table, and may update entities / commitments / core blocks.
"""
from .distill_engine import DistillEngine
from .hourly import HourlyDigest
from .daily import DailyDream

__all__ = ["DistillEngine", "HourlyDigest", "DailyDream"]
