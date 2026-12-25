#!/usr/bin/env bash
# Build and launch the native macOS Backread Usage Menu Bar app (LSUIElement).
# Compiled bundle is stored outside git in ~/Library/Application Support/Backread/.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_SWIFT="${ROOT_DIR}/macos/BackreadMenuBar.swift"
APP_SUPPORT="${HOME}/Library/Application Support/Backread"
APP_BUNDLE="${APP_SUPPORT}/BackreadMenuBar.app"
BIN_PATH="${APP_BUNDLE}/Contents/MacOS/BackreadMenuBar"
PLIST_PATH="${APP_BUNDLE}/Contents/Info.plist"

BUILD_ONLY=0
REBUILD=0
STOP_ONLY=0
HOST="${AGENT_LENS_HOST:-127.0.0.1}"
PORT="${AGENT_LENS_PORT:-4318}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --build-only)
      BUILD_ONLY=1
      shift
      ;;
    --rebuild)
      REBUILD=1
      shift
      ;;
    --stop)
      STOP_ONLY=1
      shift
      ;;
    --host)
      HOST="${2:?Missing value for --host}"
      shift 2
      ;;
    --port)
      PORT="${2:?Missing value for --port}"
      shift 2
      ;;
    -h|--help)
      echo "Usage: ./scripts/menubar.sh [--build-only] [--rebuild] [--stop] [--host HOST] [--port PORT]"
      exit 0
      ;;
    *)
      echo "[backread-menubar] Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "[backread-menubar] Error: native menu bar app requires macOS." >&2
  exit 1
fi

if [[ "${STOP_ONLY}" -eq 1 ]]; then
  pkill -f "BackreadMenuBar.app/Contents/MacOS/BackreadMenuBar" 2>/dev/null || true
  echo "[backread-menubar] Stopped."
  exit 0
fi

if ! command -v swiftc >/dev/null 2>&1; then
  echo "[backread-menubar] Error: swiftc not found. Install Xcode Command Line Tools (xcode-select --install)." >&2
  exit 1
fi

PYTHON_BIN="$(command -v python3 || echo /usr/bin/python3)"
if [[ -x "/opt/homebrew/bin/python3" ]]; then
  PYTHON_BIN="/opt/homebrew/bin/python3"
elif [[ -x "/usr/bin/python3" ]]; then
  PYTHON_BIN="/usr/bin/python3"
fi

mkdir -p "${APP_BUNDLE}/Contents/MacOS"

if [[ "${REBUILD}" -eq 1 ]] || [[ ! -x "${BIN_PATH}" ]] || [[ "${SRC_SWIFT}" -nt "${BIN_PATH}" ]]; then
  echo "[backread-menubar] Compiling native macOS menu bar app..."
  swiftc -O \
    -parse-as-library \
    -framework AppKit \
    -framework SwiftUI \
    -framework Foundation \
    "${SRC_SWIFT}" \
    -o "${BIN_PATH}"
fi

cat >"${PLIST_PATH}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key>
  <string>BackreadMenuBar</string>
  <key>CFBundleIdentifier</key>
  <string>com.backread.menubar</string>
  <key>CFBundleName</key>
  <string>Backread Usage</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0</string>
  <key>LSMinimumSystemVersion</key>
  <string>14.0</string>
  <key>LSUIElement</key>
  <true/>
  <key>BackreadRepoRoot</key>
  <string>${ROOT_DIR}</string>
  <key>BackreadHost</key>
  <string>${HOST}</string>
  <key>BackreadPort</key>
  <string>${PORT}</string>
  <key>BackreadPython</key>
  <string>${PYTHON_BIN}</string>
</dict>
</plist>
EOF

if [[ "${BUILD_ONLY}" -eq 1 ]]; then
  echo "[backread-menubar] Built -> ${APP_BUNDLE}"
  exit 0
fi

# Restart cleanly if an older instance is already running
pkill -f "BackreadMenuBar.app/Contents/MacOS/BackreadMenuBar" 2>/dev/null || true
sleep 0.2
open -a "${APP_BUNDLE}"
echo "[backread-menubar] Launched in macOS menu bar -> ${APP_BUNDLE}"
