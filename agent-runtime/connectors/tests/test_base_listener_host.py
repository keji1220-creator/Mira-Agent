"""``connectors._base.base_listener_host`` 单元测试。

通用基座本身的契约测试。镜像飞书
``plugins/feishu/host/tests/test_host.py`` 的覆盖, 但用通用 fake driver +
内存 dispatcher 验证 connector-agnostic 行为。

覆盖维度:
  - BaseListenerHost: register + start + stop 生命周期, 幂等, 并发 driver
    crash 隔离, no-driver 安全
  - PollDriver: dedup 跨 cycle, state 跨 run 持久化, 默认 dispatcher 抛错
  - EventPusher: subprocess env 经过 clean_subprocess_env (smoke)
  - 错误分类: actionable kind 每 run 触发 service_notice 一次, 其他不触发
  - subprocess env: driver 的 ``_subprocess_extra_namespace_vars`` 被叠加
  - state 冷启动 / 损坏文件: 初始化 ``_extra_state`` 为 {} (regression guard)
"""
from __future__ import annotations

import asyncio
import json
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from connectors._base import (
    BaseListenerHost,
    Driver,
    Event,
    EventPusher,
    PollDriver,
    SUBPROCESS_NAMESPACE_VARS,
)
from connectors._base.base_listener_host import _default_dispatcher


# ===========================================================================
# Fakes
# ===========================================================================

@dataclass
class _FakeResult:
    """实现 ConnectorResult 鸭子接口。"""
    ok: bool = False
    error_kind: Optional[str] = None
    error: Optional[str] = None


class _FakeHost(BaseListenerHost):
    connector_name = "fake_connector"


class _FakePollDriver(PollDriver):
    """每 cycle 从 batches 弹出一个 list 派发, 直到空; 之后 stop。"""

    connector_name = "fake_connector"
    id = "fake.poll"
    event_types = ["fake.evt"]
    poll_interval_sec = 0.05

    def __init__(self, batches: List[List[Event]], *, stop_after_n: int = 1):
        super().__init__()
        self._batches = batches
        self._cycles_remaining = stop_after_n
        self.dispatched: List[Event] = []

    async def poll_once(self) -> List[Event]:
        if not self._batches:
            await self.stop()
            return []
        events = self._batches.pop(0)
        self._cycles_remaining -= 1
        if self._cycles_remaining <= 0:
            # 让本轮 events 派发完再 stop
            asyncio.get_event_loop().call_later(
                self.poll_interval_sec * 2,
                lambda: asyncio.create_task(self.stop()),
            )
        return events

    def _load_rules_for_source(self) -> List[Any]:
        # 注入一条 synthetic rule 匹配 fake.evt
        class _R:
            id = "fake_rule"
            source = "fake_connector"
            enabled = True
            when = {"event": "fake.evt"}
            surface_type = "memory_only"
            prompt = ""
            cooldown_seconds = 0

        return [_R()]


class _CapturingDispatcher:
    """逐次记录 envelope 的 dispatcher; 配合 host 的 ``dispatcher=`` 参数用。"""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def __call__(
        self, envelope: Dict[str, Any], *, notify=None,
    ) -> Any:
        self.calls.append(envelope)
        return type("R", (), {"decision": "fired"})()


# ===========================================================================
# 1. Host: register / start / stop
# ===========================================================================

@pytest.mark.asyncio
async def test_host_register_starts_one_task_per_driver(tmp_path: Path) -> None:
    cd = _CapturingDispatcher()
    host = _FakeHost(data_root=tmp_path, dispatcher=cd)
    d1 = _FakePollDriver(batches=[[]])
    d2 = _FakePollDriver(batches=[[]])
    d2.id = "fake.poll.2"
    host.register(d1)
    host.register(d2)
    assert {d.id for d in host.drivers()} == {"fake.poll", "fake.poll.2"}

    await host.start()
    assert host._started is True
    assert len(host._tasks) == 2

    await host.stop()
    assert host._started is False
    assert not host._tasks


@pytest.mark.asyncio
async def test_host_register_idempotent_overwrites_prior(tmp_path: Path) -> None:
    """同 id 二次 register 覆盖前者 — 测试场景常用。"""
    host = _FakeHost(data_root=tmp_path, dispatcher=_CapturingDispatcher())
    d1 = _FakePollDriver(batches=[[]])
    d2 = _FakePollDriver(batches=[[]])
    # 同 id
    host.register(d1)
    host.register(d2)
    assert host.drivers() == [d2]  # 覆盖, 不重复


@pytest.mark.asyncio
async def test_host_register_after_start_is_noop(tmp_path: Path) -> None:
    host = _FakeHost(data_root=tmp_path, dispatcher=_CapturingDispatcher())
    host.register(_FakePollDriver(batches=[[]]))
    await host.start()
    late = _FakePollDriver(batches=[[]])
    late.id = "late.driver"
    host.register(late)
    assert "late.driver" not in host._tasks
    await host.stop()


@pytest.mark.asyncio
async def test_host_no_drivers_start_is_safe(tmp_path: Path) -> None:
    host = _FakeHost(data_root=tmp_path)
    await host.start()
    assert not host._tasks
    await host.stop()


@pytest.mark.asyncio
async def test_host_one_driver_crash_does_not_kill_others(tmp_path: Path) -> None:
    class _CrashingDriver(Driver):
        connector_name = "fake_connector"
        id = "crashing"
        event_types = []

        async def run(self) -> None:
            raise RuntimeError("boom")

    cd = _CapturingDispatcher()
    healthy = _FakePollDriver(batches=[[]])
    host = _FakeHost(data_root=tmp_path, dispatcher=cd)
    host.register(_CrashingDriver())
    host.register(healthy)
    await host.start()
    await asyncio.sleep(0.1)
    # 一个 driver 的异常应被隔离；host 仍可干净 stop。
    await host.stop()


@pytest.mark.asyncio
async def test_host_register_empty_id_raises(tmp_path: Path) -> None:
    host = _FakeHost(data_root=tmp_path)
    bad = _FakePollDriver(batches=[[]])
    bad.id = ""
    with pytest.raises(ValueError):
        host.register(bad)


# ===========================================================================
# 2. PollDriver: dedup + state 持久化 + dispatch
# ===========================================================================

@pytest.mark.asyncio
async def test_poll_driver_dispatches_unique_events_dedupes_repeats(
    tmp_path: Path,
) -> None:
    cd = _CapturingDispatcher()
    e1 = Event(id="m_1", event_type="fake.evt", payload={"x": 1})
    e2 = Event(id="m_2", event_type="fake.evt", payload={"x": 2})
    e1_again = Event(id="m_1", event_type="fake.evt", payload={"x": "dup"})

    driver = _FakePollDriver(batches=[[e1, e2], [e1_again]], stop_after_n=2)
    host = _FakeHost(data_root=tmp_path, dispatcher=cd)
    host.register(driver)
    await host.start()
    await asyncio.sleep(0.25)
    await host.stop()

    ids = sorted(c["payload"].get("x") for c in cd.calls)
    assert ids == [1, 2]


@pytest.mark.asyncio
async def test_poll_driver_state_persists_across_runs(tmp_path: Path) -> None:
    cd1 = _CapturingDispatcher()
    d1 = _FakePollDriver(
        batches=[[Event(id="m_1", event_type="fake.evt")]], stop_after_n=1,
    )
    h1 = _FakeHost(data_root=tmp_path, dispatcher=cd1)
    h1.register(d1)
    await h1.start()
    await asyncio.sleep(0.15)
    await h1.stop()
    assert len(cd1.calls) == 1

    # 第二个 run 用新 driver 实例 — 但 state 文件已落, 相同 id 应被去重
    cd2 = _CapturingDispatcher()
    d2 = _FakePollDriver(
        batches=[[Event(id="m_1", event_type="fake.evt")]], stop_after_n=1,
    )
    h2 = _FakeHost(data_root=tmp_path, dispatcher=cd2)
    h2.register(d2)
    await h2.start()
    await asyncio.sleep(0.15)
    await h2.stop()
    assert len(cd2.calls) == 0


@pytest.mark.asyncio
async def test_state_file_lands_under_connector_subdir(tmp_path: Path) -> None:
    """state 路径必须是 ``<data_root>/runtime/<connector_name>/<driver.id>.state.json``,
    这样不同 connector 不会互相串扰。
    """
    cd = _CapturingDispatcher()
    driver = _FakePollDriver(
        batches=[[Event(id="m_x", event_type="fake.evt")]],
    )
    host = _FakeHost(data_root=tmp_path, dispatcher=cd)
    host.register(driver)
    await host.start()
    await asyncio.sleep(0.15)
    await host.stop()

    state_file = tmp_path / "runtime" / "fake_connector" / "fake.poll.state.json"
    assert state_file.exists()
    doc = json.loads(state_file.read_text(encoding="utf-8"))
    assert "m_x" in doc.get("seen_ids", [])
    # connector 名也写入了 state, 方便人肉调试
    assert doc.get("connector") == "fake_connector"


def test_load_state_cold_start_initializes_extra_state(tmp_path: Path) -> None:
    """冷启动 (state 文件不存在) — 子类的 ``poll_once`` 在第一个 cycle 读
    ``self._extra_state`` 时必须**不**触 AttributeError。

    这是对冷启动状态初始化行为的回归保护。
    """
    driver = _FakePollDriver(batches=[])
    driver._state_path = tmp_path / "nonexistent.state.json"
    driver._seen_ids = deque(maxlen=500)
    assert not driver._state_path.exists()
    driver._load_state()
    assert hasattr(driver, "_extra_state")
    assert driver._extra_state == {}


def test_load_state_corrupt_file_initializes_extra_state(tmp_path: Path) -> None:
    """state 文件存在但解析失败 — 子类仍须拿到 ``_extra_state == {}``。"""
    state_path = tmp_path / "corrupt.state.json"
    state_path.write_text("{not json", encoding="utf-8")
    driver = _FakePollDriver(batches=[])
    driver._state_path = state_path
    driver._seen_ids = deque(maxlen=500)
    driver._load_state()
    assert driver._extra_state == {}


# ===========================================================================
# 3. 错误分类 → service_notice
# ===========================================================================

def test_classify_error_actionable_kind_fires_once(tmp_path: Path) -> None:
    """AUTH_EXPIRED / SCOPE_MISSING / NOT_INSTALLED 每 kind 每 run 触发
    service_notice 恰好一次; 其他 kind log + continue 不触发。
    """
    notices: List[tuple] = []

    class _MockDriver(Driver):
        connector_name = "fake_connector"
        id = "mock"

        async def run(self) -> None:
            raise NotImplementedError

    drv = _MockDriver()
    # 模拟 host.start 的 setup 阶段, 同步切片
    drv._data_root = tmp_path
    drv._service_notice_cb = lambda sev, msg: notices.append((sev, msg))
    drv._notify_cb = None
    drv._dispatcher = None
    drv._stopping = asyncio.Event()
    drv._notified_kinds = set()
    drv._state_path = tmp_path / "mock.state.json"
    drv._seen_ids = deque(maxlen=500)

    drv._classify_error(_FakeResult(
        ok=False, error_kind="AUTH_EXPIRED", error="auth expired",
    ))
    drv._classify_error(_FakeResult(
        ok=False, error_kind="AUTH_EXPIRED", error="auth expired again",
    ))
    drv._classify_error(_FakeResult(
        ok=False, error_kind="GENERIC", error="other err",
    ))
    assert len(notices) == 1
    assert notices[0][0] == "warning"
    # 默认消息含 connector 名 (帮用户定位)
    assert "fake_connector" in notices[0][1]


def test_classify_error_non_actionable_kind_does_not_fire(tmp_path: Path) -> None:
    """``GENERIC`` / ``RATE_LIMITED`` 不进 actionable 集合, 不触发 notice。"""
    notices: List[tuple] = []

    class _MockDriver(Driver):
        connector_name = "fake_connector"
        id = "mock2"

        async def run(self) -> None:
            raise NotImplementedError

    drv = _MockDriver()
    drv._data_root = tmp_path
    drv._service_notice_cb = lambda sev, msg: notices.append((sev, msg))
    drv._notify_cb = None
    drv._dispatcher = None
    drv._stopping = asyncio.Event()
    drv._notified_kinds = set()
    drv._state_path = tmp_path / "mock2.state.json"
    drv._seen_ids = deque(maxlen=500)

    drv._classify_error(_FakeResult(ok=False, error_kind="RATE_LIMITED"))
    drv._classify_error(_FakeResult(ok=False, error_kind="GENERIC"))
    drv._classify_error(_FakeResult(ok=False, error_kind=None))
    assert notices == []


def test_classify_error_subclass_can_add_kinds(tmp_path: Path) -> None:
    """子类可以扩展 ``_actionable_error_kinds`` 加自己的 kind, e.g. Google
    的 ``OAUTH_NEEDS_REFRESH``。
    """
    notices: List[tuple] = []

    class _GoogleishDriver(Driver):
        connector_name = "googleish"
        id = "gd"

        def _actionable_error_kinds(self):
            return super()._actionable_error_kinds() + ("OAUTH_NEEDS_REFRESH",)

        async def run(self) -> None:
            raise NotImplementedError

    drv = _GoogleishDriver()
    drv._data_root = tmp_path
    drv._service_notice_cb = lambda sev, msg: notices.append((sev, msg))
    drv._notify_cb = None
    drv._dispatcher = None
    drv._stopping = asyncio.Event()
    drv._notified_kinds = set()
    drv._state_path = tmp_path / "gd.state.json"
    drv._seen_ids = deque(maxlen=500)

    drv._classify_error(_FakeResult(ok=False, error_kind="OAUTH_NEEDS_REFRESH"))
    assert len(notices) == 1


# ===========================================================================
# 4. dispatcher injection contract
# ===========================================================================

@pytest.mark.asyncio
async def test_default_dispatcher_raises_when_not_injected() -> None:
    """没注入 dispatcher 的 host 路径 — base class 的兜底必须抛
    NotImplementedError, 让 misconfig 早爆而不是静默丢消息。
    """
    with pytest.raises(NotImplementedError):
        await _default_dispatcher({"source": "x", "rule_id": "y"})


@pytest.mark.asyncio
async def test_dispatch_event_routes_through_injected_dispatcher(
    tmp_path: Path,
) -> None:
    """envelope shape: source / rule_id / event_type / fired_at_ms / payload。"""
    cd = _CapturingDispatcher()
    driver = _FakePollDriver(batches=[[]])
    host = _FakeHost(data_root=tmp_path, dispatcher=cd)
    host.register(driver)
    await host.start()
    # 手动派发一条
    e = Event(
        id="ev1", event_type="fake.evt",
        payload={"hello": "world"},
        fired_at_ms=1715000000000,
    )
    await driver._dispatch_event(e, driver._load_rules_for_source())
    await host.stop()

    assert len(cd.calls) == 1
    env = cd.calls[0]
    assert env["source"] == "fake_connector"
    assert env["rule_id"] == "fake_rule"
    assert env["event_type"] == "fake.evt"
    assert env["fired_at_ms"] == 1715000000000
    assert env["payload"] == {"hello": "world"}


# ===========================================================================
# 5. subprocess env: 默认 + extra
# ===========================================================================

@pytest.mark.asyncio
async def test_driver_subprocess_env_strips_default_namespace_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERMES_HOME", "/x")
    monkeypatch.setenv("OPENCLAW_HOME", "/y")
    monkeypatch.setenv("LARK_CHANNEL", "z")
    monkeypatch.setenv("PATH", "/usr/bin")

    drv = _FakePollDriver(batches=[])
    await drv.setup(
        data_root=tmp_path,
        service_notice_cb=None,
        notify_cb=None,
        dispatcher=_CapturingDispatcher(),
        connector_name="fake_connector",
    )
    env = drv._subprocess_env()
    for key in SUBPROCESS_NAMESPACE_VARS:
        assert key not in env, f"{key} leaked into Driver subprocess env"
    assert env["PATH"] == "/usr/bin"


@pytest.mark.asyncio
async def test_driver_subprocess_extra_namespace_vars_strips_subclass_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """子类可声明额外要 strip 的 var (e.g. notion 的 client secret)。"""

    class _NotionishDriver(PollDriver):
        connector_name = "notionish"
        id = "notionish.poll"
        event_types = ["notionish.evt"]

        def _subprocess_extra_namespace_vars(self):
            return ("NOTION_CLIENT_SECRET", "NOTION_INTEGRATION_TOKEN")

        async def poll_once(self):
            return []

    monkeypatch.setenv("NOTION_CLIENT_SECRET", "secret-xxx")
    monkeypatch.setenv("NOTION_INTEGRATION_TOKEN", "ntn_xxx")
    monkeypatch.setenv("HERMES_HOME", "/x")
    monkeypatch.setenv("PATH", "/usr/bin")

    drv = _NotionishDriver()
    await drv.setup(
        data_root=tmp_path,
        service_notice_cb=None,
        notify_cb=None,
        dispatcher=_CapturingDispatcher(),
    )
    env = drv._subprocess_env()
    assert "NOTION_CLIENT_SECRET" not in env
    assert "NOTION_INTEGRATION_TOKEN" not in env
    assert "HERMES_HOME" not in env  # 默认仍 strip
    assert env["PATH"] == "/usr/bin"


# ===========================================================================
# 6. EventPusher subprocess env (smoke + scrub)
# ===========================================================================

class _FakeAsyncProc:
    """``asyncio.create_subprocess_exec`` 的最小 stub。"""

    def __init__(self) -> None:
        self.returncode: Optional[int] = 0
        self.pid = 4242

        class _EmptyStream:
            async def readline(self) -> bytes:
                return b""

        self.stdout = _EmptyStream()
        self.stderr = _EmptyStream()

    async def wait(self) -> int:
        return self.returncode or 0

    def terminate(self) -> None:  # pragma: no cover
        pass

    def kill(self) -> None:  # pragma: no cover
        pass


class _FakeEventPusher(EventPusher):
    connector_name = "fake_connector"
    id = "fake.pusher"
    event_types = ["fake.evt"]

    def build_cmd(self) -> List[str]:
        return ["fake-cli", "watch", "--format", "json"]

    def parse_line(self, line: str) -> Optional[Event]:
        return None


@pytest.mark.asyncio
async def test_event_pusher_scrubs_default_namespace_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERMES_HOME", "/x")
    monkeypatch.setenv("OPENCLAW_HOME", "/y")
    monkeypatch.setenv("LARK_CHANNEL", "z")
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin")

    captured: Dict[str, Any] = {}

    async def _fake_exec(*cmd: str, **kwargs: Any) -> _FakeAsyncProc:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _FakeAsyncProc()

    drv = _FakeEventPusher()
    await drv.setup(
        data_root=tmp_path,
        service_notice_cb=None,
        notify_cb=None,
        dispatcher=_CapturingDispatcher(),
    )

    with mock.patch("asyncio.create_subprocess_exec", side_effect=_fake_exec):
        await drv._spawn_and_drain()

    env = captured["kwargs"]["env"]
    for key in SUBPROCESS_NAMESPACE_VARS:
        assert key not in env, f"{key} leaked into EventPusher subprocess env"
    assert env.get("PATH") == "/usr/local/bin:/usr/bin"


@pytest.mark.asyncio
async def test_event_pusher_passes_argv_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """scrub 只动 env, 不动 argv。"""
    monkeypatch.setenv("HERMES_HOME", "/x")

    captured: Dict[str, Any] = {}

    async def _fake_exec(*cmd: str, **kwargs: Any) -> _FakeAsyncProc:
        captured["cmd"] = cmd
        return _FakeAsyncProc()

    drv = _FakeEventPusher()
    await drv.setup(
        data_root=tmp_path,
        service_notice_cb=None,
        notify_cb=None,
        dispatcher=_CapturingDispatcher(),
    )

    with mock.patch("asyncio.create_subprocess_exec", side_effect=_fake_exec):
        await drv._spawn_and_drain()

    assert captured["cmd"] == ("fake-cli", "watch", "--format", "json")


# ===========================================================================
# 7. host 注入 connector_name 到 driver
# ===========================================================================

@pytest.mark.asyncio
async def test_host_injects_its_connector_name_into_driver_setup(
    tmp_path: Path,
) -> None:
    """host 在 setup 时把自己的 ``connector_name`` 写到 driver 实例上 —
    支持同一 Driver 类被两个不同 host 复用 (罕见但合法)。
    """

    class _Foo(BaseListenerHost):
        connector_name = "foo"

    class _Bar(BaseListenerHost):
        connector_name = "bar"

    class _SharedDriver(PollDriver):
        # 故意不在类属性上设, 看 host 的注入是否生效
        id = "shared"
        event_types = ["shared.evt"]

        async def poll_once(self) -> List[Event]:
            await self.stop()
            return []

    cd = _CapturingDispatcher()

    foo = _Foo(data_root=tmp_path, dispatcher=cd)
    drv_foo = _SharedDriver()
    foo.register(drv_foo)
    await foo.start()
    await asyncio.sleep(0.05)
    await foo.stop()
    assert drv_foo.connector_name == "foo"
    assert drv_foo._state_path.parent.name == "foo"

    bar = _Bar(data_root=tmp_path, dispatcher=cd)
    drv_bar = _SharedDriver()
    bar.register(drv_bar)
    await bar.start()
    await asyncio.sleep(0.05)
    await bar.stop()
    assert drv_bar.connector_name == "bar"
    assert drv_bar._state_path.parent.name == "bar"


# ===========================================================================
# 8. ``stop()`` 未 start 是 no-op
# ===========================================================================

@pytest.mark.asyncio
async def test_stop_before_start_is_safe(tmp_path: Path) -> None:
    host = _FakeHost(data_root=tmp_path)
    # 没 start 直接 stop, 不该炸
    await host.stop()
    assert host._started is False


@pytest.mark.asyncio
async def test_stop_idempotent(tmp_path: Path) -> None:
    host = _FakeHost(data_root=tmp_path, dispatcher=_CapturingDispatcher())
    host.register(_FakePollDriver(batches=[[]]))
    await host.start()
    await host.stop()
    # 二次 stop 不该炸
    await host.stop()
