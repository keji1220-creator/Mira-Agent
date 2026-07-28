"""共享 helper for ``plugins.macos_pim.tools.*`` —
fg_tool reverse-RPC 调用 + 错误分类。

每个 tool 文件用 :func:`call_macos_pim` 反向调 mac-app 上的
``MacosPimToolDispatcher.invoke``, 不直接接触 EventKit (那是 mac-app 的工作)。
mac-app 返回的 result dict 走 :func:`to_tool_response` 翻译成 LLM 看到的
JSON string。

设计与 ``plugins.feishu._lark`` 平行 (LarkResult / run_lark /
to_tool_response):

==================  ===========================================
``plugins.feishu``    ``plugins.macos_pim``  (本模块)
==================  ===========================================
LarkResult            MacosPimResult
run_lark              call_macos_pim
to_tool_response      to_tool_response  (本文件)
_classify             _classify
==================  ===========================================

错误 kind taxonomy (跟 mac-app side 的 MacosPimToolDispatcher 返回 dict
里的 ``error_kind`` 字段对齐):

  - ``PERMISSION_DENIED`` — EventKit TCC 没授权 (actionable, surface 给用户)
  - ``NOT_FOUND`` — id 找不到 reminder / event
  - ``SAVE_FAILED`` — store.save 失败 (e.g. CloudKit sync 冲突)
  - ``REMOVE_FAILED`` — store.remove 失败
  - ``NO_LIST`` / ``NO_CALENDAR`` — 没可写 list/calendar (e.g. iCloud 未登)
  - ``DATE_ERROR`` — 日期 component 计算异常 (极罕见)
  - ``RPC_TIMEOUT`` — mac-app 没在 timeout 内回 (网络 / 进程挂)
  - ``RPC_UNAVAILABLE`` — mac-app 不在线 (daemon 跑 cron 时常见, 走 RETRY)
  - ``GENERIC`` — 其它
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


@dataclass
class MacosPimResult:
    """``call_macos_pim`` 的返回。跟 LarkResult 对齐, 减少 mental overhead。

    fields:
        ok: True iff mac-app side dispatch + 业务执行都成功。
        data: 成功时的 result payload (mac-app 端的 ``data`` 字段)。
        error_kind: 失败 kind, 取自 mac-app 返回的 ``error_kind`` (e.g.
            ``"PERMISSION_DENIED"``) 或 ``call_mac_json`` 报的 transport
            错误 (``"RPC_TIMEOUT"`` / ``"RPC_UNAVAILABLE"``)。
        error: 人类可读 message。
        raw: mac-app 返的原 dict, 调试用。
    """

    ok: bool
    data: Any = None
    error_kind: Optional[str] = None
    error: Optional[str] = None
    raw: Optional[Dict[str, Any]] = None


def call_macos_pim(
    method: str,
    args: Optional[Dict[str, Any]] = None,
    *,
    timeout: float = 30.0,
) -> MacosPimResult:
    """反向调用 mac-app 的 :class:`MacosPimToolDispatcher`。

    Args:
        method: mac-app side method 名, e.g. ``"macos_pim_reminders_list"``。
            必须在 ``MacosPimToolDispatcher.supportedMethods`` 里 — 否则
            mac-app 报 ``methodNotFound``。
        args: 传给 invoke 的 args dict。可选; 默认 {}。
        timeout: 等 mac-app 响应的秒数。默认 30s, 跟 ``MacAppReverseRPCToolBase``
            的默认对齐。

    Returns:
        :class:`MacosPimResult`。**永不 raise** — 转输错误 / 业务错误都
        翻译成 ``ok=False`` + ``error_kind``。

    实现细节:
        - 使用 ``plugins.focus_guardian.stdio_bridge.call_mac`` (返 dict),
          不是 ``call_mac_json`` (返 string), 这样我们能直接读 ``ok`` 字段
          决定 result.ok 取值。
        - stdio_bridge 在 mac-app 不在线时返 ``{"ok": False, "error":
            "fg_tool unavailable — mac-app not currently connected"}`` →
          我们 classify 成 ``RPC_UNAVAILABLE`` 让 cron skill 知道这种"等下
          一 tick 就好"的情况, 跟 ``PERMISSION_DENIED`` 这种"用户必须 act"
          的情况要区分对待。
    """
    if args is None:
        args = {}

    # Lazy import — avoid circulars during plugin discovery / early boot.
    try:
        from plugins.focus_guardian.stdio_bridge import call_mac  # type: ignore
    except Exception as exc:
        return MacosPimResult(
            ok=False,
            error_kind="RPC_UNAVAILABLE",
            error=f"stdio_bridge import failed: {exc}",
        )

    try:
        resp = call_mac(method, args, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return MacosPimResult(
            ok=False,
            error_kind="RPC_UNAVAILABLE",
            error=f"call_mac crashed: {type(exc).__name__}: {exc}",
        )

    if not isinstance(resp, dict):
        return MacosPimResult(
            ok=False,
            error_kind="GENERIC",
            error=f"unexpected non-dict response: {type(resp).__name__}",
            raw=None,
        )

    # call_mac wraps mac-app response:
    #   success → {"ok": True, "data": <mac-side result dict>}
    #   transport error → {"ok": False, "error": "<msg>"}
    # mac-side result dict 自身也带 ok/data/error_kind/error 字段 (我们在
    # MacosPimToolDispatcher 里这么设计的)。**两层 ok 都要看**:
    #   1. resp.ok == False → transport/timeout 问题 → RPC_* error_kind
    #   2. resp.ok == True 但 resp.data.ok == False → 业务错误 → 用 data
    #      自己的 error_kind
    if resp.get("ok") is not True:
        err_msg = str(resp.get("error", "")).strip()
        kind = _classify_transport_error(err_msg)
        return MacosPimResult(
            ok=False,
            error_kind=kind,
            error=err_msg or "unknown transport error",
            raw=resp,
        )

    payload = resp.get("data")
    # mac-side data 也是 dict (我们的 dispatcher invoke 总返 dict)
    if isinstance(payload, dict):
        inner_ok = payload.get("ok")
        if inner_ok is False:
            return MacosPimResult(
                ok=False,
                data=None,
                error_kind=str(payload.get("error_kind") or "GENERIC"),
                error=str(payload.get("error") or ""),
                raw=resp,
            )
        if inner_ok is True:
            return MacosPimResult(
                ok=True,
                data=payload.get("data"),
                raw=resp,
            )
        # 没 ok 字段 — 当作直接 data
        return MacosPimResult(ok=True, data=payload, raw=resp)
    return MacosPimResult(ok=True, data=payload, raw=resp)


def to_tool_response(result: MacosPimResult) -> str:
    """把 :class:`MacosPimResult` 序列化成 LLM tool handler 必须返的 JSON
    string。

    成功时 envelope shape:
        ``{"ok": true, "data": <data>}``

    失败时 envelope shape:
        ``{"ok": false, "error_kind": <kind>, "error": <msg>, "remediation": <suggestion>}``

    remediation 字段帮 LLM 决定下一步，例如 PERMISSION_DENIED 应引导用户到
    macOS 系统设置授权，RPC_UNAVAILABLE 应等待下一 cron tick 而不是立刻 retry。
    """
    if result.ok:
        return json.dumps(
            {"ok": True, "data": result.data},
            ensure_ascii=False,
        )
    payload = {
        "ok": False,
        "error_kind": result.error_kind,
        "error": result.error,
        "remediation": _remediation(result.error_kind),
    }
    if result.error_kind in {
        "PERMISSION_DENIED",
        "RPC_UNAVAILABLE",
        "RPC_TIMEOUT",
        "METHOD_UNREGISTERED",
        "READ_ONLY_MODE",
    }:
        payload["status"] = "ACTION_REQUIRED"
    return json.dumps(
        payload,
        ensure_ascii=False,
    )


# ----------------------------------------------------------------------------
# 内部 helpers
# ----------------------------------------------------------------------------


def _classify_transport_error(msg: str) -> str:
    """把 stdio_bridge 的 error 字符串 classify 到我们的 kind taxonomy。

    stdio_bridge 几个固定错误源:
      - ``fg_tool unavailable — mac-app not currently connected`` → RPC_UNAVAILABLE
      - ``fg_tool timeout after Xs (method)`` → RPC_TIMEOUT
      - ``no MacDispatcher installed`` → RPC_UNAVAILABLE
      - mac-app 返的 ``unknown fg_tool '<name>'`` (没注册 router) → METHOD_UNREGISTERED
        (常见于 mac-app 没启动 macos_pim emitter 时, 比如冷启动早期)
    """
    lc = (msg or "").lower()
    if "not currently connected" in lc or "no macdispatcher" in lc:
        return "RPC_UNAVAILABLE"
    if "timeout" in lc:
        return "RPC_TIMEOUT"
    if "unknown fg_tool" in lc:
        return "METHOD_UNREGISTERED"
    return "GENERIC"


def _remediation(kind: Optional[str]) -> str:
    """给 LLM (和最终通过 trace viewer 看到的人) 一个可执行的下一步建议。"""
    if kind == "PERMISSION_DENIED":
        return (
            "请在 系统设置 → 隐私与安全性 → 提醒事项 / 日历 里授权 Mira。"
        )
    if kind == "NOT_FOUND":
        return "id 不存在 — 先调 *_list 类工具确认对的 id 再 retry。"
    if kind == "SAVE_FAILED" or kind == "REMOVE_FAILED":
        return "EventKit 写操作失败, 可能 iCloud sync 冲突。等 30s 后 retry; 仍失败则告诉用户手动检查 Reminders/Calendar.app。"
    if kind == "NO_LIST":
        return "用户没创建任何 reminder list。让用户在 Reminders.app 里新建一个 list 后 retry。"
    if kind == "NO_CALENDAR":
        return "没可写的 calendar。让用户在 Calendar.app 里检查 iCloud 日历是否登入。"
    if kind == "RPC_UNAVAILABLE":
        return "mac-app 当前不在线。如果是 cron skill, 不要 retry — 等下一 tick mac-app 重连。如果是 user-facing chat, 提示用户打开 FocusGuardian。"
    if kind == "RPC_TIMEOUT":
        return "mac-app 30s 没响应 — 大概率 EventKit 在 lookup 大批量数据。args 缩 limit 后 retry。"
    if kind == "METHOD_UNREGISTERED":
        return "mac-app 启动了但 macos_pim dispatcher 还没注册 (冷启动竞态)。等 5s 后 retry。"
    if kind == "READ_ONLY_MODE":
        return (
            "Mac PIM is read-only in this beta. Use Calendar.app or Reminders.app "
            "for writes, then let Mira ingest the updated state."
        )
    return "检查 raw 字段定位原因。"


def read_only_write_blocked_result() -> MacosPimResult:
    return MacosPimResult(
        ok=False,
        error_kind="READ_ONLY_MODE",
        error=(
            "Mac PIM write tools are disabled in beta read-only mode; "
            "no Calendar or Reminders write was attempted."
        ),
    )
