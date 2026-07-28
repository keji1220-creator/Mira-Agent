from __future__ import annotations

from agent.run_profiles import (
    resolve_run_profile,
    resolve_run_profile_inventory,
    run_profile_tool_matrix,
    run_profile_tool_matrix_diagnostics,
)
from toolsets import resolve_multiple_toolsets


def _register_profile_matrix_tools():
    import tools.emit_surface_event_tool  # noqa: F401
    import tools.memory_search_tool  # noqa: F401
    import tools.semantic_memory_write_tool  # noqa: F401


def _register_connector_profile_tools():
    from tools.registry import registry

    from plugins.feishu import register_all as register_feishu
    from plugins.macos_pim import register_all as register_macos_pim
    from plugins.notion import register_all as register_notion
    from plugins.obsidian import register_all as register_obsidian

    register_feishu(registry)
    register_macos_pim(registry)
    register_notion(registry)
    register_obsidian(registry)


def test_resolves_known_memory_runtime_profiles():
    expected = {
        "chat",
        "hotkey_voice",
        "user_cron",
        "system_cron_ingest",
        "heartbeat",
        "trigger",
        "hourly_dream",
        "daily_dream",
    }

    resolved = {name: resolve_run_profile(name) for name in expected}

    assert set(resolved) == expected
    assert resolved["chat"].session_kind == "chat"
    assert resolved["hotkey_voice"].session_kind == "hotkey_voice"
    assert resolved["heartbeat"].visibility == "normal"
    assert resolved["heartbeat"].skip_memory is False
    assert resolved["hourly_dream"].visibility == "hidden"
    assert resolved["daily_dream"].visibility == "hidden"
    assert "cronjob" in resolved["daily_dream"].disabled_toolsets


def test_job_explicit_config_overrides_profile_defaults():
    job = {
        "model": "custom/model",
        "max_iterations": 3,
        "skip_memory": True,
        "enabled_toolsets": ["custom_tools"],
        "disabled_toolsets": ["messaging"],
        "metadata": {"session_kind": "daily_dream"},
    }

    profile = resolve_run_profile("daily_dream", job=job)

    assert profile.model == "custom/model"
    assert profile.max_iterations == 3
    assert profile.skip_memory is True
    assert profile.enabled_toolsets == ["custom_tools"]
    assert profile.disabled_toolsets == ["messaging"]


def test_user_cron_job_toolset_guess_does_not_narrow_chat_equivalent_profile():
    profile = resolve_run_profile(
        "user_cron",
        job={"enabled_toolsets": ["web", "search"]},
        entrypoint="cron",
    )

    assert profile.enabled_toolsets is None


def test_user_cron_internal_job_can_opt_into_toolset_override():
    profile = resolve_run_profile(
        "user_cron",
        job={
            "enabled_toolsets": ["terminal"],
            "metadata": {"allow_toolset_override": True},
        },
        entrypoint="cron",
    )

    assert profile.enabled_toolsets == ["terminal"]


def test_unknown_profile_falls_back_by_entrypoint():
    assert resolve_run_profile("something_new", entrypoint="cron").session_kind == "user_cron"
    assert resolve_run_profile("something_new", entrypoint="chat").session_kind == "chat"


def test_dream_profiles_resolve_memory_and_session_tools():
    import tools.memory_search_tool  # registers memory_search
    import tools.semantic_memory_write_tool  # registers semantic_memory_write

    for name in ("hourly_dream", "daily_dream"):
        profile = resolve_run_profile(name)
        tools = set(resolve_multiple_toolsets(profile.enabled_toolsets or []))

        assert {"memory", "memory_search", "semantic_memory_write", "session_search"} <= tools
        assert "cronjob" in (profile.disabled_toolsets or [])
        assert profile.visibility == "hidden"


def test_trigger_profile_uses_explicit_read_memory_allowlist():
    import tools.memory_search_tool  # registers memory_search
    import tools.semantic_memory_write_tool  # registers semantic_memory_write
    import tools.emit_surface_event_tool  # registers emit_surface_event

    profile = resolve_run_profile("trigger")
    tools = set(resolve_multiple_toolsets(profile.enabled_toolsets or []))

    assert {"memory", "session_search", "surface"} <= set(profile.enabled_toolsets or [])
    assert {
        "memory",
        "memory_search",
        "semantic_memory_write",
        "session_search",
        "emit_surface_event",
    } <= tools
    assert "cronjob" in (profile.disabled_toolsets or [])
    assert "send_message" not in tools
    assert "terminal" not in tools
    assert "read_file" not in tools


def test_heartbeat_can_emit_surface_events():
    import tools.emit_surface_event_tool  # registers emit_surface_event

    heartbeat = resolve_run_profile("heartbeat")
    inventory = resolve_run_profile_inventory("heartbeat")
    assert heartbeat.enabled_toolsets is None
    assert inventory.enabled_toolsets is None
    assert "emit_surface_event" in set(inventory.tool_names)


def test_user_cron_uses_chat_equivalent_runtime_tools():
    _register_profile_matrix_tools()

    user_cron = resolve_run_profile("user_cron")
    inventory = resolve_run_profile_inventory("user_cron")

    assert user_cron.enabled_toolsets is None
    assert inventory.enabled_toolsets is None
    assert user_cron.disabled_toolsets is None
    assert inventory.disabled_toolsets == ()
    assert {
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
        "memory_search",
        "session_search",
        "emit_surface_event",
        "skill_view",
        "browser_navigate",
        "vision_analyze",
        "image_generate",
    } <= set(inventory.tool_names)


def test_heartbeat_uses_chat_equivalent_runtime_tools():
    _register_profile_matrix_tools()

    heartbeat = resolve_run_profile("heartbeat")
    inventory = resolve_run_profile_inventory("heartbeat")

    assert heartbeat.enabled_toolsets is None
    assert inventory.enabled_toolsets is None
    assert heartbeat.disabled_toolsets is None
    assert inventory.disabled_toolsets == ()
    assert heartbeat.max_iterations == 4
    assert heartbeat.skip_memory is False
    assert {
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
        "memory_search",
        "session_search",
        "emit_surface_event",
        "skill_view",
        "browser_navigate",
        "vision_analyze",
        "image_generate",
    } <= set(inventory.tool_names)


def test_chat_profile_uses_full_runtime_instead_of_product_narrowing():
    _register_profile_matrix_tools()
    _register_connector_profile_tools()

    profile = resolve_run_profile("chat")
    inventory = resolve_run_profile_inventory("chat")
    tools = set(inventory.tool_names)

    assert profile.enabled_toolsets is None
    assert inventory.enabled_toolsets is None
    assert {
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
        "memory_search",
        "semantic_memory_write",
        "session_search",
        "emit_surface_event",
        "skill_view",
        "browser_navigate",
        "vision_analyze",
        "image_generate",
    } <= tools


def test_narrow_product_profiles_require_explicit_connector_config():
    _register_profile_matrix_tools()
    _register_connector_profile_tools()

    default_inventory = resolve_run_profile_inventory("trigger")
    assert {
        "feishu",
        "macos_pim",
        "notion",
        "obsidian",
    }.isdisjoint(set(default_inventory.enabled_toolsets or ()))

    inventory = resolve_run_profile_inventory(
        "trigger",
        config={
            "connectors": {
                "feishu": {"enabled": True},
                "macos_pim": {"enabled": True},
                "calendar": {"enabled": True},
                "reminders": {"enabled": True},
                "notion": {"enabled": True},
                "obsidian": {"enabled": True},
            },
        },
    )

    assert {
        "feishu",
        "macos_pim",
        "notion",
        "obsidian",
    } <= set(inventory.enabled_toolsets or ())
    assert {
        "feishu_docs_fetch",
        "feishu_send_message",
        "macos_pim_calendar_events_today",
        "macos_pim_reminders_create",
        "notion_query_database",
        "obsidian_create_note",
    } <= set(inventory.tool_names)


def test_run_profile_inventory_expands_toolsets_to_tool_names():
    import tools.emit_surface_event_tool  # registers emit_surface_event
    import tools.memory_search_tool  # registers memory_search

    inventory = resolve_run_profile_inventory("trigger")

    assert inventory.session_kind == "trigger"
    assert {"memory", "session_search", "surface"} <= set(
        inventory.enabled_toolsets or ()
    )
    assert inventory.disabled_toolsets == ("cronjob", "messaging", "clarify")
    assert {"memory", "memory_search", "session_search", "emit_surface_event"} <= set(
        inventory.tool_names
    )
    assert "cronjob" not in inventory.tool_names
    assert "send_message" not in inventory.tool_names


def test_run_profile_tool_matrix_covers_beta_session_kinds():
    _register_profile_matrix_tools()

    matrix = run_profile_tool_matrix()

    assert set(matrix) == {
        "chat",
        "hotkey_voice",
        "user_cron",
        "system_cron_ingest",
        "heartbeat",
        "trigger",
        "hourly_dream",
        "daily_dream",
    }
    assert matrix["system_cron_ingest"].tool_names == ()
    assert "cronjob" in matrix["user_cron"].tool_names
    assert "emit_surface_event" in matrix["user_cron"].tool_names
    assert "cronjob" in matrix["heartbeat"].tool_names
    assert "emit_surface_event" in matrix["heartbeat"].tool_names


def test_run_profile_tool_matrix_diagnostics_are_clean_for_beta_profiles():
    _register_profile_matrix_tools()

    diagnostics = run_profile_tool_matrix_diagnostics()

    assert set(diagnostics) == {
        "chat",
        "hotkey_voice",
        "user_cron",
        "system_cron_ingest",
        "heartbeat",
        "trigger",
        "hourly_dream",
        "daily_dream",
    }
    for kind, diagnostic in diagnostics.items():
        assert diagnostic.ok, (
            f"{kind}: missing={diagnostic.missing_required_tools} "
            f"leaked={diagnostic.leaked_disallowed_tools}"
        )


def test_autonomous_profiles_keep_write_and_execution_tools_out():
    _register_profile_matrix_tools()

    matrix = run_profile_tool_matrix()
    diagnostics = run_profile_tool_matrix_diagnostics()
    constrained_profiles = (
        "trigger",
        "hourly_dream",
        "daily_dream",
        "system_cron_ingest",
    )

    for kind in constrained_profiles:
        assert diagnostics[kind].leaked_disallowed_tools == ()

    heartbeat_tools = set(matrix["heartbeat"].tool_names)
    assert {
        "take_ui_snapshot",
        "click_element",
        "type_text",
        "keyboard_shortcut",
        "launch_app",
    }.isdisjoint(heartbeat_tools)
    assert matrix["system_cron_ingest"].tool_names == ()


def test_profiles_expose_required_memory_read_tools():
    _register_profile_matrix_tools()

    diagnostics = run_profile_tool_matrix_diagnostics()

    assert {
        "memory",
        "memory_search",
        "session_search",
    } <= set(diagnostics["chat"].required_tools)
    assert {
        "memory_search",
        "session_search",
        "semantic_memory_write",
    } <= set(diagnostics["trigger"].required_tools)
    assert {
        "memory",
        "memory_search",
        "session_search",
        "semantic_memory_write",
    } <= set(diagnostics["daily_dream"].required_tools)
