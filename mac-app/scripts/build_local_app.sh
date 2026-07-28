#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mac_app_dir="$(cd "${script_dir}/.." && pwd)"
repo_root="$(cd "${mac_app_dir}/.." && pwd)"

output_root="${MIRA_BUILD_OUT:-${repo_root}/dist-local}"
scratch_path="${MIRA_SWIFT_SCRATCH:-${output_root}/swift-build}"
app_path="${output_root}/Mira.app"
runtime_source="${repo_root}/agent-runtime"
packager_python="${MIRA_PYTHON:-python3}"

if ! "${packager_python}" -c \
  'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
  >/dev/null 2>&1; then
  echo "Mira requires Python 3.11 or newer; set MIRA_PYTHON to that interpreter." >&2
  exit 1
fi

if [ ! -f "${runtime_source}/gateway/run.py" ]; then
  echo "agent-runtime source is missing: ${runtime_source}" >&2
  exit 1
fi

echo "→ build Swift executable"
swift build \
  --package-path "${mac_app_dir}" \
  --scratch-path "${scratch_path}" \
  -c release

echo "→ assemble local app bundle"
rm -rf "${app_path}"
mkdir -p "${app_path}/Contents/MacOS" "${app_path}/Contents/Resources"
cp "${scratch_path}/release/FocusGuardian" \
  "${app_path}/Contents/MacOS/FocusGuardian"
cp "${mac_app_dir}/Info.plist" "${app_path}/Contents/Info.plist"

echo "→ compile source runtime into the local app payload"
"${packager_python}" \
  "${script_dir}/package_agent_runtime.py" \
  "${runtime_source}" \
  "${app_path}/Contents/Resources/agent-runtime"

echo "→ ad-hoc sign local developer build"
codesign --force --deep --sign - \
  --identifier "ai.proactive.focusguardian" \
  --entitlements "${mac_app_dir}/FocusGuardian.entitlements" \
  "${app_path}"

FG_DAEMON_PYTHON="${packager_python}" \
  "${script_dir}/verify_app_payload.sh" "${app_path}"
codesign --verify --deep --strict --verbose=2 "${app_path}"

echo "Built local developer app: ${app_path}"
echo "This app uses your external Python environment; it is not a notarized distribution."
