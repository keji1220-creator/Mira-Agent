"""Pytest config for the observability test tree.

The package imports via ``from observability.X import ...``, so we need
``agent-runtime/`` on ``sys.path`` for pytest to resolve them when the
suite is invoked from the repo root (``pytest agent-runtime/observability/
tests``). The main suite's ``agent-runtime/tests/conftest.py`` already
does this for tests under ``tests/``; the package-local suite mirrors it.
"""

from __future__ import annotations

import sys
from pathlib import Path

_AGENT_RUNTIME_ROOT = Path(__file__).resolve().parents[2]
if str(_AGENT_RUNTIME_ROOT) not in sys.path:
    sys.path.insert(0, str(_AGENT_RUNTIME_ROOT))
