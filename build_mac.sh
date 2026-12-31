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

export MACOSX_DEPLOYMENT_TARGET="${MACOSX_DEPLOYMENT_TARGET:-14.0}"

UNAME_ARCH="$(uname -m)"
case "$UNAME_ARCH" in
  arm64|aarch64) ASSET_ARCH="arm64" ;;
  x86_64|amd64)  ASSET_ARCH="x86_64" ;;
  *)             ASSET_ARCH="$UNAME_ARCH" ;;
esac
DMG_NAME="AiSync-macOS-${ASSET_ARCH}.dmg"

pyinstaller \
  --noconfirm \
  --clean \
  --windowed \
  --add-data "$ROOT/assets/ai-sync.png:assets" \
  --name "AiSync" \
  "$ROOT/app.py"

rm -rf "$ROOT/dist/dmg_stage" "$ROOT/dist/$DMG_NAME" "$ROOT/dist/AiSync-macOS.dmg"
mkdir -p "$ROOT/dist/dmg_stage"
cp -R "$ROOT/dist/AiSync.app" "$ROOT/dist/dmg_stage/"
ln -s /Applications "$ROOT/dist/dmg_stage/Applications"
hdiutil create -volname "Ai Sync" -srcfolder "$ROOT/dist/dmg_stage" -ov -format UDZO "$ROOT/dist/$DMG_NAME"
rm -rf "$ROOT/dist/dmg_stage"

echo ""
echo "BUILD DONE: $ROOT/dist/AiSync.app (MACOSX_DEPLOYMENT_TARGET=$MACOSX_DEPLOYMENT_TARGET, arch=$ASSET_ARCH)"
echo "DMG DONE:   $ROOT/dist/$DMG_NAME"
