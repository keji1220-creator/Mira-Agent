#!/usr/bin/env bash
set -euo pipefail

app_path="${1:-}"
if [ -z "$app_path" ]; then
  echo "usage: verify_app_payload.sh <Mira.app>" >&2
  exit 2
fi
if [ ! -d "$app_path" ]; then
  echo "release payload gate failed for ${app_path}; app bundle not found" >&2
  exit 2
fi

# The bundled, relocatable CPython lives at Contents/Resources/python and is a
# legitimate payload for self-contained application builds. Its
# stdlib + site-packages necessarily contain thousands of *.py files, a
# config-3.11-darwin dir, certifi's cacert.pem, secrets.py, etc. — all of which
# would otherwise trip the leak patterns below. We -prune that whole subtree so
# the gate only polices the app's OWN payload (main binary, Info.plist,
# and the agent-runtime pyc tree). The raw-.py leak check is handled separately
# and scoped to the agent-runtime subtree, where any .py IS a real packaging leak
# (that tree is supposed to be pyc-only).
leaks="$(
  find "$app_path" \
    -path "*/Contents/Resources/python" -prune -o \
    \( \
      -name ".git" -o \
      -path "*/.git/*" -o \
      -name "docs" -o \
      -path "*/docs/*" -o \
      -name "env" -o \
      -path "*/env/*" -o \
      -name "*.env" -o \
      -name ".env*" -o \
      -name "config" -o \
      -path "*/config/*" -o \
      -name ".config" -o \
      -path "*/.config/*" -o \
      -name "config.json" -o \
      -name "config.yaml" -o \
      -name "config.yml" -o \
      -name "*request dumps*" -o \
      -name "*request_dump*" -o \
      -name "*request-dump*" -o \
      -name "trace" -o \
      -path "*/trace/*" -o \
      -name "traces" -o \
      -path "*/traces/*" -o \
      -iname "*api_key*" -o \
      -iname "*apikey*" -o \
      -iname "*secret*" -o \
      -iname "*.pem" \
    \) -print | head -50
)"

if [ -n "$leaks" ]; then
  echo "release payload gate failed for ${app_path}; unexpected files:" >&2
  echo "$leaks" >&2
  echo "Release app bundles must not include repo metadata, docs, env/config files, request dumps, keys, traces, or raw daemon source." >&2
  exit 1
fi

# Raw daemon source leak check — scoped to the agent-runtime payload only.
# That tree is packaged pyc-only (see scripts/package_agent_runtime.py); a
# surviving *.py there means compilation/strip failed and raw source shipped.
# (The bundled CPython tree is intentionally full-source and excluded above.)
runtime_src_leaks="$(
  find "$app_path/Contents/Resources/agent-runtime" -name "*.py" -print 2>/dev/null | head -50
)"
if [ -n "$runtime_src_leaks" ]; then
  echo "release payload gate failed for ${app_path}; raw agent-runtime source present:" >&2
  echo "$runtime_src_leaks" >&2
  echo "The agent-runtime payload must be pyc-only; raw .py source must not ship." >&2
  exit 1
fi

runtime_dir="${app_path}/Contents/Resources/agent-runtime"

if [ "${FG_EXTERNAL_DISTRIBUTION:-0}" = "1" ]; then
  pyc_count=0
  if [ -d "$runtime_dir" ]; then
    pyc_count="$(find "$runtime_dir" -type f -name "*.pyc" -print | wc -l | tr -d '[:space:]')"
  fi
  if [ "$pyc_count" = "0" ]; then
    echo "release payload gate failed for ${app_path}; external distribution requires compiled agent-runtime payload" >&2
    echo "No Contents/Resources/agent-runtime/*.pyc files were found. This build is fail-safe local-dev only and is not externally distributable until full pyc packaging lands." >&2
    exit 1
  fi
fi

if [ -d "$runtime_dir" ]; then
  gate_python="${FG_DAEMON_PYTHON:-${PYTHON:-python3}}"
  if ! command -v "$gate_python" >/dev/null 2>&1 && [ ! -x "$gate_python" ]; then
    if [ "${FG_EXTERNAL_DISTRIBUTION:-0}" = "1" ]; then
      echo "release payload gate failed for ${app_path}; daemon python not found: ${gate_python}" >&2
      echo "Set FG_DAEMON_PYTHON to the interpreter that will run the bundled agent-runtime." >&2
      exit 1
    fi
    echo "⚠️  payload importability check skipped; daemon python not found: ${gate_python}" >&2
    exit 0
  fi

  if ! PYTHONPATH="${runtime_dir}${PYTHONPATH:+:${PYTHONPATH}}" "$gate_python" - "$runtime_dir" <<'PY'
import importlib
import pathlib
import sys

runtime_dir = pathlib.Path(sys.argv[1]).resolve()
if sys.version_info < (3, 11):
    raise SystemExit(
        f"python>=3.11 required for packaged agent-runtime; got {sys.version.split()[0]}"
    )
sys.path.insert(0, str(runtime_dir))
importlib.import_module("gateway.run")
importlib.import_module("gateway.platforms.macapp_stdio")
PY
  then
    echo "release payload gate failed for ${app_path}; bundled agent-runtime is not importable by ${gate_python}" >&2
    echo "The app may build but the Hermes/Mira daemon would fail at launch on a clean machine." >&2
    exit 1
  fi
fi
