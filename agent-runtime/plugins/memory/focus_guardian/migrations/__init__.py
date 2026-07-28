"""FG memory migrations.

SQL migrations: ``*.sql`` 文件按 lexical order 由 ``DistilledStore._apply_migrations``
统一跑 (CREATE IF NOT EXISTS 保证 idempotent)。

Python migrations: 文件级别 (e.g. user_model.md → USER.md 合并),由 FG
provider initialize() 调用对应 ``run_migration(...)``。每个 migration 必须
idempotent ── 跑 N 次跟跑 1 次结果一致。
"""
