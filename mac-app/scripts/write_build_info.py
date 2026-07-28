#!/usr/bin/env python3
"""Write the Mira desktop build manifest into a Mira.app bundle."""

from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence


def _git(repo_root: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _git_dirty(repo_root: Path, *, include_untracked: bool) -> bool | None:
    cmd = ["git", "-C", str(repo_root), "status", "--porcelain"]
    if not include_untracked:
        cmd.append("--untracked-files=no")
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return bool(proc.stdout.strip())


def write_build_info(
    output: Path,
    *,
    repo_root: Path,
    builder: str,
    include_untracked: bool,
) -> dict[str, object]:
    info: dict[str, object] = {
        "schema_version": 1,
        "product": "Mira",
        "builder": builder,
        "built_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "source_git_commit": _git(repo_root, "rev-parse", "HEAD"),
        "source_git_branch": _git(repo_root, "branch", "--show-current"),
        "source_git_dirty": _git_dirty(repo_root, include_untracked=include_untracked),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(info, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return info


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--builder", default="build_app.sh")
    parser.add_argument(
        "--ignore-untracked",
        action="store_true",
        help="Do not mark the source dirty because of unrelated untracked local files.",
    )
    args = parser.parse_args(argv)

    write_build_info(
        args.output,
        repo_root=args.repo_root,
        builder=args.builder,
        include_untracked=not args.ignore_untracked,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
