#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "ERROR: python3 not found. Install Python 3.11+ (e.g. brew install python python-tk)."
  exit 1
fi

if [ ! -d ".venv-mac" ]; then
  "$PYTHON_BIN" -m venv .venv-mac
fi

source .venv-mac/bin/activate
python -m pip install --upgrade pip pyinstaller

pyinstaller \
  --noconfirm \
  --clean \
  --windowed \
  --name "AiSync" \
  "$ROOT/app.py"

echo ""
echo "BUILD DONE: $ROOT/dist/AiSync.app"
