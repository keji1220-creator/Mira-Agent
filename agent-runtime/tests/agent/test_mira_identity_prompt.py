from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock


def _set_hermes_home(monkeypatch, home):
    monkeypatch.setenv("HERMES_HOME", str(home))
    import hermes_constants

    monkeypatch.setattr(
        hermes_constants,
        "_CACHED_HERMES_HOME",
        str(home),
        raising=False,
    )


def test_system_prompt_uses_mira_identity_with_truthful_upstream_provenance(
    tmp_path,
    monkeypatch,
):
    home = tmp_path / "hermes"
    (home / "memories").mkdir(parents=True)
    _set_hermes_home(monkeypatch, home)

    from run_agent import AIAgent

    agent = AIAgent(
        model="kimi-k2.6",
        provider="kimi-coding-cn",
        base_url="https://api.moonshot.cn/v1",
        api_key="sk-test",
        enabled_toolsets=[],
        quiet_mode=True,
        save_trajectories=False,
        skip_context_files=True,
    )

    prompt = agent._build_system_prompt()

    assert "产品名称是 Mira" in prompt
    assert "Hermes Agent" in prompt
    assert "Nous Research" in prompt
    assert "个人、非商业维护的独立项目" in prompt
    assert "不得暗示 Mira 是 Nous Research 的官方产品" in prompt
    assert "必须如实说明上述关系" in prompt
    assert "UPSTREAM_PROVENANCE.md" in prompt
    assert "THIRD_PARTY_NOTICES.md" in prompt


def test_system_prompt_has_runtime_diagnostic_evidence_guard(
    tmp_path,
    monkeypatch,
):
    home = tmp_path / "hermes"
    (home / "memories").mkdir(parents=True)
    _set_hermes_home(monkeypatch, home)

    from agent.prompt_builder import MIRA_RUNTIME_DIAGNOSTIC_GUARD
    from run_agent import AIAgent

    agent = AIAgent(
        model="kimi-k2.6",
        provider="kimi-coding-cn",
        base_url="https://api.moonshot.cn/v1",
        api_key="sk-test",
        enabled_toolsets=[],
        quiet_mode=True,
        save_trajectories=False,
        skip_context_files=True,
    )

    prompt = agent._build_system_prompt()

    assert MIRA_RUNTIME_DIAGNOSTIC_GUARD in prompt
    assert "mira_runtime_health" in MIRA_RUNTIME_DIAGNOSTIC_GUARD
    assert "scripts.mira_runtime_health" in MIRA_RUNTIME_DIAGNOSTIC_GUARD
    assert "scripts.mira_runtime_acceptance" not in MIRA_RUNTIME_DIAGNOSTIC_GUARD
    assert "scripts.mira_runtime_live_smoke" not in MIRA_RUNTIME_DIAGNOSTIC_GUARD
    assert "RunProfile" in MIRA_RUNTIME_DIAGNOSTIC_GUARD
    assert "toolset" in MIRA_RUNTIME_DIAGNOSTIC_GUARD
    assert "不要仅凭" in MIRA_RUNTIME_DIAGNOSTIC_GUARD
    assert "已验证事实 / 推断 / 未验证" in MIRA_RUNTIME_DIAGNOSTIC_GUARD


def test_superseded_default_persona_is_refreshed_to_mira(
    tmp_path,
    monkeypatch,
):
    home = tmp_path / "hermes"
    home.mkdir(parents=True)
    _set_hermes_home(monkeypatch, home)

    from run_agent import AIAgent

    agent = AIAgent(
        model="kimi-k2.6",
        provider="kimi-coding-cn",
        base_url="https://api.moonshot.cn/v1",
        api_key="sk-test",
        enabled_toolsets=[],
        quiet_mode=True,
        save_trajectories=False,
        skip_context_files=True,
        skip_memory=True,
    )
    stored_default_persona = "你是 Hermes Agent，一个由 Nous Research 创建的智能 AI 助手。"
    mock_db = MagicMock()
    mock_db.get_session.return_value = {"system_prompt": stored_default_persona}
    agent._session_db = mock_db
    agent._cached_system_prompt = None

    agent._ensure_cached_system_prompt(
        conversation_history=[{"role": "user", "content": "继续"}],
        system_message=None,
    )

    assert "Mira" in agent._cached_system_prompt
    assert "Hermes Agent" in agent._cached_system_prompt
    assert "Nous Research" in agent._cached_system_prompt
    assert "必须如实说明上述关系" in agent._cached_system_prompt
    mock_db.update_system_prompt.assert_called_once_with(
        agent.session_id,
        agent._cached_system_prompt,
    )


def test_current_mira_session_prompt_is_reused_for_cache(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir(parents=True)
    _set_hermes_home(monkeypatch, home)

    from agent.prompt_builder import MIRA_IDENTITY_GUARD
    from run_agent import AIAgent

    agent = AIAgent(
        model="kimi-k2.6",
        provider="kimi-coding-cn",
        base_url="https://api.moonshot.cn/v1",
        api_key="sk-test",
        enabled_toolsets=[],
        quiet_mode=True,
        save_trajectories=False,
        skip_context_files=True,
        skip_memory=True,
    )
    stored_prompt = f"你是 Mira。\n{MIRA_IDENTITY_GUARD}\nConversation started: now"
    mock_db = MagicMock()
    mock_db.get_session.return_value = {"system_prompt": stored_prompt}
    agent._session_db = mock_db
    agent._cached_system_prompt = None

    agent._ensure_cached_system_prompt(
        conversation_history=[{"role": "user", "content": "继续"}],
        system_message=None,
    )

    assert agent._cached_system_prompt == stored_prompt
    mock_db.update_system_prompt.assert_not_called()


def test_stored_prompt_product_identity_refresh_detection_is_narrow():
    from agent.prompt_builder import (
        stored_system_prompt_needs_product_identity_refresh,
    )

    assert (
        stored_system_prompt_needs_product_identity_refresh(
            "我正在研究 Hermes Agent 的官方仓库差异。"
        )
        is False
    )
    assert (
        stored_system_prompt_needs_product_identity_refresh(
            "你是 Hermes Agent，由 Nous Research 创建。"
        )
        is True
    )
    assert (
        stored_system_prompt_needs_product_identity_refresh(
            "身份边界：你在对话中的名字是 Mira，是用户的私人 AI 助理。"
        )
        is True
    )


def test_user_visible_strings_use_current_product_language():
    repo_root = Path(__file__).resolve().parents[3]
    deprecated_user_strings = {
        "mac-app/Sources/FocusGuardian/PointingCoordinator.swift": [
            "Hermes 调用失败",
        ],
        "mac-app/Sources/FocusGuardian/AgentRuntime/CUBridge.swift": [
            "Focus Guardian main app is not running",
        ],
        "mac-app/Sources/FocusGuardian/AgentRuntime/ComputerUseTools.swift": [
            "enable Focus Guardian",
        ],
        "mac-app/Sources/FocusGuardian/AgentRuntime/UISnapshot.swift": [
            "enable Focus Guardian",
        ],
    }

    for rel_path, snippets in deprecated_user_strings.items():
        text = (repo_root / rel_path).read_text(encoding="utf-8")
        for snippet in snippets:
            assert snippet not in text
