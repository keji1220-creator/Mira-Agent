# Mira Agent

[中文](README.md) | [English](README_EN.md)

[![CI](https://github.com/keji1220-creator/Mira-Agent/actions/workflows/ci.yml/badge.svg)](https://github.com/keji1220-creator/Mira-Agent/actions/workflows/ci.yml)

Mira Agent is a developer preview of a proactive macOS desktop agent. The
SwiftUI/AppKit app owns the interface, macOS permissions, Keychain, and local
signals. The Python gateway/runtime owns Hermes Agent's AIAgent, tools,
connectors, memory, and proactive runs.

> Status: Developer Preview. The public source is intended for review, local
> builds, and core-path validation. It is not a Developer ID-signed and
> Apple-notarized production release.

## What Mira adds to Hermes Agent

Mira does not replace Hermes Agent with a second agent framework. It adds a
macOS product layer and explicit runtime policies around Hermes AIAgent and
its tool system:

- **Native macOS product layer:** SwiftUI/AppKit owns the interface, TCC
  permissions, Keychain integration, local signals, and a per-user launchd
  daemon. A Unix-domain socket connects the app to the Hermes-derived Python
  runtime.
- **Connector control plane:** Connector manifests, enabled state,
  authorization/system permissions, runtime readiness, and remediation are
  modeled separately. Tool exposure follows each connector's implemented
  readiness probe; Feishu, Notion, and Obsidian use authorization or
  readiness checks. For Calendar/Reminders, product and domain toggles gate
  exposure while Swift reverse-RPC handlers enforce EventKit TCC at call
  time, so tool presence does not prove that TCC access was granted.
- **A deeper Feishu/Lark path:** The public code contains broad Agent tools,
  event drivers, and deterministic L1/L2 ingestion. This is Mira's most
  complete new connector path, but it does not mean every Feishu API has been
  live-tested with a real account.
- **Provenance-first local memory:** Hermes `MEMORY.md`, `USER.md`, and
  `session_search` are complemented by local L2 SQLite. L1 stores sessions
  and connector evidence; L2 stores people, events, documents, commitments,
  semantic records, and source references. `memory_search` queries both L2
  and native memory files. Agent semantic writes require provenance and
  confidence. The current implementation is not vector RAG.
- **Proactive runtime policies:** `RunProfile` selects policy and tool scope
  for chat, heartbeat, user cron, Dream, trigger, and hotkey-voice runs on the
  same Hermes runtime. `heartbeat_ok` is the no-op result. Useful heartbeat
  and user-cron output can create Today `surface_events`. Today is a
  projection, not a task database or memory writer.
- **Experimental event triggers:** Swift currently emits only
  `app_activated` and `focused_window_changed`. The Python daemon owns rule
  matching, the connector gate, cooldown, prompt construction, and Hermes
  AIAgent execution. This runtime is disabled by default and requires
  `MIRA_TRIGGER_ENGINE_ENABLED=1`.

Hermes already provided the core AIAgent, gateways, browser/general tools,
and many skills. They remain important foundations and are not presented as
Mira-original work.

## Current connector boundary

| Path | Developer Preview status |
|---|---|
| Feishu/Lark | Tools, event drivers, OAuth/readiness, and deterministic ingestion are implemented. Real API coverage depends on user permissions and is not claimed to be fully live-tested. |
| Apple Calendar / Reminders | Primarily read, event-sync, and local-ingestion paths. Public Agent mutation handlers return `READ_ONLY_MODE`. Product/domain toggles gate tool exposure; EventKit TCC is checked at call time. |
| Screen | Two local capture-buffer pipelines plus sparse screen summaries. Screen Recording permission is required; see [SECURITY.md](SECURITY.md). |
| Notion / Obsidian | Code exists, but these paths are not in the current default UI and remain experimental/debug paths. |

Event triggers, hotkey voice, and the computer-use bridge are disabled by
default. Screenshot buffering is independent: after
Screen Recording permission is granted, capture pipelines may run while the
trigger engine remains off. See [.env.example](.env.example) and
[SECURITY.md](SECURITY.md) for flags and data paths.

## Upstream attribution

Maintained independently by `YU JIASHENG`, this is a personal project based
on and modified from
[Hermes Agent](https://github.com/NousResearch/hermes-agent) by Nous Research.
The verified upstream baseline is
`NousResearch/hermes-agent@629d8b843d8d8507925fd35344f57de776cb1490`,
a commit between the official v0.12.0 and v0.13.0 releases. Hermes Agent is
licensed under the MIT License; its original `Copyright (c) 2025 Nous
Research` notice and complete license text are preserved.

This is an independent derivative project and is not affiliated with,
sponsored by, or endorsed by Nous Research. See
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and
[UPSTREAM_PROVENANCE.md](UPSTREAM_PROVENANCE.md).

The project is currently maintained on a non-commercial basis. This describes
the maintainer's current project status; it is not a non-commercial-use
restriction. The repository remains licensed under the applicable MIT
licenses, including the commercial-use rights those licenses grant.

## Supported scope

- macOS 14 or newer
- Swift 5.9 / Xcode Command Line Tools
- Python 3.11 or newer
- Validated paths include the Mira macOS app, the Hermes-derived runtime,
  deterministic connector/memory/gateway/trigger tests, and the explicit
  opt-in path for experimental triggers.

## Local build

From the repository root:

```bash
MIRA_PYTHON=python3.11 ./scripts/bootstrap_dev.sh
MIRA_PYTHON="$PWD/agent-runtime/.venv/bin/python" \
  ./mac-app/scripts/build_local_app.sh
open ./dist-local/Mira.app
```

The bootstrap creates `agent-runtime/.venv`, installs the public runtime and
development dependencies, and writes a secret-free config to
`~/.focusguardian/config.json` with mode `0600`.

After first launch, open Settings → Model Runtime and provide your own
Kimi/Moonshot Open Platform API key. No maintainer credential is bundled. The
key is stored in macOS Keychain and mirrored into the mode-`0600` runtime
config so the background launchd daemon can read it without displaying a
Keychain password prompt. Do not enter a key if this credential model is not
acceptable for your environment.

## Permission and data boundary

Mira can request Accessibility, Screen Recording, Input Monitoring,
Microphone, Speech Recognition, Calendar, Reminders, Contacts, Location, and
Camera permissions. Features only work after the user grants and enables the
corresponding access.

Important boundaries:

- The app is not App-Sandboxed. Enabled code and tools run with the current
  macOS user's authority.
- File and shell tools can read or modify user-accessible data.
- Relevant model input is sent to the model provider configured by the user.
- Optional cloud speech and connectors send relevant data to user-configured
  third parties.
- Local state under `~/.focusguardian/` may include configuration, logs,
  memory, session indexes, and screenshot buffers.
- Raw screenshot buffers are local files, but screen summaries, explicit image
  attachments, hotkey/computer-use paths, and similar model-backed flows may
  send selected screenshots or summaries to the configured provider. Do not
  assume that every screenshot always stays on-device.
- Revoking a macOS permission does not delete data already written to disk.

Use a test account and non-sensitive data first. See [SECURITY.md](SECURITY.md).

## Verification

```bash
audit_root="$(mktemp -d)"
git archive --format=tar HEAD | tar -xf - -C "$audit_root"
python3 "$audit_root/scripts/check_public_tree.py" "$audit_root"

cd agent-runtime
HERMES_TEST_WORKERS=4 scripts/run_tests.sh \
  tests/agent/test_run_profiles.py \
  tests/connectors \
  tests/gateway/test_macapp_stdio_runtime_tools.py \
  tests/gateway/test_irc_adapter.py \
  tests/gateway/test_teams.py \
  tests/hermes_cli/test_setup_irc.py \
  tests/hermes_cli/test_spotify_auth.py \
  tests/tools/test_spotify_client.py \
  tests/plugins/test_langfuse_plugin.py \
  tests/mac_app \
  tests/memory \
  tests/observability \
  tests/triggers \
  plugins

cd ../mac-app
swift build -c release
for target in \
  ConnectorsBaseChecks MacosPimChecks \
  ScreenCaptureHealthChecks \
  MarkdownRenderChecks; do
  swift run "$target"
done
```

CI also performs a non-editable wheel install, a `.git`-free archive
structural audit, an app-payload gate, and ad-hoc signature verification.

## Known limitations

- Only macOS is validated.
- The local app script produces an ad-hoc developer build, not a Developer ID
  signed and Apple-notarized release.
- Some connectors require the user's own third-party account, CLI, or API
  permissions.
- Notion/Obsidian and event triggers remain experimental. Triggers are off by
  default.
- Hermes TUI/Web SPA, the external `optional-skills` source, the
  `tinker-atropos` RL backend, the WhatsApp Node bridge, and the default
  NeuTTS reference voice are not bundled. The Python API/runtime remains
  independently buildable.
- The p5.js skill's in-browser HTML/PNG/GIF/SVG workflow remains available.
  The Puppeteer headless exporter and MP4 wrapper fail explicitly.
- A testable session-to-L2 promotion primitive exists, but the public runtime
  does not guarantee automatic promotion after every completed session.
- The current security model is permission- and review-based, not a strong
  isolation sandbox.

See [CONTRIBUTING.md](CONTRIBUTING.md), [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md),
and [SECURITY.md](SECURITY.md).

The public repository is
[keji1220-creator/Mira-Agent](https://github.com/keji1220-creator/Mira-Agent).
Its top-level copyright notice is `Copyright (c) 2026 YU JIASHENG`.
