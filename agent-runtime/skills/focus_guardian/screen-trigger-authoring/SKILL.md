---
name: focus_guardian/screen-trigger-authoring
description: "Author experimental, opt-in screen-event rules in ~/.focusguardian/triggers.yaml. Use for app activation or focused-window changes emitted by the Mira macOS app and matched by the daemon trigger engine."
version: 0.2.0
metadata:
  hermes:
    tags: [focus_guardian, trigger, screen, authoring, experimental]
    related_tools:
      - register_trigger
      - list_screen_triggers
      - delete_screen_trigger
---

# Screen Trigger Authoring

Help the user turn a narrowly scoped macOS screen event into a daemon-side
trigger rule.

This feature is **experimental and off by default**. It runs only when the
daemon is explicitly started with:

```bash
MIRA_TRIGGER_ENGINE_ENABLED=1
```

Saving a rule does not enable the engine. Tell the user when the rule is saved
but the feature flag is still off.

## Current runtime contract

The canonical rule file is:

```text
~/.focusguardian/triggers.yaml
```

The macOS Swift layer is a pure emitter. It does not load YAML, match rules,
evaluate conditions, apply cooldowns, or invoke an agent. It currently emits
only:

- `app_activated`
- `focused_window_changed`

The event then follows this path:

```text
Swift ScreenTriggerEngine
  -> local Unix socket method "trigger"
  -> daemon feature and connector gates
  -> generic rule matcher
  -> per-rule cooldown
  -> XML event + instruction prompt
  -> Hermes AIAgent with RunProfile(trigger)
  -> trace record
  -> trigger_result back to the macOS app
```

Do not describe `value_changed`, `idle_timeout`, or legacy `window_changed` as
supported screen events. Do not author a legacy `condition` block: the current
generic matcher ignores it, and it does not count as a safe narrowing
discriminator.

## Authoring procedure

1. Confirm the user understands that the trigger engine is experimental,
   disabled by default, and requires `MIRA_TRIGGER_ENGINE_ENABLED=1`.
2. Resolve one target app to its macOS bundle identifier. If the bundle
   identifier is unknown, ask the user to provide or verify it; do not guess.
3. Choose exactly one currently emitted event:
   `app_activated` or `focused_window_changed`.
4. Write a short instruction that says what the agent should do after the
   event. Keep secrets, credentials, private addresses, and unnecessary
   personal data out of the rule.
5. Narrow the rule with `bundle_id` or `app`. Add a generic field operator such
   as `window_title_contains` only when the emitted payload actually contains
   that field.
6. Set a cooldown of at least 60 seconds. Prefer a longer cooldown for events
   that may recur frequently.
7. Call `register_trigger`. Use `source: screen`, `backend: our_agent`, and an
   explicit `surface_type`. Do not use raw expressions, Python, SQL, or eval.
8. Confirm the saved behavior in plain language and state whether the feature
   flag must still be enabled before the rule can fire.

## Recommended tool call

```json
{
  "id": "xcode_focus_check",
  "source": "screen",
  "when": {
    "event": "app_activated",
    "bundle_id": "com.apple.dt.Xcode"
  },
  "prompt": "When Xcode becomes active, briefly remind the user of the current coding objective. Do not expose private window contents.",
  "cooldown_seconds": 900,
  "backend": "our_agent",
  "surface_type": "user_notify",
  "enabled": true,
  "overwrite": false
}
```

The corresponding canonical YAML row is:

```yaml
- id: xcode_focus_check
  source: screen
  enabled: true
  prompt: >-
    When Xcode becomes active, briefly remind the user of the current coding
    objective. Do not expose private window contents.
  when:
    event: app_activated
    bundle_id: com.apple.dt.Xcode
  cooldown_seconds: 900
  backend: our_agent
  surface_type: user_notify
  created_by: agent
```

## Safety and failure handling

- Reject an active screen rule that is not narrowed beyond the event type.
- Never place passwords, API keys, tokens, private email addresses, or other
  unnecessary PII in `triggers.yaml`; it is a user-readable plaintext file.
- If the user asks for an unsupported event, explain the two event types
  currently emitted and offer the closest safe alternative.
- If the rule identifier already exists, ask before setting
  `overwrite: true`.
- If the connector/permission gate is not ready, preserve the rule but explain
  that it will not fire until readiness is restored.
- Treat compatibility helpers such as `register_screen_trigger` as legacy
  adapters. Prefer the source-agnostic `register_trigger` path above.

## See also

- [Trigger authoring tool](../../../plugins/memory/focus_guardian/tools.py)
- [Generic trigger engine](../../../triggers/engine/__init__.py)
- [Rule store](../../../triggers/engine/rule_store.py)
- [Generic matcher](../../../triggers/engine/match.py)
- [XML prompt builder](../../../triggers/engine/prompt_build.py)
- [Trigger agent runner](../../../triggers/engine/agent_runner.py)
- [Run profiles](../../../agent/run_profiles.py)
- [macOS socket adapter](../../../gateway/platforms/macapp_stdio.py)
- [Swift screen emitter](../../../../mac-app/Sources/FocusGuardian/ScreenTriggerEngine.swift)
- [Architecture overview](../../../../ARCHITECTURE.md)
