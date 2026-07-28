"""Best-effort dual-write bridge from distilled memory to structured memory.

The capture, commitment, Dream, and Feishu ingestion paths call the public
``mirror_*`` functions after their primary distilled write succeeds.
``distilled.sqlite`` remains the source of truth. Mirror failures are logged
to the audit log and never roll back or interrupt the primary write.

The bridge currently mirrors people, documents, commitments, events, and
threads. It preserves the originating distilled identifiers in metadata so
records remain traceable across the two stores.
"""
from __future__ import annotations

import logging
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional

from .models import (
    Commitment,
    Document,
    Event,
    Person,
    Thread,
)
from .store import MemoryStore

logger = logging.getLogger(__name__)


__all__ = [
    "mirror_entity_to_r5",
    "mirror_commitment_to_r5",
    "mirror_feishu_im_event_to_r5",
]


# ============================================================
# L2 store accessor — module-level lazy singleton
# ============================================================
#
# 每个 mirror call 开一个新 MemoryStore 太贵 (sqlite_connect ~5ms + WAL pragma).
# 但跨 test 间 FG_DATA_ROOT 会换 — 所以提供 reset hook 给测试。

_R5_STORE: Optional[MemoryStore] = None


def _get_r5_store() -> MemoryStore:
    """返回 lazy-init MemoryStore。**测试用 monkeypatch.setattr 注入失败**。"""
    global _R5_STORE
    if _R5_STORE is None:
        _R5_STORE = MemoryStore()
    return _R5_STORE


def _reset_r5_store() -> None:
    """Test hook — 清 module-level singleton 让下个 call 重 init。
    生产代码不应调它。"""
    global _R5_STORE
    if _R5_STORE is not None:
        try:
            _R5_STORE.close()
        except Exception:
            pass
        _R5_STORE = None


# ============================================================
# Failure logging
# ============================================================


def _log_r5_failure(
    *,
    fn_name: str,
    target_id: str,
    exception: BaseException,
) -> None:
    """L2 write 挂了 — 记 audit_log + warning。不 raise.

    audit_log 在 distilled.sqlite — 走 DistilledStore.audit。lazy import,
    避免 ingest_bridge ↔ store 在 plugin init 时 cycle。
    """
    logger.warning(
        "ingest_bridge.%s: L2 write failed for %s: %s: %s",
        fn_name,
        target_id,
        type(exception).__name__,
        exception,
    )
    try:
        # Lazy import — store.py 是 sibling 模块, 但 ingest_bridge 现在
        # 是 memory/ 子包, 反向 import 父级 store.py 是合法的。
        from ..store import DistilledStore, get_fg_memory_root

        distilled = DistilledStore(get_fg_memory_root())
        distilled.audit(
            actor=f"ingest_bridge:{fn_name}",
            action="replace",
            target_table="r5",
            target_id=target_id[:200],
            detail=f"{type(exception).__name__}: {exception}"[:500],
        )
    except Exception as audit_exc:  # noqa: BLE001
        # audit 也挂了 — 不能再 raise, 否则就是阻断主 path 了。只 log。
        logger.warning(
            "ingest_bridge._log_r5_failure: audit_log write also failed: %s",
            audit_exc,
        )


# ============================================================
# Public mirror functions
# ============================================================


def mirror_entity_to_r5(
    *,
    entity_type: str,
    canonical_name: str,
    distilled_entity_id: str,
    aliases: Optional[List[str]] = None,
    attributes: Optional[Dict[str, Any]] = None,
    source: str = "dialog",
    timestamp_ms: Optional[int] = None,
) -> None:
    """把一个 distilled.entities 行镜像到 L2。

    Routing:
    - ``entity_type == 'person'``    → L2 ``people`` (upsert by id)
    - ``entity_type == 'document'``  → L2 ``documents`` (upsert by id)
      - 其他类型 → 跳过（当前 structured schema 不支持）
    """
    if not canonical_name or not canonical_name.strip():
        return
    aliases = aliases or []
    attributes = attributes or {}
    now_ms = int(timestamp_ms or time.time() * 1000)

    try:
        store = _get_r5_store()
    except Exception as exc:  # noqa: BLE001
        _log_r5_failure(
            fn_name="mirror_entity_to_r5",
            target_id=f"{entity_type}:{canonical_name}",
            exception=exc,
        )
        return

    try:
        if entity_type == "person":
            # 同一 distilled entity_id 多次 mirror 必须得到同一 L2 id (upsert 语义)。
            person_id = "per_" + _stable_suffix(distilled_entity_id)
            meta: Dict[str, Any] = {
                "distilled_entity_id": distilled_entity_id,
                "aliases": list(aliases),
                "attributes": dict(attributes),
                "ingested_via": f"ingest_bridge.mirror_entity_to_r5({source})",
            }
            # 如 attributes 含明确 cross-source id 字段, 提到顶层列方便 query
            feishu_ids = _extract_id_list(attributes, ("feishu_open_id", "feishu_id"))
            slack_ids = _extract_id_list(attributes, ("slack_id", "slack_user_id"))
            notion_ids = _extract_id_list(attributes, ("notion_id", "notion_user_id"))
            google_ids = _extract_id_list(attributes, ("google_id", "gmail_address"))
            emails = _extract_id_list(attributes, ("email", "emails"))

            person = Person(
                id=person_id,
                display_name=canonical_name.strip()[:200],
                emails=emails,
                feishu_open_ids=feishu_ids,
                slack_ids=slack_ids,
                notion_ids=notion_ids,
                google_ids=google_ids,
                last_seen_at=now_ms,
                importance_score=float(attributes.get("importance_score", 0.0) or 0.0),
                meta=meta,
            )
            store.upsert_person(person)

        elif entity_type == "document":
            doc_id = "doc_" + _stable_suffix(distilled_entity_id)
            url = attributes.get("url") if isinstance(attributes, dict) else None
            source_label = attributes.get("source") if isinstance(attributes, dict) else None
            document = Document(
                id=doc_id,
                source=str(source_label or source),
                source_doc_id=str(distilled_entity_id),
                title=canonical_name.strip()[:200],
                url=str(url) if url else None,
                owner_person_id=None,
                last_modified_at=now_ms,
                meta={
                    "distilled_entity_id": distilled_entity_id,
                    "aliases": list(aliases),
                    "attributes": dict(attributes),
                    "ingested_via": f"ingest_bridge.mirror_entity_to_r5({source})",
                },
            )
            store.upsert_document(document)

        else:
            # 其他 entity_type 当前 L2 没对应表 — 静默跳过。不算 failure。
            return

    except Exception as exc:  # noqa: BLE001
        _log_r5_failure(
            fn_name="mirror_entity_to_r5",
            target_id=f"{entity_type}:{distilled_entity_id}",
            exception=exc,
        )


def mirror_commitment_to_r5(
    *,
    distilled_commitment_id: str,
    text: str,
    committer: Optional[str],
    committee: Optional[str] = None,
    source_event_id: Optional[str] = None,
    status: str = "open",
    due_at_ms: Optional[int] = None,
    created_at_ms: Optional[int] = None,
    importance: float = 0.0,
    connector_source: Optional[str] = None,
    connector_domain: Optional[str] = None,
    extra_meta: Optional[Dict[str, Any]] = None,
) -> None:
    """把一个 distilled.commitments 行镜像到 L2 commitments。"""
    if not text or not text.strip():
        return
    created_at_ms = int(created_at_ms or time.time() * 1000)

    try:
        store = _get_r5_store()
    except Exception as exc:  # noqa: BLE001
        _log_r5_failure(
            fn_name="mirror_commitment_to_r5",
            target_id=distilled_commitment_id,
            exception=exc,
        )
        return

    try:
        com_id = "com_" + _stable_suffix(distilled_commitment_id)
        partner_ids: List[str] = []
        if committee:
            partner_ids.append(str(committee))

        meta: Dict[str, Any] = {
            "distilled_commitment_id": distilled_commitment_id,
            "raw_committer": committer,
            "raw_committee": committee,
        }
        if connector_source:
            meta["connector_source"] = connector_source
        if connector_domain:
            meta["connector_domain"] = connector_domain
        if extra_meta:
            meta.update(extra_meta)

        commitment = Commitment(
            id=com_id,
            text=text.strip()[:2000],
            owner_person_id=str(committer) if committer else None,
            partner_person_ids=partner_ids,
            source_thread_id=None,
            source_event_id=str(source_event_id) if source_event_id else None,
            status=status,
            due_at=int(due_at_ms) if due_at_ms is not None else None,
            created_at=created_at_ms,
            resolved_at=None,
            importance_score=float(importance or 0.0),
            meta=meta,
        )
        store.insert_commitment(commitment)
    except sqlite3.IntegrityError:
        # PK 冲突 — 同个 distilled commitment 二次 mirror, 视作 OK (best-effort
        # idempotent), 不报 failure。
        logger.debug(
            "ingest_bridge.mirror_commitment_to_r5: already exists, skip: %s",
            distilled_commitment_id,
        )
    except Exception as exc:  # noqa: BLE001
        _log_r5_failure(
            fn_name="mirror_commitment_to_r5",
            target_id=distilled_commitment_id,
            exception=exc,
        )


def mirror_feishu_im_event_to_r5(envelope: Dict[str, Any]) -> None:
    """把 feishu im_p2p_received / im_mention envelope 镜像到 structured memory。

    distilled.sqlite **没有** events 表 — IM event 走 trigger router 直接 spawn
    agent, 不持久化。因此这里直接写 structured-memory store。

    写入:
      - ``people``: sender_open_id → person (upsert by feishu_open_id)
      - ``threads``: chat_id → thread (upsert by source_thread_id)
      - ``events``: 完整 envelope payload 落 events.payload + related_*
    """
    if not isinstance(envelope, dict):
        return
    source = envelope.get("source") or "feishu"
    event_type = envelope.get("event_type") or ""
    payload = envelope.get("payload") or {}
    fired_at_ms = int(envelope.get("fired_at_ms") or time.time() * 1000)
    message_id = str(payload.get("message_id") or "")
    chat_id = str(payload.get("chat_id") or "")
    sender_open_id = str(payload.get("sender_open_id") or "")

    if not message_id:
        # 没 message_id 无 dedup key, skip。
        return

    try:
        store = _get_r5_store()
    except Exception as exc:  # noqa: BLE001
        _log_r5_failure(
            fn_name="mirror_feishu_im_event_to_r5",
            target_id=message_id,
            exception=exc,
        )
        return

    try:
        # ── 1. sender → people ──────────────────────────────────
        sender_person_id: Optional[str] = None
        if sender_open_id:
            sender_person_id = "per_feishu_" + _stable_suffix(sender_open_id)
            sender_display = (
                payload.get("sender_name")
                or payload.get("sender_open_id")
                or "feishu_user"
            )
            person = Person(
                id=sender_person_id,
                display_name=str(sender_display).strip()[:200],
                feishu_open_ids=[sender_open_id],
                last_seen_at=fired_at_ms,
                meta={
                    "ingested_via": "ingest_bridge.mirror_feishu_im_event_to_r5",
                    "source_event_id": message_id,
                },
            )
            store.upsert_person(person)

        # ── 2. chat_id → threads ────────────────────────────────
        thread_id: Optional[str] = None
        if chat_id:
            thread_id = "thr_feishu_" + _stable_suffix(chat_id)
            participants = [sender_person_id] if sender_person_id else []
            thread = Thread(
                id=thread_id,
                source="feishu",
                source_thread_id=chat_id,
                title=str(payload.get("preview") or "")[:80] or None,
                participants=participants,
                last_activity_at=fired_at_ms,
                created_at=fired_at_ms,
                meta={
                    "chat_type": payload.get("chat_type"),
                    "ingested_via": "ingest_bridge.mirror_feishu_im_event_to_r5",
                },
            )
            store.upsert_thread(thread)

        # ── 3. event ───────────────────────────────────────────
        # 用 message_id 做 stable suffix → 重复 mirror 同 message 拿同一 L2 event id;
        # 但 insert_event 没 upsert 语义 (走 INSERT)。先查 get_event 判存在再
        # 决定 skip。
        evt_id = "evt_feishu_" + _stable_suffix(message_id)
        existing = store.get_event(evt_id)
        if existing is None:
            event = Event(
                id=evt_id,
                source=source,
                event_type=event_type,
                occurred_at=fired_at_ms,
                ingested_at=int(time.time() * 1000),
                payload=dict(payload),
                related_person_ids=[sender_person_id] if sender_person_id else [],
                related_thread_id=thread_id,
                importance_score=0.0,
                meta={
                    "ingested_via": "ingest_bridge.mirror_feishu_im_event_to_r5",
                    "rule_id": envelope.get("rule_id"),
                },
            )
            store.insert_event(event)
    except Exception as exc:  # noqa: BLE001
        _log_r5_failure(
            fn_name="mirror_feishu_im_event_to_r5",
            target_id=message_id,
            exception=exc,
        )


# ============================================================
# Internal helpers
# ============================================================


def _stable_suffix(seed: str) -> str:
    """从输入 seed 生成 stable 16-char hex suffix (作 L2 id 的尾段)。

    同一 distilled entity_id 多次 mirror 必须得到相同 L2 id 才能 upsert 正常。
    用 uuid5(namespace=NAMESPACE_OID, name=seed) — 比 hash 稳定跨进程。
    """
    if not seed:
        seed = uuid.uuid4().hex
    return uuid.uuid5(uuid.NAMESPACE_OID, str(seed)).hex[:16]


def _extract_id_list(attrs: Dict[str, Any], keys: tuple) -> List[str]:
    """从 entity attributes JSON 里抽出 list[str] 形式的 cross-source id 字段。

    支持单值 (``"feishu_open_id": "ou_abc"``) 和 list 值 (``"emails": [...]``)。
    去重保序。
    """
    out: List[str] = []
    seen = set()
    if not isinstance(attrs, dict):
        return out
    for k in keys:
        v = attrs.get(k)
        if v is None:
            continue
        if isinstance(v, str):
            if v and v not in seen:
                seen.add(v)
                out.append(v)
        elif isinstance(v, list):
            for item in v:
                if isinstance(item, str) and item and item not in seen:
                    seen.add(item)
                    out.append(item)
    return out
