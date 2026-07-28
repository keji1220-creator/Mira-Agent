"""Tests for the L2 memory query API (schema / store / query).

Each test isolates the DB to a tempdir — no test ever touches the
user's real ~/.focusguardian/memory tree. We rely on either an
explicit `db_path=` to MemoryStore or on monkeypatching FG_DATA_ROOT
combined with reset_default_store() to scrub the cached default.
"""
