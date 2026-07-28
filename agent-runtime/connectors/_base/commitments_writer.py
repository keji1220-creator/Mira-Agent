"""Reusable commitment extraction for caller-provided ingest Markdown.

This module is a library primitive: callers explicitly provide source files,
and the writer can extract and persist commitment records. Importing it does
not schedule a connector, start a cron job, or prove that a connector feeds
memory end to end. In particular, the public Developer Preview does not ship
deterministic Notion or Obsidian memory-ingest jobs.

API contract
============

    from connectors._base.commitments_writer import write_commitments_from_ingest

    result = write_commitments_from_ingest(
        source="feishu",
        domain="mail",
        ingest_files=[Path("...md"), ...],
        dialog_context=None,
        llm_model=None,
        max_tokens=4096,
        dry_run=False,
    )

返回 ``CommitmentsWriteResult`` (见下).

设计决策
========

1. **Schema 演进**: 现 ``commitments`` 表 ``source`` 列 CHECK 约束只允许
   ``'dialog' | 'screen' | 'connector'`` — 不允许 ``'feishu'`` 之类。我们
   **不破坏现有 reader**, 也不改 store.py。本模块在写入前调
   ``_ensure_commitments_schema(conn)`` 做幂等 migration:

     - 加 ``source_id TEXT`` (NULL-able + UNIQUE 索引): connector 侧的 stable
       唯一 id, 例如 ``"feishu:mail:2026-05-20/im-123.md#L4"``。dedup key。
     - 加 ``connector_source TEXT`` (例如 ``"feishu"``, ``"notion"``).
     - 加 ``connector_domain TEXT`` (例如 ``"mail"``, ``"task"``).

   ``source`` 列写入仍是 ``'connector'`` (保持 CHECK 约束);
   细分通过 ``connector_source`` + ``connector_domain`` 表达。

2. **LLM 调用路径**: 不走 ``HelperAgentFactory``。原因:

     - ``HelperAgentFactory.get_or_create`` 不接受 ``max_tokens`` — 加它要
       改 helper_agent.py + AIAgent 的 cached instance 没法按 per-call 改
       max_tokens (会污染并发别的 slot)。

     - 直接复用 ``agent.auxiliary_client`` 暴露的 ``resolve_provider_client``
       做 cheap-route 解析 (Doubao Lite / OpenRouter deepseek-chat fallback),
       + 一次性 ``client.chat.completions.create`` 调用 + ``max_tokens`` 显
       式传入。这条路径在 capture / extractor 之外的 cron skill 上下文
       完全适配 — connector skill 本来就是 spawn 的子上下文。

     - 与 extractor.py 通过 HelperAgent 调 Doubao 的设计**并行不冲突** —
       extractor 是在 user-facing chat 后做的细抽取 (要 reuse 长 cache);
       本模块是 cron skill 末尾的一次性批处理 (每个 cron 周期 spawn 一次),
       不需要 cache。

3. **dedup 策略**: 以 ``source_id`` UNIQUE 索引保证不重复写。每个 ingest
   文件按 line range 拼 stable id (``f"{source}:{domain}:{rel_path}#L{start}-L{end}"``);
   即便 LLM 同一文件抽出多条 commitment, 每条用 ``json_index`` 拼出独立 id。

4. **线程安全 (cron 并发)**: 多 connector 的 cron skill 可能并发跑。SQLite
   WAL mode 由 store.py 的 migration 001 已经开启 (``PRAGMA journal_mode=WAL``)。
   我们用短 transaction (``BEGIN IMMEDIATE`` 风险高 — 用 ``with conn:`` 自动
   commit/rollback) + 每个 commitment 一次 ``INSERT OR IGNORE`` 走 source_id
   UNIQUE 索引天然 race-safe。

5. **失败模式**:

     - 没 API key → ``CommitmentsWriteResult.wrote_count=0`` + ``errors``
       含 ``"no_api_key"``, 不 raise。
     - LLM 抛 exception (网络 / 限流 / 模型崩) → 对**单个文件** surface 错误
       到 ``errors``, 继续处理后面文件。**不 crash skill**。
     - LLM 返回非法 JSON → parse 失败该文件 fall through 到 errors, ``wrote_count``
       不增。
     - ``dry_run=True`` → LLM 仍跑 (验证 parse 链路通), 但跳过 sqlite 写入,
       parse 出的 commitments 文本 surface 到 ``errors[0]`` 供调试。

Public references
=================

    - repository-root ``ARCHITECTURE.md`` — connector and memory boundaries
    - plugins/memory/focus_guardian/store.py — DistilledStore.upsert_commitment
    - plugins/memory/focus_guardian/dream/distill_engine.py — dream cycle 的
      commitments 抽取参考 (我们复刻它的 prompt 结构)
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)


__all__ = [
    "CommitmentsWriteResult",
    "write_commitments_from_ingest",
    # 暴露以下 helper 供测试 + 高级调用方 fine-tune 替换. 不属于 stable API
    # 但允许 ``monkeypatch.setattr`` 注入 stub.
    "EXTRACTION_SYSTEM_PROMPT",
    "_ensure_commitments_schema",
    "_call_llm_extract",
    "_parse_extraction_json",
    "_build_source_id",
    "_resolve_distilled_sqlite_path",
]


# ============================================================
# 返回结构 (任务 contract)
# ============================================================


@dataclass
class CommitmentsWriteResult:
    """``write_commitments_from_ingest`` 的返回值.

    fields:
        wrote_count: 真正新写入 ``commitments`` 表的行数 (不含 dedup skip).
        skipped_count: 因 ``source_id`` 已存在被 INSERT OR IGNORE 命中的数量.
        inspected_files: 本次扫描的 ingest 文件数 (含 LLM 返 [] 的 / parse 失败的).
        llm_call_count: 实际发出的 LLM 调用次数 (按文件粒度 1 文件 1 调用).
        llm_total_tokens: 累计消耗 token (prompt + completion). 0 if 未上报 usage.
        errors: 每个失败 surface 一条字符串, e.g. ``"feishu:mail:foo.md: LLM timeout"``.
            非 fatal — 调用方根据需要 alert / retry.
    """

    wrote_count: int = 0
    skipped_count: int = 0
    inspected_files: int = 0
    llm_call_count: int = 0
    llm_total_tokens: int = 0
    errors: List[str] = field(default_factory=list)


# ============================================================
# LLM 抽取 prompt
# ============================================================

EXTRACTION_SYSTEM_PROMPT = """你是一个专门做 commitments 抽取的助手。给你一段来自外部数据源 (邮件 / IM 消息 / 任务记录 / 笔记) 的 markdown 文档，请识别出其中所有 commitment 并以严格 JSON 数组返回。

什么是 commitment？
- 任何"某人答应/承诺/同意/计划 在某时间前做某事"的陈述。
- 必须有显式的 action (动词 + 宾语)，不要抽含糊的"我会考虑一下"。
- 不限于"用户"——用户之外其他明确主体的承诺也要抽。
- 不抽过去已完成的事实陈述 ("我昨天交了报告" 不是 commitment)。

每条 commitment 的字段:
- actor: 谁做承诺。优先用文档中明确出现的名字; 没具体名字时用 "sender" / "user" / "recipient".
- action: 承诺的具体动作 (一句话，≤80 字)。保留中文原文，不要 paraphrase 成英文。
- due_at_iso: ISO 8601 格式截止时间, 例如 "2026-05-25T18:00:00+08:00". 没明确时间填 null.
- context_excerpt: 原文中最能体现这条 commitment 的片段, ≤200 字 (会保留作为 evidence).
- json_index: 你输出 array 里的索引 (0-based), 我们用来拼 source_id 做 dedup. 你**必须**填这个 field, 从 0 递增.

约束:
- 输出严格 JSON array，不要 markdown 代码块包裹，不要解释文字。
- 如果文档里没有 commitment, 返回 [].
- 不要编造 — 文档里没说的字段填 null."""


# ============================================================
# Public API
# ============================================================


def write_commitments_from_ingest(
    source: str,
    domain: str,
    ingest_files: List[Path],
    *,
    dialog_context: Optional[str] = None,
    llm_model: Optional[str] = None,
    max_tokens: int = 4096,
    dry_run: bool = False,
    # 测试 hook — 注入 fake LLM caller / fake sqlite 路径
    _llm_caller: Optional[Callable[..., Tuple[str, int]]] = None,
    _distilled_path: Optional[Path] = None,
) -> CommitmentsWriteResult:
    """主入口 — 把若干 ingest markdown 文件抽取并写入 commitments 表.

    Args:
        source: connector 名 (用作 ``connector_source`` 列). e.g. ``"feishu"``,
            ``"notion"``, ``"obsidian"``, ``"macos_pim"``, ``"generic_mail"``.
        domain: 数据子域. e.g. ``"mail"``, ``"task"``, ``"note"``, ``"reminder"``.
        ingest_files: 本轮 cron skill 新写入的 ingest markdown 文件 paths. 通常
            是 ``~/.focusguardian/memory/<source>/<domain>/<date>/...md``.
        dialog_context: 可选. im_message 域可以传 thread 上下文摘要, LLM 会
            在判断 actor 身份时参考. 其他域填 None.
        llm_model: override 默认 model. None → 走 cheap 路径 (Doubao Lite /
            OpenRouter deepseek-chat fallback). 通过 env ``FG_HELPER_COMMITMENTS_EXTRACTOR_MODEL``
            也能 override.
        max_tokens: completion 输出长度上限. 默认 4096, 用于限制 provider
            request size.
        dry_run: True 时 LLM 仍跑 (验证链路通), 但跳过 sqlite 写入. ``wrote_count=0``,
            parse 出的 commitments 数量 surface 到 ``errors[0]``.
        _llm_caller: **测试用**. 注入函数签名:
            ``fn(*, system_prompt, user_message, model, max_tokens) -> (raw_text, total_tokens)``.
            默认走真 LLM (``_call_llm_extract``).
        _distilled_path: **测试用**. 覆盖 distilled.sqlite 文件路径. 默认走
            ``store.get_fg_memory_root() / "distilled" / "distilled.sqlite"``.

    Returns:
        ``CommitmentsWriteResult`` — fields 含义见 dataclass docstring.

    Raises:
        从不 raise — 所有 error 走 ``result.errors``. 即使 sqlite 自己挂了
        (例如 corrupt), 也只是把异常 stringify 到 errors 里. caller 不会被
        connector cron skill 末尾的 commitments write 干扰.
    """
    result = CommitmentsWriteResult()

    # ── input 校验 ──────────────────────────────────────────────
    if not source or not isinstance(source, str):
        result.errors.append(f"invalid source: {source!r}")
        return result
    if not domain or not isinstance(domain, str):
        result.errors.append(f"invalid domain: {domain!r}")
        return result
    if not ingest_files:
        # 空列表 — skill 这次没新文件, no-op, 不算 error
        return result

    # ── 解析 sqlite 路径 + 跑 schema migration ────────────────
    db_path = _distilled_path or _resolve_distilled_sqlite_path()
    try:
        # parent dir 必须存在 (store.py 通常已创建, 但 cron skill 独立 spawn 可能没; 兜底)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if not dry_run:
            with _open_conn(db_path) as conn:
                _ensure_commitments_schema(conn)
    except Exception as e:
        result.errors.append(f"schema_migration_failed: {type(e).__name__}: {e}")
        return result

    # ── 逐文件抽取 + 写入 ──────────────────────────────────────
    llm_caller = _llm_caller or _call_llm_extract

    for ingest_file in ingest_files:
        result.inspected_files += 1
        try:
            file_outcome = _process_one_file(
                ingest_file=ingest_file,
                source=source,
                domain=domain,
                dialog_context=dialog_context,
                llm_model=llm_model,
                max_tokens=max_tokens,
                dry_run=dry_run,
                db_path=db_path,
                llm_caller=llm_caller,
            )
            result.wrote_count += file_outcome["wrote"]
            result.skipped_count += file_outcome["skipped"]
            result.llm_call_count += file_outcome["llm_calls"]
            result.llm_total_tokens += file_outcome["llm_tokens"]
            for err in file_outcome["errors"]:
                result.errors.append(err)
            if dry_run and file_outcome["parsed_commitments"]:
                # dry_run mode: surface 解析出来的 commitments 数量到 errors[0]
                # 当 hint, 方便测试 + 调试 ("看 LLM 都抽出了啥但没写")
                preview = json.dumps(
                    file_outcome["parsed_commitments"],
                    ensure_ascii=False,
                )
                # truncate preview to 500 chars to avoid massive error strings
                if len(preview) > 500:
                    preview = preview[:500] + "..."
                result.errors.append(
                    f"DRY_RUN[{ingest_file.name}]: parsed {len(file_outcome['parsed_commitments'])} commitments: {preview}"
                )
        except Exception as e:
            # 文件级 catch-all — 不让一个文件挂的 connector 整个挂.
            logger.exception("commitments_writer: file %s crashed", ingest_file)
            result.errors.append(
                f"{source}:{domain}:{ingest_file.name}: unexpected: {type(e).__name__}: {e}"
            )

    return result


# ============================================================
# Per-file processing
# ============================================================


def _process_one_file(
    *,
    ingest_file: Path,
    source: str,
    domain: str,
    dialog_context: Optional[str],
    llm_model: Optional[str],
    max_tokens: int,
    dry_run: bool,
    db_path: Path,
    llm_caller: Callable[..., Tuple[str, int]],
) -> Dict[str, Any]:
    """处理单个 ingest 文件: 读取 → LLM 抽取 → 写库.

    返回 dict (而不是 dataclass) 因为这是内部 aggregation helper, 不属于
    public API; ``write_commitments_from_ingest`` 把它 fold 进
    ``CommitmentsWriteResult``.

    keys:
        wrote (int), skipped (int), llm_calls (int), llm_tokens (int),
        errors (List[str]), parsed_commitments (List[dict]).
    """
    out: Dict[str, Any] = {
        "wrote": 0,
        "skipped": 0,
        "llm_calls": 0,
        "llm_tokens": 0,
        "errors": [],
        "parsed_commitments": [],
    }

    # ── 1. 读文件 ──────────────────────────────────────────────
    if not ingest_file.exists() or not ingest_file.is_file():
        out["errors"].append(f"{source}:{domain}:{ingest_file.name}: file_not_found")
        return out
    try:
        raw_content = ingest_file.read_text(encoding="utf-8")
    except Exception as e:
        out["errors"].append(
            f"{source}:{domain}:{ingest_file.name}: read_failed: {e}"
        )
        return out
    if not raw_content.strip():
        # 空文件 — 直接 skip, 不算 error
        return out

    # ── 2. 解析 frontmatter + body ─────────────────────────────
    frontmatter, body = _split_yaml_frontmatter(raw_content)

    # ── 3. 构造 LLM user_message ───────────────────────────────
    user_message_parts = [f"# 文档元信息\n\n- source: {source}\n- domain: {domain}"]
    if frontmatter:
        # frontmatter 序列化为 plain text 给 LLM
        user_message_parts.append("\n## YAML frontmatter\n")
        for k, v in frontmatter.items():
            user_message_parts.append(f"- {k}: {v}")
    if dialog_context:
        user_message_parts.append(f"\n## 对话上下文 (参考身份判断)\n\n{dialog_context}")
    user_message_parts.append("\n## 文档正文\n\n" + body)
    user_message = "\n".join(user_message_parts)

    # 限制总 prompt 大小, 避免 cost 失控. 8000 chars 跟 extractor.py 对齐.
    if len(user_message) > 8000:
        user_message = user_message[:8000]

    # ── 4. 调 LLM ──────────────────────────────────────────────
    try:
        raw_response, tokens_used = llm_caller(
            system_prompt=EXTRACTION_SYSTEM_PROMPT,
            user_message=user_message,
            model=llm_model,
            max_tokens=max_tokens,
        )
        out["llm_calls"] += 1
        out["llm_tokens"] += int(tokens_used or 0)
    except Exception as e:
        out["errors"].append(
            f"{source}:{domain}:{ingest_file.name}: llm_error: {type(e).__name__}: {e}"
        )
        return out

    # raw_response 为 None / "" — extractor 直接说没 commitment, 不算 error
    if not raw_response or not raw_response.strip():
        return out

    # ── 5. parse JSON ──────────────────────────────────────────
    commitments = _parse_extraction_json(raw_response)
    if not commitments:
        # LLM 返 [] 或 parse 失败但 [] 也是合法 — 在 _parse_extraction_json
        # 内 logger.warning 已记录. caller 视角:文件没抽到任何东西不报错.
        return out
    out["parsed_commitments"] = commitments

    # ── 6. 写入 sqlite ─────────────────────────────────────────
    if dry_run:
        # dry_run 不写, but caller (上层) 会 surface parsed_commitments 到 errors
        return out

    rel_path = _safe_relative_path(ingest_file, source)
    now_ms = int(time.time() * 1000)
    # 收集 distilled.sqlite 写成功的 commitment, 在 sqlite commit 之后批量
    # mirror 到 structured-memory store。先 commit 后 mirror，确保镜像失败不
    # 影响主写入路径。
    r5_mirror_queue: List[Dict[str, Any]] = []
    try:
        with _open_conn(db_path) as conn:
            for c in commitments:
                # source_id 用 (source, domain, rel_path, json_index) 拼; 即使
                # LLM 同文件抽出 N 条, json_index 区分开. 多次跑同文件 → 同 id
                # → UNIQUE 索引 reject = dedupe.
                json_idx = c.get("json_index")
                if json_idx is None or not isinstance(json_idx, int):
                    # LLM 没填 json_index 时, 用 commitments 在数组里的位置作 fallback
                    json_idx = commitments.index(c)
                source_id = _build_source_id(source, domain, rel_path, json_idx)

                action_text = (c.get("action") or "").strip()
                if not action_text:
                    out["errors"].append(
                        f"{source}:{domain}:{ingest_file.name}: empty_action at idx {json_idx}"
                    )
                    continue

                actor = (c.get("actor") or "user").strip() or "user"
                excerpt = (c.get("context_excerpt") or "").strip()[:200]

                # due_at_iso → ms epoch (与 store.py upsert_commitment 一致的存法)
                due_at_ms: Optional[int] = None
                due_iso = c.get("due_at_iso")
                if due_iso:
                    try:
                        dt = datetime.fromisoformat(str(due_iso).replace("Z", "+00:00"))
                        due_at_ms = int(dt.timestamp() * 1000)
                    except Exception:
                        # 格式不对 — 不阻止 commitment 写入, 只把 due_at 留 None
                        out["errors"].append(
                            f"{source}:{domain}:{ingest_file.name}: bad_due_iso: {due_iso!r}"
                        )

                # commitment_id 是表 PK; 我们走 INSERT OR IGNORE 用 source_id 的
                # UNIQUE 索引来 dedupe (PK 每次 new UUID, 不参与 dedupe).
                cid = "com_" + uuid.uuid4().hex[:16]

                # evidence 用 ingest 文件 path + excerpt
                evidence_json = json.dumps(
                    [{"source_file": rel_path, "excerpt": excerpt}],
                    ensure_ascii=False,
                )

                try:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO commitments(
                            commitment_id, text, committer, committee,
                            committed_at, due_at, due_type, status, status_changed_at,
                            source, source_event_id,
                            entities, related_commitments, evidence, importance,
                            source_id, connector_source, connector_domain
                        ) VALUES (
                            ?, ?, ?, ?,
                            ?, ?, ?, 'open', ?,
                            'connector', ?,
                            '[]', '[]', ?, ?,
                            ?, ?, ?
                        )
                        """,
                        (
                            cid,
                            action_text,
                            actor,
                            None,  # committee — connector 抽取阶段不强求
                            now_ms,
                            due_at_ms,
                            "hard_deadline" if due_at_ms else "open",
                            now_ms,
                            rel_path,  # source_event_id reuse rel path; 跟 schema CHECK 兼容
                            evidence_json,
                            6.0,  # importance default — 跟 distill_engine 对齐
                            source_id,
                            source,
                            domain,
                        ),
                    )
                    if cur.rowcount > 0:
                        out["wrote"] += 1
                        # 排队 semantic-memory mirror — 只 mirror 真写进去的
                        # (rowcount > 0). UNIQUE 命中跳过的 (dedup) 不再镜像,
                        # 避免无意义的 IntegrityError 噪声。
                        r5_mirror_queue.append({
                            "distilled_commitment_id": cid,
                            "text": action_text,
                            "committer": actor,
                            "source_event_id": rel_path,
                            "due_at_ms": due_at_ms,
                            "created_at_ms": now_ms,
                            "excerpt": excerpt,
                        })
                    else:
                        # rowcount == 0 → UNIQUE 索引命中 → dedup
                        out["skipped"] += 1
                except sqlite3.Error as e:
                    out["errors"].append(
                        f"{source}:{domain}:{ingest_file.name}: sqlite_insert_error: {e}"
                    )
                    continue
            conn.commit()
    except sqlite3.Error as e:
        out["errors"].append(
            f"{source}:{domain}:{ingest_file.name}: sqlite_connection_error: {e}"
        )
        return out

    # ── Structured-memory mirror after distilled commit, best-effort ──
    # mirror_commitment_to_r5 内部 try/except + audit_log, 永不 raise。
    # lazy import 防 ingest_bridge 在 connector skill spawn 时 import 顺序 cycle。
    if r5_mirror_queue:
        try:
            from plugins.memory.focus_guardian.memory.ingest_bridge import (  # type: ignore
                mirror_commitment_to_r5,
            )
        except Exception as e:
            logger.debug(
                "commitments_writer: ingest_bridge import failed (%s); skip mirror",
                e,
            )
        else:
            for item in r5_mirror_queue:
                mirror_commitment_to_r5(
                    distilled_commitment_id=item["distilled_commitment_id"],
                    text=item["text"],
                    committer=item["committer"],
                    source_event_id=item["source_event_id"],
                    due_at_ms=item["due_at_ms"],
                    created_at_ms=item["created_at_ms"],
                    importance=6.0,
                    connector_source=source,
                    connector_domain=domain,
                    extra_meta={"context_excerpt": item["excerpt"]},
                )

    return out


# ============================================================
# Schema migration
# ============================================================


def _ensure_commitments_schema(conn: sqlite3.Connection) -> None:
    """幂等加 ``source_id`` / ``connector_source`` / ``connector_domain`` 三列.

    现有 ``commitments`` schema 见 store.py 的 migration 001 — ``source`` 列
    有 CHECK 约束限定 ``'dialog' | 'screen' | 'connector'``。我们**不动它**,
    通过加新列细分 connector 来源。

    ALTER TABLE ADD COLUMN 在 SQLite 不支持 IF NOT EXISTS, 所以 try/except
    捕 "duplicate column name" 跳过。

    UNIQUE 索引在 ``source_id`` 上做幂等创建 — 这是 dedup key。NULL 值
    在 SQLite UNIQUE 索引里允许多个 (符合 SQL 标准), 所以历史 commitments
    (没 source_id) 不会受影响.
    """
    # 1. ALTER TABLE — 三个列每个独立 try/except 跳过 "duplicate column".
    for column_sql in (
        "ALTER TABLE commitments ADD COLUMN source_id TEXT",
        "ALTER TABLE commitments ADD COLUMN connector_source TEXT",
        "ALTER TABLE commitments ADD COLUMN connector_domain TEXT",
    ):
        try:
            conn.execute(column_sql)
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if "duplicate column" not in msg:
                raise
            logger.debug("commitments_writer: column already exists: %s", column_sql)

    # 2. UNIQUE 索引 on source_id. IF NOT EXISTS 安全幂等.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS "
        "idx_comm_source_id ON commitments(source_id) "
        "WHERE source_id IS NOT NULL"
    )

    # 3. 辅助索引 — connector_source + connector_domain 的常用过滤
    conn.execute(
        "CREATE INDEX IF NOT EXISTS "
        "idx_comm_connector ON commitments(connector_source, connector_domain)"
    )
    conn.commit()


# ============================================================
# LLM caller — 默认实现
# ============================================================


# 缓存 OpenAI client 一次 — 避免每次重新建 (httpx 起 client ~50ms).
# 注意: 这是 module-level cache, 多线程并发跑 connector cron skill 时共享 client.
# OpenAI / httpx client 本身是 thread-safe (内部 connection pool), 所以 OK.
_client_cache_lock = threading.Lock()
_client_cache: Dict[str, Any] = {}


def _response_attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _uses_responses_api(base_url: Optional[str], model: Optional[str]) -> bool:
    return (
        "ark.cn-beijing.volces.com" in str(base_url or "").lower()
        and "doubao-seed-2-0-lite" in str(model or "").lower()
    )


def _extract_responses_output_text(response: Any) -> str:
    direct = _response_attr(response, "output_text")
    if direct:
        return str(direct)
    output = _response_attr(response, "output", []) or []
    parts: List[str] = []
    for item in output:
        content = _response_attr(item, "content", []) or []
        for block in content:
            text = _response_attr(block, "text") or _response_attr(block, "output_text")
            if text:
                parts.append(str(text))
    return "\n".join(parts)


def _responses_usage_total_tokens(response: Any) -> int:
    usage = _response_attr(response, "usage")
    total = _response_attr(usage, "total_tokens", 0) if usage is not None else 0
    try:
        return int(total or 0)
    except (TypeError, ValueError):
        return 0


def _call_llm_extract(
    *,
    system_prompt: str,
    user_message: str,
    model: Optional[str] = None,
    max_tokens: int = 4096,
) -> Tuple[str, int]:
    """实际去调 LLM。返回 ``(raw_response_text, total_tokens_used)``.

    解析路径:
    1. 通过 helper_agent 的 ``resolve_slot_api`` 拿 (api_key, base_url, model).
       slot 名 ``"commitments_extractor"``, 落 cheap 路径 (Doubao Lite, OpenRouter
       deepseek-chat fallback).
    2. 用 OpenAI SDK 兼容 API 调 chat.completions, 显式传 ``max_tokens``.
    3. 没 API key → raise ``RuntimeError("no_api_key")`` (caller catch + surface 进 errors).
    4. 任何 HTTP / network 错误 → re-raise (caller catch + surface).

    ``model=None`` → 用 slot resolution 推荐的 model. 显式传 model 优先级最高.
    """
    # 通过 plugins.memory.focus_guardian.helper_agent.resolve_slot_api 复用解析逻辑.
    # 这条 import 是 lazy 的 — 避免 connectors._base 反向 import memory plugin
    # 在测试 / 早期启动顺序里出 circular.
    try:
        from plugins.memory.focus_guardian.helper_agent import resolve_slot_api  # type: ignore
    except Exception as e:
        raise RuntimeError(
            f"cannot import resolve_slot_api: {e}; commitments LLM disabled"
        ) from e

    api_key, base_url, default_model = resolve_slot_api("commitments_extractor")
    if not api_key:
        raise RuntimeError("no_api_key")

    final_model = model or default_model
    if not final_model:
        raise RuntimeError("no_model_resolved")

    # client cache key = (base_url, api_key prefix) — api_key 可能被换 (例如 env 切),
    # 但同 prefix 同 base_url 共享 client 是 OK 的.
    cache_key = f"{base_url}|{api_key[:8] if api_key else ''}"
    with _client_cache_lock:
        client = _client_cache.get(cache_key)
        if client is None:
            try:
                from openai import OpenAI  # type: ignore
            except Exception as e:
                raise RuntimeError(f"openai sdk not installed: {e}") from e
            client = OpenAI(api_key=api_key, base_url=base_url)
            _client_cache[cache_key] = client

    if _uses_responses_api(base_url, final_model):
        response = client.responses.create(
            model=final_model,
            input=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            max_output_tokens=max_tokens,
            temperature=0.2,
        )
        return _extract_responses_output_text(response), _responses_usage_total_tokens(response)

    response = client.chat.completions.create(
        model=final_model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ],
        max_tokens=max_tokens,
        temperature=0.2,  # 抽取任务低温度, 减少 hallucination
    )
    # OpenAI SDK 返回 ChatCompletion. usage 字段可能为 None (某些 provider 不上报).
    raw_text = response.choices[0].message.content or ""
    total_tokens = 0
    if hasattr(response, "usage") and response.usage is not None:
        total_tokens = getattr(response.usage, "total_tokens", 0) or 0
    return raw_text, int(total_tokens)


# ============================================================
# 解析 helpers
# ============================================================


# 与 extractor._strip_codeblock 同思路 — LLM 偶尔会 ```json 包裹
_CODEBLOCK_PREFIX_RE = re.compile(r"^```[a-zA-Z0-9_-]*\n?")
_CODEBLOCK_SUFFIX_RE = re.compile(r"\n?```\s*$")


def _parse_extraction_json(raw: str) -> List[Dict[str, Any]]:
    """从 LLM raw 输出解析 commitments JSON 数组. 容错:

    - ```json ... ``` 代码块包裹 → strip
    - 前后有 LLM "解释文字" → 找第一个 ``[`` 截断
    - 非法 JSON → 返回 [] + logger.warning
    - 非 list 顶层 → 返回 []
    - list 中非 dict 项 → 跳过
    - 缺 ``action`` field 的项 → 跳过 (action 是必需的)
    """
    if not raw:
        return []
    s = raw.strip()
    s = _CODEBLOCK_PREFIX_RE.sub("", s)
    s = _CODEBLOCK_SUFFIX_RE.sub("", s)
    s = s.strip()
    # 容错: 模型有时在 JSON 前后加废话, 找第一个 [
    if not s.startswith("["):
        idx = s.find("[")
        if idx >= 0:
            s = s[idx:]
        else:
            return []
    # 再容错: 找最后一个 ] (模型 truncate 时尾部可能丢)
    last_bracket = s.rfind("]")
    if last_bracket >= 0:
        s = s[: last_bracket + 1]

    try:
        data = json.loads(s)
    except json.JSONDecodeError as e:
        logger.warning(
            "commitments_writer: failed to parse JSON: %s | raw=%r", e, raw[:200]
        )
        return []
    if not isinstance(data, list):
        logger.warning(
            "commitments_writer: top-level not array (got %s)", type(data).__name__
        )
        return []

    out: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        action = item.get("action")
        if not action or not isinstance(action, str) or not action.strip():
            continue
        # 标准化 fields — 不存在的填默认
        out.append(
            {
                "actor": item.get("actor") or "user",
                "action": action.strip(),
                "due_at_iso": item.get("due_at_iso"),
                "context_excerpt": item.get("context_excerpt") or "",
                "json_index": item.get("json_index"),
            }
        )
    return out


def _split_yaml_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    """Parse ``---\\nkey: val\\n---\\nbody`` markdown frontmatter.

    返回 ``(frontmatter_dict, body_text)``. frontmatter 解析失败 → 返回
    ``({}, original_text)``. 我们不依赖 PyYAML — connector skill 可能在
    minimal venv 里跑, 用简单 key:value 解析覆盖 99% case (frontmatter
    里都是 string field).

    YAML 支持的子集:
    - ``key: value`` 一行
    - 不支持嵌套 dict / list (会 stringify 整行)
    """
    if not text.startswith("---"):
        return {}, text
    # 第二个 --- 在哪
    second_marker = text.find("\n---", 3)
    if second_marker < 0:
        return {}, text
    frontmatter_text = text[3:second_marker].strip()
    body = text[second_marker + 4 :].lstrip("\n")

    fm: Dict[str, Any] = {}
    for line in frontmatter_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        fm[key.strip()] = val.strip().strip('"').strip("'")
    return fm, body


# ============================================================
# sqlite + 路径 helpers
# ============================================================


@contextmanager
def _open_conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    """打开 sqlite 连接, 短 transaction. WAL mode 由 store.py 已经 set.

    timeout=10s 避免 cron 并发时被锁死. row_factory 走 Row 方便测试 introspect.
    """
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    # isolation_level=None → autocommit; 我们手动 BEGIN/COMMIT (default DEFERRED)
    # 来控并发. UNIQUE 索引 INSERT OR IGNORE 在 WAL mode 下 race-safe.
    conn.row_factory = sqlite3.Row
    # 显式 WAL — store.py 通常已经开过, 但 cron skill 启动顺序不保证.
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")  # WAL + NORMAL 通常足够 + 快
        conn.execute("BEGIN")
        yield conn
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _resolve_distilled_sqlite_path() -> Path:
    """跟 store.py 一致 — 走 ``FG_DATA_ROOT`` env 或 ``~/.focusguardian``."""
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        root = Path(explicit).expanduser() / "memory"
    else:
        root = Path.home() / ".focusguardian" / "memory"
    return root / "distilled" / "distilled.sqlite"


def _build_source_id(source: str, domain: str, rel_path: str, json_index: int) -> str:
    """拼 stable source_id 给 UNIQUE 索引 dedup 用.

    格式: ``"<source>:<domain>:<rel_path>#J<json_index>"``.

    json_index 加 J 前缀防止万一未来 rel_path 自己含 ``#L\\d+`` (markdown line ref)
    撞 key.
    """
    return f"{source}:{domain}:{rel_path}#J{json_index}"


def _safe_relative_path(ingest_file: Path, source: str) -> str:
    """从绝对路径里截出相对 connector memory root 的部分, 拼 source_id 用.

    fallback: 找不到对应 root 就用文件名 (够 dedup 一个文件内的 commitments,
    跨日期 / 跨 dir 重复风险接受 — 极端 edge case).
    """
    name = ingest_file.name
    # 优先尝试相对 ~/.focusguardian/memory/<source>/
    try:
        memory_root = _resolve_distilled_sqlite_path().parent.parent  # .../memory/
        source_root = memory_root / source
        if source_root in ingest_file.parents:
            return str(ingest_file.relative_to(source_root))
    except Exception:
        pass
    return name
