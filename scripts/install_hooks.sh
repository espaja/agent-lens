#!/usr/bin/env bash
# Install Git pre-commit hook delegating to canonical ./.harness/merge_gate.sh.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GIT_COMMON_DIR="$(git -C "$REPO_ROOT" rev-parse --git-common-dir)"
if [[ "$GIT_COMMON_DIR" != /* ]]; then
  GIT_COMMON_DIR="${REPO_ROOT}/${GIT_COMMON_DIR}"
fi

HOOKS_DIR="${GIT_COMMON_DIR}/hooks"
mkdir -p "$HOOKS_DIR"
PRE_COMMIT="${HOOKS_DIR}/pre-commit"

cat > "$PRE_COMMIT" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
TOPLEVEL="$(git rev-parse --show-toplevel)"
exec "${TOPLEVEL}/.harness/merge_gate.sh" --allow-staged-protected
EOF
chmod +x "$PRE_COMMIT"

echo "[install_hooks] Installed Git pre-commit gate -> ${PRE_COMMIT}"
