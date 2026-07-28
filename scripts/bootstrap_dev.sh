#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "${script_dir}/.." && pwd)"
runtime_root="${repo_root}/agent-runtime"
bootstrap_python="${MIRA_PYTHON:-python3}"
venv_root="${runtime_root}/.venv"
data_root="${MIRA_DATA_ROOT:-${HOME}/.focusguardian}"
config_path="${MIRA_CONFIG_PATH:-${data_root}/config.json}"

if ! "${bootstrap_python}" -c \
  'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
  >/dev/null 2>&1; then
  echo "Mira requires Python 3.11 or newer; set MIRA_PYTHON accordingly." >&2
  exit 1
fi

echo "→ create Python environment"
"${bootstrap_python}" -m venv "${venv_root}"
"${venv_root}/bin/python" -m pip install --upgrade pip
"${venv_root}/bin/python" -m pip install -e "${runtime_root}[dev,feishu,web]"

echo "→ write a secret-free local config"
MIRA_BOOTSTRAP_CONFIG="${config_path}" \
MIRA_BOOTSTRAP_RUNTIME="${runtime_root}" \
MIRA_BOOTSTRAP_PYTHON="${venv_root}/bin/python" \
"${venv_root}/bin/python" - <<'PY'
import json
import os
import tempfile
from pathlib import Path

config_path = Path(os.environ["MIRA_BOOTSTRAP_CONFIG"]).expanduser().resolve()
runtime_path = Path(os.environ["MIRA_BOOTSTRAP_RUNTIME"]).resolve()
# Keep the venv entry-point path intact. Resolving this symlink would turn
# `.venv/bin/python` into the Homebrew/system interpreter and lose the venv's
# installed dependencies when launchd starts the gateway.
python_path = Path(os.environ["MIRA_BOOTSTRAP_PYTHON"]).expanduser().absolute()

if config_path.exists():
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Refusing to overwrite malformed config {config_path}: {exc}")
    if not isinstance(payload, dict):
        raise SystemExit(f"Refusing to overwrite non-object config: {config_path}")
else:
    payload = {}

defaults = {
    "llm": {
        "provider": "moonshot-cn",
        "base_url": "https://api.moonshot.cn/v1",
        "model_timeline": "kimi-k2.5",
        "model_reduce": "kimi-k2.5",
        "model_classify": "kimi-k2.5",
        "api_key": "",
    },
    "capture": {
        "min_capture_gap_seconds": 5.0,
        "same_window_dedup_seconds": 30.0,
    },
    "session": {
        "gap_minutes": 15,
        "max_session_hours": 4,
        "flush_minutes": 5,
    },
    "hermes": {
        "provider": "moonshot-cn",
        "model": "kimi-k2.5",
        "base_url": "https://api.moonshot.cn/v1",
        "python_interpreter": str(python_path),
        "hermes_repo_path": str(runtime_path),
    },
}

for section_name, section_defaults in defaults.items():
    current = payload.get(section_name)
    if current is None:
        current = {}
        payload[section_name] = current
    if not isinstance(current, dict):
        raise SystemExit(f"Refusing to replace non-object section: {section_name}")
    for key, value in section_defaults.items():
        current.setdefault(key, value)

# Bootstrap owns the local runtime location. Refresh these two paths when a
# developer moves the clone or migrates from an installed distribution.
payload["hermes"]["python_interpreter"] = str(python_path)
payload["hermes"]["hermes_repo_path"] = str(runtime_path)

config_path.parent.mkdir(parents=True, exist_ok=True)
with tempfile.NamedTemporaryFile(
    mode="w",
    encoding="utf-8",
    dir=config_path.parent,
    prefix=".config.",
    suffix=".tmp",
    delete=False,
) as handle:
    json.dump(payload, handle, indent=2, ensure_ascii=False, sort_keys=True)
    handle.write("\n")
    temp_path = Path(handle.name)
os.chmod(temp_path, 0o600)
os.replace(temp_path, config_path)
os.chmod(config_path, 0o600)
print(f"Config: {config_path}")
PY

echo "Bootstrap complete."
echo "No API key was written. Add your own key from Mira Settings after launch."
