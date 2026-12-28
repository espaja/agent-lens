#!/usr/bin/env bash
# Keep the same entry point in source checkouts and installed hosts.
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec "${LENS_PYTHON:-python3}" -B "${ROOT_DIR}/macos/menubar.py" "$@"
