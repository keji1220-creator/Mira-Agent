from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest


def _dashboard_args() -> SimpleNamespace:
    return SimpleNamespace(
        status=False,
        stop=False,
        tui=False,
        host="127.0.0.1",
        port=9119,
        no_open=True,
        insecure=False,
    )


def test_missing_tui_fails_before_node_setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from hermes_cli import main

    monkeypatch.delenv("HERMES_TUI_DIR", raising=False)

    def unexpected_node_setup() -> None:
        raise AssertionError("Node setup must not run when the TUI is absent")

    monkeypatch.setattr(main, "_ensure_tui_node", unexpected_node_setup)
    with pytest.raises(SystemExit) as exc:
        main._make_tui_argv(tmp_path / "ui-tui", tui_dev=False)
    assert exc.value.code == 2


def test_external_tui_bundle_is_resolved_without_install(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hermes_cli import main

    bundle = tmp_path / "tui"
    entry = bundle / "dist" / "entry.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("// test bundle\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_TUI_DIR", str(bundle))
    monkeypatch.setattr(main, "_ensure_tui_node", lambda: None)
    monkeypatch.setattr(main.shutil, "which", lambda name: f"/test-bin/{name}")

    argv, cwd = main._make_tui_argv(tmp_path / "missing-source", tui_dev=False)
    assert argv == ["/test-bin/node", str(entry)]
    assert cwd == bundle


def test_dashboard_rejects_incomplete_external_dist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hermes_cli import main

    monkeypatch.setitem(sys.modules, "fastapi", types.ModuleType("fastapi"))
    monkeypatch.setitem(sys.modules, "uvicorn", types.ModuleType("uvicorn"))
    monkeypatch.setenv("HERMES_WEB_DIST", str(tmp_path / "missing"))

    with pytest.raises(SystemExit) as exc:
        main.cmd_dashboard(_dashboard_args())
    assert exc.value.code == 2


def test_dashboard_normalizes_external_dist_before_server_import(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hermes_cli import main

    dist = tmp_path / "spa"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html>\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_WEB_DIST", "~/spa")
    monkeypatch.setitem(sys.modules, "fastapi", types.ModuleType("fastapi"))
    monkeypatch.setitem(sys.modules, "uvicorn", types.ModuleType("uvicorn"))

    calls: list[dict[str, object]] = []
    server = types.ModuleType("hermes_cli.web_server")
    server.start_server = lambda **kwargs: calls.append(kwargs)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server", server)

    main.cmd_dashboard(_dashboard_args())
    assert os.environ["HERMES_WEB_DIST"] == str(dist)
    assert calls == [
        {
            "host": "127.0.0.1",
            "port": 9119,
            "open_browser": False,
            "allow_public": False,
            "embedded_chat": False,
        }
    ]


def test_whatsapp_setup_fails_before_tty_or_config_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hermes_cli import main

    monkeypatch.setattr(main, "PROJECT_ROOT", tmp_path)

    def unexpected_call(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("setup must fail before prompting or writing configuration")

    monkeypatch.setattr(main, "_require_tty", unexpected_call)
    monkeypatch.setattr("builtins.input", unexpected_call)
    with pytest.raises(SystemExit) as exc:
        main.cmd_whatsapp(SimpleNamespace())
    assert exc.value.code == 2


def test_neutts_requires_operator_supplied_reference_media(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tools import tts_tool

    monkeypatch.setattr(
        tts_tool.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("synthesis must not start without reference media")
        ),
    )

    with pytest.raises(ValueError, match="ref_audio.*ref_text"):
        tts_tool._generate_neutts("hello", str(tmp_path / "out.wav"), {"neutts": {}})

    with pytest.raises(FileNotFoundError, match="ref_audio.*ref_text"):
        tts_tool._generate_neutts(
            "hello",
            str(tmp_path / "out.wav"),
            {
                "neutts": {
                    "ref_audio": str(tmp_path / "missing.wav"),
                    "ref_text": str(tmp_path / "missing.txt"),
                }
            },
        )


def test_rl_backend_absence_is_explicit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tools import rl_training_tool

    missing_backend = tmp_path / "tinker-atropos"
    monkeypatch.setattr(rl_training_tool, "TINKER_ATROPOS_ROOT", missing_backend)
    monkeypatch.setattr(
        rl_training_tool,
        "ENVIRONMENTS_DIR",
        missing_backend / "tinker_atropos" / "environments",
    )
    monkeypatch.setenv("TINKER_API_KEY", "test-only")
    monkeypatch.setenv("WANDB_API_KEY", "test-only")

    assert rl_training_tool.check_rl_api_keys() is False
    payload = json.loads(asyncio.run(rl_training_tool.rl_list_environments()))
    assert payload["environments"] == []


def test_p5_headless_wrapper_is_an_explicit_unsupported_path() -> None:
    runtime = Path(__file__).resolve().parents[2]
    wrapper = runtime / "skills" / "creative" / "p5js" / "scripts" / "render.sh"
    result = subprocess.run(
        ["bash", str(wrapper)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
