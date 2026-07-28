#!/usr/bin/env python3
"""Structural safety gate for a source export.

The command prints paths and rule names only. It never prints matching secret
values or file contents.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path


FORBIDDEN_NAMES = {
    ".env",
    ".envrc",
    "credentials.json",
    "cookies.json",
    "id_rsa",
    "id_ed25519",
}
FORBIDDEN_DIRECTORY_NAMES = {
    ".pytest_cache",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "venv",
}
FORBIDDEN_SUFFIXES = {
    ".db",
    ".sqlite",
    ".sqlite3",
    ".log",
    ".jsonl",
    ".trace",
    ".pem",
    ".p12",
    ".pfx",
    ".key",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".pdf",
    ".wav",
    ".mp3",
    ".mp4",
    ".woff",
    ".woff2",
    ".ttf",
    ".ico",
    ".icns",
}
USER_PATH_PATTERN = re.compile(rb"/" + rb"Users/([^/\s'\"`]+)")
ALLOWED_USER_PATH_COMPONENTS = {b"example", b"<username>"}
REQUIRED_TEXT_BY_PATH = {
    "README.md": (
        "基于 Nous Research 开源项目".encode("utf-8"),
        b"Hermes Agent",
        b"YU JIASHENG",
    ),
    "README_EN.md": (
        b"personal project based",
        b"Hermes Agent",
        b"Nous Research",
        b"YU JIASHENG",
    ),
    "UPSTREAM_PROVENANCE.md": (
        b"Nous Research",
        b"Hermes Agent",
        b"independently maintained",
    ),
    "THIRD_PARTY_NOTICES.md": (
        b"agent-runtime/THIRD_PARTY_NOTICES.md",
        b"agent-runtime/THIRD_PARTY_LICENSES/",
    ),
    "agent-runtime/THIRD_PARTY_NOTICES.md": (
        b"Nous Research",
        b"Hermes Agent",
        b"THIRD_PARTY_LICENSES/HERMES_AGENT-MIT.txt",
        b"a08b65a90a454fbfe2ea4025f5bcdab08640d983",
        b"db33ea3b92147c3dfe943bd5b9252ecdbdac7e29",
        b"f3644f123e0cb72ffb095d4661780e10072848fc",
        b"f8c6ddd4cb08aab493fcaab69d44c5085083152e",
        b"5be897cec3403e38575c8c6920532ae53db207a8",
        b"bbc0a3ce2f35ce9b43653e344a6319bfef82264d",
    ),
    "agent-runtime/LICENSE": (
        b"MIT License",
        b"Copyright (c) 2025 Nous Research",
    ),
    "agent-runtime/MIRA_AGENT_LICENSE.txt": (
        b"MIT License",
        b"Copyright (c) 2026 YU JIASHENG",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/HERMES_AGENT-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2025 Nous Research",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/JIMLIU_BAOYU_SKILLS-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2026 Jim Liu",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/COCOON_AI_ARCHITECTURE_DIAGRAM-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2025 Cocoon AI",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/VOLTAGENT_AWESOME_DESIGN_MD-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2026 VoltAgent",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/OBRA_SUPERPOWERS-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2025 Jesse Vincent",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/GSD_GET_SHIT_DONE-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2025 Lex Christopherson",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/ORCHESTRA_RESEARCH_AI_RESEARCH_SKILLS-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2025 Claude AI Research Skills Contributors",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/OPENCLAW-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2025 Peter Steinberger",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/IRONCLAW-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2026 NEAR AI",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/NANOCLAW-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2026 Gavriel",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/OPENCODE-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2025 opencode",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/KILOCODE-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2025 Kilo Code",
        b"Copyright (c) 2025 opencode",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/CLINE-APACHE-2.0.txt": (
        b"Apache License",
        b"Copyright 2026 Cline Bot Inc.",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/XDEVPLATFORM_XURL-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2024 Santiago Medina Rolong",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/BLOGWATCHER-MIT.txt": (
        b"MIT License",
        b"Copyright (c) 2026",
    ),
    "agent-runtime/THIRD_PARTY_LICENSES/GOOGLE_DESIGN_MD-APACHE-2.0.txt": (
        b"Apache License",
        b"Version 2.0, January 2004",
    ),
    "agent-runtime/MANIFEST.in": (
        b"include MIRA_AGENT_LICENSE.txt",
        b"include THIRD_PARTY_NOTICES.md",
        b"recursive-include THIRD_PARTY_LICENSES *.txt",
    ),
    "agent-runtime/pyproject.toml": (
        b"license-files = [",
        b'"MIRA_AGENT_LICENSE.txt"',
        b'"THIRD_PARTY_NOTICES.md"',
        b'"THIRD_PARTY_LICENSES/*.txt"',
    ),
    "agent-runtime/skills/creative/design-md/SKILL.md": (
        b"license: Apache-2.0",
        b"google-labs-code/design.md",
    ),
    "agent-runtime/agent/prompt_builder.py": (
        "基于 Nous Research 的开源项目 Hermes Agent 修改".encode("utf-8"),
        "个人、非商业维护的独立项目".encode("utf-8"),
        "不得暗示 Mira 是 Nous Research 的官方产品".encode("utf-8"),
    ),
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path, nargs="?", default=Path.cwd())
    args = parser.parse_args()
    root = args.root.resolve()
    failures: list[tuple[str, str]] = []

    if (root / ".git").exists():
        failures.append((".git", "inherited Git metadata is not allowed in an export"))

    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            target = (path.parent / os.readlink(path)).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                failures.append((relative, "symlink escapes public tree"))
            if not target.exists():
                failures.append((relative, "symlink target is missing"))
            continue
        if path.is_dir():
            if path.name in FORBIDDEN_DIRECTORY_NAMES or path.name.endswith(".egg-info"):
                failures.append((relative, "generated build, cache, or virtualenv directory"))
            continue
        if path.name in FORBIDDEN_NAMES:
            failures.append((relative, "forbidden credential/config filename"))
        if path.suffix.lower() in FORBIDDEN_SUFFIXES:
            failures.append((relative, "unapproved binary, media, or runtime-data suffix"))
        data = path.read_bytes()
        if b"\0" in data:
            failures.append((relative, "unapproved binary content"))
            continue
        for match in USER_PATH_PATTERN.finditer(data):
            if match.group(1) not in ALLOWED_USER_PATH_COMPONENTS:
                failures.append((relative, "non-placeholder macOS user path"))

    for relative, required_fragments in REQUIRED_TEXT_BY_PATH.items():
        path = root / relative
        if not path.is_file():
            failures.append((relative, "required attribution file is missing"))
            continue
        data = path.read_bytes()
        for fragment in required_fragments:
            if fragment not in data:
                failures.append(
                    (relative, "required upstream attribution is missing")
                )

    upstream_license = root / "agent-runtime/LICENSE"
    bundled_license = (
        root / "agent-runtime/THIRD_PARTY_LICENSES/HERMES_AGENT-MIT.txt"
    )
    if upstream_license.is_file() and bundled_license.is_file():
        if upstream_license.read_bytes() != bundled_license.read_bytes():
            failures.append(
                (
                    "agent-runtime/THIRD_PARTY_LICENSES/HERMES_AGENT-MIT.txt",
                    "bundled upstream license copy does not match",
                )
            )

    project_license = root / "LICENSE"
    runtime_project_license = root / "agent-runtime/MIRA_AGENT_LICENSE.txt"
    if project_license.is_file() and runtime_project_license.is_file():
        if project_license.read_bytes() != runtime_project_license.read_bytes():
            failures.append(
                (
                    "agent-runtime/MIRA_AGENT_LICENSE.txt",
                    "packaged project license copy does not match",
                )
            )

    if failures:
        print(f"public tree audit failed with {len(failures)} finding(s):", file=sys.stderr)
        for path, rule in failures:
            print(f"- {path}: {rule}", file=sys.stderr)
        return 1
    print("public tree audit passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
