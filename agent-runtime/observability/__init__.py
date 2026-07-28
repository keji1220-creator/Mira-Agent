"""Trace platform observability package.

This package owns:
- SQLite schema for trace sessions / events meta / agent-editable component
  versions (SP / tool description / memory snapshot / trigger rule set).
- Storage primitives (pure functions) for inserting versions, recording trace
  sessions / events, and resolving the active version for a given kind +
  source filter.
- Path conventions for live + archive JSONL trace files under
  ``~/.focusguardian/traces/``.

The public API below exposes storage, tracing, HTTP and editor integration
primitives used by the runtime.
"""

from observability.bootstrap import bootstrap_in_tree_versions
from observability.bootstrap_sync import (
    sync_in_tree_constants_to_sp_versions,
    sync_in_tree_tool_descriptions_to_tool_sp_versions,
    sync_user_memory_pack_to_memory_snapshots,
    sync_user_triggers_yaml_to_trigger_rule_sets,
)
from observability.paths import (
    DEFAULT_DATA_ROOT,
    archive_root,
    jsonl_path_for,
    live_root,
    source_bucket,
    traces_root,
)
from observability.storage import (
    SCHEMA_FILE,
    SOURCE_FILTER_ANY,
    activate_version,
    archive_sp,
    archive_tool_sp,
    get_active_version,
    get_sp_version,
    get_tool_sp_version,
    init_storage,
    insert_sp_draft,
    insert_tool_sp_draft,
    insert_version,
    list_sp_history,
    list_sp_layers,
    list_tool_sp_history,
    list_tool_sp_tools,
    promote_sp,
    promote_tool_sp,
    record_event_meta,
    record_trace_session,
    record_trace_session_tool_versions,
    update_trace_session_end,
)
from observability.emitter import (
    TraceEmitter,
    get_tracer,
    init_tracer,
)
from observability.api import (
    DEFAULT_HOST as API_DEFAULT_HOST,
    DEFAULT_PORT as API_DEFAULT_PORT,
    build_server as build_api_server,
    shutdown_server as shutdown_api_server,
    start_api_server,
)
from observability.version_change_hook import (
    VersionChangeEvent,
    notify_active_version_change,
    register_default_subscribers,
    subscribe,
    unsubscribe,
)

__all__ = [
    "API_DEFAULT_HOST",
    "API_DEFAULT_PORT",
    "DEFAULT_DATA_ROOT",
    "SCHEMA_FILE",
    "SOURCE_FILTER_ANY",
    "TraceEmitter",
    "VersionChangeEvent",
    "activate_version",
    "archive_root",
    "archive_sp",
    "archive_tool_sp",
    "bootstrap_in_tree_versions",
    "build_api_server",
    "get_active_version",
    "get_sp_version",
    "get_tool_sp_version",
    "get_tracer",
    "init_storage",
    "init_tracer",
    "insert_sp_draft",
    "insert_tool_sp_draft",
    "insert_version",
    "jsonl_path_for",
    "list_sp_history",
    "list_sp_layers",
    "list_tool_sp_history",
    "list_tool_sp_tools",
    "live_root",
    "notify_active_version_change",
    "promote_sp",
    "promote_tool_sp",
    "record_event_meta",
    "record_trace_session",
    "record_trace_session_tool_versions",
    "register_default_subscribers",
    "shutdown_api_server",
    "source_bucket",
    "start_api_server",
    "subscribe",
    "sync_in_tree_constants_to_sp_versions",
    "sync_in_tree_tool_descriptions_to_tool_sp_versions",
    "sync_user_memory_pack_to_memory_snapshots",
    "sync_user_triggers_yaml_to_trigger_rule_sets",
    "traces_root",
    "unsubscribe",
    "update_trace_session_end",
]
