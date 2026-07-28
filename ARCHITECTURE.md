# Public architecture

This document describes implementation facts in the public Developer Preview.
Experimental paths are identified explicitly and are not implied to be enabled
or live-tested.

## 1. Runtime and process boundary

1. `mac-app/Sources/FocusGuardian` builds the SwiftUI/AppKit macOS app.
2. The app owns the UI, macOS TCC permission requests, Keychain interaction,
   local sensors, and user-visible configuration.
3. `FgDaemonLaunchAgent` starts `python -m gateway.run` as a per-user launchd
   agent.
4. The app and `gateway.platforms.macapp_stdio` communicate over a
   Unix-domain socket below the app data root.
5. The gateway maps app messages into the Hermes-derived AIAgent, tool
   registry, connectors, local memory, cron scheduler, and trigger engine.

Mira does not replace Hermes Agent's AIAgent. `RunProfile` is a thin policy
mapping around the same Hermes runtime: it selects visibility, tool scope,
iteration limits, and memory behavior for a given run kind.

## 2. Source layout and inheritance

- `mac-app/`: the native macOS application, local signals, connector UI,
  daemon bridge, configuration, and executable check targets.
- `agent-runtime/`: readable Python source derived from Hermes Agent plus Mira
  extensions.
- `scripts/`: public bootstrap and structural audit commands.

The core AIAgent, gateways, browser/general tools, and many skills are
inherited from Hermes Agent. Mira-specific work is concentrated in the native
macOS product layer, connector control/readiness, local structured memory,
proactive run policies, and the event-trigger pipeline.

## 3. Connector control plane

Connector state is deliberately split into separate questions:

- a static manifest describes identity, user-facing capabilities, auth type,
  and required macOS permission;
- control-plane state records whether the user wants the connector enabled;
- implemented runtime probes report authorization, permission, health, and
  remediation;
- the readiness gate applies those implemented probes when deciding whether
  the Agent may expose connector tools in the current run.

A UI toggle therefore does not imply that credentials or TCC permissions are
ready. Conversely, preserving an OAuth token does not force a disabled
connector back into the Agent tool set.

The current `macos_pim` Python gate is a deliberate exception: product and
Calendar/Reminders domain toggles control tool exposure, while the Swift
EventKit bridge and handlers check TCC when a reverse-RPC call executes and
return permission/remediation errors when needed. Tool presence is therefore
not proof of Calendar or Reminders authorization. Feishu, Notion, and
Obsidian use their implemented authorization/readiness probes before
exposure.

Current public boundaries:

- **Feishu/Lark** has the broadest Mira connector implementation: Agent tools,
  event drivers, local OAuth/readiness checks, and deterministic L1/L2 ingest.
  This is code and deterministic-test coverage, not a claim that every API was
  live-tested against every permission combination.
- **Apple Calendar and Reminders** expose read, event-sync, and deterministic
  ingest paths. The public preview's Agent mutation handlers return
  `READ_ONLY_MODE`; users make changes in Calendar.app or Reminders.app and
  Mira observes the resulting state.
- **Screen** is permission-gated and supplies local activity/capture evidence.
- **Notion and Obsidian** have code paths in the tree but are hidden in the
  current default UI and remain experimental/debug capabilities.

## 4. Memory

Mira keeps Hermes-native long-term memory and adds a local structured layer:

- **L1 evidence:** raw sessions under `~/.focusguardian/sessions/`, the local
  screen timeline in `~/.focusguardian/index.db`, and deterministic connector
  evidence below `~/.focusguardian/memory/`.
- **L2 structured memory:** SQLite records for people, events, documents,
  commitments, semantic facts, screen summaries, and provenance references.
- **Hermes native memory:** `MEMORY.md`, `USER.md`, and `session_search`.

`memory_search` queries L2 stores and native memory files using bounded
keyword/type dispatch. It is not vector RAG. Deterministic Feishu and macOS
PIM workers normalize source data into L1/L2 without asking an LLM to invent
facts. Agent-facing `semantic_memory_write` accepts distilled L2 records only,
requires a supported source, confidence, and at least one provenance field,
and rejects raw transcript/image dumps.

Screen summaries are deliberately sparse and source-referenced. They are not
supposed to infer people, relationships, commitments, or durable user facts
from pixels alone.

Session-promotion primitives exist and are covered as persistence boundaries,
but the public runtime does not currently guarantee automatic L2 promotion
after every completed session. The project also does not claim physical
deletion from every store merely because a forget/filter rule hides an item
from a query.

## 5. Proactive runs and surfaces

The proactive paths are distinct even though they share Hermes AIAgent:

- **Heartbeat:** a cron-awakened bounded run. Exact `heartbeat_ok` means
  nothing user-visible happened; useful output proceeds normally.
- **User cron:** a user-requested scheduled Agent run.
- **Dream:** bounded `hourly_dream` and `daily_dream` profiles for memory
  consolidation. The names identify profiles, not a guarantee that every
  installation executes at exactly that interval.
- **Today:** a projection of active `surface_events`. It is not a task
  database, is not the system of record for Calendar/Reminders, and is not a
  memory writer.
- **Event trigger:** a rule-driven run described below.
- **Hotkey voice:** a separate opt-in input/run profile.

`RunProfile` applies policy at Agent construction time rather than creating a
second execution framework. Computer-use tools are excluded from the normal
bounded profiles in this preview.

## 6. Experimental trigger pipeline

The screen side currently works as follows:

1. `ScreenTriggerEngine.swift` is a pure event emitter. It does not read YAML,
   match rules, or enforce cooldowns.
2. It emits only `app_activated` and `focused_window_changed` envelopes to the
   daemon. The payload can include bundle ID, app name, a sanitized window
   title, AX URL/role, and a local screenshot path when a fresh ring-buffer
   frame exists.
3. The Python trigger engine loads canonical rules from
   `~/.focusguardian/triggers.yaml`.
4. `triggers.engine.match` evaluates the event clauses, then the connector
   gate and per-rule cooldown run.
5. The engine builds a bounded XML prompt and dispatches through the Hermes
   AIAgent using `RunProfile(trigger)`.
6. Trace state and a `trigger_result` callback record the result for the
   macOS surface.

The trigger engine is experimental and disabled by default. Set
`MIRA_TRIGGER_ENGINE_ENABLED=1` before launching the daemon to opt in.
`MIRA_HOTKEY_VOICE_ENABLED=1` independently enables hotkey voice.
`FG_ENABLE_COMPUTER_USE_BRIDGE=1` or `FG_ENABLE_COMPUTER_USE_TOOLS=1`
independently enables the computer-use bridge. None of those flags is enabled
by the public defaults.

## 7. Screen capture and data flow

Screen Recording permission gates both screenshot pipelines:

- `StreamCapturer` takes a frontmost-window screenshot roughly every five
  seconds, stores timestamped PNGs in
  `~/.focusguardian/capture-buffer/`, and can run Apple Vision OCR locally.
  AppDelegate asks cleanup to retain roughly six hours of files; cleanup is
  best effort.
- `CaptureRingBuffer` takes a main-display screenshot roughly every five
  seconds, resizes it to at most 800×500, and cycles through ten slots in
  `~/.focusguardian/capture_buffer/`. A default sensitive-app bundle blocklist
  is always unioned with the user list, and stale leftover files older than
  24 hours are purged on a best-effort schedule.

These capture pipelines are independent of the trigger enable flag. Once
Screen Recording permission is granted, they may run while the trigger engine
is off. Set `FG_PASSIVE_CAPTURE_DISABLED=1` and
`FG_CAPTURE_RING_DISABLED=1` before app launch to opt out of the two pipelines.
Permission-change refreshes use the same gates.

Raw capture buffers are local files. Selected screenshots, OCR excerpts, or
derived summaries can nevertheless be sent to the user's configured model
provider by screen-summary, explicit image attachment, hotkey/computer-use, or
similar model-backed flows. The architecture therefore does not claim that
every screenshot always remains on-device.

## 8. Local state, credentials, and packaging

The default data root is `~/.focusguardian/`. Depending on enabled features,
it can contain:

- mode-`0600` `config.json`;
- memory files and SQLite indexes;
- session and observability state;
- logs;
- both capture buffers;
- the Unix socket and launchd runtime metadata.

These are runtime outputs and are never part of the source export.

The foreground app accepts a user-provided model key, stores it in macOS
Keychain, and mirrors it into the mode-`0600` runtime config so the background
daemon can read it without an interactive Keychain prompt. No maintainer
credential is required or bundled.

The repository retains readable Swift and Python source. The local `.app`
builder compiles the bundled Python runtime to `.pyc` only for the app payload
and then runs `verify_app_payload.sh`. This payload optimization does not
replace or obscure the public Python source tree.
