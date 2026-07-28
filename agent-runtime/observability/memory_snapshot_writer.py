"""Reverse-sync the active ``memory_snapshot`` row to disk + live MemoryStore.

What this module does
---------------------
When a memory snapshot is promoted, both the database pointer and the
on-disk memory files must be updated, followed by a live MemoryStore reload.

This module performs that reverse sync in two parts:

* :func:`sync_active_memory_snapshot_to_disk` —— 读 SQLite active row,
  原子地把三个 blob 写到对应的 on-disk 路径。由 editor handler 在
  promote 时**同步**调一次, 失败 5xx 反馈给操作员, 跟 trigger editor
  现在的行为对齐 (``editor.py:_atomic_write_text``)。
* :func:`sync_memory_snapshot_on_event` —— 注册到 ``version_change_hook``
  的 subscriber 回调。filter 出 ``kind == 'memory_snapshot'`` 事件后,
  调 live ``MemoryStore.load_from_disk()`` (前提是 daemon 启动时通过
  :func:`register_live_memory_store` 注入了 store)。subscriber **不**自
  己开 DB conn——那会要求一个固定的 data root, 在 test / 多 profile 下
  都是错的。盘 IO 完全留给 handler。

为什么这么切?
--------------
* **handler 同步写盘** —— 失败可以 HTTP 5xx 直接反馈, UX 跟 trigger
  editor 一致。
* **subscriber 只刷 live store** —— ``register_default_subscribers``
  是 ``version_change_hook`` 预留的扩展点; reload 需要的是 in-process
  store ref, 这只能在 daemon 启动时通过 :func:`register_live_memory_store`
  注入, subscriber 是拿到 store 的自然位置。

Atomicity contract (handler-side write)
---------------------------------------
"全成或全败"——三个 file 任一 stage (写 .tmp + fsync) 失败时, 所有已写
的 .tmp 都会被清理, on-disk 真实文件**不动**。stage 全部成功后再依序
``os.replace``。replace 阶段一个 file 已经动了再 fail 的情形是 OS-level
异常, 属于极少数, 不在 unit-test 范围。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from observability import storage

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────
# Path resolution (DI-friendly, mirrors editor.trigger_yaml_path_provider)
# ─────────────────────────────────────────────────────────────────────────


def _default_memory_md_path() -> Path:
    """``HERMES_HOME / memories / MEMORY.md``."""
    try:
        from tools.memory_tool import get_memory_dir  # type: ignore

        return Path(get_memory_dir()) / "MEMORY.md"
    except Exception:
        from hermes_constants import get_hermes_home  # type: ignore

        return get_hermes_home() / "memories" / "MEMORY.md"


def _default_user_md_path() -> Path:
    """``HERMES_HOME / memories / USER.md``."""
    try:
        from tools.memory_tool import get_memory_dir  # type: ignore

        return Path(get_memory_dir()) / "USER.md"
    except Exception:
        from hermes_constants import get_hermes_home  # type: ignore

        return get_hermes_home() / "memories" / "USER.md"


def _default_soul_md_path() -> Path:
    """``HERMES_HOME / SOUL.md`` —— 跟 ``load_soul_md`` 对齐."""
    try:
        from agent.prompt_builder import get_hermes_home  # type: ignore

        return get_hermes_home() / "SOUL.md"
    except Exception:
        from hermes_constants import get_hermes_home  # type: ignore

        return get_hermes_home() / "SOUL.md"


# Tests monkeypatch these three to point at tmp_path. Production daemon
# leaves the defaults, which resolve through ``hermes_constants.get_hermes_home()``
# at call time (not at import time, so profile switches still take effect).
memory_md_path_provider: Callable[[], Path] = _default_memory_md_path
user_md_path_provider: Callable[[], Path] = _default_user_md_path
soul_md_path_provider: Callable[[], Path] = _default_soul_md_path


# ─────────────────────────────────────────────────────────────────────────
# Live MemoryStore injection (set once at daemon-start)
# ─────────────────────────────────────────────────────────────────────────


_live_memory_store_lock = threading.RLock()
_live_memory_store: Optional[Any] = None


def register_live_memory_store(store: Any) -> None:
    """Inject the agent's live ``MemoryStore`` so subscriber can reload it.

    Called by ``MacappStdioAdapter._build_agent`` (or whoever instantiates
    the long-lived agent) right after ``AIAgent.__init__`` runs. Subsequent
    ``memory_snapshot`` activations will call ``store.load_from_disk()`` so
    the in-process ``_system_prompt_snapshot`` stays in sync with the
    on-disk files we just wrote.

    Idempotent on the same instance. Passing ``None`` clears the reference
    (used in tests).
    """
    global _live_memory_store
    with _live_memory_store_lock:
        _live_memory_store = store


def _get_live_memory_store() -> Optional[Any]:
    """Return the registered live store, or None if no daemon is running."""
    with _live_memory_store_lock:
        return _live_memory_store


# ─────────────────────────────────────────────────────────────────────────
# Atomic 3-file write
# ─────────────────────────────────────────────────────────────────────────


def _stage_one(target_path: Path, content: str) -> Path:
    """Write *content* to a temp file next to *target_path* + fsync.

    Returns the temp path. Caller is responsible for either calling
    ``os.replace(tmp, target)`` to commit or ``os.unlink(tmp)`` to abort.

    Hoisted to a module-level function (not a closure inside
    ``sync_active_memory_snapshot_to_disk``) so unit tests can monkeypatch
    it to simulate disk-full / permission-denied on a specific path.
    """
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=target_path.name + ".",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                # fsync isn't supported on every fs (tmpfs in CI); the
                # os.replace below is still atomic at directory level so
                # we tolerate.
                pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return Path(tmp_name)


def _atomic_write_three(
    *,
    memory_md_path: Path,
    memory_md_content: str,
    user_md_path: Path,
    user_md_content: str,
    soul_md_path: Path,
    soul_md_content: str,
) -> None:
    """Atomically write all three blobs, or write none.

    Phase 1: stage all three to ``.tmp`` files (each tmp is fsynced).
        If any stage fails, unlink any tmps we already staged and re-raise.
        Three on-disk targets are untouched.
    Phase 2: ``os.replace`` each tmp onto its target. (Failure here is
        OS-level and would leave a partial state — not solvable at
        userland without a journaling layer; we accept the rare case.)

    Why this instead of one big "transaction": the three files live in
    two directories (``memories/`` + HERMES_HOME root). Cross-dir atomic
    commit is impossible without a journal, so we do the best Phase-1
    can guarantee (no half-written tmp visible to readers) and accept
    Phase-2 commit risk.
    """
    staged: list[tuple[Path, Path]] = []  # [(tmp, target)]
    try:
        # Stage order: MEMORY → USER → SOUL. The atomicity test injects a
        # failure on SOUL stage to verify MEMORY+USER targets stay
        # untouched.
        tmp1 = _stage_one(memory_md_path, memory_md_content)
        staged.append((tmp1, memory_md_path))
        tmp2 = _stage_one(user_md_path, user_md_content)
        staged.append((tmp2, user_md_path))
        tmp3 = _stage_one(soul_md_path, soul_md_content)
        staged.append((tmp3, soul_md_path))
    except BaseException:
        # Roll back: delete every tmp we staged. Targets unchanged.
        for tmp, _target in staged:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise

    # Phase 2: commit. If a replace fails mid-way, surface the error;
    # we don't try to "undo" already-replaced files (no journaled rollback).
    for tmp, target in staged:
        os.replace(str(tmp), str(target))


# ─────────────────────────────────────────────────────────────────────────
# Public sync entrypoint
# ─────────────────────────────────────────────────────────────────────────


def sync_active_memory_snapshot_to_disk(
    conn: sqlite3.Connection,
    *,
    source_filter: str = storage.SOURCE_FILTER_ANY,
) -> Optional[int]:
    """Write the currently-active ``memory_snapshot`` row to disk.

    Reads ``active_versions(kind='memory_snapshot', subkey='')`` for the
    given *source_filter*, joins to the snapshot row, atomically writes
    the three blobs to:

    * ``HERMES_HOME / memories / MEMORY.md``
    * ``HERMES_HOME / memories / USER.md``
    * ``HERMES_HOME / SOUL.md``

    (Paths are resolved through the three module-level
    ``*_path_provider`` callables so tests can redirect them.)

    Returns the ``version_id`` written, or ``None`` when no active row
    exists yet (e.g. fresh DB with no bootstrap).

    Raises on disk-write failure; atomic contract guarantees no partial
    write (see :func:`_atomic_write_three`). Callers decide whether to
    propagate (handler → 5xx) or swallow (subscriber → log).
    """
    active = storage.get_active_version(
        conn, kind="memory_snapshot", subkey="", source=source_filter,
    )
    if active is None:
        return None
    memory_md = active.get("content") or ""
    user_md = active.get("user_md_content") or ""
    soul_md = active.get("soul_md_content") or ""
    _atomic_write_three(
        memory_md_path=memory_md_path_provider(),
        memory_md_content=memory_md,
        user_md_path=user_md_path_provider(),
        user_md_content=user_md,
        soul_md_path=soul_md_path_provider(),
        soul_md_content=soul_md,
    )
    return int(active["version_id"])


# ─────────────────────────────────────────────────────────────────────────
# version_change_hook subscriber
# ─────────────────────────────────────────────────────────────────────────


def sync_memory_snapshot_on_event(event: Any) -> None:
    """Subscriber callback for ``version_change_hook``.

    Triggered on every ``notify_active_version_change`` call. We filter
    to ``kind == 'memory_snapshot'`` and ignore everything else (SP/Tool
    have their own subscribers).

    Responsibility split with the editor handler:

    * **Handler** (``editor.handle_POST_memory_activate``) writes the
      three blobs to disk synchronously — it owns the
      ``sqlite3.Connection`` for the current request, knows the
      ``source_filter``, and surfaces failures as HTTP 5xx to the
      operator. The handler-side write is where the atomicity contract
      lives. (This mirrors the trigger editor's yaml-write path.)
    * **This subscriber** only reloads the live ``MemoryStore`` (if one
      was registered at daemon-start) so the next agent turn picks up
      the new blocks in the system prompt. The subscriber does NOT open
      its own DB connection — doing so would require pinning a global
      data-root that's wrong in tests + risk reading stale rows under
      concurrent activations.

    Exceptions are caught and logged so one bad subscriber doesn't
    poison the broadcast chain.
    """
    if getattr(event, "kind", None) != "memory_snapshot":
        return

    # Reload the live MemoryStore so the next agent turn sees the new
    # block in its system prompt. Handler already wrote on-disk files;
    # load_from_disk just re-reads them into ``_system_prompt_snapshot``.
    store = _get_live_memory_store()
    if store is None:
        return
    try:
        store.load_from_disk()
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning(
            "memory_snapshot_writer: live MemoryStore.load_from_disk failed: %s",
            exc,
        )
