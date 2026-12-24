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
      echo "Builds web/dist and installs standalone Backread host runtime into \${AGENT_LENS_HOME}/host/."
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

if [[ ! -s "${ROOT_DIR}/web/dist/index.html" ]]; then
  echo "[release:host] No built UI found. Run without --skip-build." >&2
  exit 1
fi

mkdir -p "${HOST_DIR}/bin" "${HOST_DIR}/scripts" "${HOST_DIR}/web"

python3 - "${ROOT_DIR}" "${HOST_DIR}" <<'PY'
import pathlib, shutil, sys

root = pathlib.Path(sys.argv[1]).resolve()
host = pathlib.Path(sys.argv[2]).resolve()

if root == host:
    raise SystemExit("Run release:host from the source checkout.")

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

# The installed CLI and the source checkout share the same dispatcher.
for command in backread agent-lens; do
  cp "${HOST_DIR}/scripts/lens" "${HOST_DIR}/bin/${command}"
  chmod +x "${HOST_DIR}/bin/${command}"
done
ln -sf lens "${HOST_DIR}/scripts/backread"
"${HOST_DIR}/bin/backread" replay --help >/dev/null
echo "[release:host] Installed Backread in ${HOST_DIR}"
echo "[release:host] Binary: ${HOST_DIR}/bin/backread"
