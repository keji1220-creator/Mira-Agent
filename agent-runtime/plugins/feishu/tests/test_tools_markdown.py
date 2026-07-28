"""Tests for the feishu markdown tools.

Covers:

- ``feishu_markdown_create_in_drive`` — writes content to a temp .md
  file, uploads via ``lark-cli drive +upload`` with the expected argv,
  and always cleans up the temp file (even when lark-cli fails).
- ``feishu_markdown_fetch_from_drive`` — calls ``lark-cli drive
  +download --file-token <X> --format markdown`` with ``fmt=None``
  (so run_lark doesn't try to parse the body as JSON), and returns
  the raw markdown text to the model.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List
from unittest import mock

from plugins.feishu._lark import LarkResult
from plugins.feishu.tools import (
    feishu_markdown_create_in_drive,
    feishu_markdown_fetch_from_drive,
)


def _ok_json_result(data: Dict[str, Any]) -> LarkResult:
    return LarkResult(
        ok=True, data=data, raw_stdout=json.dumps(data),
        raw_stderr="", code=0,
    )


def _ok_text_result(text: str) -> LarkResult:
    """Mimic run_lark's response when fmt=None: data is the raw stdout string."""
    return LarkResult(
        ok=True, data=text, raw_stdout=text, raw_stderr="", code=0,
    )


# ============================================================================
# feishu_markdown_create_in_drive
# ============================================================================


def test_markdown_create_uploads_with_md_suffix_and_cleans_temp_file():
    """Happy path: handler writes content to a temp .md file, builds the
    correct upload argv, and removes the temp file after the run."""
    captured: Dict[str, Any] = {}

    def fake_run_lark(args: List[str], **kwargs: Any) -> LarkResult:
        captured["args"] = list(args)
        captured["kwargs"] = kwargs
        # --file flag carries the temp path.
        local_path = args[args.index("--file") + 1]
        captured["tmp_path_during_call"] = local_path
        captured["tmp_existed_during_call"] = os.path.exists(local_path)
        with open(local_path, "r", encoding="utf-8") as fh:
            captured["tmp_contents"] = fh.read()
        return _ok_json_result({
            "file_token": "boxbn_abc",
            "url": "https://feishu.cn/file/boxbn_abc",
        })

    with mock.patch.object(
        feishu_markdown_create_in_drive, "run_lark", side_effect=fake_run_lark,
    ):
        raw = feishu_markdown_create_in_drive._handler({
            "parent_folder_token": "fldrcnXYZ",
            "name": "weekly-notes",
            "content": "# Hello\n\nbody body body",
        })

    # `markdown +create --file --folder-token --name`.
    args = captured["args"]
    assert args[0] == "markdown"
    assert args[1] == "+create"
    assert "--file" in args
    assert "--folder-token" in args
    assert args[args.index("--folder-token") + 1] == "fldrcnXYZ"
    assert "--name" in args
    # name does NOT already end with .md → handler appends .md
    assert args[args.index("--name") + 1] == "weekly-notes.md"

    # run_lark kwargs
    assert captured["kwargs"]["fmt"] == "json"
    assert captured["kwargs"]["as_identity"] == "user"

    # Temp file existed during the call + content matches what we passed.
    assert captured["tmp_existed_during_call"] is True
    assert captured["tmp_contents"] == "# Hello\n\nbody body body"
    # The handler's temp file lives in the system temp dir.
    assert captured["tmp_path_during_call"].endswith(".md")

    # After the handler returns, the temp file is gone.
    assert not os.path.exists(captured["tmp_path_during_call"])

    # Response surfaces the LarkResult data unwrapped.
    parsed = json.loads(raw)
    assert parsed["ok"] is True
    assert parsed["data"]["file_token"] == "boxbn_abc"


def test_markdown_create_preserves_existing_md_extension():
    """If the user passes 'notes.md' (already has extension), the
    handler must not double-append to 'notes.md.md'."""
    captured: Dict[str, Any] = {}

    def fake_run_lark(args: List[str], **kwargs: Any) -> LarkResult:
        captured["args"] = list(args)
        return _ok_json_result({"file_token": "boxbn_ok"})

    with mock.patch.object(
        feishu_markdown_create_in_drive, "run_lark", side_effect=fake_run_lark,
    ):
        feishu_markdown_create_in_drive._handler({
            "parent_folder_token": "fldrA",
            "name": "notes.md",
            "content": "x",
        })

    name_value = captured["args"][captured["args"].index("--name") + 1]
    assert name_value == "notes.md"


def test_markdown_create_cleans_temp_file_on_lark_failure():
    """When lark-cli fails, the temp file MUST still be removed."""
    captured: Dict[str, Any] = {}

    def fake_run_lark(args: List[str], **kwargs: Any) -> LarkResult:
        # --file flag.
        local_path = args[args.index("--file") + 1]
        captured["tmp_path"] = local_path
        captured["tmp_existed_during_call"] = os.path.exists(local_path)
        return LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="quota exceeded",
            code=1, error_kind="GENERIC", error="quota exceeded",
        )

    with mock.patch.object(
        feishu_markdown_create_in_drive, "run_lark", side_effect=fake_run_lark,
    ):
        raw = feishu_markdown_create_in_drive._handler({
            "parent_folder_token": "fldr1",
            "name": "x",
            "content": "y",
        })

    assert captured["tmp_existed_during_call"] is True
    # Cleaned up even though the upload failed.
    assert not os.path.exists(captured["tmp_path"])

    parsed = json.loads(raw)
    assert parsed["ok"] is False
    assert parsed["error_kind"] == "GENERIC"


def test_markdown_create_missing_required_args_short_circuits():
    """Missing parent_folder_token / name / content: error without
    calling lark-cli."""
    called = {"hit": False}

    def fake_run_lark(*_a: Any, **_kw: Any) -> LarkResult:
        called["hit"] = True
        return _ok_json_result({})

    with mock.patch.object(
        feishu_markdown_create_in_drive, "run_lark", side_effect=fake_run_lark,
    ):
        # Missing parent_folder_token
        raw1 = feishu_markdown_create_in_drive._handler(
            {"name": "x", "content": "y"},
        )
        # Missing name
        raw2 = feishu_markdown_create_in_drive._handler(
            {"parent_folder_token": "f", "content": "y"},
        )

    assert called["hit"] is False
    for raw in (raw1, raw2):
        parsed = json.loads(raw)
        assert parsed["ok"] is False


def test_markdown_create_empty_content_is_allowed():
    """An empty markdown file is a valid (if weird) upload. Don't
    short-circuit on an empty content string."""
    captured: Dict[str, Any] = {}

    def fake_run_lark(args: List[str], **kwargs: Any) -> LarkResult:
        # --file flag.
        local_path = args[args.index("--file") + 1]
        with open(local_path, "r", encoding="utf-8") as fh:
            captured["tmp_contents"] = fh.read()
        return _ok_json_result({"file_token": "boxbn_empty"})

    with mock.patch.object(
        feishu_markdown_create_in_drive, "run_lark", side_effect=fake_run_lark,
    ):
        raw = feishu_markdown_create_in_drive._handler({
            "parent_folder_token": "fldr1",
            "name": "empty",
            "content": "",
        })

    assert captured["tmp_contents"] == ""
    parsed = json.loads(raw)
    assert parsed["ok"] is True


def test_markdown_create_schema_metadata():
    schema = feishu_markdown_create_in_drive.SCHEMA
    assert schema["name"] == "feishu_markdown_create_in_drive"
    assert schema["metadata"]["domain"] == "markdown"
    assert schema["metadata"]["dangerous"] is False
    assert set(schema["parameters"]["required"]) == {
        "parent_folder_token", "name", "content",
    }


# ============================================================================
# feishu_markdown_fetch_from_drive
# ============================================================================


def test_markdown_fetch_calls_download_with_markdown_format():
    """Handler invokes drive +download --file-token <X> --format markdown
    and returns the raw markdown body to the model."""
    captured: Dict[str, Any] = {}
    body = "# Title\n\nSome **markdown** content."

    def fake_run_lark(args: List[str], **kwargs: Any) -> LarkResult:
        captured["args"] = list(args)
        captured["kwargs"] = kwargs
        return _ok_text_result(body)

    with mock.patch.object(
        feishu_markdown_fetch_from_drive, "run_lark", side_effect=fake_run_lark,
    ):
        raw = feishu_markdown_fetch_from_drive._handler(
            {"file_token": "boxbn_xyz"},
        )

    # native `markdown +fetch --file-token`.
    assert captured["args"] == [
        "markdown", "+fetch",
        "--file-token", "boxbn_xyz",
    ]
    assert captured["kwargs"]["fmt"] == "json"
    assert captured["kwargs"]["as_identity"] == "user"

    parsed = json.loads(raw)
    assert parsed["ok"] is True
    assert parsed["data"] == body


def test_markdown_fetch_missing_file_token_short_circuits():
    called = {"hit": False}

    def fake_run_lark(*_a: Any, **_kw: Any) -> LarkResult:
        called["hit"] = True
        return _ok_text_result("")

    with mock.patch.object(
        feishu_markdown_fetch_from_drive, "run_lark", side_effect=fake_run_lark,
    ):
        raw = feishu_markdown_fetch_from_drive._handler({"file_token": "  "})

    assert called["hit"] is False
    parsed = json.loads(raw)
    assert parsed["ok"] is False
    assert "file_token" in parsed["error"]


def test_markdown_fetch_propagates_lark_failure():
    """When lark-cli returns a classified error, the handler must
    surface error_kind + remediation, not silently swallow it."""

    def fake_run_lark(args: List[str], **kwargs: Any) -> LarkResult:
        return LarkResult(
            ok=False, data=None, raw_stdout="", raw_stderr="not authenticated",
            code=1, error_kind="AUTH_EXPIRED", error="not authenticated",
        )

    with mock.patch.object(
        feishu_markdown_fetch_from_drive, "run_lark", side_effect=fake_run_lark,
    ):
        raw = feishu_markdown_fetch_from_drive._handler(
            {"file_token": "boxbn_x"},
        )

    parsed = json.loads(raw)
    assert parsed["ok"] is False
    assert parsed["error_kind"] == "AUTH_EXPIRED"
    assert "lark-cli auth login" in parsed["remediation"]


def test_markdown_fetch_schema_metadata():
    schema = feishu_markdown_fetch_from_drive.SCHEMA
    assert schema["name"] == "feishu_markdown_fetch_from_drive"
    assert schema["metadata"]["domain"] == "markdown"
    assert schema["metadata"]["dangerous"] is False
    assert schema["parameters"]["required"] == ["file_token"]


# ============================================================================
# tools/ package auto-discovery
# ============================================================================


def test_register_callbacks_invoke_registry():
    """Each module's register() must call the registry with its schema +
    handler. We're not auto-discovery-testing here (that's covered by
    plugins/feishu/tools/__init__.py + the listener-level integration
    surface); we just check the local contract."""
    calls: List[Dict[str, Any]] = []

    class FakeRegistry:
        def register(self, *args: Any, **kwargs: Any) -> None:
            calls.append({"args": args, "kwargs": kwargs})

    registry = FakeRegistry()
    feishu_markdown_create_in_drive.register(registry)
    feishu_markdown_fetch_from_drive.register(registry)

    assert len(calls) == 2
    names = {c["kwargs"].get("name") for c in calls}
    assert names == {
        "feishu_markdown_create_in_drive",
        "feishu_markdown_fetch_from_drive",
    }
