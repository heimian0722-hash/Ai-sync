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
  --add-data "$ROOT/assets/ai-sync.png:assets" \
  --name "AiSync" \
  "$ROOT/app.py"

rm -rf "$ROOT/dist/dmg_stage" "$ROOT/dist/AiSync-macOS.dmg"
mkdir -p "$ROOT/dist/dmg_stage"
cp -R "$ROOT/dist/AiSync.app" "$ROOT/dist/dmg_stage/"
ln -s /Applications "$ROOT/dist/dmg_stage/Applications"
hdiutil create -volname "Ai Sync" -srcfolder "$ROOT/dist/dmg_stage" -ov -format UDZO "$ROOT/dist/AiSync-macOS.dmg"
rm -rf "$ROOT/dist/dmg_stage"

echo ""
echo "BUILD DONE: $ROOT/dist/AiSync.app"
echo "DMG DONE:   $ROOT/dist/AiSync-macOS.dmg"
