#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "ERROR: python3 not found. Install Python 3.11+ and tkinter (e.g. sudo apt-get install -y python3 python3-venv python3-tk)."
  exit 1
fi

if [ ! -d ".venv-linux" ]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv --python "$PYTHON_BIN" .venv-linux
  else
    "$PYTHON_BIN" -m venv .venv-linux
  fi
fi

if command -v uv >/dev/null 2>&1; then
  uv pip install --python .venv-linux/bin/python pyinstaller
else
  .venv-linux/bin/python -m pip install --upgrade pip pyinstaller
fi

.venv-linux/bin/pyinstaller \
  --noconfirm \
  --clean \
  --onefile \
  --windowed \
  --name "AiSync" \
  "$ROOT/app.py"

echo ""
echo "BUILD DONE: $ROOT/dist/AiSync"
