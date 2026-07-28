"""Per-source matchers for the trigger engine.

Each module in this package self-registers via
``triggers.router.register_source`` at import time. The package
``triggers/__init__.py`` imports them all so the matchers are available
by default; third parties can register more by calling
``register_source`` directly.
"""
