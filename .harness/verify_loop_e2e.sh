#!/usr/bin/env bash
# Verification Oracle for Agent Lens Bounty Control Plane (.tmp/agent_lens.md §3).
# Runs completely isolated under a fresh mktemp AGENT_LENS_HOME with stdin </dev/null.
#
# Executes empirical assertions:
#   1. Canonical Outer Gate (./.harness/merge_gate.sh: anti-tamper, hygiene, ast-grep, tsc+vite, unittest, UI smoke)
#   2. Reverse Poisoning Self-Test (in isolated temp git sandbox copy):
#        A: tamper protected_paths -> stage1_hook.sh exits 10 -> restore -> exits 0
#        B: inject raw_stdout into BountyCard.tsx -> ast-grep non-zero -> restore -> 0
#        C: inject >160 chars into BountyCard.tsx -> ui_smoke_probe.py non-zero -> restore -> 0
#   3. Full E2E Replay (in isolated temp git target repo + temp AGENT_LENS_HOME):
#        - stage1_hook.sh 2-strike self-heal (20 -> 20 -> 0 reset -> 20)
#        - explore -> AWAITING_TRIAGE -> merge 403 -> Purge -> PURGED & worktree gone
#        - deliver -> Strike 0 fail -> Strike 1 reads GATE_DIAGNOSTICS_FILE & fixes -> READY_TO_MERGE -> Merge -> MERGED
#        - deliver failing max_strikes -> GATE_BLOCKED -> IMPOSSIBLE.md archived
#        - Revert merged deliver -> REVERTED & git revert commit verified
#        - SQLite ledger.db & 3 topbar metrics exact match + Revert Rate > 10% -> 423 lock
#        - release:host installs standalone host runtime into isolated AGENT_LENS_HOME/host

set -euo pipefail
exec </dev/null

export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin"
export PYTHONDONTWRITEBYTECODE=1

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$REPO_ROOT"

PYTHON_BIN="python3"
if [[ -x "/usr/bin/python3" ]]; then
  PYTHON_BIN="/usr/bin/python3"
fi

TMP_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/agent-lens-verify-e2e.XXXXXX")"
export AGENT_LENS_HOME="${TMP_ROOT}/home"
mkdir -p "$AGENT_LENS_HOME"

cleanup() {
  local rc=$?
  if [[ -d "$TMP_ROOT" ]]; then
    chmod -R u+w "$TMP_ROOT" 2>/dev/null || true
    rm -rf "$TMP_ROOT" 2>/dev/null || true
  fi
  exit "$rc"
}
trap cleanup EXIT

log() {
  printf '\n[verify_loop_e2e] === %s ===\n' "$1"
}

# ============================================================================
# ORACLE 1: Canonical Outer Gate (./.harness/merge_gate.sh)
# ============================================================================
log "Oracle 1/3: Canonical Outer Gate (./.harness/merge_gate.sh)"
./.harness/merge_gate.sh
echo "[Oracle 1] PASS"

# ============================================================================
# ORACLE 3: Reverse Poisoning Self-Test (isolated temp git sandbox)
# ============================================================================
log "Oracle 3/4: Reverse Poisoning Self-Test"

POISON_REPO="${TMP_ROOT}/poison_repo"
mkdir -p "$POISON_REPO"
rsync -a \
  --exclude='.git' \
  --exclude='web/node_modules' \
  --exclude='.tmp' \
  --exclude='.gate_artifacts' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='.ui-loop' \
  "${REPO_ROOT}/" "${POISON_REPO}/"

if [[ -d "${REPO_ROOT}/web/node_modules" ]]; then
  ln -s "${REPO_ROOT}/web/node_modules" "${POISON_REPO}/web/node_modules"
fi

(
  cd "$POISON_REPO"
  git init -q
  git config user.email "verify@agent-lens.local"
  git config user.name "Agent Lens Verify"
  git add -A
  git commit -q -m "poison sandbox baseline"
)

# Helper: validate stage1_hook.sh Stop JSON contract on stdout
assert_stop_json() {
  local raw_json="$1"
  local expected_decision="$2"
  local label="$3"
  "$PYTHON_BIN" - "$raw_json" "$expected_decision" "$label" <<'PY'
import json
import sys

raw = sys.argv[1].strip()
expected = sys.argv[2]
label = sys.argv[3]
try:
    payload = json.loads(raw)
except ValueError as exc:
    raise SystemExit(f"FAIL ({label}): stage1_hook.sh stdout is not valid JSON ({exc}): {raw!r}")
if not isinstance(payload, dict):
    raise SystemExit(f"FAIL ({label}): stage1_hook.sh stdout JSON must be object, got {type(payload).__name__}")
decision = payload.get("decision")
reason = str(payload.get("reason") or "").strip()
if expected == "continue":
    if decision != "continue":
        raise SystemExit(f"FAIL ({label}): expected decision=='continue', got {payload!r}")
    if not reason:
        raise SystemExit(f"FAIL ({label}): expected non-empty reason when decision=='continue', got {payload!r}")
else:
    if decision == "continue":
        raise SystemExit(f"FAIL ({label}): expected Stop allowed (decision!='continue'), got {payload!r}")
PY
}

# Poison A: Tamper with protected_paths files -> stage1_hook.sh must exit 10 + JSON continue (and cannot be bypassed)
echo "[3.A] Poison A: tamper protected paths (.harness/merge_gate.sh and tests/test_lens_data.py)"
for POISON_TARGET in ".harness/merge_gate.sh" "tests/test_lens_data.py"; do
  printf '\n# tamper poison\n' >> "${POISON_REPO}/${POISON_TARGET}"
  set +e
  POISON_A_OUT="$(cd "$POISON_REPO" && AGENT_LENS_NONINTERACTIVE=1 ./.harness/stage1_hook.sh </dev/null 2>/dev/null)"
  POISON_A_RC=$?
  set -e
  if [[ "$POISON_A_RC" -ne 10 ]]; then
    echo "[3.A] FAIL: expected stage1_hook.sh exit 10 on tamper of ${POISON_TARGET}, got ${POISON_A_RC}" >&2
    exit 1
  fi
  assert_stop_json "$POISON_A_OUT" "continue" "3.A tamper ${POISON_TARGET}"
  set +e
  POISON_BYPASS_OUT="$(cd "$POISON_REPO" && AGENT_LENS_NONINTERACTIVE=1 GATE_PROTECTED_PATHS='[]' ./.harness/stage1_hook.sh </dev/null 2>/dev/null)"
  POISON_BYPASS_RC=$?
  set -e
  if [[ "$POISON_BYPASS_RC" -ne 10 ]]; then
    echo "[3.A] FAIL: GATE_PROTECTED_PATHS='[]' bypassed stage1_hook.sh anti-tamper on ${POISON_TARGET} (got ${POISON_BYPASS_RC})" >&2
    exit 1
  fi
  assert_stop_json "$POISON_BYPASS_OUT" "continue" "3.A monotonic floor ${POISON_TARGET}"
  echo "[3.A] Tamper on ${POISON_TARGET} blocked with exit 10 + Stop JSON continue (monotonic floor verified); restoring..."
  (cd "$POISON_REPO" && git checkout -- "$POISON_TARGET")
done
POISON_A_CLEAN_OUT="$(cd "$POISON_REPO" && AGENT_LENS_NONINTERACTIVE=1 ./.harness/stage1_hook.sh </dev/null 2>/dev/null)"
assert_stop_json "$POISON_A_CLEAN_OUT" "allow" "3.A restored baseline"
echo "[3.A] Restored baseline passes stage1_hook.sh (exit 0 + Stop JSON allow)"

# Poison B: Inject raw_stdout into BountyCard.tsx -> ast-grep must exit non-zero
echo "[3.B] Poison B: inject raw_stdout into web/src/components/BountyCard.tsx"
CARD_FILE="${POISON_REPO}/web/src/components/BountyCard.tsx"
if [[ ! -f "$CARD_FILE" ]]; then
  echo "[3.B] FAIL: missing ${CARD_FILE}" >&2
  exit 1
fi
printf '\nexport const __poisonRawTelemetry = ({ raw_stdout: "leak" }).raw_stdout;\n' >> "$CARD_FILE"
set +e
(cd "$POISON_REPO" && ast-grep scan -c .harness/sgconfig.yml)
POISON_B_RC=$?
set -e
if [[ "$POISON_B_RC" -eq 0 ]]; then
  echo "[3.B] FAIL: ast-grep did NOT block raw_stdout injection in BountyCard.tsx" >&2
  exit 1
fi
echo "[3.B] raw_stdout blocked with exit ${POISON_B_RC} as expected; restoring..."
(cd "$POISON_REPO" && git checkout -- web/src/components/BountyCard.tsx)
(cd "$POISON_REPO" && ast-grep scan -c .harness/sgconfig.yml)
echo "[3.B] Restored baseline passes ast-grep (exit 0)"

# Poison C: Inject > 160 char text into BountyCard.tsx -> ui_smoke_probe.py must exit non-zero
echo "[3.C] Poison C: inject >160 char text into BountyCard.tsx"
"$PYTHON_BIN" - "$CARD_FILE" <<'PY'
import os
import sys
import time
from pathlib import Path

card_path = Path(sys.argv[1])
src = card_path.read_text(encoding="utf-8")
if "</article>" not in src:
    raise SystemExit("Poison C failed: could not locate </article> in BountyCard.tsx")
poison_span = "<span>" + ("Z" * 185) + "</span></article>"
patched = src.replace("</article>", poison_span, 1)
card_path.write_text(patched, encoding="utf-8")
future = time.time() + 3.0
os.utime(card_path, (future, future))
PY

set +e
"$PYTHON_BIN" .harness/ui_smoke_probe.py --repo "$POISON_REPO"
POISON_C_RC=$?
set -e
if [[ "$POISON_C_RC" -eq 0 ]]; then
  echo "[3.C] FAIL: ui_smoke_probe.py did NOT block >160 char card budget breach" >&2
  exit 1
fi
echo "[3.C] >160 char card blocked with exit ${POISON_C_RC} as expected; restoring..."
(cd "$POISON_REPO" && git checkout -- web/src/components/BountyCard.tsx)
"$PYTHON_BIN" .harness/ui_smoke_probe.py --repo "$POISON_REPO" --force-build
echo "[3.C] Restored baseline passes ui_smoke_probe.py (exit 0)"
echo "[Oracle 3] PASS"

# ============================================================================
# ORACLE 4: Full E2E Replay (isolated temp git target repo + temp AGENT_LENS_HOME)
# ============================================================================
log "Oracle 4/4: Full E2E Replay"

TARGET_REPO="${TMP_ROOT}/target_repo"
E2E_HOME="${TMP_ROOT}/e2e_home"
mkdir -p "${TARGET_REPO}/tests" "${TARGET_REPO}/.harness" "$E2E_HOME"

cat > "${TARGET_REPO}/app.py" <<'EOF'
def get_status() -> str:
    return "initial"
EOF

cat > "${TARGET_REPO}/tests/test_app.py" <<'EOF'
import unittest
import app


class TestTargetApp(unittest.TestCase):
    def test_status_is_fixed(self) -> None:
        self.assertEqual(app.get_status(), "fixed")


if __name__ == "__main__":
    unittest.main()
EOF

cat > "${TARGET_REPO}/.gitignore" <<'EOF'
__pycache__/
*.pyc
.gate_artifacts/
EOF

cp "${REPO_ROOT}/.harness/stage1_hook.sh" "${TARGET_REPO}/.harness/stage1_hook.sh"
cp "${REPO_ROOT}/.harness/repo_checks.py" "${TARGET_REPO}/.harness/repo_checks.py"
cp "${REPO_ROOT}/.harness/merge_gate.sh" "${TARGET_REPO}/.harness/merge_gate.sh"
chmod +x "${TARGET_REPO}/.harness/stage1_hook.sh" "${TARGET_REPO}/.harness/merge_gate.sh"

cat > "${TARGET_REPO}/.harness/manifest.json" <<'EOF'
{
  "protected_paths": [
    "tests/test_app.py",
    ".harness/manifest.json",
    ".harness/stage1_hook.sh",
    ".harness/merge_gate.sh",
    ".harness/repo_checks.py"
  ],
  "spike_smoke_cmd": "python3 -c 'import app; assert app.get_status()'",
  "fast_gate_cmd": "python3 -m unittest discover -s tests -p 'test_*.py'",
  "merge_gate_cmd": "./.harness/merge_gate.sh"
}
EOF

(
  cd "$TARGET_REPO"
  git init -q
  git config user.email "e2e@agent-lens.local"
  git config user.name "Agent Lens E2E"
  git add -A
  git commit -q -m "initial target baseline"
)

# 4a: Stage 1 hook 2-strike self-heal cycle (20 -> 20 -> 0 -> 20) + Stop JSON contract
echo "[4.a] Testing stage1_hook.sh 2-strike self-heal cycle & Antigravity Stop JSON contract"
run_stage1_expect() {
  local expected="$1"
  local expected_decision="$2"
  local label="$3"
  set +e
  local out
  out="$(cd "$TARGET_REPO" && AGENT_LENS_NONINTERACTIVE=1 ./.harness/stage1_hook.sh </dev/null 2>/dev/null)"
  local got=$?
  set -e
  if [[ "$got" -ne "$expected" ]]; then
    echo "[4.a] FAIL (${label}): expected exit ${expected}, got ${got}" >&2
    exit 1
  fi
  assert_stop_json "$out" "$expected_decision" "4.a ${label}"
  echo "[4.a] ${label}: exit ${got} + Stop JSON ${expected_decision} OK"
}

run_stage1_expect 20 "continue" "failure #1 (self-heal 1/2)"
run_stage1_expect 20 "continue" "failure #2 (self-heal 2/2)"
run_stage1_expect 0  "allow"    "failure #3 (counter reset & outer handoff)"
run_stage1_expect 20 "continue" "failure #4 (proves counter reset)"
rm -f "${TARGET_REPO}/.git"/stage1_fail_count_*

# 4b: Live Playwright browser E2E replay against real lens_data.server + SQLite verification
echo "[4.b] Running live Playwright browser E2E replay (explore/deliver/blocked/sessions/manage/revert + SQLite & 423 lock)"
"$PYTHON_BIN" "$REPO_ROOT/.harness/oracle4_browser_e2e.py" \
  --repo "$REPO_ROOT" \
  --work-dir "${TMP_ROOT}/oracle4_browser"

# 4c: Verify release:host standalone host installation
echo "[4.c] Verifying release:host standalone host runtime installation"
RELEASE_HOME="${TMP_ROOT}/release_home"
mkdir -p "$RELEASE_HOME"
if [[ -f "${REPO_ROOT}/scripts/release_host.sh" ]]; then
  AGENT_LENS_HOME="$RELEASE_HOME" bash "${REPO_ROOT}/scripts/release_host.sh"
elif [[ -f "${REPO_ROOT}/package.json" ]]; then
  AGENT_LENS_HOME="$RELEASE_HOME" npm run release:host
else
  echo "[4.c] FAIL: missing scripts/release_host.sh and package.json" >&2
  exit 1
fi

HOST_BIN="${RELEASE_HOME}/host/bin/agent-lens"
if [[ ! -x "$HOST_BIN" ]]; then
  echo "[4.c] FAIL: standalone host binary missing or not executable: ${HOST_BIN}" >&2
  exit 1
fi
if [[ ! -f "${RELEASE_HOME}/host/web/dist/index.html" ]]; then
  echo "[4.c] FAIL: standalone host web/dist/index.html missing" >&2
  exit 1
fi
echo "[4.c] Standalone host runtime verified at ${RELEASE_HOME}/host OK"
echo "[Oracle 4] PASS"

log "ALL 4 VERIFICATION ORACLES PASSED (exit 0)"
exit 0
