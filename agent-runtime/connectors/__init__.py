"""Shared connector infrastructure for the Mira runtime.

The public package contains connector control-plane/readiness models plus
listener, subprocess-environment, and commitment-writing primitives under
``connectors._base``. Concrete connector integrations live under ``plugins/``
and in the macOS app.

No connector-specific ``connectors/<name>/skills`` tree is included in the
Developer Preview. Compatibility imports exposed through
``plugins.feishu._lark`` remain backed by
``connectors._base._subprocess_env``.
"""
