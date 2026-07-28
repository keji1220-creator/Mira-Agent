"""NtnResult、``_classify`` 和 user-message tests。

mirror ``plugins/feishu/tests/test_lark_classify.py`` 模式 (虽然 feishu 那边没单独
分出 classify test 文件 — classify 走在 tool tests 内)。我们这里独立测因为
``_classify`` 接口的 invariant 决定了 service_notice 链路是否对。

不打真 ntn — 全部用 stub 注入 stderr/stdout/exit code, 直接调 ``_classify``
helper 或 ``run_ntn`` (with patched subprocess.run)。
"""
from __future__ import annotations

import json
from typing import Any, Dict
from unittest import mock

import pytest

from plugins.notion._ntn import (
    NtnResult,
    _classify,
    _user_message_for,
    run_ntn,
    to_tool_response,
    NOTION_ACTIONABLE_KINDS,
)


# ============================================================
# 1. _classify — 7 个 kind 分类
# ============================================================


class TestClassifyAuthExpired:
    """ntn 没 login / token 失效 → AUTH_EXPIRED。"""

    def test_not_authenticated_stderr(self) -> None:
        assert _classify("Error: not authenticated", "", 1) == "AUTH_EXPIRED"

    def test_login_required_stderr(self) -> None:
        assert _classify("login required, run ntn login", "", 1) == "AUTH_EXPIRED"

    def test_ntn_login_hint_stderr(self) -> None:
        assert _classify("Please run 'ntn login' to authenticate", "", 1) == "AUTH_EXPIRED"

    def test_http_401_stderr(self) -> None:
        assert _classify("HTTP 401: Unauthorized", "", 1) == "AUTH_EXPIRED"

    def test_unauthorized_code_in_stdout_json(self) -> None:
        """Notion 错误 body 里 code=unauthorized → AUTH_EXPIRED (即便 ntn 自己
        没在 stderr 翻译)。"""
        body = json.dumps({"object": "error", "status": 401, "code": "unauthorized"})
        assert _classify("HTTP 401", body, 1) == "AUTH_EXPIRED"


class TestClassifyScopeMissing:
    """integration 没 share / OAuth scope 不够 → SCOPE_MISSING。"""

    def test_http_403_forbidden(self) -> None:
        assert _classify("HTTP 403: Forbidden", "", 1) == "SCOPE_MISSING"

    def test_restricted_resource_in_stdout(self) -> None:
        body = json.dumps({"object": "error", "code": "restricted_resource"})
        assert _classify("HTTP 403", body, 1) == "SCOPE_MISSING"

    def test_object_not_found_in_stdout(self) -> None:
        """Notion 404 + object_not_found 经常是 integration 没 share — 归
        SCOPE_MISSING 给用户 actionable 提示。"""
        body = json.dumps({"object": "error", "code": "object_not_found"})
        assert _classify("HTTP 404", body, 1) == "SCOPE_MISSING"

    def test_scope_missing_stderr(self) -> None:
        assert _classify("scope is missing", "", 1) == "SCOPE_MISSING"

    def test_integration_not_authorized(self) -> None:
        assert _classify("integration is not authorized for this page", "", 1) == "SCOPE_MISSING"


class TestClassifyRateLimited:
    def test_429_status(self) -> None:
        assert _classify("HTTP 429", "", 1) == "RATE_LIMITED"

    def test_rate_limit_phrase(self) -> None:
        assert _classify("rate limit exceeded", "", 1) == "RATE_LIMITED"

    def test_too_many_requests(self) -> None:
        assert _classify("Too Many Requests", "", 1) == "RATE_LIMITED"

    def test_rate_limited_code_in_stdout(self) -> None:
        body = json.dumps({"object": "error", "code": "rate_limited"})
        assert _classify("", body, 1) == "RATE_LIMITED"

    def test_exit_429_code_path(self) -> None:
        """ntn 可能直接用 HTTP code 当 exit (罕见, 但 _classify 兜底要 handle)。"""
        assert _classify("", "", 429) == "RATE_LIMITED"


class TestClassifyNetwork:
    """GFW / VPN 断流 / DNS 失败 → NETWORK。"""

    def test_etimedout(self) -> None:
        assert _classify("dial tcp: ETIMEDOUT", "", 1) == "NETWORK"

    def test_econnreset(self) -> None:
        assert _classify("ECONNRESET", "", 1) == "NETWORK"

    def test_econnrefused(self) -> None:
        assert _classify("connect: ECONNREFUSED", "", 1) == "NETWORK"

    def test_enotfound(self) -> None:
        assert _classify("ENOTFOUND api.notion.com", "", 1) == "NETWORK"

    def test_timed_out_phrase(self) -> None:
        assert _classify("request timed out after 30s", "", 1) == "NETWORK"

    def test_unreachable(self) -> None:
        assert _classify("api.notion.com unreachable", "", 1) == "NETWORK"

    def test_exit_124_is_network(self) -> None:
        """我们 own 的 timeout 兜底 (subprocess.TimeoutExpired) 用 124。"""
        assert _classify("", "", 124) == "NETWORK"


class TestClassifyGeneric:
    """unknown / 5xx → GENERIC。"""

    def test_empty(self) -> None:
        assert _classify("", "", 1) == "GENERIC"

    def test_unrelated_stderr(self) -> None:
        assert _classify("ENOENT no such file", "", 1) == "GENERIC"


# ============================================================
# 2. user message — 每个 kind 都给 actionable 提示
# ============================================================


def test_user_message_each_kind_has_remediation() -> None:
    for kind in ("NOT_INSTALLED", "AUTH_EXPIRED", "SCOPE_MISSING",
                 "RATE_LIMITED", "NETWORK"):
        msg = _user_message_for(kind, "raw")
        assert isinstance(msg, str) and len(msg) > 10, (
            f"{kind}: user message too short: {msg!r}"
        )
        # 必须 mention 来源 (Notion / ntn)
        assert "Notion" in msg or "notion" in msg or "ntn" in msg, (
            f"{kind}: msg doesn't reference Notion/ntn: {msg!r}"
        )


def test_user_message_not_installed_mentions_install_command() -> None:
    msg = _user_message_for("NOT_INSTALLED", "")
    assert "ntn" in msg
    # 应该告诉用户怎么装 — 包含 install 命令的 hint
    assert "install" in msg.lower() or "ntn.dev" in msg or "npm" in msg.lower()


def test_user_message_auth_expired_mentions_oauth_path() -> None:
    msg = _user_message_for("AUTH_EXPIRED", "")
    # 必须告诉用户去 Settings 重新连接。
    assert "Settings" in msg or "设置" in msg or "连接" in msg


def test_user_message_generic_fallback_includes_kind() -> None:
    msg = _user_message_for("GENERIC", "something broke")
    assert "GENERIC" in msg
    assert "something broke" in msg


def test_notion_actionable_kinds_constant_matches_base() -> None:
    """NOTION_ACTIONABLE_KINDS 必须含 AUTH_EXPIRED / SCOPE_MISSING /
    NOT_INSTALLED — base 框架按这个集合走 service_notice。"""
    s = set(NOTION_ACTIONABLE_KINDS)
    for must in ("AUTH_EXPIRED", "SCOPE_MISSING", "NOT_INSTALLED"):
        assert must in s, f"{must} should be actionable"


# ============================================================
# 3. to_tool_response — JSON shape (跟 feishu/lark 对齐)
# ============================================================


def test_to_tool_response_success_shape() -> None:
    r = NtnResult(ok=True, data={"results": []}, code=0)
    out = to_tool_response(r)
    parsed = json.loads(out)
    assert parsed["ok"] is True
    assert parsed["data"] == {"results": []}


def test_to_tool_response_failure_shape() -> None:
    r = NtnResult(
        ok=False, code=1, error_kind="AUTH_EXPIRED",
        error="not authenticated",
    )
    out = to_tool_response(r)
    parsed = json.loads(out)
    assert parsed["ok"] is False
    assert parsed["error_kind"] == "AUTH_EXPIRED"
    assert parsed["error"] == "not authenticated"
    assert "remediation" in parsed
    assert "Notion" in parsed["remediation"] or "ntn" in parsed["remediation"]


def test_to_tool_response_unknown_kind_fallback() -> None:
    """error_kind=None 时 fallback GENERIC remediation, 不 raise。"""
    r = NtnResult(ok=False, code=1, error_kind=None, error="weird")
    out = to_tool_response(r)
    parsed = json.loads(out)
    assert parsed["ok"] is False
    assert "remediation" in parsed


# ============================================================
# 4. run_ntn — ntn 不在 PATH 时 NOT_INSTALLED 立刻返
# ============================================================


def test_run_ntn_not_installed_when_binary_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``shutil.which("ntn")`` 返 None 时立刻返 NOT_INSTALLED, 不 spawn。"""
    monkeypatch.setattr("plugins.notion._ntn.shutil.which", lambda name: None)
    r = run_ntn("api", "v1/users/me")
    assert r.ok is False
    assert r.error_kind == "NOT_INSTALLED"
    assert "ntn" in (r.error or "").lower()


def test_run_ntn_subprocess_success_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """exit 0 + JSON stdout → ok=True + parsed data。"""
    monkeypatch.setattr("plugins.notion._ntn.shutil.which",
                        lambda name: "/usr/local/bin/ntn")
    fake_proc = mock.MagicMock(
        returncode=0,
        stdout=json.dumps({"object": "user", "id": "u_me"}),
        stderr="",
    )
    monkeypatch.setattr("plugins.notion._ntn.subprocess.run",
                        lambda *a, **kw: fake_proc)
    r = run_ntn("api", "v1/users/me")
    assert r.ok is True
    assert r.data == {"object": "user", "id": "u_me"}


def test_run_ntn_subprocess_auth_expired_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """exit != 0 + auth stderr → AUTH_EXPIRED。"""
    monkeypatch.setattr("plugins.notion._ntn.shutil.which",
                        lambda name: "/usr/local/bin/ntn")
    fake_proc = mock.MagicMock(
        returncode=1,
        stdout="",
        stderr="Error: not authenticated. Please run 'ntn login'.",
    )
    monkeypatch.setattr("plugins.notion._ntn.subprocess.run",
                        lambda *a, **kw: fake_proc)
    r = run_ntn("api", "v1/users/me")
    assert r.ok is False
    assert r.error_kind == "AUTH_EXPIRED"


def test_run_ntn_subprocess_timeout_returns_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``subprocess.TimeoutExpired`` → NETWORK + code=124。"""
    import subprocess as sub
    monkeypatch.setattr("plugins.notion._ntn.shutil.which",
                        lambda name: "/usr/local/bin/ntn")

    def _raise(*a, **kw):
        raise sub.TimeoutExpired(cmd=["ntn"], timeout=30)
    monkeypatch.setattr("plugins.notion._ntn.subprocess.run", _raise)
    r = run_ntn("api", "v1/users/me", timeout_sec=30.0)
    assert r.ok is False
    assert r.error_kind == "NETWORK"
    assert r.code == 124


def test_run_ntn_non_json_stdout_is_parse_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """exit 0 + 非 JSON stdout → PARSE_ERROR (除非 parse_json=False)。"""
    monkeypatch.setattr("plugins.notion._ntn.shutil.which",
                        lambda name: "/usr/local/bin/ntn")
    fake_proc = mock.MagicMock(
        returncode=0,
        stdout="not valid json {",
        stderr="",
    )
    monkeypatch.setattr("plugins.notion._ntn.subprocess.run",
                        lambda *a, **kw: fake_proc)
    r = run_ntn("api", "v1/users/me")
    assert r.ok is False
    assert r.error_kind == "PARSE_ERROR"


def test_run_ntn_parse_json_false_returns_raw_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``parse_json=False`` 时不解析, 直接返 raw stdout。"""
    monkeypatch.setattr("plugins.notion._ntn.shutil.which",
                        lambda name: "/usr/local/bin/ntn")
    fake_proc = mock.MagicMock(
        returncode=0,
        stdout="ntn version 1.0.0\n",
        stderr="",
    )
    monkeypatch.setattr("plugins.notion._ntn.subprocess.run",
                        lambda *a, **kw: fake_proc)
    r = run_ntn("--version", parse_json=False)
    assert r.ok is True
    assert "1.0.0" in (r.data or "")


def test_run_ntn_passes_body_via_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """body 参数应该被 json.dumps 后通过 stdin pipe 给 ntn (不是 -d / inline)。"""
    monkeypatch.setattr("plugins.notion._ntn.shutil.which",
                        lambda name: "/usr/local/bin/ntn")
    captured: Dict[str, Any] = {}

    def _capture(cmd, **kw):
        captured["cmd"] = cmd
        captured["input"] = kw.get("input")
        captured["env"] = kw.get("env")
        return mock.MagicMock(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr("plugins.notion._ntn.subprocess.run", _capture)
    run_ntn("api", "v1/search", "-X", "POST", body={"query": "hello"})
    assert captured["cmd"][:5] == ["ntn", "api", "v1/search", "-X", "POST"]
    # body 应该作为 stdin JSON 传
    assert captured["input"] is not None
    parsed_body = json.loads(captured["input"])
    assert parsed_body == {"query": "hello"}
