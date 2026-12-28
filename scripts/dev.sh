#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CALLER_CWD="$(pwd)"
MODE="dev"
HOST_CLI=""
PORT_CLI=""
WEB_PORT_CLI=""
REPO_CLI=""
EXTRA_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --prod)
      MODE="prod"
      shift
      ;;
    --port)
      PORT_CLI="${2:?Missing value for --port}"
      shift 2
      ;;
    --host)
      HOST_CLI="${2:?Missing value for --host}"
      shift 2
      ;;
    --web-port)
      WEB_PORT_CLI="${2:?Missing value for --web-port}"
      shift 2
      ;;
    --repo)
      REPO_CLI="${2:?Missing value for --repo}"
      shift 2
      ;;
    -h|--help)
      echo "Usage: ./scripts/dev.sh [--prod] [--repo PATH] [--host HOST] [--port PORT] [--web-port WEB_PORT] [extra lens_data.server args...]"
      echo "  default    : Starts local API (lens_data.server) + Vite HMR dev server"
      echo "  --prod     : Serves built web/dist directly from lens_data.server on one port"
      echo "  --repo     : Bind target Git repository path (default: caller cwd)"
      echo "  --no-menubar: Skip the native macOS menu bar for this launch"
      echo "  env vars   : AGENT_LENS_HOST, AGENT_LENS_PORT, AGENT_LENS_WEB_PORT (or LENS_WEB_PORT), AGENT_LENS_HOME"
      echo "  pass-thru  : Extra args (e.g. --mock-only, --home, --code-root) are forwarded to lens_data.server"
      exit 0
      ;;
    *)
      EXTRA_ARGS+=("$1")
      shift
      ;;
  esac
done

if [[ -n "${REPO_CLI}" ]]; then
  if [[ "${REPO_CLI}" != /* ]]; then
    REPO_CLI="${CALLER_CWD}/${REPO_CLI}"
  fi
  EXTRA_ARGS=(--repo "${REPO_CLI}" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"})
else
  EXTRA_ARGS=(--repo "${CALLER_CWD}" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"})
fi

cd "${ROOT_DIR}"
for extra_bin in "/opt/homebrew/bin" "/usr/local/bin" "${HOME}/.local/bin"; do
  if [[ -d "${extra_bin}" && ":${PATH}:" != *":${extra_bin}:"* ]]; then
    export PATH="${PATH}:${extra_bin}"
  fi
done

# Fallback PATH lookup for npm/node (newest ~/.nvm/versions/node/*/bin + Homebrew/local)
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
    echo "[backread] Error: npm not found in PATH. Install Node.js 18+ or load nvm." >&2
    exit 1
  fi
}

# Auto-link web/node_modules from main repository when running inside a linked git worktree
ensure_web_node_modules() {
  local local_nm="${ROOT_DIR}/web/node_modules"
  if [[ -L "${local_nm}" && ! -e "${local_nm}" ]]; then
    rm -f "${local_nm}"
  fi
  if [[ ! -e "${local_nm}" ]]; then
    local main_nm=""
    main_nm="$(python3 - "${ROOT_DIR}" <<'PY'
import pathlib, subprocess, sys

root = pathlib.Path(sys.argv[1]).resolve()
proc = subprocess.run(
    ["git", "-C", str(root), "rev-parse", "--git-common-dir"],
    stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL,
    text=True,
)
if proc.returncode == 0 and proc.stdout.strip():
    common_dir = pathlib.Path(proc.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = (root / common_dir).resolve()
    else:
        common_dir = common_dir.resolve()
    main_repo = common_dir.parent if common_dir.name == ".git" else root
    if main_repo != root:
        cand = main_repo / "web" / "node_modules"
        if cand.is_dir():
            print(str(cand))
PY
    )" || true
    if [[ -n "${main_nm}" && -d "${main_nm}" ]]; then
      ln -s "${main_nm}" "${local_nm}"
      echo "[backread] Linked web/node_modules from main repository worktree"
    fi
  fi
  if [[ ! -d "${local_nm}" ]]; then
    echo "[backread] Error: missing web/node_modules in ${ROOT_DIR}/web. Run: npm --prefix web install" >&2
    exit 1
  fi
}

# Check port availability; fail fast if explicitly requested, else pick next free port
resolve_available_port() {
  local host="$1"
  local desired="$2"
  local explicit="$3"
  local avoid="${4:-0}"
  python3 - "${host}" "${desired}" "${explicit}" "${avoid}" <<'PY'
import socket, sys

host = sys.argv[1] or "127.0.0.1"
desired = int(sys.argv[2])
explicit = sys.argv[3] == "1"
avoid = int(sys.argv[4])

def is_free(bind_host: str, port: int) -> bool:
    if port == avoid or port <= 0 or port > 65535:
        return False
    probe_host = "127.0.0.1" if bind_host in ("0.0.0.0", "", "::") else bind_host
    try:
        with socket.create_connection((probe_host, port), timeout=0.15):
            return False
    except OSError:
        pass
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((bind_host, port))
        return True
    except PermissionError:
        sys.stderr.write("[backread] The current environment does not allow local HTTP listeners.\n")
        sys.exit(4)
    except OSError:
        return False
    finally:
        sock.close()

if is_free(host, desired):
    print(desired)
    sys.exit(0)

if explicit:
    sys.exit(2)

for cand in range(desired + 1, desired + 21):
    if is_free(host, cand):
        print(cand)
        sys.exit(0)

sys.exit(3)
PY
}

wait_for_backend_ready() {
  local host="$1"
  local port="$2"
  local pid="$3"
  python3 - "${host}" "${port}" "${pid}" <<'PY'
import os, subprocess, sys, time, urllib.request

host = sys.argv[1] or "127.0.0.1"
port = int(sys.argv[2])
pid = int(sys.argv[3])
probe_host = "127.0.0.1" if host in ("0.0.0.0", "", "::") else host
url = f"http://{probe_host}:{port}/api/health"

def is_alive_non_zombie(target_pid: int) -> bool:
    try:
        os.kill(target_pid, 0)
    except OSError:
        return False
    try:
        res = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(target_pid)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.0,
        )
        stat = res.stdout.strip().upper()
        if not stat or stat.startswith("Z"):
            return False
    except OSError:
        pass
    return True

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
deadline = time.monotonic() + 3.5
while time.monotonic() < deadline:
    if not is_alive_non_zombie(pid):
        sys.stderr.write(f"[backread] Error: backend process (pid {pid}) exited before listening on {host}:{port}.\n")
        sys.exit(1)
    try:
        with opener.open(url, timeout=0.5) as resp:
            if 200 <= resp.status < 300:
                sys.exit(0)
    except Exception:
        time.sleep(0.1)

sys.stderr.write(f"[backread] Error: backend failed to respond on {url} within 3.5s.\n")
sys.exit(1)
PY
}

export NO_PROXY="127.0.0.1,localhost${NO_PROXY:+,${NO_PROXY}}"
export no_proxy="127.0.0.1,localhost${no_proxy:+,${no_proxy}}"

if [[ "${MODE}" == "prod" ]]; then
  if [[ ! -f "${ROOT_DIR}/web/dist/index.html" ]] || [[ -n "$(find web/src web/public web/index.html web/package.json web/package-lock.json web/vite.config.ts -type f -newer web/dist/index.html -print -quit 2>/dev/null)" ]]; then
    ensure_npm_in_path
    ensure_web_node_modules
    echo "[backread] Building production bundle in web/dist ..."
    npm --prefix "${ROOT_DIR}/web" run build
  fi
  PROD_ARGS=()
  if [[ -n "${HOST_CLI}" ]]; then
    PROD_ARGS+=(--host "${HOST_CLI}")
  fi
  if [[ -n "${PORT_CLI}" ]]; then
    PROD_ARGS+=(--port "${PORT_CLI}")
  elif [[ -z "${AGENT_LENS_PORT:-}" ]]; then
    PROD_ARGS+=(--auto-port)
  fi
  exec python3 -m lens_data.server ${PROD_ARGS[@]+"${PROD_ARGS[@]}"} ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
fi

# Resolve defaults with precedence: CLI > Env > ~/.config/agent-lens/settings.json > Built-in defaults
CFG_HOST="127.0.0.1"
CFG_PORT="4318"
CFG_WEB_PORT="5173"
if CFG_LINE="$(python3 -c 'from lens_data.settings import load_settings; s = load_settings(); print(f"{s.host}\t{s.port}\t{s.web_port}")' 2>/dev/null)"; then
  IFS=$'\t' read -r CFG_HOST CFG_PORT CFG_WEB_PORT <<< "${CFG_LINE}"
fi

HOST="${HOST_CLI:-${AGENT_LENS_HOST:-${CFG_HOST}}}"
PORT="${PORT_CLI:-${AGENT_LENS_PORT:-${CFG_PORT}}}"
WEB_PORT="${WEB_PORT_CLI:-${AGENT_LENS_WEB_PORT:-${LENS_WEB_PORT:-${CFG_WEB_PORT}}}}"

PORT_EXPLICIT="0"
if [[ -n "${PORT_CLI}" || -n "${AGENT_LENS_PORT:-}" ]]; then
  PORT_EXPLICIT="1"
fi

WEB_PORT_EXPLICIT="0"
if [[ -n "${WEB_PORT_CLI}" || -n "${AGENT_LENS_WEB_PORT:-}" || -n "${LENS_WEB_PORT:-}" ]]; then
  WEB_PORT_EXPLICIT="1"
fi

ORIG_PORT="${PORT}"
if RESOLVED_PORT="$(resolve_available_port "${HOST}" "${PORT}" "${PORT_EXPLICIT}" "0")"; then
  if [[ "${RESOLVED_PORT}" != "${ORIG_PORT}" ]]; then
    echo "[backread] Port ${ORIG_PORT} is already in use; using free API port ${RESOLVED_PORT} for this session"
    PORT="${RESOLVED_PORT}"
  fi
else
  rc=$?
  if [[ "${rc}" -eq 4 ]]; then exit 4; fi
  if [[ "${rc}" -eq 2 ]]; then
    echo "[backread] Error: API port ${HOST}:${ORIG_PORT} is already in use. Stop the existing process or pass --port <free_port>." >&2
  else
    echo "[backread] Error: no free API port available near ${HOST}:${ORIG_PORT}." >&2
  fi
  exit 1
fi

BACKEND_PID=""
VITE_PID=""
cleanup() {
  if [[ -n "${VITE_PID}" ]] && kill -0 "${VITE_PID}" 2>/dev/null; then
    pkill -TERM -P "${VITE_PID}" 2>/dev/null || true
    kill "${VITE_PID}" 2>/dev/null || true
    wait "${VITE_PID}" 2>/dev/null || true
  fi
  if [[ -n "${BACKEND_PID}" ]] && kill -0 "${BACKEND_PID}" 2>/dev/null; then
    pkill -TERM -P "${BACKEND_PID}" 2>/dev/null || true
    kill "${BACKEND_PID}" 2>/dev/null || true
    wait "${BACKEND_PID}" 2>/dev/null || true
  fi
}
trap cleanup INT TERM HUP EXIT

ensure_npm_in_path
ensure_web_node_modules

ORIG_WEB_PORT="${WEB_PORT}"
if RESOLVED_WEB_PORT="$(resolve_available_port "127.0.0.1" "${WEB_PORT}" "${WEB_PORT_EXPLICIT}" "${PORT}")"; then
  if [[ "${RESOLVED_WEB_PORT}" != "${ORIG_WEB_PORT}" ]]; then
    echo "[backread] Port ${ORIG_WEB_PORT} is already in use; using free Web port ${RESOLVED_WEB_PORT} for this session"
    WEB_PORT="${RESOLVED_WEB_PORT}"
  fi
else
  rc=$?
  if [[ "${rc}" -eq 2 ]]; then
    echo "[backread] Error: Web port 127.0.0.1:${ORIG_WEB_PORT} is already in use. Stop the existing process or pass --web-port <free_port>." >&2
  else
    echo "[backread] Error: no free Web port available near 127.0.0.1:${ORIG_WEB_PORT}." >&2
  fi
  exit 1
fi

echo "[backread] Starting data server on http://${HOST}:${PORT}"
BACKREAD_DEV_WEB_PORT="${WEB_PORT}" python3 -m lens_data.server --reload --host "${HOST}" --port "${PORT}" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} &
BACKEND_PID=$!

wait_for_backend_ready "${HOST}" "${PORT}" "${BACKEND_PID}"

echo "[backread] Starting Vite dev server on http://127.0.0.1:${WEB_PORT} (proxying /api -> http://${HOST}:${PORT})"
AGENT_LENS_HOST="${HOST}" \
AGENT_LENS_PORT="${PORT}" \
AGENT_LENS_WEB_PORT="${WEB_PORT}" \
LENS_WEB_PORT="${WEB_PORT}" \
LENS_API_URL="http://${HOST}:${PORT}" \
npm --prefix "${ROOT_DIR}/web" run dev &
VITE_PID=$!
wait "${VITE_PID}"
