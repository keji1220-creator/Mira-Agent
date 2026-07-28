-- ============================================================
-- Focus Guardian Memory Provider — distilled-memory schema
-- 安全幂等：所有 CREATE 用 IF NOT EXISTS
-- 范围：L2 distilled (entities/commitments/digests/reflections/patterns) + audit
-- L1 raw 在 plugin code 里管 (jsonl per session / per source)
-- L3 core 在 ~/.focusguardian/memory/core/*.md / *.json (markdown / json file)
-- ============================================================

PRAGMA journal_mode=WAL;

-- Migration metadata
CREATE TABLE IF NOT EXISTS migration_meta (
  version TEXT PRIMARY KEY,
  applied_at INTEGER NOT NULL,
  description TEXT
);

-- ============================================================
-- L2 — entities (人/项目/文档/应用/topic/organization)
-- ============================================================
CREATE TABLE IF NOT EXISTS entities (
  entity_id TEXT PRIMARY KEY,
  type TEXT NOT NULL CHECK (type IN ('person', 'project', 'document', 'application', 'topic', 'organization')),
  canonical_name TEXT NOT NULL,
  aliases TEXT DEFAULT '[]',         -- JSON array
  attributes TEXT DEFAULT '{}',      -- JSON: type-specific 字段

  first_seen INTEGER NOT NULL,
  last_seen INTEGER NOT NULL,
  mention_count INTEGER DEFAULT 0,

  importance_score REAL DEFAULT 0,

  source_dialog_count INTEGER DEFAULT 0,
  source_screen_count INTEGER DEFAULT 0,
  source_connector_count INTEGER DEFAULT 0,

  embedding BLOB,
  deleted_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_entities_type ON entities(type);
CREATE INDEX IF NOT EXISTS idx_entities_last_seen ON entities(last_seen DESC);
CREATE INDEX IF NOT EXISTS idx_entities_importance ON entities(importance_score DESC);

-- FTS5 全文索引（canonical_name + aliases + attributes）
CREATE VIRTUAL TABLE IF NOT EXISTS entities_fts USING fts5(
  entity_id UNINDEXED,
  canonical_name, aliases, attributes,
  tokenize = 'porter unicode61'
);

-- entity → events 反向索引
CREATE TABLE IF NOT EXISTS entity_event_refs (
  entity_id TEXT NOT NULL,
  event_id TEXT NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('dialog', 'screen', 'connector')),
  ts INTEGER NOT NULL,
  PRIMARY KEY (entity_id, event_id, source)
);

CREATE INDEX IF NOT EXISTS idx_eer_ts ON entity_event_refs(entity_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_eer_source_ts ON entity_event_refs(source, ts DESC);

-- entity 关系图（人↔人 / 人↔项目）
CREATE TABLE IF NOT EXISTS entity_relations (
  from_entity TEXT NOT NULL,
  to_entity TEXT NOT NULL,
  relation_type TEXT NOT NULL,
  weight REAL DEFAULT 1.0,
  first_observed INTEGER,
  last_observed INTEGER,
  evidence TEXT DEFAULT '[]',
  PRIMARY KEY (from_entity, to_entity, relation_type)
);

-- ============================================================
-- L2 — commitments (承诺 lifecycle 状态机)
-- ============================================================
CREATE TABLE IF NOT EXISTS commitments (
  commitment_id TEXT PRIMARY KEY,
  text TEXT NOT NULL,                      -- 自然语言原文，永远不 paraphrase

  committer TEXT NOT NULL,                 -- 'user' | entity_id
  committee TEXT,                          -- entity_id of recipient

  committed_at INTEGER NOT NULL,
  due_at INTEGER,
  due_type TEXT CHECK (due_type IN ('soft_deadline', 'hard_deadline', 'open')),

  status TEXT NOT NULL DEFAULT 'open'
    CHECK (status IN ('open', 'in_progress', 'completed', 'failed', 'canceled', 'forgotten')),
  status_changed_at INTEGER,

  source TEXT NOT NULL CHECK (source IN ('dialog', 'screen', 'connector')),
  source_event_id TEXT NOT NULL,

  entities TEXT DEFAULT '[]',
  related_commitments TEXT DEFAULT '[]',

  evidence TEXT DEFAULT '[]',
  importance REAL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_comm_status_due ON commitments(status, due_at);
CREATE INDEX IF NOT EXISTS idx_comm_committer ON commitments(committer);

-- ============================================================
-- L2 — digests (multi-tier dream 产物)
-- ============================================================
CREATE TABLE IF NOT EXISTS digests (
  digest_id TEXT PRIMARY KEY,
  tier TEXT NOT NULL CHECK (tier IN ('micro', 'hourly', 'daily', 'weekly')),
  window_start INTEGER NOT NULL,
  window_end INTEGER NOT NULL,
  generated_at INTEGER NOT NULL,
  generated_by TEXT NOT NULL,

  summary TEXT,
  key_events TEXT DEFAULT '[]',

  user_state_distribution TEXT DEFAULT '{}',
  top_apps TEXT DEFAULT '[]',
  top_topics TEXT DEFAULT '[]',
  people_interacted TEXT DEFAULT '[]',
  commitments_made TEXT DEFAULT '[]',
  commitments_completed TEXT DEFAULT '[]',

  source_event_count_dialog INTEGER DEFAULT 0,
  source_event_count_screen INTEGER DEFAULT 0,
  source_event_count_connector INTEGER DEFAULT 0,

  embedding BLOB
);

CREATE INDEX IF NOT EXISTS idx_digest_tier_window ON digests(tier, window_start DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS digests_fts USING fts5(
  digest_id UNINDEXED,
  summary, top_topics,
  tokenize = 'porter unicode61'
);

-- ============================================================
-- L2 — patterns (周期性行为)
-- ============================================================
CREATE TABLE IF NOT EXISTS patterns (
  pattern_id TEXT PRIMARY KEY,
  description TEXT NOT NULL,

  day_of_week INTEGER,
  hour_range TEXT,

  trigger_app TEXT,
  trigger_state TEXT,

  observations INTEGER NOT NULL DEFAULT 0,
  confidence REAL,

  first_observed INTEGER,
  last_observed INTEGER,

  user_acked INTEGER DEFAULT 0,
  user_disputed INTEGER DEFAULT 0
);

-- ============================================================
-- L2 — reflections (待评估 ping 池 + 决策审计)
-- ============================================================
CREATE TABLE IF NOT EXISTS reflections (
  reflection_id TEXT PRIMARY KEY,
  generated_at INTEGER NOT NULL,

  trigger_type TEXT NOT NULL
    CHECK (trigger_type IN ('importance_accum', 'state_change', 'commitment_due',
                            'pattern_match', 'periodic_idle', 'external_event')),
  trigger_evidence TEXT,

  candidate_message TEXT,
  intent TEXT,
  urgency REAL,
  user_state_at_gen TEXT,

  decision TEXT NOT NULL DEFAULT 'pending'
    CHECK (decision IN ('pending', 'sent', 'suppressed', 'expired', 'deferred')),
  decision_at INTEGER,
  decision_reason TEXT,

  user_response TEXT
    CHECK (user_response IS NULL OR user_response IN ('engaged', 'dismissed', 'snoozed', 'angry', 'no_response')),
  user_response_at INTEGER,

  related_commitment TEXT,
  related_entities TEXT DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_refl_decision ON reflections(decision, generated_at DESC);
CREATE INDEX IF NOT EXISTS idx_refl_response ON reflections(user_response, generated_at DESC);

-- ============================================================
-- audit log (memory 修改追溯，user "我什么时候改过 X" 查询源)
-- ============================================================
CREATE TABLE IF NOT EXISTS audit_log (
  audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,                   -- 'add' | 'replace' | 'remove' | 'redact'
  target_table TEXT NOT NULL,
  target_id TEXT NOT NULL,
  detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_log(target_table, target_id);

-- ============================================================
-- Migration record
-- ============================================================
INSERT OR IGNORE INTO migration_meta(version, applied_at, description)
VALUES ('001_dialog_memory', strftime('%s', 'now') * 1000,
        'entities/entity_event_refs/entity_relations/commitments/digests/digests_fts/patterns/reflections/audit_log');
