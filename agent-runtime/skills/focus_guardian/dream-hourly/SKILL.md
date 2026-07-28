---
name: focus_guardian/dream-hourly
description: "Mira hourly dream worker. Mira run that consolidates recent session, connector, and screen-summary evidence into L2 memory."
version: 0.2.0
metadata:
  hermes:
    tags: [focus_guardian, dream, hourly, memory]
    related_skills:
      - focus_guardian/heartbeat
      - focus_guardian/dream-daily
    cron:
      timezone: local
      jitter_seconds: 60
---

# Mira Dream Hourly

Hourly dream is a Mira worker. It is scheduled by cron, resolved through the
`hourly_dream` RunProfile, and uses bounded memory/session tools.

## Runtime Contract

Official path:

```text
cron -> RunProfile(hourly_dream) -> Hermes AIAgent
     -> session_search / memory_search / semantic_memory_write
```

Removed Agent tool path:

```text
fg_run_dream_* as registered Focus Guardian tool
```

Managed cron prompts must not ask the Agent to call the former dream entry
tool. Legacy direct backfill/debug helpers are outside this Agent tool
contract.

## Responsibility

Hourly dream is a short-cycle memory compressor.

It reads:

- recent session promotion records;
- recent Feishu / Calendar / Reminders L2 deltas;
- screen summaries;
- recent L2 graph and semantic updates.

It writes:

- `hourly_digest` semantic records;
- small, provenance-backed L2 semantic records when evidence is strong.

It must not write:

- `MEMORY.md`;
- `USER.md`;
- `SOUL.md`;
- people/project/commitment graph facts inferred only from screen frames.

## Tool Boundary

Allowed tool categories should be provided by the `hourly_dream` RunProfile:

- `session_search` for raw session evidence;
- `memory_search` for existing L2/L3 context;
- `semantic_memory_write` for L2 records.

Hourly dream should not receive broad Focus Guardian wrapper tools as the normal
path.

## Output Contract

The durable output is memory state, not a user notification.

Expected result:

- write an `hourly_digest` or skip with a structured no-op;
- preserve provenance for all L2 records;
- leave user-facing delivery decisions to heartbeat/product surfaces.

## See Also

- [Run profiles](../../../agent/run_profiles.py)
- [Cron scheduler](../../../cron/scheduler.py)
- [Architecture overview](../../../../ARCHITECTURE.md)
