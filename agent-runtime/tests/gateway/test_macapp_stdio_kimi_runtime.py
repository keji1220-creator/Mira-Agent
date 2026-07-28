from __future__ import annotations

from gateway.config import PlatformConfig
from gateway.platforms.macapp_stdio import (
    MacappStdioAdapter,
    _final_text_from_agent_result,
    _visible_chat_exception_text,
)


def _write_legacy_openrouter_config(root):
    (root / "config.json").write_text(
        """
        {
          "hermes": {
            "model": "bytedance-seed/seed-2.0-lite",
            "models": {"chat": "bytedance-seed/seed-2.0-lite"},
            "base_url": "https://openrouter.ai/api/v1"
          }
        }
        """,
        encoding="utf-8",
    )


def test_macapp_stdio_runtime_uses_kimi_open_platform_key(monkeypatch, tmp_path):
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("FG_LLM_MODEL", "kimi-k2.6")
    monkeypatch.setenv("FG_LLM_PROVIDER", "kimi-coding-cn")
    monkeypatch.setenv("FG_LLM_BASE_URL", "https://api.moonshot.cn/v1")
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-platform-test")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("FG_API_KEY", raising=False)

    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    kwargs = adapter._resolve_runtime_kwargs()

    assert kwargs["model"] == "kimi-k2.7-code"
    assert kwargs["base_url"] == "https://api.moonshot.cn/v1"
    assert kwargs["api_key"] == "sk-platform-test"
    assert kwargs["provider"] == "kimi-coding-cn"
    assert kwargs["api_mode"] == "chat_completions"


def test_macapp_stdio_defaults_to_kimi_open_platform_when_provider_env_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-platform-test")
    monkeypatch.delenv("FG_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("FG_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("FG_LLM_MODEL", raising=False)
    monkeypatch.delenv("FG_MODEL", raising=False)
    monkeypatch.delenv("FG_BASE_URL", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("FG_API_KEY", raising=False)

    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    kwargs = adapter._resolve_runtime_kwargs()

    assert kwargs["provider"] == "kimi-coding-cn"
    assert kwargs["model"] == "kimi-k2.7-code"
    assert kwargs["base_url"] == "https://api.moonshot.cn/v1"
    assert kwargs["api_key"] == "sk-platform-test"


def test_macapp_stdio_surfaces_kimi_for_coding_access_denied():
    final_text = _final_text_from_agent_result({
        "final_response": None,
        "failed": True,
        "completed": False,
        "error": (
            "HTTP 403: Kimi For Coding is currently only available for "
            "Coding Agents such as Kimi CLI, Claude Code, Roo Code, Kilo Code, etc."
        ),
    })

    assert "模型调用失败" in final_text
    assert "403" in final_text
    assert "当前 provider" in final_text
    assert "api.kimi.com/coding" not in final_text


def test_macapp_stdio_migrates_stale_kimi_coding_runtime_to_open_platform(monkeypatch, tmp_path):
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("FG_LLM_MODEL", "kimi-for-coding")
    monkeypatch.setenv("FG_LLM_PROVIDER", "kimi-coding")
    monkeypatch.setenv("FG_LLM_BASE_URL", "https://api.kimi.com/coding")
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-platform-test")
    monkeypatch.setenv("KIMI_API_KEY", "sk-kimi-test")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("FG_API_KEY", raising=False)

    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    kwargs = adapter._resolve_runtime_kwargs()

    assert kwargs["provider"] == "kimi-coding-cn"
    assert kwargs["model"] == "kimi-k2.7-code"
    assert kwargs["base_url"] == "https://api.moonshot.cn/v1"
    assert kwargs["api_key"] == "sk-platform-test"
    assert kwargs["api_mode"] == "chat_completions"


def test_macapp_stdio_exception_becomes_visible_text():
    text = _visible_chat_exception_text(RuntimeError("HTTP 401: Invalid Authentication"))

    assert "模型调用失败" in text
    assert "401" in text
    assert "API key" in text
    assert "Invalid Authentication" not in text


def test_macapp_stdio_runtime_uses_mira_keychain_when_env_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("FG_LLM_MODEL", "kimi-k2.6")
    monkeypatch.setenv("FG_LLM_PROVIDER", "kimi-coding-cn")
    monkeypatch.setenv("FG_LLM_BASE_URL", "https://api.moonshot.cn/v1")
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    monkeypatch.delenv("KIMI_CN_API_KEY", raising=False)
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    monkeypatch.delenv("KIMI_CODING_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("FG_API_KEY", raising=False)
    monkeypatch.setattr(
        "gateway.platforms.macapp_stdio._read_mira_kimi_keychain",
        lambda: "sk-platform-keychain-test",
    )

    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    kwargs = adapter._resolve_runtime_kwargs()

    assert kwargs["provider"] == "kimi-coding-cn"
    assert kwargs["api_key"] == "sk-platform-keychain-test"


def test_macapp_stdio_env_model_overrides_legacy_config(monkeypatch, tmp_path):
    _write_legacy_openrouter_config(tmp_path)
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("FG_LLM_MODEL", "kimi-k2.6")
    monkeypatch.setenv("FG_LLM_PROVIDER", "kimi-coding-cn")
    monkeypatch.setenv("FG_LLM_BASE_URL", "https://api.moonshot.cn/v1")
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-platform-test")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("FG_API_KEY", raising=False)

    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    kwargs = adapter._resolve_runtime_kwargs()

    assert kwargs["model"] == "kimi-k2.7-code"


def test_macapp_stdio_ready_model_matches_resolved_runtime(monkeypatch, tmp_path):
    _write_legacy_openrouter_config(tmp_path)
    monkeypatch.setenv("FG_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("FG_LLM_MODEL", "kimi-k2.6")
    monkeypatch.setenv("FG_LLM_PROVIDER", "kimi-coding-cn")
    monkeypatch.setenv("FG_LLM_BASE_URL", "https://api.moonshot.cn/v1")
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-platform-test")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("FG_API_KEY", raising=False)

    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    assert adapter._resolve_ready_model() == "kimi-k2.7-code"
