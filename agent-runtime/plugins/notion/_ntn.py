"""Shared helper: invoke ``ntn`` (Notion 官方 CLI) from a Python tool handler.

The wrapper delegates authentication to the CLI and macOS Keychain, exposes
``ntn api`` coverage and reuses the shared subprocess environment isolation.

Module shape 严格 mirror ``plugins/feishu/_lark.py``: ``NtnResult`` dataclass
+ ``run_ntn`` subprocess wrapper + 7-kind 错误分类。任何 Notion REST endpoint
都可以直接通过 ``run_ntn("api", "POST", "v1/search", "-d", json_body)`` 触发,
不需要为每个 endpoint 写 wrapper。

Returns ``NtnResult`` 让 caller branch 在 auth/scope/network 错误上 surface
人话错误而不是 raw stderr。

API contract
============

::

    from plugins.notion._ntn import run_ntn, NtnResult, to_tool_response

    result: NtnResult = run_ntn("api", "POST", "v1/search", body={"query": "Q2"})
    if not result.ok:
        # result.error_kind ∈ {NOT_INSTALLED, AUTH_EXPIRED, SCOPE_MISSING,
        #                       RATE_LIMITED, NETWORK, PARSE_ERROR, GENERIC}
        ...
    data: dict = result.data  # parsed JSON body

Error 分类 (7 kinds — 跟 LarkResult 对齐):

  ====================  ====================================================
  error_kind            含义
  ====================  ====================================================
  NOT_INSTALLED         ``ntn`` 不在 PATH (用户没装 / npm-global 未在 PATH)
  AUTH_EXPIRED          需要 ``ntn login`` (stderr: "not authenticated" /
                        HTTP 401 / "Login required")
  SCOPE_MISSING         OAuth scope 不够 / integration 没 share 给目标 page
                        (HTTP 403 / 404 + object_not_found)
  RATE_LIMITED          HTTP 429 / "rate limit"
  NETWORK               api.notion.com 不可达 (GFW / VPN 断流 /
                        ETIMEDOUT / ECONNRESET)
  PARSE_ERROR           exit 0 但 stdout 非 JSON (ntn CLI bug 兜底)
  GENERIC               其他 (5xx / unknown command / etc)
  ====================  ====================================================

PATH 解析
==========

``ntn`` 通过 ``curl -fsSL https://ntn.dev | bash`` 装 (Notion 官方推荐)
或后续 ``npm install -g @notionhq/cli`` 命令 (release 时确认包名)。Binary
落 ``~/.npm-global/bin/ntn`` 或 ``/usr/local/bin/ntn`` — daemon plist 的
The daemon PATH includes these locations so ``shutil.which("ntn")`` can find
the binary.

如果用户没装 ntn (``shutil.which`` 返 None), ``run_ntn`` 立刻返回
``NOT_INSTALLED`` 而不是空跑 — 跟 ``run_lark`` 一致行为。

Token 管理
==========

完全交给 ``ntn`` 自己 — 它 ``login`` 时跳浏览器 OAuth, 把 access_token
写到 macOS Keychain (Service=Notion 或类似)。我们**不**自己读 token /
管 token, 跟 lark-cli pattern 完全一致 (lark-cli 也是自己管 token, 我们
不碰)。

env scrub
==========

复用 ``connectors._base._subprocess_env.clean_subprocess_env``:

  - SUBPROCESS_NAMESPACE_VARS (HERMES_HOME / OPENCLAW_HOME / LARK_CHANNEL)
    — daemon 自己依赖的, 但是 spawn 出去的子进程不应该看见
  - 额外 strip: ``NOTION_TOKEN``, ``NOTION_API_KEY``, ``NOTION_INTEGRATION_TOKEN``
    — namespace 防 user shell 里有这些 var 时污染 ntn 的 Keychain-based 凭据
    路径
"""
from __future__ import annotations

import json
import logging
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

# 复用 generic env scrub helper, 跟 feishu 路径同源。
# extra_vars: Notion namespace 变量, 防 user shell 设过类似的 token env 污染 ntn。
from connectors._base._subprocess_env import (
    SUBPROCESS_NAMESPACE_VARS,
    clean_subprocess_env,
)

logger = logging.getLogger(__name__)


# ============================================================
# 常量
# ============================================================

#: Notion-specific namespace vars 在 ``clean_subprocess_env(extra_vars=...)``
#: 时叠加的列表。这些是用户 shell 里可能存在的 Notion-related env, 我们
#: 不希望它们污染 ntn 子进程 (ntn 应该走 Keychain, 不应该被 env 抢)。
_NTN_NAMESPACE_VARS: Tuple[str, ...] = (
    "NOTION_TOKEN",
    "NOTION_API_KEY",
    "NOTION_INTEGRATION_TOKEN",
)

#: 单次 ntn call 默认超时秒数，避免子进程 hang 拖住 cron。
DEFAULT_TIMEOUT_SEC = 30.0

#: actionable error kinds — 触发 service_notice 走 base_listener_host.py 的
#: per-kind-per-run surface 机制。
NOTION_ACTIONABLE_KINDS: Tuple[str, ...] = (
    "AUTH_EXPIRED",
    "SCOPE_MISSING",
    "NOT_INSTALLED",
)


# ============================================================
# NtnResult — conform 到 ConnectorResult Protocol
# ============================================================


@dataclass
class NtnResult:
    """``ntn`` subprocess 调用的结构化返回值。

    Conform 到 :class:`connectors._base.ConnectorResult` Protocol
    (鸭子接口要求 ``ok`` / ``error_kind`` / ``error``)。

    fields:
        ok:           True 当 exit 0 且 stdout 解析成 JSON 成功 (或不要求 JSON 的 verb)。
        data:         成功时是 parsed JSON (dict 或 list); 失败为 None。
        raw_stdout:   原始 stdout (debug 用, 失败时也保留)。
        raw_stderr:   原始 stderr (用于 _classify 看错误特征)。
        code:         exit code (124 = timeout, 127 = NOT_INSTALLED, 其余跟 ntn 自己 emit)。
        error_kind:   失败时分类标签 (7 种之一); 成功时 None。
        error:        给用户/agent 看的人话错误 (≤300 字符); 成功时 None。
    """

    ok: bool
    data: Any = None
    raw_stdout: str = ""
    raw_stderr: str = ""
    code: int = 0
    error_kind: Optional[str] = None
    error: Optional[str] = None


# ============================================================
# 错误分类
# ============================================================


def _classify(stderr: str, stdout: str, code: int) -> str:
    """从 stderr / stdout / exit code 推断错误 kind。

    mirror ``_lark._classify`` 模式但加几个 Notion 特定 signal:
      - ``"object_not_found"`` (Notion 错误体里的 ``code`` 字段) 经常是
        integration 没 share — 归 SCOPE_MISSING 给用户 actionable 提示。
      - ``"please run 'ntn login'"`` 是 ntn CLI 自己 emit 的 — 直接归
        AUTH_EXPIRED。
    """
    se = (stderr or "").lower()
    so = (stdout or "").lower()

    # Notion / ntn 自己的 auth 信号
    if (
        "not authenticated" in se
        or "not logged in" in se
        or "login required" in se
        or "ntn login" in se
        or "please log in" in se
        or "unauthorized" in se
        or "http 401" in se
        or "status 401" in se
        or ('"code": "unauthorized"' in so)
    ):
        return "AUTH_EXPIRED"

    # Scope / share / object_not_found
    if (
        "scope" in se and ("missing" in se or "required" in se or "insufficient" in se)
    ):
        return "SCOPE_MISSING"
    if (
        "forbidden" in se
        or "http 403" in se
        or "status 403" in se
        or ('"code": "restricted_resource"' in so)
        or ('"code": "object_not_found"' in so)
        or "integration is not authorized" in se
        or "integration does not have access" in se
    ):
        return "SCOPE_MISSING"

    # Rate limit
    if (
        "rate limit" in se
        or "too many requests" in se
        or "http 429" in se
        or code == 429
        or ('"code": "rate_limited"' in so)
    ):
        return "RATE_LIMITED"

    # Network
    if (
        "etimedout" in se
        or "econnreset" in se
        or "econnrefused" in se
        or "enotfound" in se
        or "network" in se
        or "unreachable" in se
        or "timed out" in se
        or "dial tcp" in se
    ):
        return "NETWORK"

    # exit 124 是我们 own 的 timeout 标记
    if code == 124:
        return "NETWORK"

    return "GENERIC"


def _user_message_for(kind: str, raw: str) -> str:
    """给用户看的 service_notice 文案。每个 actionable kind 一条可执行提示。"""
    if kind == "NOT_INSTALLED":
        return (
            "Notion CLI (`ntn`) 未安装。运行 "
            "`curl -fsSL https://ntn.dev | bash` (或 `npm install -g @notionhq/cli`), "
            "然后重启 Focus Guardian。"
        )
    if kind == "AUTH_EXPIRED":
        return (
            "Notion 登录已失效或未登录。在 Focus Guardian Settings 里点 "
            "‘连接 Notion’ 重新走 OAuth (会弹浏览器一次)。"
        )
    if kind == "SCOPE_MISSING":
        return (
            "Notion integration 没访问到目标 page/database。"
            "在 Notion 里打开要让 agent 看到的顶层 page, 点右上 ‘…’ → "
            "‘Connections’ → 添加 Focus Guardian integration。"
        )
    if kind == "RATE_LIMITED":
        return (
            "Notion API 限流 (3 req/s)。ntn 已自动退避; 如果持续触发请稍后 "
            "再试。"
        )
    if kind == "NETWORK":
        return (
            "Notion API 不可达 (api.notion.com)。Notion 在中国大陆需要 "
            "科学上网, 请检查 VPN / 代理后重试。"
        )
    return f"Notion driver error ({kind}): {raw}"


# ============================================================
# 主入口 — run_ntn
# ============================================================


def run_ntn(
    *args: str,
    body: Optional[Dict[str, Any]] = None,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    parse_json: bool = True,
    env_extras: Optional[Dict[str, str]] = None,
) -> NtnResult:
    """Spawn ``ntn`` subprocess 跑给定 args, 返回 structured result。

    Args:
        *args: 传给 ntn 的 argv (不含 ``"ntn"`` 本身)。典型用法::

            run_ntn("api", "GET", "v1/users/me")
            run_ntn("api", "POST", "v1/search", body={"query": "Q2"})
            run_ntn("api", "POST", "v1/databases/abc/query", body={"page_size": 50})
            run_ntn("whoami")
            run_ntn("login")     # 实际上 login 走 mac-app 自己 spawn 路径,
                                  # 不会经过这个 wrapper

        body: 如果有 JSON body, 会通过 stdin pipe 给 ntn (ntn 的 ``api`` 子命令
            接受 stdin JSON, 跟 ``-d`` 是 mutually-exclusive 路径; 我们选 stdin
            因为 inline JSON 在 shell 里 escape 头疼, stdin 更 robust)。
        timeout_sec: kill subprocess 的上限。默认 30s。daemon hot path 调用方
            可以传更短 (e.g. driver poll cycle 10s)。
        parse_json: 是否要把 stdout 解析为 JSON。``True`` (默认) 时, 若 ntn
            exit 0 但 stdout 不是 JSON, 返回 PARSE_ERROR。``False`` 时直接
            返 raw stdout (e.g. ``ntn login`` 输出 progress, 没 JSON)。
        env_extras: 额外要 strip 的 env vars (在 ``_NTN_NAMESPACE_VARS`` 之上叠加)。
            主要用于测试; 生产路径不传。

    Returns:
        :class:`NtnResult`。从不 raise — 所有异常翻译为 ``ok=False`` + ``error_kind``。
    """
    if shutil.which("ntn") is None:
        return NtnResult(
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            code=127,
            error_kind="NOT_INSTALLED",
            error=(
                "ntn CLI not found on PATH. Install with "
                "`curl -fsSL https://ntn.dev | bash`."
            ),
        )

    cmd: List[str] = ["ntn", *args]
    body_str: Optional[str] = None
    if body is not None:
        try:
            body_str = json.dumps(body, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            return NtnResult(
                ok=False,
                data=None,
                raw_stdout="",
                raw_stderr=str(exc),
                code=2,
                error_kind="GENERIC",
                error=f"JSON encode of body failed: {exc}",
            )

    # 拼最终 env_extras: 默认 Notion namespace + caller 给的额外
    extra_strip = list(_NTN_NAMESPACE_VARS)
    if env_extras:
        extra_strip.extend(env_extras.keys())
    sub_env = clean_subprocess_env(extra_vars=extra_strip)
    # caller 可以传 env_extras 加 var (不只是 strip) — 但目前生产无需求,
    # 仅用 strip semantics; env_extras dict 的 value 我们在 strip 完后再
    # merge 进 sub_env (用于测试场景)。
    if env_extras:
        for k, v in env_extras.items():
            if v is not None:
                sub_env[k] = v

    logger.debug("notion ntn: %s", shlex.join(cmd))
    try:
        proc = subprocess.run(
            cmd,
            input=body_str,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=sub_env,
        )
    except subprocess.TimeoutExpired as exc:
        return NtnResult(
            ok=False,
            data=None,
            raw_stdout=exc.stdout or "",
            raw_stderr=exc.stderr or "",
            code=124,
            error_kind="NETWORK",
            error=f"ntn timed out after {timeout_sec}s",
        )
    except FileNotFoundError:
        # shutil.which check 已经守住, 但 spawn 时还能因为 PATH race
        # (e.g. user 删了 binary) 跳到这里。
        return NtnResult(
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            code=127,
            error_kind="NOT_INSTALLED",
            error="ntn binary disappeared between which() and spawn",
        )
    except Exception as exc:  # noqa: BLE001
        return NtnResult(
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr=str(exc),
            code=1,
            error_kind="GENERIC",
            error=str(exc),
        )

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""

    if proc.returncode != 0:
        kind = _classify(stderr, stdout, proc.returncode)
        # 给 caller 一个紧凑的 error msg — 优先 stderr, fallback stdout
        msg_src = (stderr or stdout).strip()
        return NtnResult(
            ok=False,
            data=None,
            raw_stdout=stdout,
            raw_stderr=stderr,
            code=proc.returncode,
            error_kind=kind,
            error=msg_src[:300] if msg_src else f"exit {proc.returncode}",
        )

    # exit 0 路径
    if not parse_json or not stdout.strip():
        return NtnResult(
            ok=True,
            data=stdout if not parse_json else None,
            raw_stdout=stdout,
            raw_stderr=stderr,
            code=0,
        )

    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return NtnResult(
            ok=False,
            data=None,
            raw_stdout=stdout,
            raw_stderr=stderr,
            code=0,
            error_kind="PARSE_ERROR",
            error=f"ntn stdout was not valid JSON: {exc}",
        )

    return NtnResult(
        ok=True,
        data=parsed,
        raw_stdout=stdout,
        raw_stderr=stderr,
        code=0,
    )


# ============================================================
# Tool response serializer
# ============================================================


def to_tool_response(result: NtnResult) -> str:
    """把 :class:`NtnResult` 序列化为 agent tool 返回 LLM 的 JSON 字符串。

    成功: ``{ok: true, data: ...}``
    失败: ``{ok: false, error_kind, error, remediation}``

    String shape 跟 :func:`plugins.feishu._lark.to_tool_response` 严格对齐
    — 让 agent 那边解析 contract 统一 (跨 connector 同 schema)。
    """
    if result.ok:
        return json.dumps(
            {"ok": True, "data": result.data},
            ensure_ascii=False,
        )
    return json.dumps(
        {
            "ok": False,
            "error_kind": result.error_kind,
            "error": result.error,
            "remediation": _user_message_for(
                result.error_kind or "GENERIC", result.error or ""
            ),
        },
        ensure_ascii=False,
    )


# ============================================================
# 便捷 helper — ntn whoami (mac-app + Settings UI 都用)
# ============================================================


def ntn_whoami() -> NtnResult:
    """轻量 wrapper — 调 ``ntn whoami`` 拿当前登录的 workspace + user 信息。

    用例:
      - mac-app 启动时 query: 已经 logged in 吗?
      - daemon 启动时 query: connector 是否 ready, 决定是否 register driver
      - Settings UI 显示 workspace 名

    expected shape (best-effort, ntn 文档没明说; 我们 graceful 接受任何 JSON):
        ``{user: {id, name, email}, workspace: {id, name}}``

    若 ntn 没安装 → NOT_INSTALLED;
    若 ntn 装了但未登录 → AUTH_EXPIRED;
    若 OAuth 成功且 token 有效 → ok=True + data。
    """
    return run_ntn("whoami", timeout_sec=10.0)


__all__ = [
    "NtnResult",
    "run_ntn",
    "ntn_whoami",
    "to_tool_response",
    "NOTION_ACTIONABLE_KINDS",
    "DEFAULT_TIMEOUT_SEC",
    "_classify",
    "_user_message_for",
    "_NTN_NAMESPACE_VARS",
]
