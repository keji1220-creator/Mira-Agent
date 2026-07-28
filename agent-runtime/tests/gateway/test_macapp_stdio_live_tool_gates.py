from __future__ import annotations

from gateway.config import PlatformConfig
from gateway.platforms.macapp_stdio import MacappStdioAdapter


def test_macapp_chat_build_exposes_cronjob_with_real_check_fn(
    monkeypatch,
    tmp_path,
) -> None:
    fg_root = tmp_path / "fg"
    hermes_home = tmp_path / "hermes"
    (fg_root / "runtime").mkdir(parents=True)
    (hermes_home / "memories").mkdir(parents=True)
    monkeypatch.setenv("FG_DATA_ROOT", str(fg_root))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-test")
    monkeypatch.delenv("HERMES_GATEWAY_SESSION", raising=False)
    monkeypatch.delenv("HERMES_INTERACTIVE", raising=False)
    monkeypatch.delenv("HERMES_EXEC_ASK", raising=False)
    monkeypatch.setattr(
        "gateway.platforms.macapp_stdio._read_mira_kimi_keychain",
        lambda: None,
    )

    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    assert "cronjob" in set(adapter._build_agent().valid_tool_names)
