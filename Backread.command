#!/bin/bash
# Double-click in Finder to start the actual local application. Stop with Ctrl+C.
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONDONTWRITEBYTECODE=1
echo "Backread · 保持此窗口打开，按 Control+C 停止服务。"
exec ./scripts/dev.sh --prod --host 127.0.0.1 --open-chrome
