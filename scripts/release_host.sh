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
SKIP_BUILD="${AGENT_LENS_SKIP_WEB_BUILD:-0}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-build)
      SKIP_BUILD="1"
      shift
      ;;
    --home)
      AGENT_LENS_HOME="${2:?Missing value for --home}"
      HOST_DIR="${AGENT_LENS_HOME}/host"
      shift 2
      ;;
    -h|--help)
      echo "Usage: ./scripts/release_host.sh [--skip-build] [--home AGENT_LENS_HOME]"
      echo "Builds web/dist and installs standalone Agent Lens host runtime into \${AGENT_LENS_HOME}/host/."
      exit 0
      ;;
    *)
      echo "[release:host] Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

ensure_npm_in_path() {
  if command -v npm >/dev/null 2>&1; then
    return 0
  fi
  local extra_path=""
  extra_path="$(python3 - <<'PY'
import pathlib, re

candidates = []
nvm_dir = pathlib.Path.home() / ".nvm" / "versions" / "node"
if nvm_dir.is_dir():
    ver_dirs = [p for p in nvm_dir.iterdir() if p.is_dir() and (p / "bin").is_dir()]
    ver_dirs.sort(
        key=lambda p: tuple(int(x) for x in re.findall(r"\d+", p.name)) or (0,),
        reverse=True,
    )
    for vd in ver_dirs:
        candidates.append(str(vd / "bin"))

for fixed in ("/opt/homebrew/bin", "/usr/local/bin"):
    if pathlib.Path(fixed).is_dir():
        candidates.append(fixed)

print(":".join(candidates))
PY
  )"
  if [[ -n "${extra_path}" ]]; then
    export PATH="${extra_path}:${PATH}"
  fi
  if ! command -v npm >/dev/null 2>&1; then
    echo "[release:host] Error: npm not found in PATH." >&2
    exit 1
  fi
}

if [[ "${SKIP_BUILD}" != "1" ]]; then
  ensure_npm_in_path
  echo "[release:host] Building frontend bundle in ${ROOT_DIR}/web/dist ..."
  npm --prefix "${ROOT_DIR}/web" run build
fi

mkdir -p "${HOST_DIR}/bin" "${HOST_DIR}/scripts" "${HOST_DIR}/web"

python3 - "${ROOT_DIR}" "${HOST_DIR}" <<'PY'
import pathlib, shutil, sys

root = pathlib.Path(sys.argv[1]).resolve()
host = pathlib.Path(sys.argv[2]).resolve()

def sync_tree(src: pathlib.Path, dst: pathlib.Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    if not src.exists():
        return
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store", "mock_fixtures.py"),
    )

sync_tree(root / "lens_data", host / "lens_data")
sync_tree(root / "web" / "dist", host / "web" / "dist")

scripts_dst = host / "scripts"
scripts_dst.mkdir(parents=True, exist_ok=True)
for name in ("lens", "dev.sh", "release_host.sh", "bounty_runner.sh"):
    src_file = root / "scripts" / name
    if src_file.is_file():
        dst_file = scripts_dst / name
        shutil.copy2(src_file, dst_file)
        dst_file.chmod(0o755)
PY

cat > "${HOST_DIR}/bin/agent-lens" <<'EOF'
#!/bin/sh
set -eu

SUBCMD="${1:-}"
case "${SUBCMD}" in
  write-card|sync-sessions|init|brief|seed|focus|unfocus|trace|attach|wait|resolve|fold|matters|import-legacy|sync-cloud|hook)
    if [ ! -L "$0" ]; then
      case "$0" in
        */*) BIN_DIR="${0%/*}" ;;
        *) BIN_DIR="." ;;
      esac
      HOST_DIR="${BIN_DIR}/.."
    else
      SOURCE="$0"
      while [ -L "${SOURCE}" ]; do
        DIR="$(cd -P "$(dirname "${SOURCE}")" && pwd)"
        SOURCE="$(readlink "${SOURCE}")"
        case "${SOURCE}" in
          /*) ;;
          *) SOURCE="${DIR}/${SOURCE}" ;;
        esac
      done
      HOST_DIR="$(cd -P "$(dirname "${SOURCE}")/.." && pwd)"
    fi
    for extra_bin in "/opt/homebrew/bin" "/usr/local/bin" "${HOME:-}/.local/bin"; do
      case ":${PATH}:" in
        *":${extra_bin}:"*) ;;
        *) [ -d "${extra_bin}" ] && PATH="${PATH}:${extra_bin}" ;;
      esac
    done
    export PATH
    # Apple's launcher rebuilds the standard-library cache for every fresh
    # HOME. Prefer the standalone interpreter when no virtualenv was chosen.
    if [ -z "${LENS_PYTHON:-}" ] && [ "$(command -v python3)" = /usr/bin/python3 ] && [ -x /opt/homebrew/bin/python3 ]; then
      LENS_PYTHON=/opt/homebrew/bin/python3
    fi
    if [ "$SUBCMD" = "sync-sessions" ] || [ "$SUBCMD" = "write-card" ]; then
      export PYTHONPATH="${HOST_DIR}${PYTHONPATH:+:${PYTHONPATH}}"
      shift
      if [ "$SUBCMD" = "write-card" ]; then
        exec "${LENS_PYTHON:-python3}" -B -m lens_data.matter_ledger.card "$@"
      fi
      exec "${LENS_PYTHON:-python3}" -B -m lens_data.session_archive "$@"
    fi
    exec "${LENS_PYTHON:-python3}" -S "${HOST_DIR}/lens_data/matter_ledger/cli.py" "$@"
    ;;
esac

SOURCE="$0"
while [ -L "${SOURCE}" ]; do
  DIR="$(cd -P "$(dirname "${SOURCE}")" && pwd)"
  SOURCE="$(readlink "${SOURCE}")"
  case "${SOURCE}" in
    /*) ;;
    *) SOURCE="${DIR}/${SOURCE}" ;;
  esac
done
HOST_DIR="$(cd -P "$(dirname "${SOURCE}")/.." && pwd)"

export PYTHONPATH="${HOST_DIR}${PYTHONPATH:+:${PYTHONPATH}}"
for extra_bin in "/opt/homebrew/bin" "/usr/local/bin" "${HOME:-}/.local/bin"; do
  case ":${PATH}:" in
    *":${extra_bin}:"*) ;;
    *) [ -d "${extra_bin}" ] && PATH="${PATH}:${extra_bin}" ;;
  esac
done
export PATH
if [ -z "${AGENT_LENS_RUNNER_CMD:-}" ] && [ -x "${HOST_DIR}/scripts/bounty_runner.sh" ]; then
  export AGENT_LENS_RUNNER_CMD="${HOST_DIR}/scripts/bounty_runner.sh"
fi

case "${SUBCMD}" in
  serve)
    shift
    exec python3 -m lens_data.bounty serve --static-dir "${HOST_DIR}/web/dist" "$@"
    ;;
  run|verify|resume|open|merge|purge|revert|impossible|metrics|inspect|doctor|preflight|import)
    exec python3 -m lens_data.bounty "$@"
    ;;
  ""|--*)
    exec python3 -m lens_data.bounty serve --static-dir "${HOST_DIR}/web/dist" "$@"
    ;;
  *)
    exec python3 -m lens_data.bounty "$@"
    ;;
esac
EOF
chmod +x "${HOST_DIR}/bin/agent-lens"

echo "[release:host] Installed standalone Agent Lens host runtime to: ${HOST_DIR}"
echo "[release:host] Binary: ${HOST_DIR}/bin/agent-lens"
