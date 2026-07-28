"""Bitable record-changed driver — opt-in per (app_token, table_id).

Fires ``bitable.record_changed`` when any field of a record in an
explicitly-watched bitable table changes. Bitable change events are
intentionally OPT-IN per table (see ``ARCHITECTURE.md``
§1.2 exception #3): a generic "every base, every table" poller would
fan out far past most users' tolerable noise floor. The opt-in shape:
each rule supplies ``when.app_token`` + ``when.table_id``, and this
driver only polls the union of (app_token, table_id) pairs that at
least one rule names.

Detection is checksum-based. For each watched table the driver queries
``lark-cli base +data-query --app-token <X> --table-id <Y>`` and
computes a deterministic sha1 over each row's field-values. The driver
keeps the per-record checksum from the previous cycle in
``_extra_state["seen_records"][app_token][table_id]`` (a dict
``record_id → checksum``); a record fires iff its current checksum
differs from the persisted one. The framework-managed seen-id set
provides idempotency at the *event* level (one ``(app_token, table_id,
record_id, new_checksum)`` quadruple fires at most once across cycles
+ restarts).

Why not poll-by-modified-time: the bitable APIs surface a
``last_modified_time`` per record but its granularity + propagation
delay across the user's various base regions are not consistent
enough to rely on as the source of truth — checksum-on-the-payload is
deterministic.

Cadence: 5 minutes. Bitable record edits aren't realtime-sensitive
(a 5-min lag for a "did anyone touch the budget sheet" surfacing is
fine), and tighter polling fan-outs hit lark-cli rate ceilings when
the user opts in many tables.

Payload shape (canonical — see
``plugins/memory/focus_guardian/triggers/sources/feishu.py`` for the
matcher contract):

  {
    "app_token":     "bascn...",
    "table_id":      "tblxxx...",
    "record_id":     "recyyy...",
    "record_fields": {...},          # current field values
    "prev_checksum": "<sha1>" | None, # None on first sighting
    "event_type":    "bitable.record_changed",
  }
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Dict, List, Optional, Set, Tuple

from ..._lark import LarkResult, run_lark
from ..base import Event, PollDriver

logger = logging.getLogger("feishu.host.bitable")


class BitableRecordChangedDriver(PollDriver):
    """Periodic poll over ``lark-cli base +data-query`` for opted-in
    bitable tables.

    Opt-in scope: the union of (app_token, table_id) pairs supplied by
    feishu rules with ``when.event == "bitable.record_changed"``. Tables
    not named by any rule are NEVER polled.
    """

    id = "bitable.record_changed"
    event_types = ["bitable.record_changed"]

    #: 5-minute cadence. See module docstring for rationale.
    poll_interval_sec: float = 5 * 60.0

    async def poll_once(self) -> List[Event]:
        rules = self._load_rules_for_source()
        scopes = _collect_table_scopes(rules)
        if not scopes:
            # No rule has opted any table in — nothing to do this cycle.
            return []

        # _extra_state is populated by ``base._load_state`` only when a
        # state file already exists; on cold start the attribute may be
        # missing entirely. Defensively initialize so the framework's
        # ``_save_state`` reads our checksum cache back later.
        extra = getattr(self, "_extra_state", None)
        if not isinstance(extra, dict):
            extra = {}
            self._extra_state = extra

        # Ensure the per-table checksum cache is shaped correctly.
        seen_records = extra.setdefault("seen_records", {})
        if not isinstance(seen_records, dict):
            # Corrupted state — start fresh; framework will rewrite next save.
            seen_records = {}
            extra["seen_records"] = seen_records

        out: List[Event] = []
        for app_token, table_id in sorted(scopes):
            try:
                events = await self._poll_table(
                    app_token, table_id, seen_records,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "feishu bitable.record_changed: poll (%s, %s) crashed: %s",
                    app_token, table_id, exc,
                )
                continue
            out.extend(events)
        return out

    async def _poll_table(
        self,
        app_token: str,
        table_id: str,
        seen_records: Dict[str, Dict[str, Dict[str, str]]],
    ) -> List[Event]:
        # lark-cli verb verified against `lark-cli base +record-list --help`
        # +data-query takes JSON --dsl, awkward for a
        # bare "list records in a table" call. +record-list is the dedicated
        # listing verb. Flag is --base-token (NOT --app-token); table_id remains.
        result: LarkResult = await self._run_lark_async(
            [
                "base", "+record-list",
                "--base-token", app_token,
                "--table-id", table_id,
            ],
            fmt="json", as_identity="user", timeout_sec=20.0,
        )
        if not result.ok:
            self._classify_lark_error(result)
            return []

        records = _extract_records(result.data)
        # Per-table checksum bucket lives at
        # _extra_state["seen_records"][app_token][table_id].
        per_app = seen_records.setdefault(app_token, {})
        prev_table: Dict[str, str] = per_app.setdefault(table_id, {})
        next_table: Dict[str, str] = {}

        events: List[Event] = []
        for rec in records:
            record_id = (
                rec.get("record_id")
                or rec.get("id")
                or rec.get("recordId")
            )
            if not record_id:
                continue
            fields = rec.get("fields") or rec.get("field_values") or {}
            if not isinstance(fields, dict):
                fields = {}
            checksum = _checksum_fields(fields)
            next_table[str(record_id)] = checksum
            prev_checksum = prev_table.get(str(record_id))
            if prev_checksum == checksum:
                continue
            # Either new record (prev_checksum is None) or changed
            # (prev_checksum != checksum). Framework dedup by the event
            # id ensures we only fire once per (record, new-checksum)
            # across cycles + restarts.
            events.append(Event(
                id=f"{app_token}:{table_id}:{record_id}:{checksum}",
                event_type="bitable.record_changed",
                payload={
                    "app_token": app_token,
                    "table_id": table_id,
                    "record_id": str(record_id),
                    "record_fields": fields,
                    "prev_checksum": prev_checksum,
                    "event_type": "bitable.record_changed",
                },
            ))

        # Replace the per-table cache with the current snapshot so the
        # next cycle compares against what we just saw (and deleted
        # records drop out of the cache instead of lingering forever).
        per_app[table_id] = next_table
        return events

    async def _run_lark_async(self, args, **kwargs) -> LarkResult:
        """Run lark-cli in a worker thread to keep the asyncio loop alive.

        Tests override this by monkeypatching to return a canned
        ``LarkResult`` synchronously.
        """
        import asyncio
        return await asyncio.to_thread(run_lark, args, **kwargs)


def _collect_table_scopes(rules: List[Any]) -> Set[Tuple[str, str]]:
    """Return the set of (app_token, table_id) pairs at least one rule
    has opted into. Rules missing either field are skipped with a
    one-shot log line — the matcher rejects them at dispatch time too.
    """
    scopes: Set[Tuple[str, str]] = set()
    for rule in rules:
        when = getattr(rule, "when", None) or {}
        if when.get("event") != "bitable.record_changed":
            continue
        app_token = when.get("app_token")
        table_id = when.get("table_id")
        if not app_token or not table_id:
            logger.warning(
                "feishu bitable rule %s: missing app_token or table_id "
                "(both required); rule inert",
                getattr(rule, "id", "<unknown>"),
            )
            continue
        scopes.add((str(app_token), str(table_id)))
    return scopes


def _extract_records(data: Any) -> List[Dict[str, Any]]:
    """Pull the list-of-records array out of whatever shape ``base
    +data-query`` emits. Read defensively — the open-platform shape
    nests under ``{ok, data: {records: [...]}}`` but third-party
    wrappers sometimes flatten.
    """
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("records"), list):
        return [r for r in data["records"] if isinstance(r, dict)]
    if isinstance(data.get("items"), list):
        return [r for r in data["items"] if isinstance(r, dict)]
    inner = data.get("data")
    if isinstance(inner, dict):
        if isinstance(inner.get("records"), list):
            return [r for r in inner["records"] if isinstance(r, dict)]
        if isinstance(inner.get("items"), list):
            return [r for r in inner["items"] if isinstance(r, dict)]
        if isinstance(inner.get("rows"), list):
            return [r for r in inner["rows"] if isinstance(r, dict)]
    if isinstance(data.get("rows"), list):
        return [r for r in data["rows"] if isinstance(r, dict)]
    return []


def _checksum_fields(fields: Dict[str, Any]) -> str:
    """Deterministic sha1 over the field-value mapping.

    Stability requirements:
      - Key ordering: ``json.dumps(..., sort_keys=True)`` so a different
        emit ordering by lark-cli doesn't synthesize a false-positive
        change.
      - Unicode: ``ensure_ascii=False`` keeps the payload byte-stable
        across Python builds (the default would escape non-ASCII into
        ``\\uXXXX`` which is stable, but loses readability if a log
        ever shows the digest input).
      - Non-JSON-serializable values: fall back to ``repr()`` so the
        checksum is always computable (e.g. lark-cli sometimes embeds
        ``datetime``-like custom objects depending on its build).
    """
    try:
        blob = json.dumps(fields, sort_keys=True, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        blob = repr(sorted(fields.items())).encode("utf-8")
    return hashlib.sha1(blob).hexdigest()


def register(host: Any) -> None:
    host.register(BitableRecordChangedDriver())


__all__ = ["BitableRecordChangedDriver", "register"]
