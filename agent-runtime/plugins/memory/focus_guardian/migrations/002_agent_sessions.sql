-- ============================================================
-- Agent-session schema
-- agent_sessions: helper LLM calls captured with transcript and outcome
-- prompt_blobs: deduplicated storage for repeated system prompts
-- ALTER reflections / digests: FK to the agent_session that produced them
-- 安全幂等：所有 CREATE 用 IF NOT EXISTS；ALTER 容错（SQLite 不支持 IF NOT EXISTS on ADD COLUMN）
-- ============================================================

-- ============================================================
-- prompt_blobs — dedup store for system prompts (and large input payloads)
-- ============================================================
-- Repeated system prompts are stored once and referenced by SHA-256 hash.
--
-- Convention: callers compute hash externally and INSERT OR IGNORE before
-- writing the agent_sessions row. Read path: JOIN on prompt_hash.
CREATE TABLE IF NOT EXISTS prompt_blobs (
  blob_hash TEXT PRIMARY KEY,           -- 'sha256:<hex64>'
  content TEXT NOT NULL,
  byte_size INTEGER NOT NULL,
  first_seen INTEGER NOT NULL,
  last_seen INTEGER NOT NULL,
  ref_count INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_prompt_blobs_last_seen ON prompt_blobs(last_seen DESC);

-- ============================================================
-- agent_sessions — one row per hermes/helper LLM call
-- ============================================================
-- session_type 命名空间:
--   'user_dialog'              → mac-app 主对话每次 user→agent 闭环
--   'helper.dream_hourly'      → Hourly Dream
--   'helper.dream_daily'       → Daily Dream
--   'helper.entity_extractor'  → entity 抽取 (mac-app sidebar 默认隐藏)
--   'helper.<name>'            → other helper sessions
--
-- outcome:
--   'completed'  → LLM 正常返回
--   'error'      → 调用失败 / 解析失败 / API 错误
--
-- messages: pre-seeded message stack (JSON array of {role, content}) — set by
--   completed helper calls so the daemon can load the history.
CREATE TABLE IF NOT EXISTS agent_sessions (
  session_id TEXT PRIMARY KEY,
  session_type TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  duration_ms INTEGER,                  -- LLM round-trip; null for pre-seeded sessions

  -- 大 SP 走 prompt_blobs；input/response 直存因为通常每次都不同（dedup 收益小）
  prompt_hash TEXT,                     -- → prompt_blobs(blob_hash)
  input_payload TEXT,                   -- the 'user message' shipped to AIAgent
  response TEXT,                        -- raw LLM response text
  parsed_output TEXT,

  model TEXT,                           -- e.g. 'doubao-seed-2-0-lite-260428'
  outcome TEXT NOT NULL DEFAULT 'completed',
  error TEXT,                           -- non-null only when outcome='error'

  trigger_type TEXT,                    -- 'commitment_due' / 'state_change' / ...
  trigger_evidence TEXT,                -- JSON

  -- 跨表关联
  parent_session_id TEXT,               -- nesting (extractor → user_dialog turn)
  related_reflection_id TEXT,
  related_digest_id TEXT,               -- Dream → 关联到 digests.digest_id

  -- 可继续聊的会话
  messages_history TEXT NOT NULL DEFAULT '[]',  -- JSON array of {role, content}
  -- last user/agent activity for sidebar sort + retention
  last_active_at INTEGER NOT NULL,

  -- UI surface flag — 是否在 sidebar SessionList 默认展示
  surface INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_agent_sessions_created ON agent_sessions(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_sessions_type_created ON agent_sessions(session_type, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_sessions_surface ON agent_sessions(surface, last_active_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_sessions_parent ON agent_sessions(parent_session_id);
CREATE INDEX IF NOT EXISTS idx_agent_sessions_outcome ON agent_sessions(outcome, created_at DESC);

-- FTS5 search over input/response/parsed_output — for SessionList search box (v1)
CREATE VIRTUAL TABLE IF NOT EXISTS agent_sessions_fts USING fts5(
  session_id UNINDEXED,
  input_payload, response, parsed_output,
  tokenize = 'porter unicode61'
);

-- ============================================================
-- reflections / digests: FK back to producer agent_session
-- ============================================================
-- SQLite ALTER TABLE ADD COLUMN doesn't support IF NOT EXISTS, so we wrap
-- in a defensive "try INSERT into pragma_table_info-derived guard" trick.
-- The Python migration runner (DistilledStore._apply_migrations) catches
-- "duplicate column name" and treats it as already-applied.

ALTER TABLE reflections ADD COLUMN trigger_session_id TEXT;
ALTER TABLE digests     ADD COLUMN dream_session_id   TEXT;

-- ============================================================
-- Migration record
-- ============================================================
INSERT OR IGNORE INTO migration_meta(version, applied_at, description)
VALUES ('002_agent_sessions', strftime('%s', 'now') * 1000,
        'agent_sessions / prompt_blobs / FK from reflections+digests');
