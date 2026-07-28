"""Focus Guardian memory compatibility package.

The package does not register a separate memory-provider wrapper. The runtime
uses the native MemoryStore for ``MEMORY.md``, ``USER.md`` and ``SOUL.md``.

保留的内容:
* proxy config apply (daemon launchd 不继承 shell HTTPS_PROXY,需要在 import
  时早 apply)
* module-level submodule imports (capture.py / helper_agent.py / dream /
  heartbeat / triggers 仍 import-able 供 cron 各 skill 直接调用)

The native ``memory_search`` tool also reads the L2 SQLite stores
(``memory.sqlite`` and ``distilled.sqlite``).

参考: ``ARCHITECTURE.md``
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# ── Module-level: apply proxy config from ~/.focusguardian/config.json ──────
# Daemon spawned by launchd doesn't inherit user shell env (no HTTPS_PROXY
# even if user has it set in their shell config). Apply here at module-load
# so the env vars are in place before AIAgent's _create_openai_client() runs.
try:
    from .model_config import apply_proxy_config as _apply_proxy_config
    _apply_proxy_config()
except Exception as _e:
    logger.debug("FG module-load proxy apply failed (non-fatal): %s", _e)


# No provider class or registration function is exposed here. Plugin discovery
# therefore leaves memory-provider ownership with the native runtime.
__all__: list[str] = []
