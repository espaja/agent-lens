#!/usr/bin/env bash
set -euo pipefail

SOURCE="${BASH_SOURCE[0]}"
while [[ -h "${SOURCE}" ]]; do
  DIR="$(cd -P "$(dirname "${SOURCE}")" && pwd)"
  SOURCE="$(readlink "${SOURCE}")"
  [[ "${SOURCE}" != /* ]] && SOURCE="${DIR}/${SOURCE}"
done
ROOT_DIR="$(cd -P "$(dirname "${SOURCE}")/.." && pwd)"

AGENT_LENS_HOME="${AGENT_LENS_HOME:-${HOME}/.agent-lens}"
HOST_DIR="${AGENT_LENS_HOME}/host"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-build)
      echo "[release:host] --skip-build does not disable the required acceptance build." >&2
      shift
      ;;
    --home)
      AGENT_LENS_HOME="${2:?Missing value for --home}"
      HOST_DIR="${AGENT_LENS_HOME}/host"
      shift 2
      ;;
    -h|--help)
      echo "Usage: ./scripts/release_host.sh [--skip-build] [--home AGENT_LENS_HOME]"
      echo "Runs full acceptance including the web build, then installs Backread into \${AGENT_LENS_HOME}/host/."
      exit 0
      ;;
    *)
      echo "[release:host] Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

# All public entry points reach this gate before touching the installation.
# The full gate already builds web/dist. Do not rebuild a different artifact.
if [[ ! -x "$ROOT_DIR/.harness/merge_gate.sh" ]]; then
  echo "[release:host] Run from a source checkout with the complete acceptance harness." >&2
  exit 1
fi
(cd "$ROOT_DIR" && ./.harness/merge_gate.sh)
python3 -B - "$ROOT_DIR" "$AGENT_LENS_HOME" <<'PYTHON'
from pathlib import Path
import sys

root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root / "scripts"))
from _package_host import install

install(root, Path(sys.argv[2]).resolve())
PYTHON
echo "[release:host] Installed Backread in ${HOST_DIR}"
echo "[release:host] Binary: ${HOST_DIR}/bin/backread"
