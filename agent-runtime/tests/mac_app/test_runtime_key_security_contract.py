from __future__ import annotations

import subprocess
import os
import sys
import importlib.util
import json
import shutil
import textwrap
from pathlib import Path
from types import SimpleNamespace

from gateway.platforms.macapp_stdio import (
    _ChatSession,
    _final_text_from_agent_result,
)


REPO_ROOT = Path(__file__).resolve().parents[3]
LAUNCH_AGENT = REPO_ROOT / "mac-app/Sources/FocusGuardian/AgentRuntime/Backend/FgDaemonLaunchAgent.swift"
HERMES_BACKEND = REPO_ROOT / "mac-app/Sources/FocusGuardian/AgentRuntime/Backend/HermesBackend.swift"
PAYLOAD_GATE = REPO_ROOT / "mac-app/scripts/verify_app_payload.sh"
PACKAGE_RUNTIME = REPO_ROOT / "mac-app/scripts/package_agent_runtime.py"
BUILD_APP = REPO_ROOT / "mac-app/scripts/build_local_app.sh"
BOOTSTRAP_DEV = REPO_ROOT / "scripts/bootstrap_dev.sh"


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_launch_agent_plist_never_persists_provider_api_keys():
    source = _source(LAUNCH_AGENT)

    assert "FG_LLM_PROVIDER" in source
    assert "FG_LLM_MODEL" in source
    assert "FG_LLM_BASE_URL" in source
    assert "apiKeyEnvName" not in source
    assert "apiKey:" not in source
    assert "FG_API_KEY" not in source
    assert "MOONSHOT_API_KEY" not in source
    assert "OPENROUTER_API_KEY" not in source


def test_swift_backend_starts_daemon_without_local_api_key_gate():
    source = _source(HERMES_BACKEND)

    assert "guard config.apiKeyAvailable" not in source
    assert "throw BackendError.missingAPIKey" not in source
    assert "apiKeyAvailable: apiKey != nil" in source


def test_missing_key_agent_result_is_visible_and_provider_neutral():
    text = _final_text_from_agent_result({
        "failed": True,
        "completed": False,
        "final_response": None,
        "error": (
            "Provider 'openrouter' is set in config.yaml but no API key was "
            "found. Set the OPENROUTER_API_KEY environment variable."
        ),
    })

    assert "模型调用失败" in text
    assert "API key" in text
    assert text.strip()


def test_trigger_failures_put_visible_error_in_final_response():
    emitted: list[tuple[str, dict]] = []

    def emit_event(name: str, **payload):
        emitted.append((name, payload))

    fake_session = SimpleNamespace(
        emit_event=emit_event
    )
    result = SimpleNamespace(
        ok=False,
        rule_id="rule_missing_key",
        session_id="trigger_session",
        final_response="",
        error=(
            "Provider 'kimi-coding-cn' is set in config.yaml but no API key "
            "was found. Set the MOONSHOT_API_KEY environment variable."
        ),
    )

    _ChatSession._emit_trigger_results(
        fake_session,
        {"source": "screen", "type": "screen.snapshot"},
        [result],
    )

    assert emitted
    event_type, payload = emitted[0]
    assert event_type == "trigger_result"
    assert payload["decision"] == "failed"
    assert "模型调用失败" in payload["final_response"]
    assert "API key" in payload["final_response"]
    assert payload["error"] == payload["final_response"]


def test_package_payload_gate_rejects_secret_and_source_artifacts(tmp_path):
    app = tmp_path / "FocusGuardian.app"
    contents = app / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    (contents / "Resources" / "docs").mkdir(parents=True)
    (contents / "Resources" / "env").mkdir(parents=True)
    (contents / "Resources" / ".git").mkdir(parents=True)
    for relative in [
        "Contents/Resources/.env",
        "Contents/Resources/config.yaml",
        "Contents/Resources/api_key.txt",
        "Contents/Resources/request_dumps/turn.json",
        "Contents/Resources/request dumps/turn.json",
        "Contents/Resources/traces/live.jsonl",
        "Contents/Resources/docs/readme.md",
        "Contents/Resources/env/runtime",
        "Contents/Resources/.git/HEAD",
    ]:
        target = app / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("leak", encoding="utf-8")

    result = subprocess.run(
        [str(PAYLOAD_GATE), str(app)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "release payload gate failed" in result.stderr
    assert ".git" in result.stderr
    assert "docs" in result.stderr
    assert "env" in result.stderr
    assert "config.yaml" in result.stderr
    assert "api_key.txt" in result.stderr
    assert "request_dumps" in result.stderr
    assert "request dumps" in result.stderr
    assert "traces" in result.stderr


def test_build_app_runs_shared_package_payload_gate():
    source = _source(BUILD_APP)

    assert '"${script_dir}/verify_app_payload.sh"' in source
    assert '"${script_dir}/package_agent_runtime.py"' in source
    assert "MIRA_PYTHON" in source
    assert "MIRA_BUILD_OUT" in source
    assert "requires Python 3.11 or newer" in source
    assert "Contents/Resources/agent-runtime" in source
    assert 'FG_DAEMON_PYTHON="${packager_python}"' in source
    assert source.index('"${script_dir}/package_agent_runtime.py"') < source.index('"${script_dir}/verify_app_payload.sh"')
    assert "LaunchServices.framework" not in source


def test_bootstrap_preserves_venv_python_and_refreshes_runtime_paths():
    source = _source(BOOTSTRAP_DEV)

    assert (
        'Path(os.environ["MIRA_BOOTSTRAP_PYTHON"]).expanduser().absolute()'
        in source
    )
    assert 'payload["hermes"]["python_interpreter"] = str(python_path)' in source
    assert 'payload["hermes"]["hermes_repo_path"] = str(runtime_path)' in source


def test_swift_backend_prefers_and_accepts_compiled_bundle_runtime():
    source = _source(HERMES_BACKEND)

    assert "bundledAgentRuntimePath" in source
    assert "gateway/run.pyc" in source
    assert "isAgentRuntimePathValid" in source
    assert "fileExists(atPath: \"\\(config.hermesRepoPath)/gateway/run.py\")" not in source


def test_agent_runtime_packager_outputs_pyc_only_external_payload(tmp_path):
    source = tmp_path / "agent-runtime"
    (source / "gateway").mkdir(parents=True)
    (source / "gateway" / "__init__.py").write_text("", encoding="utf-8")
    (source / "gateway" / "run.py").write_text(
        "def main():\n    return 'ok'\n",
        encoding="utf-8",
    )
    (source / "gateway" / "platforms").mkdir()
    (source / "gateway" / "platforms" / "__init__.py").write_text("", encoding="utf-8")
    (source / "gateway" / "platforms" / "macapp_stdio.py").write_text("", encoding="utf-8")
    (source / "docs").mkdir()
    (source / "docs" / "design.md").write_text("secret design", encoding="utf-8")
    (source / ".env").write_text("KEY=secret", encoding="utf-8")
    (source / "config.json").write_text("{}", encoding="utf-8")

    app = tmp_path / "FocusGuardian.app"
    runtime_dest = app / "Contents" / "Resources" / "agent-runtime"

    result = subprocess.run(
        [sys.executable, str(PACKAGE_RUNTIME), str(source), str(runtime_dest)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (runtime_dest / "gateway" / "run.pyc").exists()
    assert (runtime_dest / "gateway" / "__init__.pyc").exists()
    assert (runtime_dest / "gateway" / "run.pyc").read_bytes()[:4] == importlib.util.MAGIC_NUMBER
    assert not list(runtime_dest.rglob("*.py"))
    assert not (runtime_dest / "docs").exists()
    assert not (runtime_dest / ".env").exists()
    assert not (runtime_dest / "config.json").exists()

    gate_env = {
        **os.environ,
        "FG_EXTERNAL_DISTRIBUTION": "1",
        "FG_DAEMON_PYTHON": sys.executable,
    }
    gate = subprocess.run(
        [str(PAYLOAD_GATE), str(app)],
        env=gate_env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert gate.returncode == 0, gate.stderr


def test_pyc_only_payload_preserves_builtin_tool_discovery(tmp_path):
    source = tmp_path / "agent-runtime"
    (source / "gateway").mkdir(parents=True)
    (source / "gateway" / "__init__.py").write_text("", encoding="utf-8")
    (source / "gateway" / "run.py").write_text("", encoding="utf-8")

    tools_dir = source / "tools"
    tools_dir.mkdir()
    (tools_dir / "__init__.py").write_text("", encoding="utf-8")
    shutil.copy2(REPO_ROOT / "agent-runtime/tools/registry.py", tools_dir / "registry.py")
    (tools_dir / "fake_tool.py").write_text(
        textwrap.dedent(
            """
            from tools.registry import registry

            def handle_fake_tool(**_kwargs):
                return '{"ok": true}'

            registry.register(
                name="fake_tool",
                toolset="fake",
                schema={
                    "name": "fake_tool",
                    "description": "Fake tool",
                    "parameters": {"type": "object", "properties": {}},
                },
                handler=handle_fake_tool,
                description="Fake tool",
            )
            """
        ).lstrip(),
        encoding="utf-8",
    )

    runtime_dest = tmp_path / "FocusGuardian.app" / "Contents" / "Resources" / "agent-runtime"
    package = subprocess.run(
        [sys.executable, str(PACKAGE_RUNTIME), str(source), str(runtime_dest)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert package.returncode == 0, package.stderr
    assert not list(runtime_dest.rglob("*.py"))

    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                import json
                from tools.registry import discover_builtin_tools, registry

                imported = discover_builtin_tools()
                print(json.dumps({
                    "imported": imported,
                    "tools": registry.get_all_tool_names(),
                }))
                """
            ),
        ],
        env={**os.environ, "PYTHONPATH": str(runtime_dest)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert probe.returncode == 0, probe.stderr
    payload = json.loads(probe.stdout)
    assert payload["imported"] == ["tools.fake_tool"]
    assert payload["tools"] == ["fake_tool"]
