-- Trace platform schema.
--
-- Owned by `agent-runtime/observability/`. Lives in the same SQLite file as
-- hermes_state (`~/.focusguardian/state.db` by default), but in a separate
-- namespace: every table here is prefixed `trace_`, `sp_`, `tool_sp_`,
-- `memory_`, `trigger_`, `active_`, or `notification_`. We do not modify any
-- table owned by hermes_state.SessionDB.
--
-- All CREATE statements are IF NOT EXISTS so re-running on an already-
-- initialized DB is a no-op (init_storage idempotency requirement).

-- ─────────────────────────────────────────────────────────────────────────
-- trace_sessions — one row per agent run (chat / cron / trigger / sub-agent
-- / eval). Both root sessions and sub-agent child sessions land here.
-- ─────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS trace_sessions (
    id TEXT PRIMARY KEY,                  -- session_id (free-form string; daemon-assigned)
    source TEXT NOT NULL,                 -- chat_voice / chat_text / cron_<job_id> / trigger_<rule_id> / subagent_<parent_sid> / eval_<case_id>
    parent_session_id TEXT,
    started_at_ms INTEGER NOT NULL,
    ended_at_ms INTEGER,
    outcome TEXT,                         -- success / failed / timeout / blocked / cancelled
    final_response_preview TEXT,          -- first 500 chars
    model TEXT,
    total_turns INTEGER,
    total_tool_calls INTEGER,
    total_input_tokens INTEGER,
    total_output_tokens INTEGER,
    total_cost_usd REAL,
    total_elapsed_ms INTEGER,
    sp_version_id INTEGER,                -- FK → sp_versions.id (root SP composite that this session used)
    memory_snapshot_id INTEGER,           -- FK → memory_snapshots.id
    trigger_rule_set_id INTEGER,          -- FK → trigger_rule_sets.id
    -- tool_sp_versions is a set per session — see trace_session_tool_sp_versions
    jsonl_path TEXT NOT NULL,             -- path relative to data_root (~/.focusguardian)
    jsonl_bytes INTEGER,
    FOREIGN KEY (parent_session_id) REFERENCES trace_sessions(id),
    FOREIGN KEY (sp_version_id) REFERENCES sp_versions(id),
    FOREIGN KEY (memory_snapshot_id) REFERENCES memory_snapshots(id),
    FOREIGN KEY (trigger_rule_set_id) REFERENCES trigger_rule_sets(id)
);
CREATE INDEX IF NOT EXISTS idx_trace_sessions_started ON trace_sessions(started_at_ms DESC);
CREATE INDEX IF NOT EXISTS idx_trace_sessions_source ON trace_sessions(source);
CREATE INDEX IF NOT EXISTS idx_trace_sessions_outcome ON trace_sessions(outcome);
CREATE INDEX IF NOT EXISTS idx_trace_sessions_parent ON trace_sessions(parent_session_id);

-- Per-session set of advertised tools and which description version each one
-- used. Decoupled from trace_sessions because the cardinality (~80 tools per
-- session) would otherwise blow up the main row.
CREATE TABLE IF NOT EXISTS trace_session_tool_sp_versions (
    session_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    tool_sp_version_id INTEGER NOT NULL,
    PRIMARY KEY (session_id, tool_name),
    FOREIGN KEY (session_id) REFERENCES trace_sessions(id),
    FOREIGN KEY (tool_sp_version_id) REFERENCES tool_sp_versions(id)
);

-- ─────────────────────────────────────────────────────────────────────────
-- trace_events_meta — one row per event. The *body* of the event lives in
-- the per-session JSONL file at trace_sessions.jsonl_path. We store an
-- offset here so the HTTP server can seek directly to a single event.
--
-- The reason for the split: query "all sessions where tool_x was called"
-- should be a SQL index lookup, not a JSONL scan. But we don't want to
-- duplicate the full body (which can be 50KB+ per LLM round trip) in SQLite.
-- ─────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS trace_events_meta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    turn_id INTEGER,
    type TEXT NOT NULL,                   -- session_start / turn_start / llm_request / llm_response / tool_call_start / tool_call_end / reverse_rpc / error / compaction_start / compaction_end / memory_write / skill_write / session_end / notification / sp_snapshot / tool_inventory / memory_snapshot / trigger_match / prompt_built / llm_stream_delta
    -- Hot query columns (NULLABLE; not all event types populate them):
    tool_name TEXT,
    tool_call_id TEXT,
    tool_ok INTEGER,                      -- 0 / 1 / NULL
    elapsed_ms INTEGER,
    request_count INTEGER,                -- retry hint for llm_request
    jsonl_byte_offset INTEGER NOT NULL,   -- offset of this event line in the session JSONL
    FOREIGN KEY (session_id) REFERENCES trace_sessions(id)
);
CREATE INDEX IF NOT EXISTS idx_trace_events_session_ts ON trace_events_meta(session_id, ts_ms);
CREATE INDEX IF NOT EXISTS idx_trace_events_type ON trace_events_meta(type);
CREATE INDEX IF NOT EXISTS idx_trace_events_tool ON trace_events_meta(tool_name) WHERE tool_name IS NOT NULL;

-- ─────────────────────────────────────────────────────────────────────────
-- Agent-editable component version tables (SP / Tool / Memory / Trigger).
--
-- Every save creates a new immutable row. `active_versions` (below) is the
-- one-row-per-(kind, subkey, source_filter) pointer table.
-- ─────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sp_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    layer_name TEXT NOT NULL,             -- e.g. "DEFAULT_AGENT_IDENTITY", "MEMORY_GUIDANCE", "PLATFORM_HINTS:macos"
    content TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    parent_version_id INTEGER,            -- previous version (diff base)
    status TEXT NOT NULL,                 -- 'draft' / 'active' / 'archived'
    author TEXT NOT NULL,                 -- 'user' / 'agent' / 'in_tree' / 'file_edit'
    note TEXT,                            -- commit message
    created_at_ms INTEGER NOT NULL,
    FOREIGN KEY (parent_version_id) REFERENCES sp_versions(id)
);
CREATE INDEX IF NOT EXISTS idx_sp_versions_layer ON sp_versions(layer_name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sp_versions_sha ON sp_versions(layer_name, content_sha256);

CREATE TABLE IF NOT EXISTS tool_sp_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool_name TEXT NOT NULL,
    description TEXT NOT NULL,
    schema_json TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    parent_version_id INTEGER,
    status TEXT NOT NULL,
    author TEXT NOT NULL,
    note TEXT,
    created_at_ms INTEGER NOT NULL,
    FOREIGN KEY (parent_version_id) REFERENCES tool_sp_versions(id)
);
CREATE INDEX IF NOT EXISTS idx_tool_sp_versions_name ON tool_sp_versions(tool_name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_tool_sp_versions_sha ON tool_sp_versions(tool_name, content_sha256);

CREATE TABLE IF NOT EXISTS memory_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- one row = one memory pack snapshot (MEMORY.md + USER.md + SOUL.md together)
    memory_md_content TEXT NOT NULL,
    user_md_content TEXT NOT NULL,
    soul_md_content TEXT NOT NULL,
    content_sha256 TEXT NOT NULL UNIQUE,
    parent_version_id INTEGER,
    status TEXT NOT NULL,
    author TEXT NOT NULL,
    note TEXT,
    created_at_ms INTEGER NOT NULL,
    FOREIGN KEY (parent_version_id) REFERENCES memory_snapshots(id)
);

CREATE TABLE IF NOT EXISTS trigger_rule_sets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    yaml_content TEXT NOT NULL,           -- triggers.yaml full text
    content_sha256 TEXT NOT NULL UNIQUE,
    parent_version_id INTEGER,
    status TEXT NOT NULL,
    author TEXT NOT NULL,
    note TEXT,
    created_at_ms INTEGER NOT NULL,
    FOREIGN KEY (parent_version_id) REFERENCES trigger_rule_sets(id)
);

-- ─────────────────────────────────────────────────────────────────────────
-- active_versions — one pointer per (kind, subkey, source_filter).
--
-- Lookup contract (encoded in storage.get_active_version):
--   1. Look up exact source match first (source_filter = source).
--   2. Then wildcard ('*').
--   3. If neither hits, caller falls back to the in-tree constant.
--
-- A/B rollouts use source_filter to scope a draft to a single source class.
-- ─────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS active_versions (
    kind TEXT NOT NULL,                   -- 'sp' / 'tool_sp' / 'memory_snapshot' / 'trigger_rule_set'
    subkey TEXT NOT NULL,                 -- sp: layer_name. tool_sp: tool_name. memory_snapshot: ''. trigger_rule_set: ''.
    source_filter TEXT NOT NULL,          -- '*' default, otherwise 'chat_voice' / 'cron_*' / 'trigger_feishu_*' / ...
    version_id INTEGER NOT NULL,
    rollout_pct INTEGER NOT NULL DEFAULT 100,
    activated_at_ms INTEGER NOT NULL,
    activated_by TEXT NOT NULL,
    PRIMARY KEY (kind, subkey, source_filter)
);

-- ─────────────────────────────────────────────────────────────────────────
-- notification_events — user-facing surfaces emitted by the agent. The
-- session that produced the surface (UN banner / TTS / pet bubble / inline
-- chat) leaves a row here so we can answer "did the user click?".
-- ─────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS notification_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    ts_ms INTEGER NOT NULL,
    surface TEXT NOT NULL,                -- un_banner / tts / pet_speech_bubble / inline_chat
    body_preview TEXT,
    user_action TEXT,                     -- delivered / clicked / dismissed / ignored / unknown
    FOREIGN KEY (session_id) REFERENCES trace_sessions(id)
);
CREATE INDEX IF NOT EXISTS idx_notification_ts ON notification_events(ts_ms DESC);

-- Schema-version meta: trace platform owns its own version counter so we
-- can ratchet independently of hermes_state's SCHEMA_VERSION.
CREATE TABLE IF NOT EXISTS trace_schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
