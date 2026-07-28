DROP TABLE IF EXISTS agent_sessions_fts;
DROP TABLE IF EXISTS agent_sessions;
DROP TABLE IF EXISTS reflections;
DROP TABLE IF EXISTS prompt_blobs;

INSERT OR IGNORE INTO migration_meta(version, applied_at, description)
VALUES ('003_drop_legacy_p4', strftime('%s', 'now') * 1000,
        'drop legacy reflections / agent_sessions / agent_sessions_fts / prompt_blobs');
