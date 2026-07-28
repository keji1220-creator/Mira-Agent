"""Deterministic macOS PIM ingest worker.

Calendar and Reminders live in EventKit, so Python cannot read them directly.
This worker calls the existing mac-app reverse-RPC tools, writes raw snapshots
as L1 evidence, and mirrors stable native objects into L2 semantic records.
It never runs Agent and never writes final MEMORY.md / USER.md files.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from plugins.macos_pim._macos_pim import (
    MacosPimResult,
    _remediation as _macos_pim_remediation,
    call_macos_pim,
)
from plugins.memory.focus_guardian.memory import (
    MemoryStore,
    SemanticRecord,
    SourceRef,
)


PimRunner = Callable[[str, Dict[str, Any]], MacosPimResult]


def _default_data_root() -> Path:
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".focusguardian"


def _default_runner(method: str, args: Dict[str, Any]) -> MacosPimResult:
    return call_macos_pim(method, args)


@dataclass
class MacosPimIngestResult:
    ok: bool
    domains: Dict[str, int] = field(default_factory=dict)
    errors: List[Dict[str, Any]] = field(default_factory=list)
    l1_root: str = ""


class MacosPimIngestWorker:
    """One-shot Calendar/Reminders snapshot ingester."""

    DOMAIN_CALLS: Dict[str, tuple[str, Dict[str, Any]]] = {
        "reminders": ("macos_pim_reminders_list", {"completed": False, "limit": 500}),
        "calendar": ("macos_pim_calendar_events_upcoming", {"hours": 168}),
    }

    def __init__(
        self,
        *,
        data_root: Optional[Path] = None,
        runner: PimRunner = _default_runner,
        now_ms: Optional[int] = None,
        store: Optional[MemoryStore] = None,
        domains: Optional[Iterable[str]] = None,
    ) -> None:
        self.data_root = data_root or _default_data_root()
        self.runner = runner
        self.now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        self.l1_root = self.data_root / "memory" / "macos_pim"
        self.store = store or MemoryStore(
            db_path=self.data_root / "memory" / "db" / "memory.sqlite"
        )
        self._owns_store = store is None
        self.domains = _normalize_domains(domains, self.DOMAIN_CALLS)

    @staticmethod
    def stable_suffix(value: str, length: int = 16) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]

    def close(self) -> None:
        if self._owns_store:
            self.store.close()

    def run(self) -> MacosPimIngestResult:
        result = MacosPimIngestResult(ok=True, l1_root=str(self.l1_root))
        try:
            for domain in self.domains:
                method, args = self.DOMAIN_CALLS[domain]
                pim_result = self.runner(method, dict(args))
                snapshot_path = self._write_snapshot(domain, pim_result)
                if not pim_result.ok:
                    result.ok = False
                    result.domains[domain] = 0
                    error = {
                        "domain": domain,
                        "error_kind": pim_result.error_kind,
                        "error": pim_result.error,
                        "remediation": _macos_pim_remediation(pim_result.error_kind),
                    }
                    if _requires_action(pim_result.error_kind):
                        error["status"] = "ACTION_REQUIRED"
                    result.errors.append(error)
                    continue
                count = self._write_l2(domain, pim_result.data, snapshot_path)
                result.domains[domain] = count
            self._write_last_run(result)
            return result
        finally:
            self.close()

    def _write_snapshot(self, domain: str, pim_result: MacosPimResult) -> Path:
        out_dir = self.l1_root / domain
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{self.now_ms}.json"
        path.write_text(
            json.dumps({
                "ok": pim_result.ok,
                "domain": domain,
                "captured_at": self.now_ms,
                "data": pim_result.data,
                "error_kind": pim_result.error_kind,
                "error": pim_result.error,
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path

    def _write_last_run(self, result: MacosPimIngestResult) -> None:
        sync_dir = self.l1_root / "_sync"
        sync_dir.mkdir(parents=True, exist_ok=True)
        (sync_dir / "last_run.json").write_text(
            json.dumps({
                "ok": result.ok,
                "captured_at": self.now_ms,
                "domains": result.domains,
                "errors": result.errors,
                "l1_root": result.l1_root,
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _write_l2(self, domain: str, data: Any, snapshot_path: Path) -> int:
        items = _extract_items(data, ("items", "events", "reminders", "data"))
        if domain == "reminders":
            for item in items:
                self._upsert_reminder(item, snapshot_path)
            return len(items)
        if domain == "calendar":
            for item in items:
                self._upsert_calendar_event(item, snapshot_path)
            return len(items)
        return 0

    def _upsert_reminder(self, item: Dict[str, Any], snapshot_path: Path) -> str:
        native_id = _first_string(item, ("id", "reminder_id", "url"))
        if not native_id:
            native_id = self.stable_suffix(
                json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
            )
        title = _first_string(item, ("title", "name", "text")) or native_id
        source_ref_id = "src_" + self.stable_suffix(f"macos_pim:reminders:{native_id}")
        record_id = "sem_" + self.stable_suffix(f"macos_pim:reminders:{native_id}")
        due_at = _first_int(item, ("due_at", "due_date", "deadline", "start_at"))
        completed = bool(item.get("completed")) if isinstance(item, dict) else False

        self.store.upsert_semantic_record(SemanticRecord(
            id=record_id,
            record_type="native_task",
            title=title,
            body=f"Apple Reminder: {title}",
            source="macos_pim",
            writer_type="deterministic",
            confidence=1.0,
            status="done" if completed else "active",
            subject_type="reminder",
            subject_id=native_id,
            source_ref_id=source_ref_id,
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            created_at=self.now_ms,
            updated_at=self.now_ms,
            meta={
                "connector": "macos_pim",
                "domain": "reminders",
                "native_id": native_id,
                "completed": completed,
                "due_at": due_at,
                "list_name": _first_string(item, ("list_name", "calendar_title")),
            },
        ))
        self.store.upsert_source_ref(SourceRef(
            id=source_ref_id,
            source="macos_pim",
            domain="reminders",
            native_id=native_id,
            entity_type="semantic_record",
            entity_id=record_id,
            url=f"x-apple-reminderkit://REMCDReminder/{native_id}",
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            meta={"title": title},
        ))
        return record_id

    def _upsert_calendar_event(self, item: Dict[str, Any], snapshot_path: Path) -> str:
        native_id = _first_string(item, ("id", "event_id", "calendar_event_id", "url"))
        if not native_id:
            native_id = self.stable_suffix(
                json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
            )
        title = _first_string(item, ("title", "summary", "name")) or native_id
        source_ref_id = "src_" + self.stable_suffix(f"macos_pim:calendar:{native_id}")
        record_id = "sem_" + self.stable_suffix(f"macos_pim:calendar:{native_id}")
        start_at = _first_int(item, ("start_at", "start", "start_time"))
        end_at = _first_int(item, ("end_at", "end", "end_time"))

        self.store.upsert_semantic_record(SemanticRecord(
            id=record_id,
            record_type="calendar_event",
            title=title,
            body=f"Apple Calendar event: {title}",
            source="macos_pim",
            writer_type="deterministic",
            confidence=1.0,
            subject_type="calendar_event",
            subject_id=native_id,
            source_ref_id=source_ref_id,
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            created_at=self.now_ms,
            updated_at=self.now_ms,
            meta={
                "connector": "macos_pim",
                "domain": "calendar",
                "native_id": native_id,
                "start_at": start_at,
                "end_at": end_at,
                "calendar_name": _first_string(item, ("calendar_name", "calendar_title")),
            },
        ))
        self.store.upsert_source_ref(SourceRef(
            id=source_ref_id,
            source="macos_pim",
            domain="calendar",
            native_id=native_id,
            entity_type="semantic_record",
            entity_id=record_id,
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            meta={"title": title},
        ))
        return record_id


def _extract_items(data: Any, keys: Iterable[str]) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for key in keys:
        value = data.get(key)
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]
        if isinstance(value, dict):
            nested = _extract_items(value, keys)
            if nested:
                return nested
    for value in data.values():
        if isinstance(value, dict):
            nested = _extract_items(value, keys)
            if nested:
                return nested
    return []


def _requires_action(error_kind: Optional[str]) -> bool:
    return error_kind in {
        "PERMISSION_DENIED",
        "RPC_UNAVAILABLE",
        "RPC_TIMEOUT",
        "METHOD_UNREGISTERED",
        "READ_ONLY_MODE",
    }


def _normalize_domains(
    domains: Optional[Iterable[str]],
    domain_calls: Dict[str, tuple[str, Dict[str, Any]]],
) -> List[str]:
    if domains is None:
        return list(domain_calls)
    selected: List[str] = []
    unknown: List[str] = []
    for domain in domains:
        key = str(domain or "").strip()
        if not key:
            continue
        if key not in domain_calls:
            unknown.append(key)
            continue
        if key not in selected:
            selected.append(key)
    if unknown:
        raise ValueError(
            "Unsupported macos_pim ingest domain(s): "
            + ", ".join(sorted(unknown))
        )
    return selected


def _first_string(item: Dict[str, Any], keys: Iterable[str]) -> Optional[str]:
    for key in keys:
        value = item.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def _first_int(item: Dict[str, Any], keys: Iterable[str]) -> Optional[int]:
    for key in keys:
        value = item.get(key)
        if value is None or value == "":
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def run_once(
    *,
    data_root: Optional[Path] = None,
    runner: PimRunner = _default_runner,
    now_ms: Optional[int] = None,
    domains: Optional[Iterable[str]] = None,
) -> MacosPimIngestResult:
    worker = MacosPimIngestWorker(
        data_root=data_root,
        runner=runner,
        now_ms=now_ms,
        domains=domains,
    )
    return worker.run()


__all__ = ["MacosPimIngestResult", "MacosPimIngestWorker", "run_once"]
