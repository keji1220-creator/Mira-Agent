#!/bin/bash
set -euo pipefail

if command -v python3 >/dev/null 2>&1; then
  echo "[OK] Python 3 is available for optional local file serving."
else
  echo "[WARN] Python 3 is not available; open self-contained sketches directly in a browser."
fi
echo "[OK] Browser-native HTML/PNG/GIF/SVG workflows require only a modern browser."
echo "[INFO] scripts/render.sh is an unsupported-path diagnostic, not an MP4 renderer."
