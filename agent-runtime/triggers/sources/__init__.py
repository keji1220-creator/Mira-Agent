"""Source-specific listener entrypoints for the unified trigger engine.

Each submodule owns the producer for one event source (feishu / screen /
slack / ...). A source listener:

  - polls / subscribes to its upstream data plane (feishu lark-cli,
    macOS AX, slack RTM, ...);
  - normalizes new observations into the engine's event envelope shape
    ``{source, type, time, payload}``;
  - calls :func:`triggers.engine.handle_event` once per observation.

Listeners do NOT iterate rules themselves — that's the engine's job.
Adding a new source = drop a ``triggers/sources/<name>/listener.py`` +
register its start hook from the gateway adapter.
"""
