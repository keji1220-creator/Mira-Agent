"""Deterministic Feishu ingest worker.

This is the small, cron-friendly bridge between ``lark-cli`` snapshots and
Mira's memory stack:

* L1: write raw JSON snapshots under ``<FG_DATA_ROOT>/memory/feishu/<domain>``.
* L2: normalize the useful objects into ``memory.sqlite``.

The worker is intentionally not an LLM skill. It is deterministic, fakeable in
tests, and safe to call from a preset system cron job.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from plugins.feishu._lark import LarkResult, _remediation as _lark_remediation, run_lark
from plugins.memory.focus_guardian.memory import (
    Commitment,
    Document,
    Event,
    MemoryStore,
    SemanticRecord,
    SourceRef,
)

LarkRunner = Callable[..., LarkResult]


def _default_data_root() -> Path:
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".focusguardian"


@dataclass
class FeishuIngestResult:
    ok: bool
    domains: Dict[str, int] = field(default_factory=dict)
    errors: List[Dict[str, Any]] = field(default_factory=list)
    l1_root: str = ""


class FeishuIngestWorker:
    """One-shot Feishu snapshot ingester."""

    DOMAIN_COMMANDS: Dict[str, List[str]] = {
        "status": ["auth", "status"],
        "calendar": ["calendar", "+agenda"],
        "task": ["task", "+get-my-tasks"],
        "docs": ["docs", "+search"],
        "drive": ["drive", "+search", "--query", "", "--edited-since", "7d", "--sort", "edit_time"],
        "wiki": ["wiki", "+space-list", "--page-all", "--page-size", "50"],
        "im": ["im", "+messages-search"],
        "mail": ["mail", "+triage"],
        "minutes": ["minutes", "+search"],
        "approval": ["approval", "tasks", "query"],
        "okr": ["okr", "+cycle-list"],
        "vc": ["vc", "+search"],
        "contact": ["contact", "+get-user"],
        "base": ["drive", "+search", "--query", "", "--doc-types", "bitable", "--opened-since", "30d", "--sort", "open_time"],
        "bitable": ["drive", "+search", "--query", "", "--doc-types", "bitable", "--opened-since", "30d", "--sort", "open_time"],
        "sheets": ["drive", "+search", "--query", "", "--doc-types", "sheet", "--opened-since", "30d", "--sort", "open_time"],
        "slides": ["drive", "+search", "--query", "", "--doc-types", "slides", "--opened-since", "30d", "--sort", "open_time"],
    }

    def __init__(
        self,
        *,
        data_root: Optional[Path] = None,
        runner: LarkRunner = run_lark,
        now_ms: Optional[int] = None,
        store: Optional[MemoryStore] = None,
        domains: Optional[Iterable[str]] = None,
    ) -> None:
        self.data_root = data_root or _default_data_root()
        self.runner = runner
        self.now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        self.l1_root = self.data_root / "memory" / "feishu"
        self.store = store or MemoryStore(
            db_path=self.data_root / "memory" / "db" / "memory.sqlite"
        )
        self._owns_store = store is None
        self.domains = _normalize_domains(domains, self.DOMAIN_COMMANDS)

    @staticmethod
    def stable_suffix(value: str, length: int = 16) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]

    def close(self) -> None:
        if self._owns_store:
            self.store.close()

    def run(self) -> FeishuIngestResult:
        result = FeishuIngestResult(ok=True, l1_root=str(self.l1_root))
        try:
            for domain in self.domains:
                args = self.DOMAIN_COMMANDS[domain]
                lark_result = self._call_lark(args)
                snapshot_path = self._write_snapshot(domain, lark_result)
                if not lark_result.ok:
                    result.ok = False
                    result.domains[domain] = 0
                    result.errors.append({
                        "domain": domain,
                        "error_kind": lark_result.error_kind,
                        "error": lark_result.error,
                        "remediation": _lark_remediation(lark_result.error_kind),
                    })
                    continue
                data = lark_result.data
                if domain == "docs":
                    try:
                        data = self._enrich_docs_data(lark_result.data)
                    except Exception as exc:  # noqa: BLE001 - enrichment is best-effort
                        result.errors.append({
                            "domain": domain,
                            "error_kind": "ENRICH_FAILED",
                            "error": f"{type(exc).__name__}: {exc}",
                            "remediation": (
                                "Docs enrichment is best-effort; raw search hits "
                                "were still ingested."
                            ),
                        })
                        data = lark_result.data
                if data is not lark_result.data:
                    lark_result = LarkResult(
                        ok=lark_result.ok,
                        data=data,
                        raw_stdout=lark_result.raw_stdout,
                        raw_stderr=lark_result.raw_stderr,
                        code=lark_result.code,
                        error_kind=lark_result.error_kind,
                        error=lark_result.error,
                    )
                    snapshot_path = self._write_snapshot(domain, lark_result)
                count = self._write_l2(domain, lark_result.data, snapshot_path)
                result.domains[domain] = count
            self._write_last_run(result)
            return result
        finally:
            self.close()

    def _call_lark(self, args: List[str]) -> LarkResult:
        if args == ["auth", "status"]:
            return self.runner(args, fmt=None, as_identity="", timeout_sec=20.0)
        if args == ["minutes", "+search"]:
            return self.runner(
                _minutes_search_args(self.now_ms),
                fmt="json",
                timeout_sec=45.0,
            )
        if args == ["vc", "+search"]:
            return self.runner(
                _vc_search_args(self.now_ms),
                fmt="json",
                timeout_sec=45.0,
            )
        if args == ["approval", "tasks", "query"]:
            return self.runner(
                args,
                params={"topic": "1", "status": "PENDING"},
                fmt="json",
                timeout_sec=45.0,
            )
        return self.runner(args, fmt="json", timeout_sec=45.0)

    def _enrich_docs_data(self, data: Any) -> Any:
        items = _extract_items(data, ("items", "docs", "documents", "data"))
        if not items:
            return data
        enriched: List[Dict[str, Any]] = []
        changed = False
        for item in items:
            normalized = _normalize_doc_item(item)
            token = _first_string(normalized, ("token", "doc_token", "document_id", "id"))
            fetch_payload = None
            if token:
                try:
                    fetched = self.runner(
                        ["docs", "+fetch", "--doc", token],
                        fmt="json",
                        timeout_sec=45.0,
                    )
                except Exception as exc:  # noqa: BLE001 - docs fetch is best-effort
                    normalized["fetch_status"] = "failed"
                    normalized["fetch_error_kind"] = type(exc).__name__
                    changed = True
                else:
                    if fetched.ok:
                        fetch_payload = fetched.data
                        normalized["fetch_status"] = "ok"
                    else:
                        normalized["fetch_status"] = "failed"
                        normalized["fetch_error_kind"] = (
                            fetched.error_kind or "FETCH_FAILED"
                        )
                    changed = True
            markdown = _extract_markdown(fetch_payload)
            if markdown:
                normalized["markdown"] = _truncate_text(markdown, 3000)
                normalized["markdown_length"] = len(markdown)
                changed = True
            if normalized != item:
                changed = True
            enriched.append(normalized)
        if not changed:
            return data
        return {
            "search": data,
            "items": enriched,
            "enriched_at": self.now_ms,
        }

    def _write_snapshot(self, domain: str, lark_result: LarkResult) -> Path:
        out_dir = self.l1_root / domain
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{self.now_ms}.json"
        body = {
            "ok": lark_result.ok,
            "domain": domain,
            "captured_at": self.now_ms,
            "data": lark_result.data,
            "error_kind": lark_result.error_kind,
            "error": lark_result.error,
        }
        path.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def _write_last_run(self, result: FeishuIngestResult) -> None:
        sync_dir = self.l1_root / "_sync"
        sync_dir.mkdir(parents=True, exist_ok=True)
        path = sync_dir / "last_run.json"
        path.write_text(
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
        if domain == "status":
            self._insert_snapshot_event("auth_status", domain, data, snapshot_path)
            return 1
        if domain == "calendar":
            items = _extract_items(data, ("events", "items", "calendar_items"))
            for item in items:
                self._upsert_calendar_semantic(item, snapshot_path)
            return len(items)
        if domain == "task":
            items = _extract_items(data, ("tasks", "items", "data"))
            for item in items:
                self._upsert_task_commitment(item, snapshot_path)
            return len(items)
        if domain == "docs":
            items = _extract_items(data, ("items", "docs", "documents", "data"))
            for item in items:
                self._upsert_document(item, snapshot_path)
            return len(items)
        if domain == "drive":
            return self._write_generic_domain(
                domain=domain,
                data=data,
                snapshot_path=snapshot_path,
                record_type="drive_file",
                event_type="drive_file_seen",
                subject_type="drive_file",
                item_keys=("items", "files", "documents", "data"),
                native_keys=("token", "file_token", "doc_token", "id", "url"),
                title_keys=("title", "name", "file_name"),
                body_keys=("summary", "description", "title", "name", "file_name"),
            )
        if domain == "wiki":
            return self._write_generic_domain(
                domain=domain,
                data=data,
                snapshot_path=snapshot_path,
                record_type="wiki_node",
                event_type="wiki_node_seen",
                subject_type="wiki_node",
                item_keys=("items", "nodes", "spaces", "data"),
                native_keys=("node_token", "space_id", "obj_token", "id", "url"),
                title_keys=("title", "name", "space_name"),
                body_keys=("description", "summary", "title", "name", "space_name"),
            )
        if domain == "im":
            items = _extract_items(data, ("messages", "items", "data"))
            for item in items:
                self._upsert_generic_semantic(
                    domain="im",
                    record_type="im_message",
                    event_type="im_message_seen",
                    item=item,
                    snapshot_path=snapshot_path,
                    native_keys=("message_id", "id", "msg_id", "message_app_link", "url"),
                    title_keys=("title", "chat_name", "sender_name", "from"),
                    body_keys=("text", "content", "message", "snippet", "summary"),
                    subject_type="message",
                )
            return len(items)
        if domain == "mail":
            items = _extract_items(data, ("messages", "items", "data"))
            for item in items:
                self._upsert_generic_semantic(
                    domain="mail",
                    record_type="mail_message",
                    event_type="mail_message_seen",
                    item=item,
                    snapshot_path=snapshot_path,
                    native_keys=("message_id", "mail_id", "id", "url"),
                    title_keys=("subject", "title", "from", "sender_name"),
                    body_keys=("snippet", "summary", "body_preview", "text", "content"),
                    subject_type="mail_message",
                )
            return len(items)
        if domain == "minutes":
            items = _extract_items(data, ("items", "minutes", "data"))
            for item in items:
                self._upsert_minutes_document(item, snapshot_path)
            return len(items)
        if domain == "approval":
            items = _extract_items(data, ("items", "tasks", "data", "instances"))
            for item in items:
                self._upsert_generic_semantic(
                    domain="approval",
                    record_type="approval_task",
                    event_type="approval_task_seen",
                    item=item,
                    snapshot_path=snapshot_path,
                    native_keys=("instance_id", "instance_code", "task_id", "id", "url"),
                    title_keys=("title", "name", "summary", "instance_name"),
                    body_keys=("description", "summary", "status", "title", "name"),
                    subject_type="approval_task",
                )
            return len(items)
        if domain == "okr":
            return self._write_generic_domain(
                domain=domain,
                data=data,
                snapshot_path=snapshot_path,
                record_type="okr_cycle",
                event_type="okr_cycle_seen",
                subject_type="okr_cycle",
                item_keys=("items", "cycles", "data"),
                native_keys=("cycle_id", "period_id", "id", "url"),
                title_keys=("title", "name", "period_name"),
                body_keys=("summary", "description", "title", "name", "period_name"),
            )
        if domain == "vc":
            return self._write_generic_domain(
                domain=domain,
                data=data,
                snapshot_path=snapshot_path,
                record_type="vc_meeting",
                event_type="vc_meeting_seen",
                subject_type="vc_meeting",
                item_keys=("items", "meetings", "data"),
                native_keys=("meeting_id", "id", "minute_token", "url"),
                title_keys=("topic", "title", "name", "summary"),
                body_keys=("summary", "topic", "title", "name"),
            )
        if domain == "contact":
            items = _extract_items(data, ("items", "users", "contacts", "data"))
            if not items and isinstance(data, dict):
                items = [data]
            for item in items:
                self._upsert_generic_semantic(
                    domain=domain,
                    record_type="contact_profile",
                    event_type="contact_profile_seen",
                    item=item,
                    snapshot_path=snapshot_path,
                    native_keys=("open_id", "user_id", "union_id", "id", "email"),
                    title_keys=("name", "userName", "en_name", "email"),
                    body_keys=("name", "userName", "department", "email", "mobile"),
                    subject_type="contact",
                )
            return len(items)
        if domain in {"base", "bitable", "sheets", "slides"}:
            record_type = {
                "base": "base_item",
                "bitable": "base_item",
                "sheets": "sheet_file",
                "slides": "slides_file",
            }[domain]
            return self._write_generic_domain(
                domain=domain,
                data=data,
                snapshot_path=snapshot_path,
                record_type=record_type,
                event_type=f"{domain}_item_seen",
                subject_type=record_type,
                item_keys=("items", "files", "documents", "data"),
                native_keys=("token", "file_token", "app_token", "spreadsheet_token", "id", "url"),
                title_keys=("title", "name", "file_name"),
                body_keys=("summary", "description", "title", "name", "file_name"),
            )
        return 0

    def _insert_snapshot_event(
        self,
        event_type: str,
        domain: str,
        payload: Any,
        snapshot_path: Path,
    ) -> str:
        event_id = "evt_" + self.stable_suffix(
            f"feishu:{domain}:{event_type}:{self.now_ms}:{json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)}"
        )
        event = Event(
            id=event_id,
            source="feishu",
            event_type=event_type,
            payload=payload if isinstance(payload, dict) else {"value": payload},
            occurred_at=self.now_ms,
            ingested_at=self.now_ms,
            meta={
                "connector": "feishu",
                "domain": domain,
                "raw_path": str(snapshot_path),
            },
        )
        try:
            self.store.insert_event(event)
        except Exception:
            # Event IDs include now+payload; duplicates are unlikely, but repeated
            # test fixtures can collide. L2 object upserts are the durable part.
            pass
        return event_id

    def _upsert_calendar_semantic(
        self,
        item: Dict[str, Any],
        snapshot_path: Path,
    ) -> str:
        event_id = self._insert_snapshot_event(
            "calendar_event",
            "calendar",
            item,
            snapshot_path,
        )
        native_id = _first_string(
            item,
            ("event_id", "calendar_event_id", "id", "uid", "url", "app_link"),
        )
        if not native_id:
            native_id = self.stable_suffix(
                json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
            )
        title = _first_string(item, ("summary", "title", "name")) or native_id
        source_ref_id = "src_" + self.stable_suffix(f"feishu:calendar:{native_id}")
        self.store.upsert_source_ref(SourceRef(
            id=source_ref_id,
            source="feishu",
            domain="calendar",
            native_id=native_id,
            entity_type="event",
            entity_id=event_id,
            url=_first_string(item, ("url", "link", "href", "app_link")),
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            meta={"title": title},
        ))
        record_id = "sem_" + self.stable_suffix(f"feishu:calendar:{native_id}")
        self.store.upsert_semantic_record(SemanticRecord(
            id=record_id,
            record_type="calendar_event",
            title=title,
            body=f"Feishu calendar event: {title}",
            source="feishu",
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
                "connector": "feishu",
                "domain": "calendar",
                "native_id": native_id,
                "payload": item,
            },
        ))
        return record_id

    def _upsert_document(self, item: Dict[str, Any], snapshot_path: Path) -> str:
        native_id = _first_string(item, ("token", "doc_token", "document_id", "id", "url"))
        if not native_id:
            native_id = self.stable_suffix(json.dumps(item, ensure_ascii=False, sort_keys=True, default=str))
        title = _first_string(item, ("title", "name", "display_name")) or native_id
        url = _first_string(item, ("url", "link", "href"))
        modified = _first_int(item, ("update_time", "updated_at", "last_modified_at", "modified_at"))
        markdown = _first_string(item, ("markdown", "content", "body"))
        doc_id = "doc_" + self.stable_suffix(f"feishu:docs:{native_id}")
        source_ref_id = "src_" + self.stable_suffix(f"feishu:docs:{native_id}")

        document = Document(
            id=doc_id,
            source="feishu",
            source_doc_id=native_id,
            title=title,
            url=url,
            last_modified_at=modified or self.now_ms,
            meta={
                "connector": "feishu",
                "domain": "docs",
                "source_ref": source_ref_id,
                "raw_path": str(snapshot_path),
            },
        )
        self.store.upsert_document(document)
        self.store.upsert_source_ref(SourceRef(
            id=source_ref_id,
            source="feishu",
            domain="docs",
            native_id=native_id,
            entity_type="document",
            entity_id=doc_id,
            url=url,
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            meta={"title": title},
        ))
        body = f"Feishu document: {title}"
        if markdown:
            body = f"{body}\n\n{_truncate_text(markdown, 3000)}"
        self.store.upsert_semantic_record(SemanticRecord(
            id="sem_" + self.stable_suffix(f"feishu:docs:{native_id}"),
            record_type="document",
            title=title,
            body=body,
            source="feishu",
            writer_type="deterministic",
            confidence=1.0,
            subject_type="document",
            subject_id=native_id,
            source_ref_id=source_ref_id,
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            created_at=self.now_ms,
            updated_at=self.now_ms,
            meta={
                "connector": "feishu",
                "domain": "docs",
                "native_id": native_id,
                "url": url,
                "markdown_length": len(markdown) if markdown else 0,
            },
        ))
        self._insert_snapshot_event("document_seen", "docs", item, snapshot_path)
        return doc_id

    def _upsert_minutes_document(
        self,
        item: Dict[str, Any],
        snapshot_path: Path,
    ) -> str:
        native_id = _first_string(item, ("minute_token", "token", "id", "url"))
        if not native_id:
            native_id = self.stable_suffix(
                json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
            )
        title = _first_string(item, ("title", "name", "topic")) or native_id
        url = _first_string(item, ("url", "link", "href"))
        modified = _first_int(item, ("updated_at", "update_time", "last_modified_at"))
        doc_id = "doc_" + self.stable_suffix(f"feishu:minutes:{native_id}")
        source_ref_id = "src_" + self.stable_suffix(f"feishu:minutes:{native_id}")

        self.store.upsert_document(Document(
            id=doc_id,
            source="feishu",
            source_doc_id=native_id,
            title=title,
            url=url,
            last_modified_at=modified or self.now_ms,
            meta={
                "connector": "feishu",
                "domain": "minutes",
                "source_ref": source_ref_id,
                "raw_path": str(snapshot_path),
            },
        ))
        self.store.upsert_source_ref(SourceRef(
            id=source_ref_id,
            source="feishu",
            domain="minutes",
            native_id=native_id,
            entity_type="document",
            entity_id=doc_id,
            url=url,
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            meta={"title": title},
        ))
        body = _body_from_fields(item, ("summary", "abstract", "title", "name"))
        self.store.upsert_semantic_record(SemanticRecord(
            id="sem_" + self.stable_suffix(f"feishu:minutes:{native_id}"),
            record_type="meeting_minutes",
            title=title,
            body=f"Feishu meeting minutes: {body or title}",
            source="feishu",
            writer_type="deterministic",
            confidence=1.0,
            subject_type="meeting_minutes",
            subject_id=native_id,
            source_ref_id=source_ref_id,
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            created_at=self.now_ms,
            updated_at=self.now_ms,
            meta={
                "connector": "feishu",
                "domain": "minutes",
                "native_id": native_id,
                "url": url,
            },
        ))
        self._insert_snapshot_event("minutes_seen", "minutes", item, snapshot_path)
        return doc_id

    def _upsert_generic_semantic(
        self,
        *,
        domain: str,
        record_type: str,
        event_type: str,
        item: Dict[str, Any],
        snapshot_path: Path,
        native_keys: Iterable[str],
        title_keys: Iterable[str],
        body_keys: Iterable[str],
        subject_type: str,
    ) -> str:
        native_id = _first_string(item, native_keys)
        if not native_id:
            native_id = self.stable_suffix(
                json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
            )
        title = _first_string(item, title_keys) or native_id
        body = _body_from_fields(item, body_keys) or title
        source_ref_id = "src_" + self.stable_suffix(f"feishu:{domain}:{native_id}")
        record_id = "sem_" + self.stable_suffix(f"feishu:{domain}:{native_id}")
        event_id = self._insert_snapshot_event(event_type, domain, item, snapshot_path)

        self.store.upsert_source_ref(SourceRef(
            id=source_ref_id,
            source="feishu",
            domain=domain,
            native_id=native_id,
            entity_type="semantic_record",
            entity_id=record_id,
            url=_first_string(item, ("url", "link", "href", "message_app_link")),
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            meta={"title": title, "event_id": event_id},
        ))
        meta = {
            "connector": "feishu",
            "domain": domain,
            "native_id": native_id,
            "payload": item,
        }
        for key in ("chat_name", "sender_name", "from", "status"):
            value = item.get(key)
            if value is not None:
                meta[key] = value
        self.store.upsert_semantic_record(SemanticRecord(
            id=record_id,
            record_type=record_type,
            title=title,
            body=f"Feishu {domain}: {body}",
            source="feishu",
            writer_type="deterministic",
            confidence=1.0,
            subject_type=subject_type,
            subject_id=native_id,
            source_ref_id=source_ref_id,
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            created_at=self.now_ms,
            updated_at=self.now_ms,
            meta=meta,
        ))
        return record_id

    def _write_generic_domain(
        self,
        *,
        domain: str,
        data: Any,
        snapshot_path: Path,
        record_type: str,
        event_type: str,
        subject_type: str,
        item_keys: Iterable[str],
        native_keys: Iterable[str],
        title_keys: Iterable[str],
        body_keys: Iterable[str],
    ) -> int:
        items = _extract_items(data, item_keys)
        for item in items:
            self._upsert_generic_semantic(
                domain=domain,
                record_type=record_type,
                event_type=event_type,
                item=item,
                snapshot_path=snapshot_path,
                native_keys=native_keys,
                title_keys=title_keys,
                body_keys=body_keys,
                subject_type=subject_type,
            )
        return len(items)

    def _upsert_task_commitment(self, item: Dict[str, Any], snapshot_path: Path) -> str:
        native_id = _first_string(item, ("guid", "task_guid", "task_id", "id", "url"))
        if not native_id:
            native_id = self.stable_suffix(json.dumps(item, ensure_ascii=False, sort_keys=True, default=str))
        title = _first_string(item, ("title", "summary", "name", "text", "content")) or native_id
        due_at = _first_int(item, ("due_at", "due_time", "deadline", "deadline_at"))
        status = _status_from_task(item)
        commitment_id = "com_" + self.stable_suffix(f"feishu:task:{native_id}")
        source_ref_id = "src_" + self.stable_suffix(f"feishu:task:{native_id}")
        commitment = Commitment(
            id=commitment_id,
            text=title,
            status=status,
            due_at=due_at,
            created_at=self.now_ms,
            importance_score=float(item.get("importance_score") or 0.0)
            if isinstance(item, dict) else 0.0,
            meta={
                "connector": "feishu",
                "domain": "task",
                "source_ref": source_ref_id,
                "raw_path": str(snapshot_path),
                "native_id": native_id,
            },
        )
        if self.store.get_commitment(commitment_id) is None:
            self.store.insert_commitment(commitment)
        else:
            self.store.update_commitment(commitment)
        self.store.upsert_source_ref(SourceRef(
            id=source_ref_id,
            source="feishu",
            domain="task",
            native_id=native_id,
            entity_type="commitment",
            entity_id=commitment_id,
            url=_first_string(item, ("url", "link", "href")),
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            meta={"title": title},
        ))
        self.store.upsert_semantic_record(SemanticRecord(
            id="sem_" + self.stable_suffix(f"feishu:task:{native_id}"),
            record_type="native_task",
            title=title,
            body=f"Feishu task: {title}",
            source="feishu",
            writer_type="deterministic",
            confidence=1.0,
            subject_type="task",
            subject_id=native_id,
            source_ref_id=source_ref_id,
            raw_path=str(snapshot_path),
            observed_at=self.now_ms,
            created_at=self.now_ms,
            updated_at=self.now_ms,
            meta={
                "connector": "feishu",
                "domain": "task",
                "native_id": native_id,
                "status": status,
                "due_at": due_at,
            },
        ))
        self._insert_snapshot_event("task_seen", "task", item, snapshot_path)
        return commitment_id


def _extract_items(data: Any, keys: Iterable[str]) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    search_keys = list(keys)
    if "results" not in search_keys:
        search_keys.append("results")
    for key in search_keys:
        value = data.get(key)
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]
        if isinstance(value, dict):
            nested = _extract_items(value, search_keys)
            if nested:
                return nested
    for value in data.values():
        if isinstance(value, dict):
            nested = _extract_items(value, search_keys)
            if nested:
                return nested
    return []


def _normalize_doc_item(item: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(item)
    meta = item.get("result_meta")
    if isinstance(meta, dict):
        for target, keys in {
            "token": ("token", "doc_token", "obj_token", "file_token"),
            "url": ("url", "link", "href"),
            "owner_name": ("owner_name",),
            "owner_id": ("owner_id",),
            "update_time": ("update_time", "update_time_ms"),
            "updated_at": ("updated_at", "update_time_iso"),
            "last_open_time": ("last_open_time", "last_open_time_iso"),
            "doc_types": ("doc_types", "doc_type"),
        }.items():
            if normalized.get(target):
                continue
            value = _first_string(meta, keys)
            if value:
                normalized[target] = value
    if not normalized.get("title"):
        title = _first_string(normalized, ("title_highlighted", "name", "display_name"))
        if title:
            normalized["title"] = _strip_html(title)
    return normalized


def _extract_markdown(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    data = payload.get("data")
    if isinstance(data, dict):
        text = _first_string(data, ("markdown", "content", "text"))
        if text:
            return text
    return _first_string(payload, ("markdown", "content", "text")) or ""


def _strip_html(value: str) -> str:
    return re.sub(r"<[^>]+>", "", value)


def _truncate_text(value: str, limit: int) -> str:
    text = str(value or "")
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + "\n\n_...(truncated)_"


def _normalize_domains(
    domains: Optional[Iterable[str]],
    domain_commands: Dict[str, List[str]],
) -> List[str]:
    if domains is None:
        return list(domain_commands)
    selected: List[str] = []
    unknown: List[str] = []
    for domain in domains:
        key = str(domain or "").strip()
        if not key:
            continue
        if key not in domain_commands:
            unknown.append(key)
            continue
        if key not in selected:
            selected.append(key)
    if unknown:
        raise ValueError(
            "Unsupported feishu ingest domain(s): "
            + ", ".join(sorted(unknown))
        )
    return selected


def _first_string(item: Dict[str, Any], keys: Iterable[str]) -> Optional[str]:
    for key in keys:
        value = item.get(key)
        if value is None:
            continue
        s = str(value).strip()
        if s:
            return s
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


def _body_from_fields(item: Dict[str, Any], keys: Iterable[str]) -> str:
    parts: List[str] = []
    seen = set()
    for key in keys:
        value = item.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        parts.append(text)
    return " | ".join(parts)


def _minutes_search_args(now_ms: int, *, days_back: int = 14) -> List[str]:
    end = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
    start = end - timedelta(days=days_back)
    return [
        "minutes",
        "+search",
        "--start",
        start.date().isoformat(),
        "--end",
        end.date().isoformat(),
    ]


def _vc_search_args(now_ms: int, *, days_back: int = 14) -> List[str]:
    end = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
    start = end - timedelta(days=days_back)
    return [
        "vc",
        "+search",
        "--start",
        start.date().isoformat(),
        "--end",
        end.date().isoformat(),
    ]


def _status_from_task(item: Dict[str, Any]) -> str:
    raw = str(item.get("status") or item.get("completed") or "").strip().lower()
    if raw in {"done", "completed", "complete", "true", "1"}:
        return "done"
    if raw in {"cancelled", "canceled", "deleted"}:
        return "cancelled"
    return "open"


def run_once(
    *,
    data_root: Optional[Path] = None,
    runner: LarkRunner = run_lark,
    now_ms: Optional[int] = None,
    domains: Optional[Iterable[str]] = None,
) -> FeishuIngestResult:
    worker = FeishuIngestWorker(
        data_root=data_root,
        runner=runner,
        now_ms=now_ms,
        domains=domains,
    )
    return worker.run()


__all__ = [
    "FeishuIngestResult",
    "FeishuIngestWorker",
    "run_once",
]
