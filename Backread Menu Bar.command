#!/bin/bash
# Double-click in Finder to build and start Backread Usage in the macOS top menu bar.
set -euo pipefail
cd "$(dirname "$0")"
exec ./scripts/menubar.sh "$@"
