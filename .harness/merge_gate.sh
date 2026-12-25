#!/usr/bin/env bash
# Full, fail-closed acceptance for Backread merges and releases.
# Runs: anti_tamper -> repo_hygiene -> ast_grep -> typecheck_and_build -> unit_tests -> ui_smoke
# and writes canonical camelCase GateReport JSON to .gate_artifacts/last_gate_report.json.

set -uo pipefail

export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin"
export PYTHONDONTWRITEBYTECODE=1

ALLOW_STAGED_PROTECTED=0
AUTHOR_MODE=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --allow-staged-protected)
      ALLOW_STAGED_PROTECTED=1
      shift
      ;;
    --author)
      AUTHOR_MODE=1
      shift
      ;;
    *)
      echo "[merge_gate] Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$REPO_ROOT"

PYTHON_BIN="python3"
if [[ -x "/usr/bin/python3" ]]; then
  PYTHON_BIN="/usr/bin/python3"
fi

# Auto-discover nvm / fnm / volta / Homebrew Node & npm for GUI-triggered hooks and pre-commit
ensure_node_in_path() {
  if command -v npm >/dev/null 2>&1 && command -v node >/dev/null 2>&1; then
    return 0
  fi
  local extra_path=""
  extra_path="$("$PYTHON_BIN" - <<'PY'
import os
import pathlib
import pwd
import re

homes = []
env_home = os.environ.get("HOME", "").strip()
if env_home:
    homes.append(pathlib.Path(env_home).expanduser())
try:
    pw_dir = pwd.getpwuid(os.getuid()).pw_dir
    if pw_dir:
        homes.append(pathlib.Path(pw_dir))
except KeyError:
    pw_dir = ""

candidates = []
seen = set()

def add_cand(p: pathlib.Path) -> None:
    s = str(p)
    if s not in seen:
        try:
            if p.is_dir():
                seen.add(s)
                candidates.append(s)
        except OSError:
            return

for h in homes:
    nvm_dir = h / ".nvm" / "versions" / "node"
    try:
        if nvm_dir.is_dir():
            ver_dirs = [p for p in nvm_dir.iterdir() if p.is_dir() and (p / "bin").is_dir()]
            ver_dirs.sort(
                key=lambda p: tuple(int(x) for x in re.findall(r"\d+", p.name)) or (0,),
                reverse=True,
            )
            for vd in ver_dirs:
                add_cand(vd / "bin")
    except OSError:
        nvm_dir = h
    add_cand(h / ".volta" / "bin")
    add_cand(h / ".local" / "share" / "fnm" / "aliases" / "default" / "bin")
    add_cand(h / ".fnm" / "aliases" / "default" / "bin")

for fixed in ("/opt/homebrew/bin", "/usr/local/bin"):
    add_cand(pathlib.Path(fixed))

print(":".join(candidates))
PY
  )" || extra_path=""
  if [[ -n "$extra_path" ]]; then
    export PATH="${extra_path}:${PATH}"
  fi
}

ensure_node_in_path

ARTIFACTS_DIR="${REPO_ROOT}/.gate_artifacts"
DEFAULT_REPORT_FILE="${ARTIFACTS_DIR}/last_gate_report.json"
REPORT_FILE="$DEFAULT_REPORT_FILE"
if [[ -n "${GATE_REPORT_FILE:-}" ]]; then
  REPORT_FILE="$("$PYTHON_BIN" - "$GATE_REPORT_FILE" "$ARTIFACTS_DIR" "$DEFAULT_REPORT_FILE" "${TMPDIR:-/tmp}" <<'PY'
import os
import sys

cand = str(sys.argv[1] or "").strip()
artifacts_dir = sys.argv[2]
default_report = sys.argv[3]
tmpdir_env = sys.argv[4]

if not cand or "\x00" in cand:
    print(default_report)
    sys.exit(0)

allowed_roots = []
for raw in (artifacts_dir, "/tmp", "/private/tmp", "/var/folders", "/private/var/folders", tmpdir_env):
    if not raw:
        continue
    try:
        r = os.path.realpath(raw).rstrip(os.sep)
        if r and r not in allowed_roots:
            allowed_roots.append(r)
    except OSError:
        continue

def _is_within(path_str: str, root_str: str) -> bool:
    return path_str == root_str or path_str.startswith(root_str + os.sep)

try:
    cand_abs = os.path.abspath(cand)
    parent_real = os.path.realpath(os.path.dirname(cand_abs)).rstrip(os.sep)
    target_real = os.path.realpath(cand_abs).rstrip(os.sep)
except OSError:
    print(default_report)
    sys.exit(0)

if any(_is_within(parent_real, r) for r in allowed_roots) and any(_is_within(target_real, r) for r in allowed_roots):
    print(cand_abs)
else:
    print(default_report)
PY
  )" || REPORT_FILE="$DEFAULT_REPORT_FILE"
fi
mkdir -p "$ARTIFACTS_DIR" "$(dirname "$REPORT_FILE")"

START_TS="$("$PYTHON_BIN" -c 'import time; print(f"{time.time():.6f}")')"
TMP_LOG="$(mktemp "${TMPDIR:-/tmp}/merge-gate.XXXXXX")"
cleanup() {
  rm -f "$TMP_LOG"
}
trap cleanup EXIT

write_report() {
  local passed_str="$1"
  local stage="$2"
  local code="$3"
  local reason="$4"
  local details_path="${5:-}"
  "$PYTHON_BIN" - "$REPORT_FILE" "$START_TS" "$passed_str" "$stage" "$code" "$reason" "$details_path" <<'PY'
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

report_file = Path(sys.argv[1])
start_ts = float(sys.argv[2])
passed = sys.argv[3].lower() == "true"
stage = sys.argv[4]
exit_code = int(sys.argv[5])
reason = sys.argv[6]
details_path = sys.argv[7] if len(sys.argv) > 7 else ""

diagnostics = ""
if details_path:
    p = Path(details_path)
    if p.is_file():
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        errors = [ln for ln in lines[:-80] if ln.startswith(("FAIL: ", "ERROR: "))]
        diagnostics = "\n".join(errors[:30] + lines[-80:])

duration_ms = max(0, int(round((time.time() - start_ts) * 1000.0)))
bounty_id = os.environ.get("BOUNTY_ID", "").strip() or "local"
raw_strike = os.environ.get("BOUNTY_STRIKE", "0").strip()
try:
    strike = int(raw_strike)
except ValueError:
    strike = 0

payload = {
    "bountyId": bounty_id,
    "strike": strike,
    "stage": stage,
    "passed": passed,
    "exitCode": exit_code,
    "reason": reason,
    "command": "./.harness/merge_gate.sh",
    "durationMs": duration_ms,
    "diagnostics": diagnostics,
    "createdAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
}

report_file.parent.mkdir(parents=True, exist_ok=True)
report_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY
}

fail_stage() {
  local stage="$1"
  local code="$2"
  local reason="$3"
  write_report "false" "$stage" "$code" "$reason" "$TMP_LOG"
  echo "[merge_gate:${stage}] FAILED (exit ${code}): ${reason}" >&2
  if [[ -s "$TMP_LOG" ]]; then
    tail -n 60 "$TMP_LOG" >&2
  fi
  exit "$code"
}

# Stages 1 and 2 use the same protection floor and privacy rules as local commits.
"$PYTHON_BIN" -B .harness/repo_checks.py protect "${GATE_BASE_REF:-HEAD}" \
  "$ALLOW_STAGED_PROTECTED" "$AUTHOR_MODE" >"$TMP_LOG" 2>&1
RC=$?
if [[ "$RC" -ne 0 ]]; then
  fail_stage "anti_tamper" "$RC" "Protected paths modified or manifest invalid"
fi

"$PYTHON_BIN" -B .harness/repo_checks.py hygiene >"$TMP_LOG" 2>&1
RC=$?
if [[ "$RC" -ne 0 ]]; then
  fail_stage "repo_hygiene" "$RC" "Repository hygiene or PII policy violation"
fi

IS_LENS_REPO=0
if [[ -d "${REPO_ROOT}/lens_data" || -d "${REPO_ROOT}/web" || -d "${REPO_ROOT}/.harness/rules" || -f "${REPO_ROOT}/.harness/sgconfig.yml" ]]; then
  IS_LENS_REPO=1
fi

# Stage 3: ast-grep static rules (fail-closed when Agent Lens / rules surface is present)
if [[ "$IS_LENS_REPO" -eq 1 ]]; then
  if [[ ! -f "${REPO_ROOT}/.harness/sgconfig.yml" ]]; then
    fail_stage "ast_grep" 2 "Missing .harness/sgconfig.yml"
  fi
  if ! command -v ast-grep >/dev/null 2>&1; then
    fail_stage "ast_grep" 127 "ast-grep binary not found"
  fi
  : >"$TMP_LOG"
  ast-grep scan -c "${REPO_ROOT}/.harness/sgconfig.yml" >"$TMP_LOG" 2>&1
  RC=$?
  if [[ "$RC" -ne 0 ]]; then
    fail_stage "ast_grep" "$RC" "ast-grep policy violation"
  fi
fi

# Stage 4: Full TypeScript project graph (app + node) & Vite production build
TS_SRC_COUNT=0
if [[ -d "${REPO_ROOT}/lens_data" || -d "${REPO_ROOT}/web" ]]; then
  for req_cfg in "web/package.json" "web/tsconfig.json" "web/tsconfig.app.json" "web/tsconfig.node.json"; do
    if [[ ! -f "${REPO_ROOT}/${req_cfg}" ]]; then
      fail_stage "typecheck" 2 "Missing ${req_cfg}"
    fi
  done

  : >"$TMP_LOG"
  TS_APP_OUT="$(npm --prefix "${REPO_ROOT}/web" exec -- tsc -p "${REPO_ROOT}/web/tsconfig.app.json" --noEmit --pretty false --listFiles 2>&1)"
  RC=$?
  printf '%s\n' "$TS_APP_OUT" >"$TMP_LOG"
  if [[ "$RC" -ne 0 ]]; then
    fail_stage "typecheck" "$RC" "TypeScript app typecheck (tsconfig.app.json) failed"
  fi
  TS_APP_COUNT="$(printf '%s\n' "$TS_APP_OUT" | grep -c '/web/src/.*\.tsx\?$' || true)"
  if [[ "$TS_APP_COUNT" -le 0 ]]; then
    fail_stage "typecheck" 1 "Non-vacuous check failed: 0 web/src TypeScript files compiled"
  fi

  : >"$TMP_LOG"
  TS_NODE_OUT="$(npm --prefix "${REPO_ROOT}/web" exec -- tsc -p "${REPO_ROOT}/web/tsconfig.node.json" --noEmit --pretty false --listFiles 2>&1)"
  RC=$?
  printf '%s\n' "$TS_NODE_OUT" >"$TMP_LOG"
  if [[ "$RC" -ne 0 ]]; then
    fail_stage "typecheck" "$RC" "TypeScript node typecheck (tsconfig.node.json) failed"
  fi
  TS_NODE_COUNT="$(printf '%s\n' "$TS_NODE_OUT" | grep -v '/node_modules/' | grep -c '/web/.*\.ts$' || true)"
  if [[ "$TS_NODE_COUNT" -le 0 ]]; then
    fail_stage "typecheck" 1 "Non-vacuous check failed: 0 web node TypeScript files compiled"
  fi
  TS_SRC_COUNT=$((TS_APP_COUNT + TS_NODE_COUNT))

  : >"$TMP_LOG"
  npm --prefix "${REPO_ROOT}/web" run build >"$TMP_LOG" 2>&1
  RC=$?
  if [[ "$RC" -ne 0 ]] || [[ ! -s "${REPO_ROOT}/web/dist/index.html" ]]; then
    fail_stage "vite_build" "${RC:-1}" "Vite production build failed or produced empty web/dist/index.html"
  fi
fi

# Scrub inherited Git hook environment variables (e.g. GIT_INDEX_FILE=.git/index, GIT_DIR=.git
# injected by `git commit` into pre-commit hooks) before spawning isolated temp-repo unit & smoke tests.
while IFS= read -r _git_local_var; do
  if [[ -n "$_git_local_var" ]]; then
    unset "$_git_local_var"
  fi
done < <(git rev-parse --local-env-vars 2>/dev/null || true)
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR GIT_PREFIX
# Scrub live Antigravity Desktop RPC credentials so unit & UI smoke tests can NEVER spawn
# real conversations in the host's Antigravity Desktop app (mocked tests inject fake loopback URLs).
unset ANTIGRAVITY_LS_ADDRESS ANTIGRAVITY_CSRF_TOKEN ANTIGRAVITY_PROJECT_ID ANTIGRAVITY_CONVERSATION_ID

# Stage 5: Python unit tests (>0 tests, 0 skipped)
if [[ ! -d "${REPO_ROOT}/tests" ]]; then
  fail_stage "unit_tests" 2 "Missing tests/ directory"
fi
: >"$TMP_LOG"
"$PYTHON_BIN" -m unittest discover -s tests -p "test_*.py" -v >"$TMP_LOG" 2>&1
RC=$?
if [[ "$RC" -ne 0 ]]; then
  # Explain missing capabilities without suppressing other failures or allowing a release.
  reason="tests unit suite failed"
  if grep -q 'self.socket.bind(self.server_address)' "$TMP_LOG" &&
     grep -q 'PermissionError: .*Operation not permitted' "$TMP_LOG"; then
    reason="$reason. Local port binding denied, integration checks incomplete"
  fi
  if grep -q 'sandbox_apply: Operation not permitted' "$TMP_LOG"; then
    reason="$reason. OS sandbox unavailable, isolation checks incomplete"
  fi
  fail_stage "unit_tests" "$RC" "$reason"
fi
"$PYTHON_BIN" - "$TMP_LOG" >>"$TMP_LOG" 2>&1 <<'PY'
import re
import sys
from pathlib import Path

log_text = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
m = re.search(r"^Ran\s+(\d+)\s+tests?\s+in\s+", log_text, re.MULTILINE)
if not m:
    raise SystemExit("Non-vacuous check failed: unittest summary 'Ran N tests' not found")
count = int(m.group(1))
if count <= 0:
    raise SystemExit(f"Non-vacuous check failed: expected > 0 Python tests, ran {count}")
if re.search(r"skipped=", log_text):
    raise SystemExit("Non-vacuous check failed: skipped tests are forbidden")
print(f"Verified {count} Python unit tests passed with 0 skipped")
PY
RC=$?
if [[ "$RC" -ne 0 ]]; then
  fail_stage "unit_tests" "$RC" "Python unit suite failed non-vacuous assertions"
fi

# Stage 6: Dual-viewport UI smoke probe (1440x900 & 390x844, fail-closed)
if [[ -d "${REPO_ROOT}/lens_data" || -d "${REPO_ROOT}/web" ]]; then
  if [[ ! -f "${REPO_ROOT}/.harness/ui_smoke_probe.py" ]]; then
    fail_stage "ui_smoke" 2 "Missing .harness/ui_smoke_probe.py"
  fi
  : >"$TMP_LOG"
  "$PYTHON_BIN" "${REPO_ROOT}/.harness/ui_smoke_probe.py" --repo "${REPO_ROOT}" >"$TMP_LOG" 2>&1
  RC=$?
  if [[ "$RC" -ne 0 ]]; then
    fail_stage "ui_smoke" "$RC" "UI smoke probe failed"
  fi
fi

: >"$TMP_LOG"
write_report "true" "all" 0 "All merge gate checks passed (${TS_SRC_COUNT} TS files, Vite build, Python tests, UI smoke)" ""
echo "[merge_gate] PASS -> ${REPORT_FILE}"
exit 0
