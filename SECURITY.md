# Security

## Status and threat model

Mira Agent is a Developer Preview with sensitive desktop capabilities. It is
not a hardened sandbox and must not be treated as a security boundary.

The app currently runs without App Sandbox. Swift code, the Python daemon, and
enabled tools execute with the current macOS user's authority. Accessibility,
Screen Recording, Input Monitoring, shell execution, and file access can
expose or modify sensitive data.

## Safe evaluation

- Start with a dedicated macOS test account and non-sensitive files.
- Grant only the permissions required for the path you are testing.
- Review enabled tools, connectors, and model-provider destinations before
  using real accounts.
- Keep triggers, hotkey voice, and computer use off unless you are
  intentionally testing those experimental paths.
- Use provider keys with least privilege, quotas, and rotation support.
- Do not publish `~/.focusguardian/`, logs, databases, traces, screenshots,
  generated app bundles, or `mira-runtime-health` output.
- Revoke provider keys and macOS permissions after testing if no longer
  needed.

`mira-runtime-health` does not print API-key values by design, but its output
can contain local paths, provider/model names, session or job identifiers,
connector state, and unredacted upstream error text. Treat it as private.

## Screen Recording and capture buffers

Screen Recording permission gates two separate pipelines:

1. **`StreamCapturer`**
   - takes a frontmost-window screenshot approximately every five seconds;
   - writes timestamped PNG files under
     `~/.focusguardian/capture-buffer/`;
   - can run Apple Vision OCR locally and store a bounded text excerpt with
     the local timeline;
   - is asked by AppDelegate cleanup to retain roughly six hours of PNGs.

2. **`CaptureRingBuffer`**
   - takes a main-display screenshot approximately every five seconds;
   - writes ten cyclic 800×500 PNG slots under
     `~/.focusguardian/capture_buffer/`;
   - applies a default sensitive-app bundle blocklist plus user additions from
     `~/.focusguardian/screenshot_blocklist.yaml`;
   - removes stale leftover files older than 24 hours on a best-effort
     schedule.

Both pipelines can run after Screen Recording permission is granted even when
the event-trigger engine is disabled. Set these variables before launching
Mira to opt out:

```bash
FG_PASSIVE_CAPTURE_DISABLED=1
FG_CAPTURE_RING_DISABLED=1
```

The startup and permission-refresh paths use the same gates. Revoking Screen
Recording prevents new captures but does not erase files already on disk.
Timed cleanup is best effort and can be interrupted by app termination. To
remove existing captures, quit Mira and delete the two exact directories
listed above; review the paths before deleting anything.

Raw capture buffers are local files. Selected screenshots can nevertheless be
transmitted to the user-configured model provider by screen-summary, explicit
image attachment, hotkey/computer-use, or similar model-backed flows. OCR
excerpts and derived summaries can also enter model context. Do not assume
that every screenshot always remains on-device.

## Experimental feature defaults

These paths are disabled unless explicitly enabled before launch:

```bash
MIRA_TRIGGER_ENGINE_ENABLED=0
MIRA_HOTKEY_VOICE_ENABLED=0
FG_ENABLE_COMPUTER_USE_BRIDGE=0
FG_ENABLE_COMPUTER_USE_TOOLS=0
```

The macOS computer-use and hotkey-voice opt-ins require the exact value `1`.
The Python trigger gate accepts standard truthy values. The public example
keeps all of them off.

The current Swift screen emitter only produces `app_activated` and
`focused_window_changed`. Enabling the trigger engine lets matching rules run
Hermes AIAgent with the tools allowed by `RunProfile(trigger)`; review
`~/.focusguardian/triggers.yaml` before opting in.

## Other data and network behavior

- Model prompts and relevant context are sent to the provider selected by the
  user.
- Optional cloud speech and connectors send relevant data to user-configured
  services.
- File and shell tools can read or modify data visible to the current macOS
  account.
- Local state can include configuration, logs, memory, session indexes,
  connector evidence, and capture buffers below `~/.focusguardian/`.
- The primary model key is stored in macOS Keychain and mirrored to
  `~/.focusguardian/config.json`, forced to mode `0600`, so the background
  daemon can read it without an interactive Keychain prompt.
- Removing a permission, disabling a connector, or changing a forget/filter
  rule does not automatically erase data already written to every local
  store.

## Reporting a vulnerability

Do not open a public issue for a vulnerability or suspected credential leak.
If GitHub private vulnerability reporting is available, open the repository's
**Security** tab, choose **Advisories → Report a vulnerability**, and include
affected revisions, impact, reproduction steps, and a minimal proof of concept
without real user data.

GitHub does not provide a general-purpose private-message inbox for repository
maintainers, and this project does not publish the maintainer's personal
email. If private vulnerability reporting is unavailable, do not place
sensitive details in a public issue.

## Supported versions

No production version is currently supported. Security fixes are applied to
the latest Developer Preview on `main`.
