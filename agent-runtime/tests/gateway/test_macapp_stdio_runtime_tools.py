from __future__ import annotations

import json

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.macapp_stdio import MacappStdioAdapter


OFFICIAL_CORE_TOOLS = {
    "web_search",
    "web_extract",
    "terminal",
    "process",
    "read_file",
    "write_file",
    "patch",
    "search_files",
    "execute_code",
    "delegate_task",
    "cronjob",
    "todo",
    "memory",
    "session_search",
    "skill_view",
    "browser_navigate",
    "vision_analyze",
    "image_generate",
}

MIRA_MEMORY_TOOLS = {
    "memory_search",
    "semantic_memory_write",
    "emit_surface_event",
}

MIRA_DIAGNOSTIC_TOOLS = {
    "mira_runtime_health",
}

CONNECTOR_SENTINELS = {
    "feishu_docs_fetch",
    "feishu_send_message",
    "macos_pim_calendar_events_today",
    "macos_pim_reminders_create",
    "notion_query_database",
    "obsidian_create_note",
}
MACOS_PIM_CALENDAR_TOOLS = {
    "macos_pim_calendar_event_cancel",
    "macos_pim_calendar_event_create",
    "macos_pim_calendar_events_today",
    "macos_pim_calendar_events_upcoming",
}
MACOS_PIM_REMINDER_TOOLS = {
    "macos_pim_reminders_complete",
    "macos_pim_reminders_create",
    "macos_pim_reminders_list",
}


@pytest.fixture(autouse=True)
def isolated_runtime_env(monkeypatch, tmp_path):
    fg_root = tmp_path / "fg"
    hermes_home = tmp_path / "hermes"
    (fg_root / "runtime").mkdir(parents=True, exist_ok=True)
    (hermes_home / "memories").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FG_DATA_ROOT", str(fg_root))
    monkeypatch.setenv("FG_SOUL_PATH", str(fg_root / "SOUL.md"))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-test")
    monkeypatch.delenv("MIRA_TRIGGER_ENGINE_ENABLED", raising=False)
    monkeypatch.delenv("MIRA_HOTKEY_VOICE_ENABLED", raising=False)
    monkeypatch.setattr(
        "gateway.platforms.macapp_stdio._read_mira_kimi_keychain",
        lambda: None,
    )
    import hermes_constants

    monkeypatch.setattr(
        hermes_constants,
        "_CACHED_HERMES_HOME",
        str(hermes_home),
        raising=False,
    )
    return fg_root


@pytest.fixture(autouse=True)
def make_tool_checks_environment_independent(monkeypatch):
    import model_tools
    import tools.registry as registry_module

    monkeypatch.setattr(
        registry_module,
        "_check_fn_cached",
        lambda check_fn: True,
    )
    model_tools._clear_tool_defs_cache()


@pytest.fixture
def clean_connector_toolsets():
    from tools.registry import registry

    snapshot = (
        dict(registry._tools),
        dict(registry._toolset_checks),
        dict(registry._toolset_aliases),
        registry._generation,
    )
    for entry in list(registry._tools.values()):
        if entry.toolset in {"feishu", "macos_pim", "notion", "obsidian"}:
            registry.deregister(entry.name)
    try:
        yield
    finally:
        registry._tools = snapshot[0]
        registry._toolset_checks = snapshot[1]
        registry._toolset_aliases = snapshot[2]
        registry._generation = snapshot[3] + 1
        import model_tools

        model_tools._clear_tool_defs_cache()


@pytest.fixture
def fast_agent_for_connector_refresh(monkeypatch):
    """Keep connector cache tests focused on registry refresh behavior."""
    import agent.models_dev
    import run_agent

    class RegistrySnapshotAgent:
        def __init__(self, **_kwargs):
            from tools.registry import registry

            self.valid_tool_names = list(registry._tools)

    monkeypatch.setattr(
        agent.models_dev,
        "fetch_models_dev",
        lambda force_refresh=False: {},
    )
    monkeypatch.setattr(run_agent, "AIAgent", RegistrySnapshotAgent)


def _write_connector_config(root):
    vault = root / "obsidian-vault"
    vault.mkdir(parents=True, exist_ok=True)
    (root / "config.json").write_text(
        json.dumps(
            {
                "connectors": {
                    "feishu": {"enabled": True},
                    "macos_pim": {"enabled": True},
                    "calendar": {"enabled": True},
                    "reminders": {"enabled": True},
                    "notion": {"enabled": True},
                    "obsidian": {
                        "enabled": True,
                        "vaults": [{"id": "main", "path": str(vault)}],
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _write_macos_pim_only_config(root):
    (root / "config.json").write_text(
        json.dumps(
            {
                "connectors": {
                    "macos_pim": {"enabled": True},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _write_lark_auth(home):
    lark_dir = home / ".lark-cli"
    lark_dir.mkdir(parents=True, exist_ok=True)
    (lark_dir / "config.json").write_text(
        json.dumps({
            "apps": [{
                "appId": "cli_test",
                "users": [{"userOpenId": "ou_abc", "userName": "TestUser"}],
            }],
        }),
        encoding="utf-8",
    )


def _write_notion_auth(home):
    notion_dir = home / ".config" / "ntn"
    notion_dir.mkdir(parents=True, exist_ok=True)
    (notion_dir / "auth.json").write_text(
        json.dumps({"workspace": "Mira"}),
        encoding="utf-8",
    )


def test_real_macapp_chat_agent_keeps_official_core_and_mira_memory_tools(
    clean_connector_toolsets,
    monkeypatch,
    tmp_path,
):
    fake_home = tmp_path / "home-without-lark-auth"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    agent = adapter._build_agent()
    names = set(agent.valid_tool_names)

    assert OFFICIAL_CORE_TOOLS <= names
    assert MIRA_MEMORY_TOOLS <= names
    assert MIRA_DIAGNOSTIC_TOOLS <= names
    assert "macos_pim_calendar_events_today" in names
    assert "macos_pim_reminders_create" in names
    assert "macos_pim_lists_summary" in names
    assert "feishu_docs_fetch" not in names
    assert "feishu_send_message" not in names
    assert "notion_query_database" not in names
    assert "obsidian_create_note" not in names


def test_real_macapp_chat_agent_loads_soul_but_skips_project_context(
    clean_connector_toolsets,
):
    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    agent = adapter._build_agent()

    assert agent.load_soul_identity is True
    assert agent.skip_context_files is True


def test_connector_tools_are_visible_after_explicit_authorization(
    isolated_runtime_env,
    clean_connector_toolsets,
    monkeypatch,
    tmp_path,
):
    _write_connector_config(isolated_runtime_env)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    _write_lark_auth(fake_home)
    _write_notion_auth(fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    agent = adapter._build_agent()
    names = set(agent.valid_tool_names)

    assert OFFICIAL_CORE_TOOLS <= names
    assert MIRA_MEMORY_TOOLS <= names
    assert MIRA_DIAGNOSTIC_TOOLS <= names
    assert CONNECTOR_SENTINELS <= names


def test_feishu_enabled_without_authorization_does_not_expose_feishu_tools(
    isolated_runtime_env,
    clean_connector_toolsets,
    monkeypatch,
    tmp_path,
):
    (isolated_runtime_env / "config.json").write_text(
        json.dumps({"connectors": {"feishu": {"enabled": True}}}),
        encoding="utf-8",
    )
    fake_home = tmp_path / "home-without-lark-auth"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    names = set(adapter._build_agent().valid_tool_names)

    assert OFFICIAL_CORE_TOOLS <= names
    assert MIRA_MEMORY_TOOLS <= names
    assert MIRA_DIAGNOSTIC_TOOLS <= names
    assert "feishu_docs_fetch" not in names
    assert "feishu_send_message" not in names


@pytest.mark.asyncio
async def test_cached_macapp_agent_refreshes_when_connector_readiness_changes(
    isolated_runtime_env,
    clean_connector_toolsets,
    fast_agent_for_connector_refresh,
    monkeypatch,
    tmp_path,
):
    (isolated_runtime_env / "config.json").write_text(
        json.dumps({"connectors": {"feishu": {"enabled": True}}}),
        encoding="utf-8",
    )
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    unauthenticated_agent = await adapter._ensure_agent()
    assert "feishu_docs_fetch" not in set(unauthenticated_agent.valid_tool_names)

    _write_lark_auth(fake_home)
    authenticated_agent = await adapter._ensure_agent()
    assert authenticated_agent is not unauthenticated_agent
    assert "feishu_docs_fetch" in set(authenticated_agent.valid_tool_names)

    (isolated_runtime_env / "config.json").write_text(
        json.dumps({"connectors": {"feishu": {"enabled": False}}}),
        encoding="utf-8",
    )
    disabled_agent = await adapter._ensure_agent()
    assert disabled_agent is not authenticated_agent
    assert "feishu_docs_fetch" not in set(disabled_agent.valid_tool_names)


def test_macos_pim_connector_enabled_flag_exposes_pim_tools(
    isolated_runtime_env,
    clean_connector_toolsets,
):
    _write_macos_pim_only_config(isolated_runtime_env)
    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    agent = adapter._build_agent()
    names = set(agent.valid_tool_names)

    assert "macos_pim_calendar_events_today" in names
    assert "macos_pim_reminders_create" in names


def test_macos_pim_calendar_toggle_filters_calendar_tools_only(
    isolated_runtime_env,
    clean_connector_toolsets,
):
    (isolated_runtime_env / "config.json").write_text(
        json.dumps({"connectors": {"calendar": {"enabled": False}}}),
        encoding="utf-8",
    )
    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    names = set(adapter._build_agent().valid_tool_names)

    assert MACOS_PIM_CALENDAR_TOOLS.isdisjoint(names)
    assert MACOS_PIM_REMINDER_TOOLS <= names
    assert "macos_pim_lists_summary" not in names


@pytest.mark.asyncio
async def test_cached_macapp_agent_refreshes_when_macos_pim_domain_changes(
    isolated_runtime_env,
    clean_connector_toolsets,
    fast_agent_for_connector_refresh,
):
    adapter = MacappStdioAdapter(PlatformConfig(enabled=True, token="test"))

    default_agent = await adapter._ensure_agent()
    default_names = set(default_agent.valid_tool_names)
    assert MACOS_PIM_CALENDAR_TOOLS <= default_names
    assert MACOS_PIM_REMINDER_TOOLS <= default_names

    (isolated_runtime_env / "config.json").write_text(
        json.dumps({"connectors": {"calendar": {"enabled": False}}}),
        encoding="utf-8",
    )
    calendar_disabled_agent = await adapter._ensure_agent()
    calendar_disabled_names = set(calendar_disabled_agent.valid_tool_names)

    assert calendar_disabled_agent is not default_agent
    assert MACOS_PIM_CALENDAR_TOOLS.isdisjoint(calendar_disabled_names)
    assert MACOS_PIM_REMINDER_TOOLS <= calendar_disabled_names
    assert "macos_pim_lists_summary" not in calendar_disabled_names


def test_trigger_and_hotkey_voice_features_are_off_by_default(monkeypatch):
    from gateway.platforms import macapp_stdio

    assert macapp_stdio._trigger_engine_enabled() is False
    assert macapp_stdio._hotkey_voice_enabled() is False

    monkeypatch.setenv("MIRA_TRIGGER_ENGINE_ENABLED", "1")
    monkeypatch.setenv("MIRA_HOTKEY_VOICE_ENABLED", "1")

    assert macapp_stdio._trigger_engine_enabled() is True
    assert macapp_stdio._hotkey_voice_enabled() is True
