from __future__ import annotations

import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
PACKAGE_RUNTIME = REPO_ROOT / "mac-app/scripts/package_agent_runtime.py"


def test_local_app_payload_preserves_public_skill_sources(tmp_path: Path) -> None:
    source = tmp_path / "agent-runtime"
    gateway = source / "gateway"
    gateway.mkdir(parents=True)
    (gateway / "__init__.py").write_text("", encoding="utf-8")
    (gateway / "run.py").write_text("def main():\n    return 'ok'\n", encoding="utf-8")

    skill = source / "skills" / "example"
    (skill / "references").mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Example skill\n", encoding="utf-8")
    (skill / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8")
    (skill / "LICENSE").write_text("Example license\n", encoding="utf-8")
    (skill / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")

    destination = tmp_path / "Mira.app/Contents/Resources/agent-runtime"
    result = subprocess.run(
        [sys.executable, str(PACKAGE_RUNTIME), str(source), str(destination)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (destination / "skills/example/SKILL.md").read_text() == "# Example skill\n"
    assert (destination / "skills/example/references/guide.md").is_file()
    assert (destination / "skills/example/LICENSE").is_file()
    assert (destination / "skills/example/helper.pyc").is_file()
    assert not (destination / "skills/example/helper.py").exists()
