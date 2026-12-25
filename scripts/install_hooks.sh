#!/usr/bin/env bash
# Only install into this repository. Never overwrite hooks owned by another tool.
set -euo pipefail
cd "$(dirname "$0")/.."
if git config --get core.hooksPath >/dev/null; then
  echo "Custom core.hooksPath detected. Leave the existing hooks in place and review the configuration." >&2
  exit 1
fi
git_dir="$(git rev-parse --path-format=absolute --git-common-dir)"
hooks="$git_dir/hooks"
mkdir -p "$hooks"
names=(pre-commit pre-merge-commit pre-push reference-transaction)
scratch="$(mktemp -d "$git_dir/.backread-hooks.XXXXXX")"
trap 'rm -rf "$scratch"' EXIT

cat > "$scratch/legacy" <<'LEGACY'
#!/usr/bin/env bash
set -euo pipefail
TOPLEVEL="$(git rev-parse --show-toplevel)"
exec "${TOPLEVEL}/.harness/merge_gate.sh" --allow-staged-protected
LEGACY

cat > "$scratch/hook" <<'HOOK'
#!/usr/bin/env bash
# Managed by Backread scripts/install_hooks.sh
set -euo pipefail
event="${0##*/}"
if [[ "$event" == reference-transaction ]]; then
  [[ "${1:-}" == prepared ]] || exit 0
  case "${GIT_REFLOG_ACTION:-}" in "merge "*|"pull "*|pull) ;; *) exit 0 ;; esac
fi
cd "$(git rev-parse --show-toplevel)"
if [[ ! -f .harness/git_gate.py ]]; then
  # Worktrees checked out before layered hooks retain their original gate.
  if git cat-file -e HEAD:.harness/git_gate.py 2>/dev/null; then
    echo "Missing .harness/git_gate.py" >&2
    exit 1
  fi
  if [[ "$event" == pre-commit || "$event" == pre-merge-commit ]]; then
    exec ./.harness/merge_gate.sh --allow-staged-protected
  fi
  exit 0
fi
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin"
if ! command -v node >/dev/null || ! command -v npm >/dev/null; then
  for dir in "$HOME"/.nvm/versions/node/*/bin "$HOME"/.fnm/node-versions/*/installation/bin "$HOME"/.volta/bin; do
    [[ ! -x "$dir/node" ]] || PATH="$dir:$PATH"
  done
fi
python=python3
if [[ -x /usr/bin/python3 ]]; then python=/usr/bin/python3; fi
exec "$python" -B .harness/git_gate.py "$event"
HOOK

for name in "${names[@]}"; do
  target="$hooks/$name"
  if [[ -L "$target" || -e "$target" ]]; then
    if [[ ! -L "$target" && -f "$target" ]] && {
      grep -Fxq '# Managed by Backread scripts/install_hooks.sh' "$target" ||
      { [[ "$name" == pre-commit ]] && cmp -s "$scratch/legacy" "$target"; }
    }; then
      continue
    fi
    echo "Unmanaged hook at $target. No hooks were changed." >&2
    exit 1
  fi
done

backup=""
for name in "${names[@]}"; do
  target="$hooks/$name"
  if [[ -f "$target" ]]; then
    if [[ -x "$target" ]] && cmp -s "$scratch/hook" "$target"; then continue; fi
    if [[ -z "$backup" ]]; then
      backup="$(mktemp -d "$git_dir/backread-hook-backup.XXXXXX")"
      echo "Previous hooks saved in $backup"
    fi
    cp -p "$target" "$backup/$name"
  fi
  cp "$scratch/hook" "$scratch/$name"
  chmod 755 "$scratch/$name"
  mv "$scratch/$name" "$target"
  echo "Installed $name"
done
