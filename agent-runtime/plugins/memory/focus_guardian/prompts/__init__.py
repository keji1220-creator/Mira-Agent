"""Loader for SP markdown files in this directory.

Prompts remain in Markdown so operators can edit them without touching code.
The bundled dream prompts are loaded through ``load_prompt`` below.
"""
from __future__ import annotations

from pathlib import Path

_PROMPTS_DIR = Path(__file__).parent


def load_prompt(name: str) -> str:
    """Load a prompt by basename (with or without .md).

    Raises FileNotFoundError if missing — these are operator-edited
    files, silent fallback would mask configuration errors.
    """
    if not name.endswith(".md"):
        name = name + ".md"
    path = _PROMPTS_DIR / name
    if not path.exists():
        raise FileNotFoundError(f"prompt not found: {path}")
    return path.read_text(encoding="utf-8")
