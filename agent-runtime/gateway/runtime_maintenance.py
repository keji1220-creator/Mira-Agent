"""Startup maintenance for ephemeral runtime diagnostics.

This module deliberately touches only reproducible diagnostics and runtime
scratch files. It never prunes memory source data or L3 memory documents.
"""
from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


MIN_EPOCH_SECONDS = 946684800
MAX_EPOCH_SECONDS = 4102444800


@dataclass(frozen=True)
class RuntimeMaintenanceConfig:
    retention_days: int = 7
    max_files_per_pattern: int = 2_000
    max_log_bytes: int = 5 * 1024 * 1024
    log_backups: int = 3


_EPHEMERAL_PATTERNS: tuple[str, ...] = (
    "traces/live/**/*.jsonl",
    "sessions/request_dump_*.json",
    "logs/request_dump_*.json",
    "logs/llm_failures/*",
    "memory/anchors/*.png",
    "runtime/hotkey_voice/**/*.png",
    "logs/last-*.png",
    "capture-buffer/*.png",
    "capture_buffer/*.png",
)

_ROTATED_LOGS: tuple[str, ...] = (
    "logs/app.log",
    "logs/gateway.stderr.log",
    "logs/gateway.stdout.log",
)


def run_startup_maintenance(
    *,
    data_root: Path | None = None,
    config: RuntimeMaintenanceConfig | None = None,
) -> dict:
    """Run bounded, best-effort maintenance at gateway startup."""
    root = data_root or _default_data_root()
    cfg = config or RuntimeMaintenanceConfig()
    result: dict = {
        "ok": True,
        "deleted": 0,
        "rotated": 0,
        "repaired_semantic_records": 0,
        "errors": [],
    }

    cutoff = time.time() - max(1, cfg.retention_days) * 24 * 60 * 60
    for pattern in _EPHEMERAL_PATTERNS:
        try:
            result["deleted"] += _prune_pattern(
                root,
                pattern,
                cutoff=cutoff,
                max_files=cfg.max_files_per_pattern,
            )
        except Exception as exc:  # noqa: BLE001 - maintenance is non-fatal
            result["errors"].append(f"prune:{pattern}:{type(exc).__name__}:{exc}")

    for rel_path in _ROTATED_LOGS:
        try:
            if _rotate_log(
                root / rel_path,
                max_bytes=cfg.max_log_bytes,
                backups=cfg.log_backups,
            ):
                result["rotated"] += 1
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"rotate:{rel_path}:{type(exc).__name__}:{exc}")

    try:
        result["repaired_semantic_records"] = _repair_semantic_observed_at(root)
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"repair_semantic:{type(exc).__name__}:{exc}")

    result["ok"] = not result["errors"]
    return result


def _default_data_root() -> Path:
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".focusguardian"


def _prune_pattern(
    root: Path,
    pattern: str,
    *,
    cutoff: float,
    max_files: int,
) -> int:
    files = [path for path in root.glob(pattern) if path.is_file()]
    deleted = 0
    survivors: list[Path] = []
    for path in files:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                deleted += 1
            else:
                survivors.append(path)
        except FileNotFoundError:
            continue

    if max_files > 0 and len(survivors) > max_files:
        for path in _oldest_first(survivors)[: len(survivors) - max_files]:
            try:
                path.unlink()
                deleted += 1
            except FileNotFoundError:
                continue
    return deleted


def _oldest_first(paths: Iterable[Path]) -> list[Path]:
    return sorted(paths, key=lambda path: path.stat().st_mtime)


def _rotate_log(path: Path, *, max_bytes: int, backups: int) -> bool:
    if max_bytes <= 0 or backups <= 0:
        return False
    if not path.exists() or not path.is_file():
        return False
    try:
        if path.stat().st_size <= max_bytes:
            return False
    except FileNotFoundError:
        return False

    path.parent.mkdir(parents=True, exist_ok=True)
    oldest = path.with_name(f"{path.name}.{backups}")
    if oldest.exists():
        oldest.unlink()
    for idx in range(backups - 1, 0, -1):
        src = path.with_name(f"{path.name}.{idx}")
        dst = path.with_name(f"{path.name}.{idx + 1}")
        if src.exists():
            src.replace(dst)
    path.replace(path.with_name(f"{path.name}.1"))
    path.touch()
    return True


def _repair_semantic_observed_at(root: Path) -> int:
    db_path = root / "memory" / "db" / "memory.sqlite"
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.execute(
            """
            UPDATE semantic_records
            SET observed_at = observed_at * 1000
            WHERE observed_at BETWEEN ? AND ?
            """,
            (MIN_EPOCH_SECONDS, MAX_EPOCH_SECONDS),
        )
        conn.commit()
        return int(cur.rowcount or 0)
    finally:
        conn.close()
