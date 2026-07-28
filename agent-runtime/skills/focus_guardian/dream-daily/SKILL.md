---
name: focus_guardian/dream-daily
description: "Mira daily dream worker. Mira run that compiles stable L2 memory into MEMORY.md and USER.md through native memory policy."
version: 0.2.0
metadata:
  hermes:
    tags: [focus_guardian, dream, daily, memory]
    related_skills:
      - focus_guardian/heartbeat
      - focus_guardian/dream-hourly
    cron:
      timezone: local
      jitter_seconds: 300
---

# Mira Dream Daily

Daily dream is a Mira worker. It is scheduled by cron, resolved through
the `daily_dream` RunProfile, and writes long-term memory only through the native
Hermes memory tool and memory write policy.

## Runtime Contract

Official path:

```text
cron -> RunProfile(daily_dream) -> Hermes AIAgent
     -> session_search / memory_search / semantic_memory_write / native memory tool
```

Removed Agent tool path:

```text
fg_run_dream_* as registered Focus Guardian tool
```

Managed cron prompts must not ask the Agent to call the former dream entry
tool. Legacy direct backfill/debug helpers are outside this Agent tool
contract.

## Responsibility

Daily dream is the long-term memory compiler.

It reads:

- L2 semantic records;
- L2 graph records;
- screen summaries;
- hourly digests;
- current `MEMORY.md` and `USER.md`;
- raw session evidence through `session_search` when provenance needs checking.

It writes:

- `daily_summary` semantic records;
- lifecycle updates for L2 records when needed;
- high-confidence patches to `MEMORY.md` / `USER.md` through the native
  `memory` tool.

It must not write:

- `SOUL.md`;
- final markdown files outside the native memory policy;
- source-system tasks or a new TODO truth source.

## Tool Boundary

Allowed tool categories should be provided by the `daily_dream` RunProfile:

- `session_search` for original session evidence;
- `memory_search` for durable memory and L2 context;
- `semantic_memory_write` for L2 records;
- native `memory` tool (implemented by `tools/memory_tool.py`) for
  policy-checked L3 writes.

Daily dream should not receive broad Focus Guardian wrapper tools as the normal
path.

## Output Contract

The durable output is memory state, not a user notification.

Expected result:

- write a `daily_summary`;
- apply only high-confidence `MEMORY.md` / `USER.md` patches through policy;
- audit skipped, invalid, or low-confidence patches;
- keep `SOUL.md` unchanged.

## See Also

- [Run profiles](../../../agent/run_profiles.py)
- [Cron scheduler](../../../cron/scheduler.py)
- [Architecture overview](../../../../ARCHITECTURE.md)
