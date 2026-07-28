#!/usr/bin/env python3
"""Print the Mira runtime health report.

The command is read-only and offline. It is safe to run from the app, a shell,
or a beta gate because it does not call external services or mutate state.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Sequence

from observability.mira_runtime_health import build_mira_runtime_health_report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=None)
    parser.add_argument("--hermes-home", type=Path, default=None)
    parser.add_argument("--user-home", type=Path, default=None)
    parser.add_argument("--expected-commit", default=None)
    parser.add_argument("--compact", action="store_true")
    args = parser.parse_args(argv)

    report = build_mira_runtime_health_report(
        data_root=args.data_root,
        hermes_home=args.hermes_home,
        user_home=args.user_home,
        expected_commit=args.expected_commit,
    )
    print(json.dumps(
        report,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":") if args.compact else None,
        indent=None if args.compact else 2,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
