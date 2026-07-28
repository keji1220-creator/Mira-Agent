-- Episodic memory schema for Focus Guardian (Tier 2 memory).
--
-- Lives in a separate SQLite DB (~/.focusguardian/episodic.db) so that the
-- vendored hermes-agent (agent-runtime/) can bump its own internal schema
-- without breaking us. We intentionally do NOT share hermes' DB.
--
-- Producers:
--   * Mac Swift app posts AX / screenshot polls via the fg_tool callback,
--     which lands in plugins/focus_guardian/episodic_writer.write_screen_event.
--   * Cognition / analysis layer writes derived energy_events on top.
--
-- Consumers:
--   * The hermes agent calls the search_screen_history tool (FTS5 lookup).

-- ---------------------------------------------------------------------------
-- Raw event stream (high-frequency, append-only).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS screen_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,                    -- unix seconds with ms decimals
    source TEXT NOT NULL,                -- 'ax' | 'screenshot' | 'app_switch' | 'window_focus'
    frontmost_app TEXT,                  -- e.g. "TextEdit"
    bundle_id TEXT,                      -- e.g. "com.apple.TextEdit"
    window_title TEXT,
    ax_summary TEXT,                     -- JSON: {role, focused_element, key_elements: [...]}
    screenshot_path TEXT,                -- optional path on disk
    additional_meta TEXT                 -- JSON blob for misc fields
);

CREATE INDEX IF NOT EXISTS idx_screen_events_ts ON screen_events(ts DESC);
CREATE INDEX IF NOT EXISTS idx_screen_events_app ON screen_events(frontmost_app);

-- ---------------------------------------------------------------------------
-- FTS5 index (trigram tokenizer -- works on CJK substrings).
-- ---------------------------------------------------------------------------
CREATE VIRTUAL TABLE IF NOT EXISTS screen_events_fts USING fts5(
    window_title,
    ax_summary,
    content='screen_events',
    content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS screen_events_fts_insert AFTER INSERT ON screen_events BEGIN
    INSERT INTO screen_events_fts(rowid, window_title, ax_summary)
    VALUES (new.id, new.window_title, new.ax_summary);
END;

CREATE TRIGGER IF NOT EXISTS screen_events_fts_delete AFTER DELETE ON screen_events BEGIN
    INSERT INTO screen_events_fts(screen_events_fts, rowid, window_title, ax_summary)
    VALUES ('delete', old.id, old.window_title, old.ax_summary);
END;

CREATE TRIGGER IF NOT EXISTS screen_events_fts_update AFTER UPDATE ON screen_events BEGIN
    INSERT INTO screen_events_fts(screen_events_fts, rowid, window_title, ax_summary)
    VALUES ('delete', old.id, old.window_title, old.ax_summary);
    INSERT INTO screen_events_fts(rowid, window_title, ax_summary)
    VALUES (new.id, new.window_title, new.ax_summary);
END;

-- ---------------------------------------------------------------------------
-- Derived events (output of analysis -- low frequency, semantic).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS energy_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    type TEXT NOT NULL,                  -- 'flow_start' | 'flow_break' | 'distraction' | 'app_switch_burst'
    confidence REAL,
    duration_seconds REAL,
    payload_json TEXT,
    parent_event_id INTEGER REFERENCES energy_events(id)
);

CREATE INDEX IF NOT EXISTS idx_energy_events_ts ON energy_events(ts DESC);
CREATE INDEX IF NOT EXISTS idx_energy_events_type ON energy_events(type);

-- ---------------------------------------------------------------------------
-- Bookkeeping: track when consolidation skill last ran. The skill reads
-- last_run_ts to decide which window of events to distill.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS consolidation_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),  -- singleton row
    last_run_ts REAL,
    last_run_summary TEXT
);

INSERT OR IGNORE INTO consolidation_state (id, last_run_ts, last_run_summary)
VALUES (1, NULL, NULL);
