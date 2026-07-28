"""Shared helper: invoke ``lark-cli`` from a Python tool handler.

Returns structured result so handlers can branch on auth/scope/network
errors and surface user-meaningful messages instead of raw stderr.
"""
from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# Env vars that ``lark-cli`` interprets as "agent context auto-detect"
# triggers. The daemon's launchd plist sets ``HERMES_HOME`` (pointing at
# FocusGuardian's data root — name collision with hermes upstream, not the
# same concept), and subprocesses inherit the parent env. If we let
# ``lark-cli`` see any of these, it bails with
# ``hermes context detected but lark-cli is not bound to it`` and every
# feishu driver call fails. We drop all three to be future-proof against
# the sibling vars (``OPENCLAW_HOME`` / ``LARK_CHANNEL``) being set later.
#
# These aliases point to the shared connector helper while preserving the
# Feishu import path used by tools, the listener host, cron, and tests.
from connectors._base._subprocess_env import (
    SUBPROCESS_NAMESPACE_VARS as _LARK_CLI_NAMESPACE_VARS,
    clean_subprocess_env as _clean_subprocess_env,
)


def _clean_env_for_lark_cli() -> Dict[str, str]:
    """Return a copy of ``os.environ`` with agent-context auto-detect
    env vars stripped, suitable for passing to ``subprocess.run(env=...)``
    when spawning ``lark-cli``.

    The daemon itself relies on ``HERMES_HOME`` to locate FG's data root,
    so we only scrub the env *handed to the subprocess* — never the
    process-wide env.

    Delegates to
    :func:`connectors._base._subprocess_env.clean_subprocess_env`.
    """
    return _clean_subprocess_env()


@dataclass
class LarkResult:
    ok: bool
    data: Any
    raw_stdout: str
    raw_stderr: str
    code: int
    error_kind: Optional[str] = None
    error: Optional[str] = None


def _classify(stderr: str, code: int) -> str:
    lc = (stderr or "").lower()
    if (("not authenticated" in lc) or ("login required" in lc)
            or ("token" in lc and "expir" in lc)):
        return "AUTH_EXPIRED"
    if "scope" in lc and ("missing" in lc or "required" in lc):
        return "SCOPE_MISSING"
    if "user does not have email" in lc or "user not found" in lc:
        return "RESOURCE_UNAVAILABLE"
    if "rate limit" in lc or "too many requests" in lc or code == 429:
        return "RATE_LIMITED"
    if "network" in lc or "etimedout" in lc or "econnreset" in lc:
        return "NETWORK"
    return "GENERIC"


def run_lark(
    args: List[str],
    *,
    params: Optional[Dict[str, Any]] = None,
    data: Optional[Dict[str, Any]] = None,
    as_identity: str = "user",
    fmt: Optional[str] = "json",
    page_all: bool = False,
    timeout_sec: float = 30.0,
) -> LarkResult:
    """Invoke ``lark-cli <args>`` and parse the JSON result.

    Args:
        args: positional args passed to lark-cli, e.g. ``["im", "+messages-send"]``
        params: dict for ``--params`` (URL/query)
        data: dict for ``--data`` (request body)
        as_identity: ``"user"`` or ``"bot"``
        fmt: ``--format`` value, default ``"json"``. Pass ``None`` to skip
             (some subcommands like ``auth status`` don't accept it).
        page_all: pass ``--page-all``
        timeout_sec: kill after this many seconds.

    Returns:
        LarkResult — ``ok`` is False on non-zero exit OR JSON parse error;
        ``error_kind`` is set in those cases.
    """
    if not _feishu_connector_enabled():
        return LarkResult(
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            code=0,
            error_kind="CONNECTOR_DISABLED",
            error="Feishu connector is disabled",
        )

    if shutil.which("lark-cli") is None:
        return LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="",
            code=127, error_kind="NOT_INSTALLED",
            error="lark-cli is not installed. Run: npm install -g @larksuite/cli",
        )

    cmd: List[str] = ["lark-cli", *args]
    if fmt:
        cmd += ["--format", fmt]
    if params is not None:
        cmd += ["--params", json.dumps(params, ensure_ascii=False)]
    if data is not None:
        cmd += ["--data", json.dumps(data, ensure_ascii=False)]
    if as_identity:
        cmd += ["--as", as_identity]
    if page_all:
        cmd += ["--page-all"]

    logger.debug("feishu lark-cli: %s", shlex.join(cmd))
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_sec,
            env=_clean_env_for_lark_cli(),
        )
    except subprocess.TimeoutExpired as exc:
        return LarkResult(
            ok=False, data=None,
            raw_stdout=exc.stdout or "", raw_stderr=exc.stderr or "",
            code=124, error_kind="NETWORK",
            error=f"lark-cli timed out after {timeout_sec}s",
        )
    except Exception as exc:
        return LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr=str(exc),
            code=1, error_kind="GENERIC", error=str(exc),
        )

    if proc.returncode != 0:
        return LarkResult(
            ok=False, data=None,
            raw_stdout=proc.stdout, raw_stderr=proc.stderr,
            code=proc.returncode,
            error_kind=_classify(proc.stderr, proc.returncode),
            error=(proc.stderr or proc.stdout).strip(),
        )

    if fmt not in ("json", "ndjson") or not proc.stdout.strip():
        return LarkResult(
            ok=True, data=proc.stdout, raw_stdout=proc.stdout,
            raw_stderr=proc.stderr, code=0,
        )
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return LarkResult(
            ok=False, data=None,
            raw_stdout=proc.stdout, raw_stderr=proc.stderr,
            code=0, error_kind="PARSE_ERROR",
            error=f"lark-cli stdout was not valid JSON: {exc}",
        )
    return LarkResult(
        ok=True, data=parsed, raw_stdout=proc.stdout,
        raw_stderr=proc.stderr, code=0,
    )


def to_tool_response(result: LarkResult) -> str:
    """Serialize a LarkResult into the string a tool handler returns to
    the model. Errors get a structured ``ok: false`` payload so the model
    can decide to chain to feishu-setup or surface to the user."""
    if result.ok:
        if isinstance(result.data, (dict, list)):
            return json.dumps({"ok": True, "data": result.data}, ensure_ascii=False)
        return json.dumps({"ok": True, "data": result.data}, ensure_ascii=False)
    return json.dumps({
        "ok": False,
        "error_kind": result.error_kind,
        "error": result.error,
        "remediation": _remediation(result.error_kind),
    }, ensure_ascii=False)


def _remediation(kind: Optional[str]) -> str:
    if kind == "AUTH_EXPIRED":
        return "Run `lark-cli auth login --recommend` in a terminal."
    if kind == "SCOPE_MISSING":
        return "Run `lark-cli auth login --scopes <missing-scope>` and retry."
    if kind == "RATE_LIMITED":
        return "Backoff for 60s and retry."
    if kind == "RESOURCE_UNAVAILABLE":
        return (
            "This Feishu resource is unavailable for the current user. "
            "Check the account, tenant, or product enablement."
        )
    if kind == "NOT_INSTALLED":
        return "Run `npm install -g @larksuite/cli`."
    if kind == "NETWORK":
        return "Check network / VPN / proxy. Retry after 30s."
    if kind == "CONNECTOR_DISABLED":
        return "Enable the Feishu connector in Mira Connectors before using Feishu tools."
    return "Inspect raw_stderr for cause."


def _feishu_connector_enabled() -> bool:
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        data_root = Path(explicit).expanduser()
    else:
        try:
            from utils import get_hermes_home

            hermes_home = get_hermes_home()
            default_hermes_home = Path.home() / ".hermes"
            if (
                hermes_home != default_hermes_home
                or (hermes_home / "config.json").exists()
                or hermes_home.name == ".focusguardian"
            ):
                data_root = hermes_home
            else:
                data_root = Path.home() / ".focusguardian"
        except Exception:
            data_root = Path.home() / ".focusguardian"
    try:
        from connectors.control_plane import connector_desired_enabled

        return connector_desired_enabled(data_root, "feishu")
    except Exception:
        return True
