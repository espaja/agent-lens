#!/usr/bin/env bash
# Default headless CLI runner bridge for Backread Bounty Hall (AGENT_LENS_RUNNER_CMD).
# Consumes BOUNTY_FILE, BOUNTY_STRIKE, and GATE_DIAGNOSTICS_FILE injected by lens_data.bounty.engine.
#
# Tiered KV-Cache & Context Strategy:
# - Strike 0: Fresh workspace session with full BOUNTY_FILE specification.
# - Strike 1: Resume the workspace session (--continue / -c / resume --last / --resume latest)
#             with concise gate diagnostics delta to preserve Turn 1 prompt cache (~90% discount),
#             unless AGENT_LENS_NO_RESUME=1 is set.
# - Strike 2+: Fresh workspace session with full specification + latest diagnostics to escape
#              dead-end context pollution.

set -euo pipefail

if [[ -z "${BOUNTY_FILE:-}" || ! -f "${BOUNTY_FILE}" ]]; then
  echo "[bounty_runner] Error: BOUNTY_FILE is missing or unreadable." >&2
  exit 2
fi

STRIKE="${BOUNTY_STRIKE:-0}"
NO_RESUME="${AGENT_LENS_NO_RESUME:-0}"

FULL_PROMPT="Complete the following bounty specification strictly within the current repository worktree. Do not modify read-only protected paths:"$'\n\n'"$(cat "${BOUNTY_FILE}")"

# Only trust an explicit engine-owned steering file outside the runner-writable worktree (R2).
# Fail closed if BOUNTY_STEERING_FILE is explicitly set in the environment (even empty "") and cannot be safely loaded (R11).
STEERING_CONTENT=""
if [[ -n "${BOUNTY_STEERING_FILE+x}" ]]; then
  if [[ -z "${BOUNTY_STEERING_FILE}" || -L "${BOUNTY_STEERING_FILE}" || ! -f "${BOUNTY_STEERING_FILE}" || ! -r "${BOUNTY_STEERING_FILE}" || ! -s "${BOUNTY_STEERING_FILE}" ]]; then
    echo "[bounty_runner] Error: BOUNTY_STEERING_FILE is missing, symlinked, empty, or unreadable." >&2
    exit 2
  fi
  STEERING_CONTENT="$(cat "${BOUNTY_STEERING_FILE}")"
fi

if [[ "${STRIKE}" -gt 0 && -n "${GATE_DIAGNOSTICS_FILE:-}" && ! -L "${GATE_DIAGNOSTICS_FILE}" && -f "${GATE_DIAGNOSTICS_FILE}" && -s "${GATE_DIAGNOSTICS_FILE}" ]]; then
  DIAG_CONTENT="$(cat "${GATE_DIAGNOSTICS_FILE}")"
  FULL_PROMPT="${FULL_PROMPT}"$'\n\n'"Previous gate check failed on strike ${STRIKE}. Fix all reported issues below:"$'\n'"${DIAG_CONTENT}"
  RESUME_PROMPT="Previous gate check failed on strike ${STRIKE}. Keep all hard invariants from ${BOUNTY_FILE} and read-only protected paths intact, and fix all reported issues below:"$'\n\n'"${DIAG_CONTENT}"
  if [[ -n "${STEERING_CONTENT}" && "${STEERING_CONTENT}" != "${DIAG_CONTENT}" ]]; then
    FULL_PROMPT="${FULL_PROMPT}"$'\n\n'"Human steering and preserved checkpoint context (follow strictly):"$'\n'"${STEERING_CONTENT}"
    RESUME_PROMPT="${RESUME_PROMPT}"$'\n\n'"Human steering and preserved checkpoint context (follow strictly):"$'\n'"${STEERING_CONTENT}"
  fi
elif [[ -n "${STEERING_CONTENT}" ]]; then
  FULL_PROMPT="${FULL_PROMPT}"$'\n\n'"Human steering and preserved checkpoint context (follow strictly):"$'\n'"${STEERING_CONTENT}"
  RESUME_PROMPT="${FULL_PROMPT}"
else
  RESUME_PROMPT="${FULL_PROMPT}"
fi

USE_RESUME="0"
if [[ "${STRIKE}" -eq 1 && "${NO_RESUME}" != "1" ]]; then
  USE_RESUME="1"
fi

CLI_CHOICE="${AGENT_LENS_CLI:-auto}"
EXEC_POLICY="${BOUNTY_EXECUTION_POLICY:-turbo}"

if [[ -n "${AGENT_LENS_AGY_FLAGS+x}" ]]; then
  AGY_FLAGS_RAW="${AGENT_LENS_AGY_FLAGS}"
else
  case "${EXEC_POLICY}" in
    turbo)
      AGY_FLAGS_RAW="--dangerously-skip-permissions"
      ;;
    auto)
      AGY_FLAGS_RAW="--mode auto"
      ;;
    review)
      AGY_FLAGS_RAW="--mode accept-edits"
      ;;
    *)
      AGY_FLAGS_RAW="--dangerously-skip-permissions"
      ;;
  esac
fi

_exec_with_handoff_ack() {
  local target_bin="$1"
  local ack_file="${BOUNTY_HANDOFF_ACK_FILE:-}"
  local ack_token="${BOUNTY_HANDOFF_ACK_TOKEN:-}"
  unset BOUNTY_HANDOFF_ACK_FILE BOUNTY_HANDOFF_ACK_TOKEN
  # Verify target executable before writing receipt so missing/non-executable binaries never touch ack_file
  local resolved_bin=""
  if ! resolved_bin="$(command -v -- "${target_bin}" 2>/dev/null)" || [[ -z "${resolved_bin}" ]]; then
    echo "[bounty_runner] exec: ${target_bin}: not found" >&2
    exit 127
  fi
  if [[ ! -x "${resolved_bin}" || -d "${resolved_bin}" ]]; then
    echo "[bounty_runner] exec: ${resolved_bin}: cannot execute: Permission denied" >&2
    exit 126
  fi
  if [[ -n "${ack_file}" && -n "${ack_token}" && ! -L "${ack_file}" ]]; then
    printf '%s\n' "${ack_token}" > "${ack_file}"
  fi
  shopt -s execfail
  set +e
  exec "$@"
  local rc=$?
  if [[ -n "${ack_file}" && ! -L "${ack_file}" ]]; then
    rm -f "${ack_file}"
  fi
  exit "${rc}"
}

run_with_cli() {
  local cli="$1"
  local -a extra_flags=()
  if [[ -n "${AGY_FLAGS_RAW}" ]]; then
    read -r -a extra_flags <<< "${AGY_FLAGS_RAW}"
  fi

  case "$cli" in
    agy)
      if [[ "${USE_RESUME}" == "1" ]]; then
        _exec_with_handoff_ack agy -p "${RESUME_PROMPT}" --continue ${extra_flags[@]+"${extra_flags[@]}"}
      else
        _exec_with_handoff_ack agy -p "${FULL_PROMPT}" ${extra_flags[@]+"${extra_flags[@]}"}
      fi
      ;;
    claude)
      local -a claude_flags=()
      case "${EXEC_POLICY}" in
        turbo)
          claude_flags=(--dangerously-skip-permissions)
          ;;
        auto)
          claude_flags=(--permission-mode acceptEdits)
          ;;
        review)
          claude_flags=(--permission-mode default)
          ;;
        *)
          claude_flags=(--dangerously-skip-permissions)
          ;;
      esac
      if [[ "${USE_RESUME}" == "1" ]]; then
        _exec_with_handoff_ack claude -c -p "${RESUME_PROMPT}" ${claude_flags[@]+"${claude_flags[@]}"}
      else
        _exec_with_handoff_ack claude -p "${FULL_PROMPT}" ${claude_flags[@]+"${claude_flags[@]}"}
      fi
      ;;
    codex)
      if [[ "${USE_RESUME}" == "1" ]]; then
        _exec_with_handoff_ack codex exec resume --last "${RESUME_PROMPT}"
      elif [[ "${EXEC_POLICY}" == "review" ]]; then
        _exec_with_handoff_ack codex exec "${FULL_PROMPT}"
      else
        _exec_with_handoff_ack codex exec --full-auto "${FULL_PROMPT}"
      fi
      ;;
    gemini)
      local -a gemini_flags=()
      case "${EXEC_POLICY}" in
        turbo)
          gemini_flags=(--yolo)
          ;;
        auto)
          gemini_flags=(--approval-mode auto_edit)
          ;;
        review)
          gemini_flags=()
          ;;
        *)
          gemini_flags=(--yolo)
          ;;
      esac
      if [[ "${USE_RESUME}" == "1" ]]; then
        _exec_with_handoff_ack gemini --resume latest -p "${RESUME_PROMPT}" ${gemini_flags[@]+"${gemini_flags[@]}"}
      else
        _exec_with_handoff_ack gemini -p "${FULL_PROMPT}" ${gemini_flags[@]+"${gemini_flags[@]}"}
      fi
      ;;
    *)
      echo "[bounty_runner] Unsupported AGENT_LENS_CLI='${cli}' (expected auto|agy|claude|codex|gemini)." >&2
      exit 2
      ;;
  esac
}

if [[ "$CLI_CHOICE" != "auto" ]]; then
  run_with_cli "$CLI_CHOICE"
fi

for cand in agy claude codex gemini; do
  if command -v "$cand" >/dev/null 2>&1; then
    run_with_cli "$cand"
  fi
done

echo "[bounty_runner] No headless coding CLI (agy / claude / codex / gemini) found in PATH." >&2
exit 127
