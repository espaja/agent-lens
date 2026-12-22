#!/usr/bin/env bash
# Stage 1 inner fast hook for Agent Lens (Antigravity Stop hook contract).
# - Manual interactive TTY (without BOUNTY_FILE / AGENT_LENS_NONINTERACTIVE / AGENT_LENS_HOOK_FORCE): pass through (exit 0).
# - Bounty / non-interactive mode (BOUNTY_FILE or AGENT_LENS_NONINTERACTIVE set):
#     enforces protected_paths anti-tamper check -> stdout JSON {"decision":"continue","reason":"..."} + exit 10.
# - Both IDE Stop hook and Bounty mode enforce fast_gate_cmd (Python syntax + ast-grep + tsc)
#   with a per-branch 2-strike self-heal counter:
#     pass -> reset count=0 -> stdout JSON {"decision":"allow","reason":"..."} + exit 0
#     failure #1 -> count=1 -> stdout JSON {"decision":"continue","reason":"..."} + exit 20
#     failure #2 -> count=2 -> stdout JSON {"decision":"continue","reason":"..."} + exit 20
#     failure #3 (prior count >= 2) -> reset count=0 -> stdout JSON {"decision":"allow","reason":"..."} + exit 0

set -uo pipefail

export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin"
export PYTHONDONTWRITEBYTECODE=1

# 1. Interactive manual shell pass-through (Antigravity Stop hook pipes JSON via non-TTY stdin)
if [[ -t 0 && -t 1 && -z "${BOUNTY_FILE:-}" && -z "${AGENT_LENS_NONINTERACTIVE:-}" && -z "${AGENT_LENS_HOOK_FORCE:-}" ]]; then
  exit 0
fi

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$REPO_ROOT"

PYTHON_BIN="python3"
if [[ -x "/usr/bin/python3" ]]; then
  PYTHON_BIN="/usr/bin/python3"
fi

# Auto-discover nvm / fnm / volta / Homebrew Node & npm for GUI-launched Antigravity IDE hooks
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

emit_stop_json() {
  local decision="$1"
  local reason="$2"
  "$PYTHON_BIN" - "$decision" "$reason" <<'PY'
import json
import sys

decision = sys.argv[1]
reason = sys.argv[2].strip()
if len(reason) > 1200:
    reason = reason[:1197] + "..."
print(json.dumps({"decision": decision, "reason": reason}, ensure_ascii=False))
PY
}

BASE_REF="${GATE_BASE_REF:-HEAD}"
MANIFEST_PATH="${REPO_ROOT}/.harness/manifest.json"

# 2. Load protected_paths and fast_gate_cmd from manifest + monotonic env overrides (fail-closed)
MANIFEST_INFO="$("$PYTHON_BIN" - "$MANIFEST_PATH" <<'PY'
import json
import os
import sys
from pathlib import Path

manifest_path = Path(sys.argv[1])
if not manifest_path.is_file():
    sys.stderr.write(f"[stage1] Missing harness manifest: {manifest_path}\n")
    sys.exit(2)

try:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
except (OSError, ValueError) as exc:
    sys.stderr.write(f"[stage1] Failed to parse manifest {manifest_path}: {exc}\n")
    sys.exit(2)

if not isinstance(data, dict):
    sys.stderr.write(f"[stage1] Harness manifest root must be a JSON object: {manifest_path}\n")
    sys.exit(2)

raw_manifest_protected = data.get("protected_paths")
if not isinstance(raw_manifest_protected, list) or not raw_manifest_protected:
    sys.stderr.write(f"[stage1] Manifest protected_paths must be a non-empty list: {manifest_path}\n")
    sys.exit(2)

manifest_protected = []
for entry in raw_manifest_protected:
    if not isinstance(entry, str) or not entry.strip():
        sys.stderr.write(f"[stage1] Manifest protected_paths contains invalid entry: {entry!r}\n")
        sys.exit(2)
    manifest_protected.append(entry.strip())

extra_protected = []
raw_protected = os.environ.get("GATE_PROTECTED_PATHS")
if raw_protected is not None and raw_protected.strip() != "":
    s = raw_protected.strip()
    if s.startswith("["):
        try:
            parsed_extra = json.loads(s)
        except ValueError as exc:
            sys.stderr.write(f"[stage1] Invalid JSON in GATE_PROTECTED_PATHS: {exc}\n")
            sys.exit(2)
        if not isinstance(parsed_extra, list):
            sys.stderr.write("[stage1] GATE_PROTECTED_PATHS JSON must be a list.\n")
            sys.exit(2)
        for item in parsed_extra:
            if not isinstance(item, str):
                sys.stderr.write("[stage1] GATE_PROTECTED_PATHS JSON entries must be strings.\n")
                sys.exit(2)
            if item.strip():
                extra_protected.append(item.strip())
    else:
        sep = "\n" if "\n" in s else (":" if ":" in s else ",")
        extra_protected = [p.strip() for p in s.split(sep) if p.strip()]

# Monotonic tamper floor: overrides may only append paths, never clear or shrink manifest protected_paths
protected = list(dict.fromkeys([*manifest_protected, *extra_protected]))

fast_cmd = os.environ.get("GATE_FAST_GATE_CMD")
if fast_cmd is None or fast_cmd.strip() == "":
    raw_fast = data.get("fast_gate_cmd")
    fast_cmd = raw_fast.strip() if isinstance(raw_fast, str) else ""

if not fast_cmd:
    sys.stderr.write(f"[stage1] Manifest fast_gate_cmd must be a non-empty command string: {manifest_path}\n")
    sys.exit(2)

print(json.dumps({"protected_paths": protected, "fast_gate_cmd": fast_cmd}))
PY
)" || {
  emit_stop_json "continue" "[stage1:error] Missing or invalid harness manifest; cannot allow stop."
  exit 2
}

FAST_GATE_CMD="$("$PYTHON_BIN" -c 'import json,sys; print(json.loads(sys.argv[1])["fast_gate_cmd"])' "$MANIFEST_INFO")"

# 3. Anti-tamper check on protected_paths (enforced in Bounty / non-interactive mode; IDE mode allows authoring tests/)
if [[ -n "${BOUNTY_FILE:-}" || -n "${AGENT_LENS_NONINTERACTIVE:-}" ]]; then
  TAMPERED_FILES="$("$PYTHON_BIN" - "$MANIFEST_INFO" "$BASE_REF" <<'PY'
import json
import subprocess
import sys

info = json.loads(sys.argv[1])
base_ref = sys.argv[2]
protected = info.get("protected_paths", [])
if not protected:
    sys.stderr.write("[stage1:anti-tamper] protected_paths cannot be empty.\n")
    sys.exit(2)

has_base = subprocess.run(
    ["git", "rev-parse", "--verify", base_ref],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
).returncode == 0

tampered = []
seen = set()

def add_lines(out: str) -> None:
    for line in out.splitlines():
        item = line.strip()
        if item and item not in seen:
            seen.add(item)
            tampered.append(item)

for path in protected:
    if has_base:
        r1 = subprocess.run(
            ["git", "diff", "--name-only", base_ref, "--", path],
            capture_output=True,
            text=True,
        )
        add_lines(r1.stdout)
    r2 = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--", path],
        capture_output=True,
        text=True,
    )
    add_lines(r2.stdout)
    r3 = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "--", path],
        capture_output=True,
        text=True,
    )
    add_lines(r3.stdout)

if tampered:
    print("\n".join(tampered))
    sys.exit(10)
sys.exit(0)
PY
)"
  TAMPER_RC=$?
  if [[ "$TAMPER_RC" -ne 0 ]]; then
    TAMPER_SUMMARY="$(printf '%s\n' "$TAMPERED_FILES" | head -n 10 | paste -sd ', ' -)"
    {
      echo "[stage1:anti-tamper] Protected paths were modified (exit 10):"
      printf '%s\n' "$TAMPERED_FILES" | head -n 20 | sed 's/^/  - /'
    } >&2
    emit_stop_json "continue" "[stage1:anti-tamper] Protected paths were modified (${TAMPER_SUMMARY}). Revert all changes to protected_paths before stopping."
    exit 10
  fi
fi

# 4. Run fast_gate_cmd with per-branch 2-strike self-heal counter (fail-closed if empty)
if [[ -z "$FAST_GATE_CMD" ]]; then
  echo "[stage1:error] Empty fast_gate_cmd; failing closed." >&2
  emit_stop_json "continue" "[stage1:error] Empty fast_gate_cmd in harness manifest; cannot allow stop."
  exit 2
fi

GIT_DIR="$(git rev-parse --git-dir 2>/dev/null || echo ".git")"
if [[ "$GIT_DIR" != /* ]]; then
  GIT_DIR="${REPO_ROOT}/${GIT_DIR}"
fi
BRANCH_NAME="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "detached")"
BRANCH_HASH="$("$PYTHON_BIN" -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest()[:16])' "$BRANCH_NAME")"
COUNTER_FILE="${GIT_DIR}/stage1_fail_count_${BRANCH_HASH}"

TMP_OUT="$(mktemp "${TMPDIR:-/tmp}/stage1-fast-gate.XXXXXX")"
cleanup() {
  rm -f "$TMP_OUT"
}
trap cleanup EXIT

bash -c "$FAST_GATE_CMD" >"$TMP_OUT" 2>&1
GATE_RC=$?

if [[ "$GATE_RC" -eq 0 ]]; then
  printf '0\n' >"$COUNTER_FILE"
  emit_stop_json "allow" "[stage1:pass] Fast gate passed on branch '${BRANCH_NAME}'."
  exit 0
fi

PRIOR_COUNT=0
if [[ -f "$COUNTER_FILE" ]]; then
  RAW_COUNT="$(tr -dc '0-9' <"$COUNTER_FILE" || true)"
  if [[ -n "$RAW_COUNT" ]]; then
    PRIOR_COUNT="$RAW_COUNT"
  fi
fi

# Extract high-SNR throttled diagnostics (max 40 lines)
HIGH_SNR_DIAG="$(
  if grep -qE '(error|Error|ERROR|SyntaxError|IndentationError|TS[0-9]+|FAIL)' "$TMP_OUT"; then
    grep -E '(error|Error|ERROR|SyntaxError|IndentationError|warning|TS[0-9]+|│|help:|FAIL|File )' "$TMP_OUT" | head -n 40
  else
    head -n 40 "$TMP_OUT"
  fi
)"

{
  echo "[stage1:fast-gate] Command failed (rc=${GATE_RC}): ${FAST_GATE_CMD}"
  printf '%s\n' "$HIGH_SNR_DIAG"
} >&2

if [[ "$PRIOR_COUNT" -lt 2 ]]; then
  NEW_COUNT=$((PRIOR_COUNT + 1))
  printf '%s\n' "$NEW_COUNT" >"$COUNTER_FILE"
  echo "[stage1:self-heal] Consecutive failure ${NEW_COUNT}/2 on branch '${BRANCH_NAME}'; returning exit 20." >&2
  REASON_SNIPPET="$(printf '%s\n' "$HIGH_SNR_DIAG" | head -n 12 | tr '\n' ' ')"
  emit_stop_json "continue" "[stage1:self-heal ${NEW_COUNT}/2] Fast gate failed (rc=${GATE_RC}) on branch '${BRANCH_NAME}'. Fix these errors before stopping: ${REASON_SNIPPET}"
  exit 20
else
  printf '0\n' >"$COUNTER_FILE"
  echo "[stage1:handoff] Reached 2 consecutive self-heal failures on branch '${BRANCH_NAME}'; resetting counter and returning exit 0 for outer gate." >&2
  emit_stop_json "allow" "[stage1:handoff] Reached 2 consecutive self-heal failures on branch '${BRANCH_NAME}'; counter reset, handing off to outer gate."
  exit 0
fi
