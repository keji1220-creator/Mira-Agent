"""Connector-agnostic listener / driver 基座。

The shared framework lets macos_pim, mail, obsidian, tencent_meeting and
notion reuse the same listener behavior:

  - state persistence (per-driver JSON file under
    ``$FG_DATA_ROOT/runtime/<connector_name>/<driver.id>.state.json``)
  - dedup LRU (configurable key + size)
  - error classification (基于 ``ConnectorResult`` 抽象, 任何 CLI / SDK
    wrapper 只要返回带 ``.error_kind`` / ``.error`` 的对象都能复用)
  - service_notice surfacing (once per kind per run; actionable 错误升级
    到用户)
  - exponential backoff on transient errors
  - dispatcher injection (rule engine bridge)
  - 长跑 subprocess pusher (lark-cli ``+watch`` / ``event consume`` 这类
    streaming 模式)

Driver 子类的职责仅剩:
  - ``poll_once()`` → ``List[Event]``  (for :class:`PollDriver`), OR
  - ``build_cmd()`` + ``parse_line(line)``  (for :class:`EventPusher`)

与飞书 connector 实现的对应关系:

==========================================  ==========================================
飞书 (``plugins/feishu/host/base.py``) 通用版 (本文件)
==========================================  ==========================================
``Driver``                                   :class:`Driver` (一致)
``PollDriver``                               :class:`PollDriver` (一致)
``EventPusher``                              :class:`EventPusher` (一致)
``Event``                                    :class:`Event` (一致)
``FeishuListenerHost``                       :class:`BaseListenerHost`
``LarkResult.error_kind``                    :class:`ConnectorResult` 鸭子接口
hardcoded ``"feishu"`` source                ``BaseListenerHost.connector_name`` 类属性
``feishu/<id>.state.json``                   ``<connector_name>/<id>.state.json``
``_clean_env_for_lark_cli``                  :func:`connectors._base._subprocess_env.clean_subprocess_env`
``_user_message_for(kind, raw)``             :meth:`Driver._user_message_for` (可覆盖)
==========================================  ==========================================

**back-compat 边界**: 本文件**不**触碰 ``plugins/feishu/host/base.py``。
飞书继续使用独立 host 实现。两份平行存在期间, 修飞书路径要修飞书那一份。
"""
from __future__ import annotations

import abc
import asyncio
import json
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    ClassVar,
    Deque,
    Dict,
    Iterable,
    List,
    Optional,
    Protocol,
    Set,
    Tuple,
)

from ._subprocess_env import clean_subprocess_env

logger = logging.getLogger("connectors.base")


# =============================================================================
# Event — driver 产出, host 派发给 router 的 envelope payload
# =============================================================================

@dataclass
class Event:
    """一条 connector observe 到的事件, 即将被派发到 source-agnostic 的
    trigger router。

    Driver 产出 ``Event`` 实例; base class 把它包成 router envelope shape
    ``{source, rule_id, event_type, fired_at_ms, payload}`` 然后调用
    dispatcher。Driver 不需要关心 rule matching — 那是 router 的事。
    """

    # 用来 dedup 的唯一 id。message_id / event_id / record_id 视 domain 而定。
    # Driver 必须**一致地**设置这个字段, 否则跨 poll cycle 的去重会失败。
    id: str

    # router 规则匹配用的 logical event type。例如 ``"im_mention"``,
    # ``"mail.new"``, ``"calendar.event_starting"``。规则 ``when.event`` 拿
    # 这个值匹配。
    event_type: str

    # 自由 payload dict; router 把它暴露给规则 prompt 模板做 ``{{var}}``
    # 替换。约定: 包含所有可能用于规则匹配 OR prompt 渲染的字段。
    payload: Dict[str, Any] = field(default_factory=dict)

    # 可选: 事件发生时间 (ms epoch)。为 None 时 dispatch 用
    # ``int(time.time() * 1000)``。
    fired_at_ms: Optional[int] = None


# =============================================================================
# ConnectorResult — CLI/SDK 返回值的鸭子接口
# =============================================================================

class ConnectorResult(Protocol):
    """任何 connector 自己的 CLI / SDK wrapper (lark-cli, notion-client,
    obsidian-api, mac PIM bridge, ...) 返回的结果对象只要满足这个鸭子接口,
    就可以喂给 :meth:`Driver._classify_error` 走通用的 service_notice
    surfacing 流程。

    具体的 dataclass 可以是 ``LarkResult`` (飞书已有) /  ``NotionResult``
    / ``ObsidianResult`` 等; 它们只需要暴露下面两个属性。
    """

    ok: bool
    error_kind: Optional[str]
    error: Optional[str]


# =============================================================================
# Callback 类型别名
# =============================================================================

ServiceNoticeCallback = Callable[[str, str], None]
"""(severity, message) — 每个 kind 每个 run 触发一次; mac-app 收到后 surface
为 UN banner。"""

DispatcherCallback = Callable[..., Awaitable[Any]]
"""异步 dispatcher 签名: ``await dispatcher(envelope, notify=...)`` 返回一个
shape 类似 TriggerResult 的对象 (host 会读 ``.decision`` / ``.rule_id``)。
生产调用方**必须**注入一个真实的 dispatcher (典型: bridge 到
``triggers.engine.handle_event``); 没注入时 :func:`_default_dispatcher`
抛 :class:`NotImplementedError` 以让 misconfiguration 早暴露。"""

NotifyCallback = Callable[[Any], None]
"""(TriggerResult) — 当 ``surface_type=user_notify`` 产出非静默响应时触发。
调用方把它路由到 mac-app (e.g. ``fgTriggerFired`` 事件)。"""


# =============================================================================
# Driver — 通用接口 (PollDriver / EventPusher 都继承它)
# =============================================================================

class Driver(abc.ABC):
    """每个 driver 都实现的通用接口。

    子类一般继承 :class:`PollDriver` 或 :class:`EventPusher` — 不是直接继承
    本类 — 这样能免费拿到 framework 的 state / dedup / dispatch machinery。

    类属性:
      :attr:`connector_name`: driver 所属 connector 的 source 名 (会写到
        envelope 的 ``"source"`` 字段, 也会成为 state file 的子目录名)。
        子类**或** :class:`BaseListenerHost` 子类必须覆盖, 否则会 fallback
        到 ``"unknown"``。host 会在 setup 时把 host 的 ``connector_name``
        覆盖到 driver 上 (允许同一个 driver 类被两个不同 host 共用 — 罕见
        但合法)。
    """

    #: driver 所属 connector 名。子类一般直接覆盖类属性, 例如
    #: ``connector_name = "notion"``。
    connector_name: ClassVar[str] = "unknown"

    #: 唯一 driver id。会成为 state 文件名 + dedup key。必须 filesystem-safe;
    #: 约定 ``<domain>.<mode>`` 形如 ``"mail.poll"`` / ``"obsidian.watch"``。
    id: str = ""

    #: 该 driver 可发出的 logical event type 列表。
    event_types: List[str] = []

    async def setup(
        self,
        *,
        data_root: Path,
        service_notice_cb: Optional[ServiceNoticeCallback],
        notify_cb: Optional[NotifyCallback],
        dispatcher: Optional[DispatcherCallback],
        connector_name: Optional[str] = None,
    ) -> None:
        """host 在 ``run()`` 前调用一次。stash callback + 初始化 driver-local
        state。子类如果覆盖 setup 必须调 ``super().setup`` 否则 framework
        machinery 没 wired 起来。

        ``connector_name`` 由 host 注入, 优先级高于类属性。
        """
        if connector_name:
            # 实例级覆盖, 不动类属性 (允许同一个 Driver 类被多个 host 复用)。
            self.connector_name = connector_name
        self._data_root = data_root
        self._service_notice_cb = service_notice_cb
        self._notify_cb = notify_cb
        # 生产调用方必须注入真 dispatcher (见 DispatcherCallback docstring)。
        # fallback 在 _default_dispatcher 里 raise, 让 misconfiguration 早爆。
        self._dispatcher = dispatcher or _default_dispatcher
        self._stopping = asyncio.Event()
        self._notified_kinds: Set[str] = set()
        self._state_path = (
            data_root / "runtime" / self.connector_name / f"{self.id}.state.json"
        )
        self._seen_ids: Deque[str] = deque(maxlen=self._dedup_capacity())
        self._load_state()

    @abc.abstractmethod
    async def run(self) -> None:
        """主 driver 循环。跑到 ``stop()`` 被调或不可恢复错误为止。实现要:

          - 在 cycle 之间用 ``self._wait_for_stop_or(timeout)`` 等待, 这样
            ``stop()`` 能干净退出
          - catch 自己的 per-cycle 异常, log 后继续
        """

    async def stop(self) -> None:
        """通知 run loop drain + 退出。host 在 adapter disconnect 时调;
        多次调用安全。
        """
        self._stopping.set()

    async def on_rules_changed(self, rules: List[Any]) -> None:
        """重新读 trigger 规则。可选 override; 默认 no-op。host 在收到
        SIGHUP-like 信号或显式 reload API 时触发。driver 若按规则内容
        过滤 poll/watch 范围, 在这里反应。
        """
        _ = rules  # 默认 no-op

    # ---- framework-provided utilities (子类不要 override) ----------------

    def _dedup_capacity(self) -> int:
        """per-driver seen-id LRU 上限。子类可覆盖。"""
        return 500

    def _subprocess_extra_namespace_vars(self) -> Iterable[str]:
        """子类可覆盖, 返回要在 ``clean_subprocess_env`` 里额外 strip 的 key
        列表。e.g. notion driver 可以返回 ``("NOTION_CLIENT_SECRET",)``。
        默认空。
        """
        return ()

    def _subprocess_env(self) -> Dict[str, str]:
        """driver 派生的清洗后 env, 适合传给 ``asyncio.create_subprocess_exec``。
        会自动叠加 ``SUBPROCESS_NAMESPACE_VARS`` + 子类的 extra。
        """
        return clean_subprocess_env(self._subprocess_extra_namespace_vars())

    async def _dispatch_event(self, event: Event, rules: List[Any]) -> None:
        """构造 router envelope + 对每条 ``when.event`` 匹配 ``event.event_type``
        的规则触发 dispatcher。

        子类一般不直接调; framework 的 per-mode loop (``_poll_loop`` /
        ``_pusher_loop``) 会处理。
        """
        if not self._dispatcher:
            return
        fired_at_ms = event.fired_at_ms or int(time.time() * 1000)
        for rule in rules:
            when = getattr(rule, "when", {}) or {}
            if when.get("event") != event.event_type:
                continue
            envelope = {
                "source": self.connector_name,
                "rule_id": rule.id,
                "event_type": event.event_type,
                "fired_at_ms": fired_at_ms,
                "payload": event.payload,
            }
            try:
                result = await self._dispatcher(envelope, notify=self._notify_cb)
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "connector=%s driver=%s: dispatch crashed rule=%s id=%s: %s",
                    self.connector_name, self.id, rule.id, event.id, exc,
                )
                continue
            logger.info(
                "connector=%s driver=%s rule=%s id=%s -> %s",
                self.connector_name, self.id, rule.id, event.id,
                getattr(result, "decision", "unknown"),
            )

    def _classify_error(self, result: ConnectorResult) -> None:
        """把 actionable 的 CLI/SDK 错误每 kind 每 run 通过 service_notice_cb
        surface 一次。其他错误 → log + continue。

        哪些 kind 算 actionable 由 :meth:`_actionable_error_kinds` 决定;
        默认覆盖 ``AUTH_EXPIRED`` / ``SCOPE_MISSING`` / ``NOT_INSTALLED``,
        子类可加 ``QUOTA_EXCEEDED`` / ``OAUTH_NEEDS_REFRESH`` 等。
        """
        kind = (result.error_kind or "GENERIC").upper()
        raw = (result.error or "").strip()[:300]
        logger.warning(
            "connector=%s driver=%s cli err kind=%s msg=%s",
            self.connector_name, self.id, kind, raw,
        )
        if kind not in self._actionable_error_kinds() or kind in self._notified_kinds:
            return
        self._notified_kinds.add(kind)
        if self._service_notice_cb is None:
            return
        try:
            self._service_notice_cb("warning", self._user_message_for(kind, raw))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "connector=%s driver=%s service_notice_cb crashed: %s",
                self.connector_name, self.id, exc,
            )

    def _actionable_error_kinds(self) -> Tuple[str, ...]:
        """哪些 error_kind 触发 service_notice。子类可覆盖加自己的 connector
        特定 kind (e.g. Google 的 ``OAUTH_NEEDS_REFRESH``)。
        """
        return ("AUTH_EXPIRED", "SCOPE_MISSING", "NOT_INSTALLED")

    def _user_message_for(self, kind: str, raw: str) -> str:
        """生成给用户看的 service_notice 文案。子类**强烈建议**覆盖, 提供
        connector 特定的 remediation 命令 (例如飞书是 ``lark-cli auth
        login``, notion 是 ``重新生成 integration token``)。

        默认实现给一个通用文案, 至少不会误导用户。
        """
        if kind == "AUTH_EXPIRED":
            return (
                f"{self.connector_name} authentication expired. "
                "Re-authenticate via the connector's setup script and "
                "restart Focus Guardian."
            )
        if kind == "SCOPE_MISSING":
            return (
                f"{self.connector_name} connector is missing required scopes. "
                "Re-run setup with the additional scope and restart Focus "
                "Guardian."
            )
        if kind == "NOT_INSTALLED":
            return (
                f"{self.connector_name} CLI/SDK is not installed. "
                "Run the connector's install script and restart Focus Guardian."
            )
        return f"{self.connector_name} driver error ({kind}): {raw}"

    async def _wait_for_stop_or(self, timeout_sec: float) -> bool:
        """睡最多 ``timeout_sec`` OR 在 ``stop()`` 被调时提前返回。返回
        True 表示 stop 被触发 (调用方应 break 主循环)。
        """
        if self._stopping.is_set():
            return True
        try:
            await asyncio.wait_for(self._stopping.wait(), timeout=timeout_sec)
            return True
        except asyncio.TimeoutError:
            return False

    # ---- state persistence (private; framework 拥有这个文件) -------------

    def _load_state(self) -> None:
        # 不管 success 或失败都要初始化 _extra_state, 这样冷启动 (state
        # 文件不存在) 或解析失败的路径上, 子类的 ``poll_once`` 在第一个
        # cycle 读 ``self._extra_state`` 时不会 AttributeError。
        self._extra_state: Dict[str, Any] = {}
        path = self._state_path
        if not path.exists():
            return
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "connector=%s driver=%s: state load failed (%s); starting fresh",
                self.connector_name, self.id, exc,
            )
            return
        seen = doc.get("seen_ids") or []
        if isinstance(seen, list):
            self._seen_ids.clear()
            for sid in seen[-self._dedup_capacity():]:
                if isinstance(sid, str):
                    self._seen_ids.append(sid)
        extra = doc.get("extra")
        if isinstance(extra, dict):
            self._extra_state = extra

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            doc: Dict[str, Any] = {
                "driver_id": self.id,
                "connector": self.connector_name,
                "seen_ids": list(self._seen_ids),
                "extra": getattr(self, "_extra_state", {}),
                "saved_at_ms": int(time.time() * 1000),
            }
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._state_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "connector=%s driver=%s: state save failed: %s",
                self.connector_name, self.id, exc,
            )

    # ---- rule load (default impl: 从统一 rule store 按 source 过滤) -----

    def _load_rules_for_source(self) -> List[Any]:
        """加载本 connector 当前启用的规则。默认实现读统一 rule
        store, 按 ``self.connector_name`` 过滤。

        测试可以覆盖此方法注入 mock rules。
        """
        try:
            from triggers.engine.rule_store import load_rules
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "connector=%s driver=%s: rule_store unavailable: %s",
                self.connector_name, self.id, exc,
            )
            return []
        try:
            return [r for r in load_rules() if r.source == self.connector_name]
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "connector=%s driver=%s: load_rules crashed: %s",
                self.connector_name, self.id, exc,
            )
            return []


# =============================================================================
# PollDriver — 周期 poll
# =============================================================================

class PollDriver(Driver):
    """周期 poll driver。子类实现 :meth:`poll_once` 返回 ``List[Event]``;
    base class 处理 loop / dedup / state / 错误分类 / dispatch。

    子类示例::

        class MailPollDriver(PollDriver):
            connector_name = "mail"
            id = "mail.inbox.poll"
            event_types = ["mail.new"]
            poll_interval_sec = 60.0

            async def poll_once(self) -> List[Event]:
                # 调 CLI / SDK, 解析, 返回 list of Event
                ...
    """

    #: 默认 poll 间隔。子类可覆盖。
    poll_interval_sec: float = 60.0

    #: 每 cycle 之间的窗口 overlap (秒), 用来兜底上轮边界上被延迟的消息。
    overlap_sec: int = 60

    #: poll_once 持续报错时的退避上限。
    backoff_cap_sec: float = 300.0

    async def run(self) -> None:
        backoff = 1.0
        while not self._stopping.is_set():
            t0 = time.monotonic()
            try:
                rules = self._load_rules_for_source()
                events = await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "connector=%s driver=%s: poll_once crashed: %s",
                    self.connector_name, self.id, exc,
                )
                if await self._wait_for_stop_or(backoff):
                    break
                backoff = min(backoff * 2.0, self.backoff_cap_sec)
                continue
            backoff = 1.0

            for event in events:
                if not event.id or event.id in self._seen_ids:
                    continue
                self._seen_ids.append(event.id)
                await self._dispatch_event(event, rules)

            self._save_state()
            elapsed = time.monotonic() - t0
            remaining = max(0.0, self.poll_interval_sec - elapsed)
            if remaining <= 0:
                await asyncio.sleep(0)
                continue
            if await self._wait_for_stop_or(remaining):
                break
        logger.info(
            "connector=%s driver=%s: poll loop exited",
            self.connector_name, self.id,
        )

    @abc.abstractmethod
    async def poll_once(self) -> List[Event]:
        """driver-specific: 调 CLI/SDK, 返回新事件。

        **不需要** 处理 dedup (framework 自己 dedupe)。**应该**通过
        ``self._classify_error(result)`` 上报 actionable 错误, 让用户能看到。
        """


# =============================================================================
# EventPusher — 长跑 subprocess (streaming)
# =============================================================================

class EventPusher(Driver):
    """长跑 subprocess driver。用于会 stdout 流式发 NDJSON / SSE 的 CLI
    (lark-cli ``+watch``, ``event consume`` 等)。base class 处理 spawn /
    read / 失败重启; 子类只要声明 cmd + 解析一行。

    子类示例::

        class MailWatchPusher(EventPusher):
            connector_name = "mail"
            id = "mail.watch"
            event_types = ["mail.new"]

            def build_cmd(self) -> List[str]:
                return ["mail-cli", "watch", "--format", "json"]

            def parse_line(self, line: str) -> Optional[Event]:
                obj = json.loads(line)
                return Event(
                    id=obj["message_id"],
                    event_type="mail.new",
                    payload=obj,
                )
    """

    #: 子进程持续非零退出时的退避上限。
    backoff_cap_sec: float = 300.0

    #: 子进程 stdout 单行读超时 (秒)。None = 不超时 (一直等下一条事件)。
    #: 上游有 keepalive 帧时设正值, 用来探测 hung pipe。
    read_timeout_sec: Optional[float] = None

    @abc.abstractmethod
    def build_cmd(self) -> List[str]:
        """返回要 spawn 的 argv。argv[0] 是 CLI 可执行名。"""

    @abc.abstractmethod
    def parse_line(self, line: str) -> Optional[Event]:
        """把一行 stdout 翻译为 Event (返回 None 跳过)。"""

    async def run(self) -> None:
        backoff = 1.0
        while not self._stopping.is_set():
            try:
                exit_code = await self._spawn_and_drain()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "connector=%s driver=%s: pusher loop crashed: %s",
                    self.connector_name, self.id, exc,
                )
                exit_code = -1
            if self._stopping.is_set():
                break
            logger.warning(
                "connector=%s driver=%s: subprocess exited code=%s; backoff %.0fs",
                self.connector_name, self.id, exit_code, backoff,
            )
            if await self._wait_for_stop_or(backoff):
                break
            backoff = min(backoff * 2.0, self.backoff_cap_sec)
        logger.info(
            "connector=%s driver=%s: pusher loop exited",
            self.connector_name, self.id,
        )

    async def _spawn_and_drain(self) -> int:
        cmd = self.build_cmd()
        if not cmd:
            logger.error(
                "connector=%s driver=%s: build_cmd returned empty",
                self.connector_name, self.id,
            )
            return -1
        # 把 daemon 自己依赖的 namespace 变量从交给子进程的 env 副本里剔除。
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._subprocess_env(),
        )
        assert proc.stdout is not None
        logger.info(
            "connector=%s driver=%s: spawned subprocess pid=%s cmd=%s",
            self.connector_name, self.id, proc.pid, " ".join(cmd),
        )
        try:
            while not self._stopping.is_set():
                try:
                    if self.read_timeout_sec is not None:
                        raw = await asyncio.wait_for(
                            proc.stdout.readline(), timeout=self.read_timeout_sec,
                        )
                    else:
                        raw = await proc.stdout.readline()
                except asyncio.TimeoutError:
                    logger.warning(
                        "connector=%s driver=%s: subprocess read timeout (%.0fs); restarting",
                        self.connector_name, self.id, self.read_timeout_sec,
                    )
                    break
                if not raw:
                    break  # EOF — subprocess 退出
                try:
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "connector=%s driver=%s: bad utf8: %s",
                        self.connector_name, self.id, exc,
                    )
                    continue
                if not line:
                    continue
                try:
                    event = self.parse_line(line)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "connector=%s driver=%s: parse_line crashed line=%r: %s",
                        self.connector_name, self.id, line[:200], exc,
                    )
                    continue
                if event is None:
                    continue
                if not event.id or event.id in self._seen_ids:
                    continue
                self._seen_ids.append(event.id)
                rules = self._load_rules_for_source()
                await self._dispatch_event(event, rules)
                self._save_state()
        finally:
            if proc.returncode is None:
                try:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=3.0)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
                except ProcessLookupError:
                    pass
        return proc.returncode if proc.returncode is not None else -1


# =============================================================================
# BaseListenerHost — 多 driver 任务 supervisor
# =============================================================================

class BaseListenerHost:
    """拥有多个 :class:`Driver` 实例生命周期的 host。

    用法 (典型, 由具体 connector 子类化):

      1. ``connect()`` 时实例化, 传 callback
      2. ``register(driver)`` 注册所有 driver
      3. ``await host.start()`` — fan out 一 task/driver
      4. 后续可 ``await host.reload_rules()``
      5. ``disconnect()`` 时 ``await host.stop()``

    host 本身是 lifecycle-light: 注册一次性; ``start()`` 起 task; ``stop()``
    drain。

    子类约定:
      - 覆盖 :attr:`connector_name` 类属性 (e.g. ``"notion"`` / ``"mail"``);
        host 会把它注入到每个 driver 的 setup 里
      - 一般不需要覆盖任何 method; 不够通用时可以覆盖 :meth:`_reload_rules_filter`
        把 reload 的 rule 子集换成自己的来源

    Idempotency:
      - 同 id 的 driver 重复 register → 覆盖前一个 (有用于测试)
      - ``start()`` 已 started 时 no-op
      - ``stop()`` 未 started 时 no-op; 多次调用安全
    """

    #: 子类必须覆盖。决定 driver 的 ``source`` envelope 字段 + state 路径
    #: 子目录名 + ``_load_rules_for_source`` 的过滤条件。
    connector_name: ClassVar[str] = "unknown"

    def __init__(
        self,
        *,
        notify_cb: Optional[NotifyCallback] = None,
        service_notice_cb: Optional[ServiceNoticeCallback] = None,
        dispatcher: Optional[DispatcherCallback] = None,
        data_root: Optional[Path] = None,
        connector_name: Optional[str] = None,
    ) -> None:
        env_root = os.environ.get("FG_DATA_ROOT")
        if data_root is not None:
            self._data_root = Path(data_root).expanduser()
        elif env_root:
            self._data_root = Path(env_root).expanduser()
        else:
            self._data_root = Path.home() / ".focusguardian"

        if connector_name:
            self.connector_name = connector_name

        self._notify_cb = notify_cb
        self._service_notice_cb = service_notice_cb
        self._dispatcher = dispatcher

        self._drivers: Dict[str, Driver] = {}
        self._tasks: Dict[str, asyncio.Task] = {}
        self._started = False

        self._logger = logging.getLogger(f"connectors.{self.connector_name}.host")

    # ---- registration ----------------------------------------------------

    def register(self, driver: Driver) -> None:
        """注册一个 driver。按 ``driver.id`` 幂等 — 二次注册覆盖前者
        (测试有用)。

        必须在 :meth:`start` 之前调; start 之后 register 是 no-op (打 warning),
        因为新 driver 不会被 spawn。
        """
        if not driver.id:
            raise ValueError("Driver.id must be a non-empty string")
        if self._started:
            self._logger.warning(
                "%s host: register(%s) after start — no-op",
                self.connector_name, driver.id,
            )
            return
        if driver.id in self._drivers:
            self._logger.info(
                "%s host: re-registering driver %s (replacing prior)",
                self.connector_name, driver.id,
            )
        self._drivers[driver.id] = driver

    def drivers(self) -> List[Driver]:
        """已注册 driver 快照; 保留注册顺序。"""
        return list(self._drivers.values())

    # ---- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        """每个已注册 driver fan 一个 asyncio.Task。幂等。"""
        if self._started:
            return
        self._started = True
        if not self._drivers:
            self._logger.info(
                "%s host: no drivers registered — start is a no-op",
                self.connector_name,
            )
            return
        for did, driver in self._drivers.items():
            try:
                await driver.setup(
                    data_root=self._data_root,
                    service_notice_cb=self._service_notice_cb,
                    notify_cb=self._notify_cb,
                    dispatcher=self._dispatcher,
                    connector_name=self.connector_name,
                )
            except Exception as exc:  # noqa: BLE001
                self._logger.exception(
                    "%s host: driver %s setup crashed; skipping: %s",
                    self.connector_name, did, exc,
                )
                continue
            task = asyncio.create_task(
                self._driver_supervisor(driver),
                name=f"{self.connector_name}-driver-{did}",
            )
            self._tasks[did] = task
        self._logger.info(
            "%s host: started %d driver(s): %s",
            self.connector_name, len(self._tasks), sorted(self._tasks.keys()),
        )

    async def stop(self, *, timeout_sec: float = 5.0) -> None:
        """干净 drain 所有 driver。每个 driver 的 stop event 被 set; 超时
        没退出的 task 被 cancel, 这样 adapter.disconnect 不会 hang。
        """
        if not self._started:
            return
        for driver in self._drivers.values():
            try:
                await driver.stop()
            except Exception as exc:  # noqa: BLE001
                self._logger.warning(
                    "%s host: driver %s stop() crashed: %s",
                    self.connector_name, driver.id, exc,
                )
        if self._tasks:
            done, pending = await asyncio.wait(
                self._tasks.values(),
                timeout=timeout_sec,
                return_when=asyncio.ALL_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                self._logger.warning(
                    "%s host: %d driver task(s) didn't drain in %.0fs; cancelled",
                    self.connector_name, len(pending), timeout_sec,
                )
                try:
                    await asyncio.wait(pending, timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass
        self._tasks.clear()
        self._started = False
        self._logger.info("%s host: stopped", self.connector_name)

    async def reload_rules(self) -> None:
        """通知每个 driver 规则可能变了。缓存了过滤后规则的 driver 自己
        重读。host 默认从统一的 ``triggers.engine.rule_store`` 拉,
        按 ``self.connector_name`` 过滤。
        """
        try:
            from triggers.engine.rule_store import load_rules
            rules = [r for r in load_rules() if r.source == self.connector_name]
        except Exception as exc:  # noqa: BLE001
            self._logger.warning(
                "%s host: reload_rules — load failed: %s",
                self.connector_name, exc,
            )
            rules = []
        for driver in self._drivers.values():
            try:
                await driver.on_rules_changed(rules)
            except Exception as exc:  # noqa: BLE001
                self._logger.warning(
                    "%s host: driver %s on_rules_changed crashed: %s",
                    self.connector_name, driver.id, exc,
                )

    # ---- supervisor (per-driver isolation) -------------------------------

    async def _driver_supervisor(self, driver: Driver) -> None:
        """包一个 driver 的 ``run()`` 使其 crash 不会拖垮 host。logs +
        swallow; driver 此后离线直到下次 adapter.connect。
        """
        try:
            await driver.run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._logger.exception(
                "%s host: driver %s.run() crashed permanently: %s",
                self.connector_name, driver.id, exc,
            )


# =============================================================================
# Default dispatcher trap
# =============================================================================

async def _default_dispatcher(envelope: Dict[str, Any], *, notify=None) -> Any:
    """没注入 dispatcher 的兜底。生产路径**必须**注入真 dispatcher
    (bridge 到 :func:`triggers.engine.handle_event`); 见到这个异常说明
    调用方构造 host 时漏传 ``dispatcher=...``。

    The base intentionally fails loudly instead of silently routing to a
    missing dispatcher.
    """
    raise NotImplementedError(
        "connector base: _default_dispatcher invoked. Every "
        "BaseListenerHost subclass MUST be constructed with an explicit "
        "`dispatcher=...` (bridge to triggers.engine.handle_event). "
        "Failing loud rather than silently routing nowhere."
    )


__all__ = [
    "Driver",
    "PollDriver",
    "EventPusher",
    "Event",
    "BaseListenerHost",
    "ConnectorResult",
    "ServiceNoticeCallback",
    "NotifyCallback",
    "DispatcherCallback",
]
