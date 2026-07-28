"""通用 subprocess 环境变量清洗 helper。

The Feishu path uses ``_clean_env_for_lark_cli`` to remove
``HERMES_HOME`` / ``OPENCLAW_HOME`` / ``LARK_CHANNEL``
从交给 ``lark-cli`` 子进程的 env 里剔除, 防止 ``lark-cli`` 误把当前进程
当成 "hermes 已绑定" 而 bail。

The helper is shared by connectors that spawn CLI or SDK subprocesses. They
all need the same namespace isolation, while
namespace var 列表会按 connector 不同 (e.g. ``NOTION_CLIENT_SECRET`` /
``OBSIDIAN_VAULT`` 之类)。所以这里:

  - 暴露一个 generic 的 :data:`SUBPROCESS_NAMESPACE_VARS` (基础集合),
  - 暴露一个 generic 的 :func:`clean_subprocess_env`, 调用方传
    ``extra_vars`` 列表想多剔除的 keys。

飞书的 :func:`plugins.feishu._lark._clean_env_for_lark_cli` 改成
delegate 到这里, 但符号名保留以维持兼容。

Note: daemon 自己依赖 ``HERMES_HOME`` 找数据根, 所以我们**只**清洗交给
**子进程**的 env 副本, 永远不修改 ``os.environ`` 本身。需要临时修改
``os.environ`` 的场景 (e.g. AIAgent 通过 bash tool 间接 spawn) 走
``cron.skill_runner._scrubbed_env_for_subprocess`` 这个 context manager,
它复用本模块的 namespace 列表。
"""
from __future__ import annotations

import os
from typing import Dict, Iterable, Tuple


# 通用基础集合。来源:
#   - HERMES_HOME       — FG daemon 用来 locate data root, lark-cli 见到这个
#                         就 bail。其他子进程 (notion-cli 之类)
#                         一般无关, 但保留在 default 里防止漏配
#   - OPENCLAW_HOME     — 同上
#   - LARK_CHANNEL      — lark-cli 频道 hint
#   - HERMES_EXEC_ASK   — gateway runtime flag; lark-cli also treats it as
#                         evidence of a nested Hermes context
#   - HERMES_QUIET      — gateway runtime flag
#
# 加新 connector 不要往这个常量里塞特定 key — 用 ``extra_vars`` 参数。
SUBPROCESS_NAMESPACE_VARS: Tuple[str, ...] = (
    "HERMES_HOME",
    "OPENCLAW_HOME",
    "LARK_CHANNEL",
    "HERMES_EXEC_ASK",
    "HERMES_QUIET",
)


def clean_subprocess_env(
    extra_vars: Iterable[str] = (),
    *,
    source_env: Dict[str, str] | None = None,
) -> Dict[str, str]:
    """返回一份 ``os.environ`` 的**副本**, 其中 namespace 变量已被剔除。

    Args:
        extra_vars: 调用方想额外剔除的 env key 列表 (在
            :data:`SUBPROCESS_NAMESPACE_VARS` 之上叠加)。典型用法是 connector
            自己有敏感 / 跨域污染的 var 想 strip。重复 key 安全。
        source_env: 用来作为基础的 env dict; 默认 ``os.environ``。测试可以
            传一个 dict-like 进来。

    Returns:
        新的 ``Dict[str, str]``, 适合直接传给 ``subprocess.run(env=...)``
        或 ``asyncio.create_subprocess_exec(env=...)``。

    Note:
        本函数**不会**修改 ``os.environ``。daemon 自己的 env 完整保留;
        我们只控制交给子进程的副本。
    """
    base = dict(source_env if source_env is not None else os.environ)
    # 先 strip 通用集合, 再 strip 调用方追加的。两步互不影响 — 都是 pop。
    for key in SUBPROCESS_NAMESPACE_VARS:
        base.pop(key, None)
    for key in extra_vars:
        base.pop(key, None)
    return base


__all__ = [
    "SUBPROCESS_NAMESPACE_VARS",
    "clean_subprocess_env",
]
