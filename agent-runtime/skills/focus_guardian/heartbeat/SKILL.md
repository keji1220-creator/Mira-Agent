---
name: focus_guardian/heartbeat
description: "Mira heartbeat worker. Cron-awakened Mira run: no-op returns heartbeat_ok; meaningful runs work normally and may additionally emit a surface event."
version: 0.2.0
metadata:
  hermes:
    tags: [focus_guardian, heartbeat, proactive]
    related_skills:
      - focus_guardian/dream-hourly
      - focus_guardian/dream-daily
    cron:
      timezone: local
      jitter_seconds: 60
---

# Mira Heartbeat

Heartbeat is a cron-awakened Mira run with special semantics: it wakes up
periodically, reads bounded context, and decides whether there is anything worth
attention.

The product contract is intentionally small:

```text
heartbeat_ok
```

That token is the only no-op result. If there is something worth doing, the
heartbeat is a normal Mira run: investigate, use allowed tools, perform
the useful work, and answer normally. If the result should also appear on
Home/Today, call the generic `emit_surface_event` contract as an extra
structured index. The surface event does not replace the assistant response and
does not create a task truth source.

## Runtime Contract

Official path:

```text
cron -> RunProfile(heartbeat) -> Hermes AIAgent
     -> memory_search / session_search / enabled connector tools
     -> heartbeat_ok OR normal assistant output
     -> optional emit_surface_event(surface_kind="today", ...)
```

Heartbeat is not connector ingest, not Today generation, and not a separate
memory write channel. Today is only an additional attention surface for
structured references to useful heartbeat results.

## Responsibility

Heartbeat may read:

- durable memory through `memory_search`;
- original session evidence through `session_search`;
- source-system records through connector tools when the profile allows them.

Heartbeat must not:

- write `MEMORY.md`, `USER.md`, or `SOUL.md` through a custom channel;
- create a new TODO source of truth;
- treat `emit_surface_event` as its only output path;
- treat system cron ingest as user-facing output.

If future heartbeat writes memory, it must use the same native memory policy as
realtime chat and daily dream.

## Output Contract

For now, a no-op heartbeat returns:

```text
heartbeat_ok
```

The gateway/product surface maps exactly that token to silence. Any other
substantive result is user-facing and should be visible as a heartbeat session.
When appropriate, also call `emit_surface_event` so Home/Today can show a
compact card linking back to the same session and evidence.

## See Also

- [Run profiles](../../../agent/run_profiles.py)
- [Cron scheduler](../../../cron/scheduler.py)
- [Architecture overview](../../../../ARCHITECTURE.md)
