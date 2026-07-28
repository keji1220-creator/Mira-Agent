"""triggers.sources.obsidian.ObsidianListener 测试.

Listener 只跑启动期 sanity check (不像 feishu 那样 spawn 长 background task),
所以测试覆盖很轻: start 应该 idempotent, sanity check 应该按 config 状态
做出对应行为, 不该 raise.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import List, Tuple

import pytest

from triggers.sources.obsidian import ObsidianListener


def _write_config(tmp: Path, payload: dict) -> Path:
    p = tmp / "config.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


@pytest.fixture
def collect_notices() -> Tuple[List[Tuple[str, str]], callable]:
    seen: List[Tuple[str, str]] = []
    def cb(severity: str, msg: str) -> None:
        seen.append((severity, msg))
    return seen, cb


@pytest.mark.asyncio
async def test_listener_no_config_no_notice(tmp_path: Path, collect_notices) -> None:
    seen, cb = collect_notices
    listener = ObsidianListener(
        service_notice_cb=cb,
        config_path=tmp_path / "nope.json",
    )
    await listener.start()
    assert listener.running() is True
    # 没 vault → 应该 silent (不发 banner, 用户还没开始用 obsidian connector 不该被打扰)
    assert seen == []


@pytest.mark.asyncio
async def test_listener_with_present_vault_silent(tmp_path: Path, collect_notices) -> None:
    seen, cb = collect_notices
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    cfg = _write_config(tmp_path, {
        "connectors": {"obsidian": {"vaults": [{"id": "v", "name": "V", "path": str(vault_dir)}]}}
    })
    listener = ObsidianListener(service_notice_cb=cb, config_path=cfg)
    await listener.start()
    # 一切正常 → 不发 notice
    assert seen == []


@pytest.mark.asyncio
async def test_listener_with_missing_vault_dir_notifies(tmp_path: Path, collect_notices) -> None:
    seen, cb = collect_notices
    # vault 路径配了但目录不存在
    cfg = _write_config(tmp_path, {
        "connectors": {"obsidian": {"vaults": [{"id": "ghost", "name": "G", "path": "/no/such/dir"}]}}
    })
    listener = ObsidianListener(service_notice_cb=cb, config_path=cfg)
    await listener.start()
    # 应该有 1 条 warning notice
    assert len(seen) == 1
    assert seen[0][0] == "warning"
    assert "ghost" in seen[0][1]


@pytest.mark.asyncio
async def test_listener_idempotent_start_stop(tmp_path: Path) -> None:
    listener = ObsidianListener(config_path=tmp_path / "nope.json")
    await listener.start()
    await listener.start()  # 第二次 start no-op
    assert listener.running() is True
    await listener.stop()
    assert listener.running() is False
    await listener.stop()  # 第二次 stop no-op
