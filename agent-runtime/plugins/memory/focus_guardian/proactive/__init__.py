"""Focus Guardian Proactive Engine module.

Single-LLM-call-site abstraction for all proactive paths (cron-scheduled
heartbeat / dream, screen-event matches, webhook / external-event
subscriptions).

The instrumentation wrapper observes LLM call shape and status for proactive
AIAgent instances and applies bounded connection-layer retries.
"""
