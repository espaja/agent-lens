---
name: unified-artifacts
description: Coordinate specs, task plans, canonical deliverables, tamper-evident verification evidence, and atomic handoffs across Antigravity, Codex, Claude Code, and Pi in workspaces initialized with `.agent-artifacts/`. Activate whenever starting, modifying, verifying, or handing off work in a multi-agent workspace, or when Stop/pre-commit artifact gates trigger.
---

# Unified Multi-Agent Artifacts SOP

Use the workspace-local `.agent-artifacts/` directory as the single shared state contract across Antigravity, Codex, Claude Code, and Pi. Keep tool-private stores (`~/.gemini/antigravity{,-cli}/brain/`, `~/.codex/plans/`, `~/.codex/visualizations/`, `~/.claude/plans/`) for ephemeral session scratch only—never as the sole location of a task plan, verification result, or deliverable.

## 1. Read Before Writing (Start of Turn)

1. Check `.agent-artifacts/manifest.json` for `activeTaskId`, `canonicalDeliverables`, `gitMode`, and `gateMode`.
2. Read the latest entries at the tail of `.agent-artifacts/handoffs.jsonl` to see the last agent, branch/worktree, status, evidence references, next steps, and open questions.
3. Read `.agent-artifacts/tasks/<task_id>/spec.md` (human-owned contract—do not silently alter scope or constraints) and `.agent-artifacts/tasks/<task_id>/plan.md`.
4. Check `git status` and `git worktree list` (in Git repos) before editing so you do not collide with another active writer.

If no task exists for your work yet, create and activate one first (valid `<task_id>` matches `^[a-z0-9][a-z0-9._-]{0,63}$`):

```sh
./scripts/agent-artifacts task create <task_id> \
  --workspace . \
  --title "<short title>" \
  --deliverable <key>=<relpath> \
  --set-active
```

*(If running outside the toolkit checkout, invoke `python3 -m tools.agent_artifacts` or the installed `agent-artifacts` wrapper.)*

## 2. Edit Canonical Paths Only (Zero Version Sprawl)

- Update `.agent-artifacts/tasks/<task_id>/plan.md` and `.agent-artifacts/tasks/<task_id>/deliverables/` (or the exact paths declared in `manifest.json` `canonicalDeliverables`) **in place**.
- **Never** create ad-hoc sibling forks such as `.tmp/*-v2`, `.tmp/*-v3`, `*-final`, or duplicate copies across separate workspaces.
- **Single-writer worktree rule**: in Git repositories, isolate concurrent tasks to one task per worktree/branch (`1 task = 1 worktree`), and keep mutable plans partitioned under `.agent-artifacts/tasks/<task_id>/`.
- Never write secrets, credentials, personal home paths, or private IPv4 addresses into specs, plans, deliverables, or handoffs.

## 3. Generate Script-Backed Verification Evidence

Never fabricate test outputs, claim checks passed from memory, infer success from missing events, or hand-edit evidence files. Run real verification commands through `verify`:

```sh
./scripts/agent-artifacts verify \
  --workspace . \
  --task <task_id> \
  --agent <antigravity|codex|claude|pi|human> \
  -- <command and args...>
```

- `verify` runs the subprocess directly, redacts sensitive text in `O(N)`, writes `.agent-artifacts/evidence/<task_id>/<run_id>.json` with `producer: "agent-artifacts/verify"` and a 15-field `outputSha256` digest, and exits with the subprocess exit code.
- Both `.agent-artifacts/bin/gate.py` and Backread verify `producer` and recompute `outputSha256`. Tampered, hand-crafted, or failing evidence never satisfies the gate.

## 4. Record an Atomic Handoff Before Stopping

Before ending a turn that made substantive edits, append one structured line to `.agent-artifacts/handoffs.jsonl`:

```sh
./scripts/agent-artifacts handoff \
  --workspace . \
  --task <task_id> \
  --agent <antigravity|codex|claude|pi|human> \
  --status <in_progress|ready_for_handoff|blocked|done> \
  --summary "<concise factual summary of changes and state>" \
  --deliverable <canonical/relpath> \
  --evidence .agent-artifacts/evidence/<task_id>/<run_id>.json \
  --next-owner <antigravity|codex|claude|pi|human> \
  --next-step "<actionable next step>"
```

- Pass `--session-id <id>` when known and include `[task:<task_id>]` (plus `[goal:<m-xxxx>]` if tied to a Backread Matter) in handoff prompts so read-only correlation links sessions deterministically.
- Use `--open-question "..."` for unresolved decisions instead of guessing.
- Clean read-only turns do not require a handoff entry.

## 5. Respect Gates & Instruction Budgets

- **Self-check before finishing**: run `python3 .agent-artifacts/bin/gate.py --adapter cli` (or `./scripts/agent-artifacts gate --workspace .`) to confirm handoff freshness, JSONL integrity, evidence hashes, and zero `.agent-artifacts/` staging violations under `local-exclude`.
- **CLI Stop & Git hooks**: if a Stop hook (`antigravity-stop`, `codex-stop`, `claude-stop`, `pi-settle`) or Git `pre-commit` blocks completion, resolve the reported missing handoff, evidence, or hygiene issue rather than bypassing the hook.
- **Instruction file budgets**:
  - Keep root workspace `AGENTS.md` under **8 KiB** (safe margin beneath Antigravity's **24,000 B/file** hard cap and Codex's **32,768 B** combined `project_doc_max_bytes` chain). Put detailed procedures in skills, not in `AGENTS.md`.
  - Keep `AGENTS.md` as the single repo instruction file. Do **not** add an unlinked `CLAUDE.md` or `CLAUDE.local.md`, which silently suppresses `AGENTS.md` in Claude Code v2.1.277+ unless `@AGENTS.md` is imported or `instructionFiles: "claude-md-and-agents-md"` is configured.

## Quick Command Reference

| Command | Purpose |
| --- | --- |
| `doctor [--workspace .] [--json]` | Read-only audit of host CLIs, global rule drift, budgets, trust, and `.agent-artifacts/` |
| `init [workspace] [--git-mode local-exclude\|tracked\|hybrid] [--gate-mode cli+git\|git-only\|cli-only] [--update-agents-md] [--dry-run]` | Initialize `.agent-artifacts/`, standalone `bin/gate.py`, and non-destructive CLI/Git hooks |
| `task create <id> [--title ...] [--deliverable k=v] [--set-active]` | Create task `spec.md`, `plan.md`, `deliverables/`, and register canonical deliverables |
| `task list` / `task activate <id>` | Inspect or switch `activeTaskId` in `manifest.json` |
| `verify --task <id> [--agent ...] [--session-id ...] -- <cmd...>` | Execute real check and emit tamper-evident evidence JSON |
| `handoff --task <id> --agent ... --status ... --summary "..."` | Atomically append a redacted handoff record to `handoffs.jsonl` |
| `gate [--workspace .] [--adapter cli\|antigravity-stop\|codex-stop\|claude-stop\|pi-settle\|git-pre-commit] [--require-evidence]` | Run deterministic completion / commit validation |
| `sync-global [--source ~/.agents/AGENTS.md] [--trust-pi-dir ...] [--prune-codex-stale-skills] [--apply]` | Dry-run (default) or apply backup-protected global rules & skill convergence |
