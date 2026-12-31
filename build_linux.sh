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
  --add-data "$ROOT/assets/ai-sync.png:assets" \
  --name "AiSync" \
  "$ROOT/app.py"

chmod +x "$ROOT/dist/AiSync"

# Build standard .deb package if dpkg-deb is available
if command -v dpkg-deb >/dev/null 2>&1; then
  UNAME_ARCH="$(uname -m)"
  case "$UNAME_ARCH" in
    x86_64|amd64)
      DEB_ARCH="amd64"
      ASSET_ARCH="x86_64"
      ;;
    aarch64|arm64)
      DEB_ARCH="arm64"
      ASSET_ARCH="arm64"
      ;;
    *)
      DEB_ARCH="$UNAME_ARCH"
      ASSET_ARCH="$UNAME_ARCH"
      ;;
  esac

  if [ -n "${AISYNC_VERSION:-}" ]; then
    PKG_VER="${AISYNC_VERSION#v}"
  elif [ -f "$ROOT/version_info.txt" ]; then
    PKG_VER="$("$PYTHON_BIN" -c "import re, pathlib; m=re.search(r\"ProductVersion'\\s*,\\s*'([0-9]+\\.[0-9]+\\.[0-9]+)\", pathlib.Path('$ROOT/version_info.txt').read_text(encoding='utf-8')); print(m.group(1) if m else '1.0.5')")"
  else
    PKG_VER="1.0.5"
  fi
  STAGE="$ROOT/dist/deb_stage"
  DEB_OUT="$ROOT/dist/AiSync-linux-${ASSET_ARCH}.deb"

  rm -rf "$STAGE" "$DEB_OUT"
  mkdir -p "$STAGE/DEBIAN" \
           "$STAGE/opt/ai-sync" \
           "$STAGE/usr/bin" \
           "$STAGE/usr/share/applications" \
           "$STAGE/usr/share/icons/hicolor/scalable/apps"

  cp "$ROOT/dist/AiSync" "$STAGE/opt/ai-sync/AiSync"
  chmod 0755 "$STAGE/opt/ai-sync/AiSync"
  ln -s /opt/ai-sync/AiSync "$STAGE/usr/bin/ai-sync"

  cat > "$STAGE/usr/share/applications/ai-sync.desktop" <<'EOF'
[Desktop Entry]
Version=1.0
Type=Application
Name=Ai Sync
Comment=Cross-platform sync tool for Antigravity, T3 Code, OpenCode, Skills & MCP
Exec=/opt/ai-sync/AiSync
Icon=ai-sync
Terminal=false
Categories=Utility;Network;
StartupNotify=true
EOF
  chmod 0644 "$STAGE/usr/share/applications/ai-sync.desktop"

  if [ -f "$ROOT/assets/ai-sync.svg" ]; then
    cp "$ROOT/assets/ai-sync.svg" "$STAGE/usr/share/icons/hicolor/scalable/apps/ai-sync.svg"
  else
    cat > "$STAGE/usr/share/icons/hicolor/scalable/apps/ai-sync.svg" <<'EOF'
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <defs>
    <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#1d4ed8"/>
      <stop offset="100%" stop-color="#0ea5e9"/>
    </linearGradient>
  </defs>
  <rect width="128" height="128" rx="26" fill="url(#g)"/>
  <path d="M40 48a28 28 0 0 1 45-10l6-6v22H69l9-9a18 18 0 0 0-29 7l-9-4zm48 32a28 28 0 0 1-45 10l-6 6V74h22l-9 9a18 18 0 0 0 29-7l9 4z" fill="#ffffff"/>
</svg>
EOF
  fi
  chmod 0644 "$STAGE/usr/share/icons/hicolor/scalable/apps/ai-sync.svg"

  INSTALLED_KB="$(du -sk "$STAGE/opt" | awk '{print $1}')"
  cat > "$STAGE/DEBIAN/control" <<EOF
Package: ai-sync
Version: ${PKG_VER}
Section: utils
Priority: optional
Architecture: ${DEB_ARCH}
Installed-Size: ${INSTALLED_KB}
Maintainer: heimian0722-hash
Depends: libc6, libx11-6, libfontconfig1, libxft2
Homepage: https://github.com/heimian0722-hash/Ai-sync
Description: Cross-platform AI data sync tool for Antigravity, T3 Code, OpenCode, Skills & MCP
 Lightweight GUI tool to sync Antigravity, T3 Code, OpenCode, Skills, MCP, and SSH configs over LAN/Tailscale or zip bundles.
EOF
  chmod 0644 "$STAGE/DEBIAN/control"

  cat > "$STAGE/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
chmod 0755 /opt/ai-sync/AiSync || true
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
EOF
  find "$STAGE" -type d -exec chmod 0755 {} +
  chmod 0755 "$STAGE/DEBIAN/postinst"
  dpkg-deb --build --root-owner-group "$STAGE" "$DEB_OUT"
  rm -rf "$STAGE"
  echo "DEB DONE:   $DEB_OUT"
fi

echo ""
echo "BUILD DONE: $ROOT/dist/AiSync"
