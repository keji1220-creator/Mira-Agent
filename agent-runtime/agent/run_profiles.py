"""Runtime profile resolution for Hermes/Mira agent runs.

Run profiles are a thin mapping layer: they translate a session/run kind into
the kwargs Hermes already passes to ``AIAgent``. They do not own sessions and
do not create a second agent framework.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping


CRON_DISABLED_TOOLSETS = ["cronjob", "messaging", "clarify"]
_TOOL_REGISTRY_DISCOVERED = False

# Chat, user cron and heartbeat keep the full default tool path. Product
# narrowing is limited to bounded helper runs.
PRODUCT_PROFILE_KINDS = frozenset({"hotkey_voice", "trigger"})
PRODUCT_BASE_TOOLSETS = ("memory", "session_search", "surface")
PRODUCT_CONNECTOR_TOOLSETS = ("feishu", "macos_pim", "notion", "obsidian")
COMPUTER_USE_TOOL_NAMES = (
    "take_ui_snapshot",
    "click_element",
    "type_text",
    "keyboard_shortcut",
    "launch_app",
)


@dataclass(frozen=True)
class ResolvedRunProfile:
    session_kind: str
    visibility: str = "normal"
    enabled_toolsets: list[str] | None = None
    disabled_toolsets: list[str] | None = None
    model: str | None = None
    max_iterations: int | None = None
    skip_memory: bool | None = None
    ephemeral_system_prompt: str | None = None


@dataclass(frozen=True)
class RunProfileToolInventory:
    session_kind: str
    visibility: str
    enabled_toolsets: tuple[str, ...] | None
    disabled_toolsets: tuple[str, ...]
    tool_names: tuple[str, ...]


@dataclass(frozen=True)
class RunProfileToolDiagnostics:
    session_kind: str
    required_tools: tuple[str, ...]
    disallowed_tools: tuple[str, ...]
    missing_required_tools: tuple[str, ...]
    leaked_disallowed_tools: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.missing_required_tools and not self.leaked_disallowed_tools


_REQUIRED_TOOLS_BY_PROFILE: dict[str, tuple[str, ...]] = {
    "chat": ("memory", "memory_search", "session_search", "emit_surface_event"),
    "hotkey_voice": (
        "memory",
        "memory_search",
        "session_search",
        "emit_surface_event",
    ),
    "user_cron": (
        "memory",
        "memory_search",
        "session_search",
        "emit_surface_event",
    ),
    "system_cron_ingest": (),
    "heartbeat": (
        "memory",
        "memory_search",
        "session_search",
        "emit_surface_event",
    ),
    "trigger": (
        "memory",
        "memory_search",
        "semantic_memory_write",
        "session_search",
        "emit_surface_event",
    ),
    "hourly_dream": (
        "memory",
        "memory_search",
        "semantic_memory_write",
        "session_search",
    ),
    "daily_dream": (
        "memory",
        "memory_search",
        "semantic_memory_write",
        "session_search",
    ),
}


_DISALLOWED_TOOLS_BY_PROFILE: dict[str, tuple[str, ...]] = {
    "system_cron_ingest": ("*",),
    "chat": COMPUTER_USE_TOOL_NAMES,
    "hotkey_voice": COMPUTER_USE_TOOL_NAMES,
    "heartbeat": COMPUTER_USE_TOOL_NAMES,
    "user_cron": COMPUTER_USE_TOOL_NAMES,
    "trigger": COMPUTER_USE_TOOL_NAMES,
    "hourly_dream": COMPUTER_USE_TOOL_NAMES,
    "daily_dream": COMPUTER_USE_TOOL_NAMES,
}


_PROFILE_DEFAULTS: dict[str, ResolvedRunProfile] = {
    "chat": ResolvedRunProfile(
        session_kind="chat",
        visibility="normal",
        disabled_toolsets=None,
        skip_memory=None,
    ),
    "hotkey_voice": ResolvedRunProfile(
        session_kind="hotkey_voice",
        visibility="normal",
        disabled_toolsets=None,
        skip_memory=None,
    ),
    "user_cron": ResolvedRunProfile(
        session_kind="user_cron",
        visibility="normal",
        enabled_toolsets=None,
        disabled_toolsets=None,
        skip_memory=False,
    ),
    "system_cron_ingest": ResolvedRunProfile(
        session_kind="system_cron_ingest",
        visibility="hidden",
        enabled_toolsets=[],
        disabled_toolsets=CRON_DISABLED_TOOLSETS,
        skip_memory=True,
    ),
    "heartbeat": ResolvedRunProfile(
        session_kind="heartbeat",
        visibility="normal",
        enabled_toolsets=None,
        disabled_toolsets=None,
        max_iterations=4,
        skip_memory=False,
    ),
    "trigger": ResolvedRunProfile(
        session_kind="trigger",
        visibility="normal",
        enabled_toolsets=None,
        disabled_toolsets=CRON_DISABLED_TOOLSETS,
        skip_memory=False,
    ),
    "hourly_dream": ResolvedRunProfile(
        session_kind="hourly_dream",
        visibility="hidden",
        enabled_toolsets=["memory", "session_search"],
        disabled_toolsets=CRON_DISABLED_TOOLSETS,
        max_iterations=8,
        skip_memory=False,
    ),
    "daily_dream": ResolvedRunProfile(
        session_kind="daily_dream",
        visibility="hidden",
        enabled_toolsets=["memory", "session_search"],
        disabled_toolsets=CRON_DISABLED_TOOLSETS,
        max_iterations=12,
        skip_memory=False,
    ),
}


def resolve_run_profile(
    session_kind: str | None,
    *,
    job: Mapping[str, Any] | None = None,
    entrypoint: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> ResolvedRunProfile:
    """Resolve an agent run profile into existing ``AIAgent`` kwargs.

    ``config`` is accepted for forward compatibility and to keep callers from
    needing another resolver when platform-level defaults are wired in.
    """
    _ = config
    kind = _normalize_kind(session_kind)
    if kind not in _PROFILE_DEFAULTS:
        kind = "user_cron" if str(entrypoint or "").lower() == "cron" else "chat"
    profile = _apply_product_toolset_defaults(_PROFILE_DEFAULTS[kind], config or {})
    return _apply_job_overrides(profile, job or {})


def known_session_kinds() -> tuple[str, ...]:
    return tuple(_PROFILE_DEFAULTS.keys())


def resolve_run_profile_inventory(
    session_kind: str | None,
    *,
    job: Mapping[str, Any] | None = None,
    entrypoint: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> RunProfileToolInventory:
    """Resolve a run profile into a read-only tool matrix row.

    This mirrors ``model_tools.get_tool_definitions`` at the tool-name level
    without probing availability or returning mutable schema objects.
    """
    profile = resolve_run_profile(
        session_kind,
        job=job,
        entrypoint=entrypoint,
        config=config,
    )
    enabled = (
        tuple(profile.enabled_toolsets)
        if profile.enabled_toolsets is not None
        else None
    )
    disabled = tuple(profile.disabled_toolsets or ())
    tool_names = _resolve_profile_tool_names(profile)
    return RunProfileToolInventory(
        session_kind=profile.session_kind,
        visibility=profile.visibility,
        enabled_toolsets=enabled,
        disabled_toolsets=disabled,
        tool_names=tool_names,
    )


def run_profile_tool_matrix(
    session_kinds: tuple[str, ...] | list[str] | None = None,
) -> dict[str, RunProfileToolInventory]:
    """Return read-only tool inventories keyed by session kind."""
    kinds = tuple(session_kinds) if session_kinds is not None else known_session_kinds()
    return {
        kind: resolve_run_profile_inventory(kind)
        for kind in kinds
    }


def run_profile_tool_matrix_diagnostics(
    session_kinds: tuple[str, ...] | list[str] | None = None,
) -> dict[str, RunProfileToolDiagnostics]:
    """Return required/missing/disallowed tool diagnostics by session kind."""
    matrix = run_profile_tool_matrix(session_kinds)
    diagnostics: dict[str, RunProfileToolDiagnostics] = {}
    for kind, inventory in matrix.items():
        required = _REQUIRED_TOOLS_BY_PROFILE.get(kind, ())
        disallowed = _DISALLOWED_TOOLS_BY_PROFILE.get(kind, ())
        tools = set(inventory.tool_names)
        if disallowed == ("*",):
            leaked = inventory.tool_names
        else:
            leaked = tuple(tool for tool in disallowed if tool in tools)
        missing = tuple(tool for tool in required if tool not in tools)
        diagnostics[kind] = RunProfileToolDiagnostics(
            session_kind=kind,
            required_tools=required,
            disallowed_tools=disallowed,
            missing_required_tools=missing,
            leaked_disallowed_tools=leaked,
        )
    return diagnostics


def _normalize_kind(kind: str | None) -> str:
    return str(kind or "").strip().lower()


def _resolve_profile_tool_names(profile: ResolvedRunProfile) -> tuple[str, ...]:
    _ensure_tool_registry_discovered()

    from toolsets import get_all_toolsets, resolve_multiple_toolsets

    if profile.enabled_toolsets is not None:
        included_toolsets = list(profile.enabled_toolsets)
    else:
        included_toolsets = list(get_all_toolsets().keys())

    included = set(resolve_multiple_toolsets(included_toolsets))
    disabled = set(resolve_multiple_toolsets(list(profile.disabled_toolsets or [])))
    return tuple(sorted(included - disabled))


def _ensure_tool_registry_discovered() -> None:
    global _TOOL_REGISTRY_DISCOVERED
    if _TOOL_REGISTRY_DISCOVERED:
        return
    try:
        from tools.registry import discover_builtin_tools

        discover_builtin_tools()
    except Exception:
        return
    _TOOL_REGISTRY_DISCOVERED = True


def _apply_product_toolset_defaults(
    profile: ResolvedRunProfile,
    config: Mapping[str, Any],
) -> ResolvedRunProfile:
    if profile.session_kind not in PRODUCT_PROFILE_KINDS:
        return profile
    return replace(
        profile,
        enabled_toolsets=_default_product_toolsets(config),
    )


def _default_product_toolsets(config: Mapping[str, Any]) -> list[str]:
    _ensure_product_connector_toolsets_discovered()
    toolsets = list(PRODUCT_BASE_TOOLSETS)
    toolsets.extend(_enabled_product_connector_toolsets(config))
    return toolsets


def _ensure_product_connector_toolsets_discovered() -> None:
    try:
        from tools.registry import registry
    except Exception:
        return

    registrars = (
        ("plugins.feishu", "register_all"),
        ("plugins.macos_pim", "register_all"),
        ("plugins.notion", "register_all"),
        ("plugins.obsidian", "register_all"),
    )
    for module_name, attr in registrars:
        try:
            module = __import__(module_name, fromlist=[attr])
            getattr(module, attr)(registry)
        except Exception:
            continue


def _enabled_product_connector_toolsets(config: Mapping[str, Any]) -> list[str]:
    try:
        from tools.registry import registry
        registered = set(registry.get_registered_toolset_names())
    except Exception:
        registered = set()
    return [
        toolset
        for toolset in PRODUCT_CONNECTOR_TOOLSETS
        if toolset in registered and _connector_toolset_enabled(config, toolset)
    ]


def _connector_toolset_enabled(config: Mapping[str, Any], toolset: str) -> bool:
    connectors = config.get("connectors") if isinstance(config, Mapping) else None
    if not isinstance(connectors, Mapping):
        return False

    def enabled(connector_id: str) -> bool:
        value = connectors.get(connector_id)
        if isinstance(value, Mapping) and "enabled" in value:
            return bool(value.get("enabled"))
        return False

    if toolset == "macos_pim":
        return enabled("macos_pim") and (
            enabled("calendar") or enabled("reminders")
        )
    return enabled(toolset)


def _apply_job_overrides(
    profile: ResolvedRunProfile,
    job: Mapping[str, Any],
) -> ResolvedRunProfile:
    updates: dict[str, Any] = {}
    if "enabled_toolsets" in job and job.get("enabled_toolsets") is not None:
        metadata = job.get("metadata") if isinstance(job.get("metadata"), Mapping) else {}
        allow_toolset_override = bool(metadata.get("allow_toolset_override"))
        if profile.session_kind not in {"heartbeat", "user_cron"} or allow_toolset_override:
            updates["enabled_toolsets"] = list(job.get("enabled_toolsets") or [])
    if "disabled_toolsets" in job and job.get("disabled_toolsets") is not None:
        updates["disabled_toolsets"] = list(job.get("disabled_toolsets") or [])
    if job.get("model"):
        updates["model"] = str(job.get("model"))
    if job.get("max_iterations") is not None:
        updates["max_iterations"] = int(job.get("max_iterations"))
    if job.get("skip_memory") is not None:
        updates["skip_memory"] = bool(job.get("skip_memory"))
    if job.get("ephemeral_system_prompt"):
        updates["ephemeral_system_prompt"] = str(job.get("ephemeral_system_prompt"))
    if not updates:
        return profile
    return replace(profile, **updates)
