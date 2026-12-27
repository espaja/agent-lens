# Unified Multi-Agent Artifacts

[简体中文](zh/unified-artifacts.md) · [Architecture](architecture.md) · [Config](config-guide.md) · [Home](../README.md)

When you switch between Google Antigravity, OpenAI Codex, Claude Code, and Pi on the same project, each tool keeps its own private plans, transcripts, and scratch storage. Without a shared workspace contract, parallel or sequential agents silently fork competing copies (for example, `.tmp/*-v2`, `.tmp/*-v3`, private `brain/` scratch directories, and `~/.codex/visualizations/` snapshots) while leaving canonical files stale.

The Unified Multi-Agent Artifacts workflow solves this with a strict **read/write separation**:

1. **Write-time (portable standalone toolkit)**: `./scripts/agent-artifacts` (`python3 -m tools.agent_artifacts`) initializes a self-contained `<workspace>/.agent-artifacts/` contract, a zero-dependency standalone gate (`.agent-artifacts/bin/gate.py`), and thin per-CLI hook adapters across Git and non-Git workspaces.
2. **Read-time (Backread read-only correlation)**: Backread (`lens_data/workspace_artifacts.py`) passively discovers `.agent-artifacts/` and correlates it with native 4-CLI session logs without modifying workspaces, spawning agents, or mutating reviewed `matter_ledger` decisions.

The companion cross-agent skill lives at [SKILL.md](../tools/agent_artifacts/skill/SKILL.md) and can be installed into `~/.agents/skills/unified-artifacts/SKILL.md` via `sync-global --apply`.

## Why Read/Write Separation (and Why Wire Protocols Do Not Replace It)

- **Write-time unifies only high-signal artifacts**: human-owned specs, task-scoped mutable plans, canonical deliverables, an append-only `handoffs.jsonl` ledger, and script-generated verification evidence. Target workspaces enforce these rules via `.agent-artifacts/bin/gate.py` even when Backread is stopped or an agent runs inside a sandbox.
- **Read-time leaves native logs untouched**: raw transcripts, memories, `brain/` runs, and visualizations stay in their native directories (`~/.gemini/antigravity{,-cli}/brain/`, `~/.codex/sessions/`, `~/.claude/projects/`, `~/.pi/agent/sessions/`). Backread correlates them read-only by explicit IDs, touched artifact paths, worktree/branch/commit identity, and time windows.
- **Why MCP, MCP Apps, A2A, and ACP do not replace repo-local files**:

| Protocol | Transport & Scope | Why It Does Not Replace `.agent-artifacts/` |
| --- | --- | --- |
| **MCP** (Model Context Protocol, AAIF) | Vertical agent ↔ tool/resource JSON-RPC | Exposes tools and resources, but defines no workspace artifact layout, git tracking policy, or cross-CLI handoff ledger. |
| **MCP Apps** (`SEP-1865`, `ui://`, `text/html;profile=mcp-app`) | Sandboxed double-iframe interactive UI for MCP tool results | Explicitly ephemeral/stateless UI presentation—not a local persistence or verification contract. |
| **A2A** (Agent2Agent, AAIF) | Horizontal agent ↔ agent HTTP/JSON-RPC task delegation & Agent Cards | Carries opaque wire artifacts for remote/cross-framework orchestration, not a local Git/non-Git filesystem contract. |
| **ACP** (Agent Client Protocol, Zed + JetBrains; e.g. `agy acp`) | Editor/IDE ↔ local agent subprocess JSON-RPC over stdio | Session-scoped IDE UX transport for diffs, plans, and permissions—not durable cross-CLI workspace state on disk. |

Plain, inspectable files anchored at `<workspace>/.agent-artifacts/` plus deterministic local hooks are the minimal durable layer all four CLIs can read and write reliably.

## Empirically Verified 4-CLI Compatibility Matrix

The table below reflects verified behavior across the four target tools (host binaries and bundled/official documentation): **Antigravity** CLI `1.6.4` / App `2.43.1`, **Codex** CLI `0.180.0` / App `26.1218.51550`, **Claude Code** v2.1.277+ official docs, and **Pi** `1.11.0` (`@earendil-works/pi-coding-agent`, which aliases legacy `@mariozechner/*` imports).

| Dimension | Antigravity (`1.6.4` / App `2.43.1`) | Codex (`0.180.0` / App `26.1218.51550`) | Claude Code (`v2.1.277+`) | Pi (`1.11.0`, `@earendil-works/pi-coding-agent`) |
| --- | --- | --- | --- | --- |
| **Instruction discovery & precedence** | Cumulative up to `.git`/`.jj` root (`AGENTS.md`, `GEMINI.md`, `.agents/{AGENTS,GEMINI}.md`, `.agents/rules/*.md`) + global `~/.gemini/GEMINI.md` and `~/.gemini/config/`. Realpath-deduped; does not walk subdirs below workspace root. | Global `$CODEX_HOME/{AGENTS.override.md, AGENTS.md}` + project root→CWD (max 1 file/dir): `AGENTS.override.md` > `AGENTS.md` > `project_doc_fallback_filenames` (default `[]`). | Natively reads `AGENTS.md` via `cc-plugin-agents-md@builtin` (default `instructionFiles: "claude-md-or-agents-md"`) **only if no** `CLAUDE.md`, `.claude/CLAUDE.md`, or `CLAUDE.local.md` exists in CWD/ancestors. Global `~/.claude/CLAUDE.md` and `.claude/rules/*.md` load alongside. | Global `~/.pi/agent/` + ancestors root→CWD (**first-match only per dir**, realpath-deduped; worktree shadows main repo): `AGENTS.override.md` > `AGENTS.md` > `AGENTS.MD` > `CLAUDE.md` > `CLAUDE.MD`. Context files do not require project trust. |
| **Instruction byte budgets** | **`24,000` B/file** hard cap (post `@[label](path)` expansion, line-truncated) + **`20,000` tokens** aggregate `defaultRulesBudget` (overflow demoted to path pointers). | **`32,768` B (32 KiB)** combined `project_doc_max_bytes` across project chain (warns & truncates; configurable in `config.toml`). | Soft warning at **200 lines / 40K chars** (`/status`); hard skip at **4 MiB**. Edit/Write refuse writing through symlinks. | No hardcoded byte cap (injected verbatim into `<project_context>`, bounded by model context). |
| **Native plans & `plansDirectory`** | **Not supported.** Product-scoped `~/.gemini/antigravity/brain/<id>/` (App) and `~/.gemini/antigravity-cli/brain/<id>/` (CLI) are separate. | **Not supported.** Plans live in `~/.codex/plans/` and Desktop outputs in `~/.codex/visualizations/`. | **Only CLI with `plansDirectory`** (defaults to `~/.claude/plans/`; `init` sets `.agent-artifacts/claude-plans` when unset). | **Not supported.** Only `sessionDir` is configurable; no built-in plan directory. |
| **Stop / settle hook config** | `.agents/hooks.json` (workspace, blocked in Restricted Mode), **hook-name-keyed**, **flat `Stop` array** (no matcher wrapper). Process CWD is `.agents/`, not workspace root. | `.codex/hooks.json` (`hooks` feature = `stable true`), `{"hooks":{"Stop":[{"hooks":[...]}]}}`. **Hash-trust-gated via `/hooks`**; edits invalidate trust until re-approved. | `.claude/settings.json` (`hooks.Stop`, same shape as Codex). Enforces an 8-consecutive-block cap (`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP`). | `.pi/extensions/artifact-gate.ts` (requires project trust in `~/.pi/agent/trust.json`). Must hook **`agent_before_settle`**, **not** `agent_end`. |
| **Blocking protocol & loop guard** | **Strict camelCase protojson** stdin/stdout (`cwd`, `conversationId`, `continuationActive`). **Fail-open warning**: non-zero exit codes (including exit `2`), malformed JSON, or unknown stdout keys fail open! Must **exit `0`** with `{"decision":"continue","reason":"..."}`. | **snake_case** stdin (`cwd`, `session_id`, `turn_id`, `stop_hook_active`). Blocks via **exit `0`** + `{"decision":"block","reason":"..."}` (or exit `2` + stderr). Legacy `notify` in `.codex/config.toml` is ignored. | **snake_case** stdin (`cwd`, `session_id`, `stop_hook_active`). Blocks via **exit `0`** + `{"decision":"block","reason":"..."}` (or exit `2` + stderr). | In-process TS return: `{ entries: [...event.entries, { type: "custom_message", customType: "artifact-gate", content, display: false }], continue: true }` when `gate.py --adapter pi-settle` exits non-zero (exit `2`). Guard loops via `continuedThisRun` reset on `agent_start`. |

### Critical Cross-CLI Pitfalls Built Into the Toolkit

1. **One gate engine, thin adapters**: Never share one raw hook JSON across Antigravity and Codex/Claude. `init` places all validation logic inside standalone `.agent-artifacts/bin/gate.py` and emits tool-specific adapters (`antigravity-stop`, `codex-stop`, `claude-stop`, `pi-settle`, `git-pre-commit`).
2. **Claude Code `CLAUDE.md` / `CLAUDE.local.md` shadowing trap**: Adding a personal `CLAUDE.local.md` silently disables `AGENTS.md` in Claude Code v2.1.277+ unless `CLAUDE.md` imports `@AGENTS.md` or `~/.claude/settings.json` sets `pluginConfigs["cc-plugin-agents-md@builtin"].options.instructionFiles` to `"claude-md-and-agents-md"`.
3. **Why `plansDirectory` alone cannot unify the four CLIs**: Only Claude Code supports it; Codex, Antigravity, and Pi do not. Unification must anchor on `<workspace>/.agent-artifacts/` plus `AGENTS.md` and deterministic gates.
4. **Pi `agent_before_settle` vs `agent_end`**: `agent_end` fires before retries, compaction, and queued follow-ups. Gating on `agent_before_settle` with a per-run continuation guard prevents premature triggers and infinite loops.
5. **Instruction budget ceiling**: Keep global rules around **1.5–3 KiB** and root workspace `AGENTS.md` under **8 KiB** so the combined chain stays well below Antigravity's 24,000 B/file limit and Codex's 32,768 B combined cap.

## Workspace Layout & Policies

```text
<workspace>/
  AGENTS.md                               # Optional compact contract block (< 1.5 KiB)
  .agent-artifacts/
    manifest.json                         # schemaVersion: 1, activeTaskId, canonicalDeliverables, modes
    handoffs.jsonl                        # Append-only (O_APPEND), O(N)-redacted single-line JSON records
    tasks/
      <task_id>/                          # Regex: ^[a-z0-9][a-z0-9._-]{0,63}$
        spec.md                           # Human-owned scope and acceptance constraints
        plan.md                           # Mutable task-scoped plan (edit in place)
        deliverables/                     # Task-scoped deliverable outputs
    evidence/
      <task_id>/
        <run_id>.json                     # Script-generated proof (producer + 15-field outputSha256)
    bin/
      gate.py                             # Standalone stdlib Python gate (zero external imports)
    claude-plans/                         # Optional Claude Code plansDirectory target
```

- **Evidence integrity (`outputSha256`)**: `verify` computes the SHA-256 hex digest of compact UTF-8 JSON (`sort_keys=True`, `separators=(",", ":")`) over the exact 15 canonical fields: `schemaVersion`, `runId`, `taskId`, `ts`, `producer`, `command`, `cwd`, `branch`, `headSha`, `dirtyFilesCount`, `exitCode`, `passed`, `durationMs`, `stdoutTail`, `stderrTail`, with `producer: "agent-artifacts/verify"`. Both `gate.py` and Backread recompute this hash and reject tampered or non-script evidence.
- **Git tracking modes (`--git-mode`)**:
  - `local-exclude` *(default)*: appends `.agent-artifacts/` to `.git/info/exclude` without dirtying `.gitignore`; `git-pre-commit` blocks accidental staging of `.agent-artifacts/`.
  - `tracked`: tracks `.agent-artifacts/` in Git and adds `.agent-artifacts/handoffs.jsonl merge=union` to `.gitattributes`.
  - `hybrid`: tracks `manifest.json`, `handoffs.jsonl`, and `tasks/*/spec.md`, while excluding `deliverables/`, `tasks/*/deliverables/`, `evidence/`, `bin/`, and `claude-plans/` via `.agent-artifacts/.gitignore`.
  - **Non-Git workspaces**: Git exclude/attributes/pre-commit steps are skipped cleanly; discovery anchors directly on `.agent-artifacts/manifest.json`.
- **Gate modes (`--gate-mode`)**: `cli+git` *(default, installs all 4 CLI adapters + chains `.git/hooks/pre-commit`)*, `cli-only` *(recommended for non-Git workspaces)*, or `git-only`.
- **Concurrency discipline**: isolate parallel code edits to **1 task = 1 Git worktree/branch**, partition mutable plans by `<task_id>`, and record handoffs exclusively via append-only `handoffs.jsonl`.

## Operator Runbook

Run commands from the `agent-lens` checkout using `./scripts/agent-artifacts` (or `python3 -m tools.agent_artifacts`).

### 1. Host & Workspace Audit (`doctor`, Read-Only)

Audit installed CLIs, global rule copy drift, stale Codex skill configs, Pi trust coverage, Claude shadowing risk, `AGENTS.md` byte budgets, and `.agent-artifacts/` hook health without modifying any file:

```sh
./scripts/agent-artifacts doctor
./scripts/agent-artifacts doctor --workspace ~/code/work/phi/PhiLog --json
```

### 2. Safe Global Rules & Skill Convergence (`sync-global`)

`sync-global` defaults to **dry-run** and performs zero writes until `--apply` is passed. With `--apply`, it creates a timestamped backup of every touched file (override location with `--backup-dir`) before converging global rules to `~/.agents/AGENTS.md` (refusing silent overwrites when existing files diverge rather than being identical or strict verbatim supersets), symlinking `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.gemini/GEMINI.md`, and `~/.pi/agent/AGENTS.md`, and installing [SKILL.md](../tools/agent_artifacts/skill/SKILL.md) (or `--skill-source`) into `~/.agents/skills/unified-artifacts/SKILL.md`.

```sh
# 1. Inspect the dry-run plan first (zero writes)
./scripts/agent-artifacts sync-global \
  --source ~/.agents/AGENTS.md \
  --prune-codex-stale-skills \
  --trust-pi-dir ~/code/work

# 2. Apply explicitly after reviewing the plan (creates backups first)
./scripts/agent-artifacts sync-global \
  --source ~/.agents/AGENTS.md \
  --prune-codex-stale-skills \
  --trust-pi-dir ~/code/work \
  --apply
```

### 3. Initialize Git and Non-Git Workspaces (`init`)

Every existing hook or settings file is backed up to `<file>.bak.<timestamp>` before merging. Passing `--update-agents-md` idempotently inserts a compact (< 1.5 KiB) `<!-- agent-artifacts:start --> ... <!-- agent-artifacts:end -->` contract block into `<workspace>/AGENTS.md` and checks Antigravity/Codex byte limits.

**Git workspace example** (for example, `~/code/work/phi/PhiLog`):

```sh
# Preview changes first
./scripts/agent-artifacts init ~/code/work/phi/PhiLog \
  --git-mode local-exclude \
  --gate-mode cli+git \
  --update-agents-md \
  --dry-run

# Apply initialization
./scripts/agent-artifacts init ~/code/work/phi/PhiLog \
  --git-mode local-exclude \
  --gate-mode cli+git \
  --update-agents-md
```

**Non-Git workspace example** (for example, `~/code/work/work-ops`):

```sh
# Preview changes first
./scripts/agent-artifacts init ~/code/work/work-ops \
  --gate-mode cli-only \
  --update-agents-md \
  --dry-run

# Apply initialization (skips Git exclude/pre-commit cleanly)
./scripts/agent-artifacts init ~/code/work/work-ops \
  --gate-mode cli-only \
  --update-agents-md
```

Declaring canonical deliverables per task (step 4) pins every agent to the same target file instead of spawning `.tmp/*-v2`/`-v3` forks across workspaces.

### 4. Daily Multi-Agent Handoff Workflow (`task` → `verify` → `handoff` → `gate`)

```sh
# Create and activate a task with canonical deliverable pointer(s)
./scripts/agent-artifacts task create sa8775-manual \
  --workspace ~/code/work/phi/PhiLog \
  --title "SA8775 developer manual unification" \
  --deliverable manual=platforms/sa8775/sa8775-developer-guide.html \
  --set-active

# List or switch active tasks
./scripts/agent-artifacts task list --workspace ~/code/work/phi/PhiLog
./scripts/agent-artifacts task activate sa8775-manual --workspace ~/code/work/phi/PhiLog

# Run a real check and generate tamper-evident evidence JSON
./scripts/agent-artifacts verify \
  --workspace ~/code/work/phi/PhiLog \
  --task sa8775-manual \
  --agent codex \
  -- python3 -m unittest

# Record an atomic handoff referencing the generated evidence file
./scripts/agent-artifacts handoff \
  --workspace ~/code/work/phi/PhiLog \
  --task sa8775-manual \
  --agent codex \
  --status ready_for_handoff \
  --summary "Updated canonical manual sections and verified checks." \
  --deliverable platforms/sa8775/sa8775-developer-guide.html \
  --evidence .agent-artifacts/evidence/sa8775-manual/<run_id>.json \
  --next-owner antigravity \
  --next-step "Verify rendered layout and publish export"

# Run the gate directly (or let CLI Stop / Git pre-commit hooks invoke it)
./scripts/agent-artifacts gate \
  --workspace ~/code/work/phi/PhiLog \
  --adapter cli \
  --require-evidence
```

Clean read-only turns pass silently. When substantive edits exist, `gate` checks handoff freshness, JSONL validity, secret hygiene, `evidenceRefs` (`producer`, `outputSha256`, `passed == true`), and warns on sibling version-sprawl directories (such as `.tmp/*-v2`/`-v3`).

### 5. Post-Init Manual Trust Steps

Two CLIs require explicit trust before workspace hooks/extensions execute:

- **Codex CLI (`0.180.0`)**: Open Codex in the initialized workspace, run `/hooks`, and approve `.codex/hooks.json`. Because Codex pins hooks by command hash, any future edit to the hook command disables it until you re-approve via `/hooks`.
- **Pi (`1.11.0`)**: Trust the workspace or its parent directory (for example, `~/code/work`) either interactively in Pi or via `./scripts/agent-artifacts sync-global --trust-pi-dir ~/code/work --apply` so `~/.pi/agent/trust.json` enables `.pi/extensions/artifact-gate.ts`.
- **Antigravity**: Confirm the workspace is not opened in Restricted Mode (which blocks workspace `.agents/hooks.json`).
- **Claude Code**: If the workspace also contains `CLAUDE.md` or `CLAUDE.local.md`, import `@AGENTS.md` in `CLAUDE.md` or set `pluginConfigs["cc-plugin-agents-md@builtin"].options.instructionFiles` to `"claude-md-and-agents-md"` in `~/.claude/settings.json`.

### 6. Backread Read-Only Correlation & Governance

Backread consumes `.agent-artifacts/` passively with `O_NOFOLLOW`, bounded reads, linear `O(N)` secret scrubbing (`scrub_sensitive_text`), and stat-signature `parse_cache` (never caching errors):

- **HTTP API (`lens_data/server.py` + `lens_data/workspace_artifacts.py`)**:
  - `GET /api/workspace-artifacts?workspace=<path>` returns the parsed manifest, task specs/plans/deliverables, `handoffs.jsonl` (including `diagnostics.malformedLines` without crashing), verified evidence integrity flags, and correlated 4-CLI sessions.
  - Enforces Backread's workspace path allowlist, blocks secret paths, rejects `POST` with `405`, and always sends `Cache-Control: no-store`.
- **Strict Layered Session Correlation**:
  - `linked`: explicit `sessionId` in `handoffs.jsonl` or `[task:<task_id>]` / `[goal:<m-xxxx>]` tag in session turns.
  - `observed`: session `files_read`/`files_modified` touched `.agent-artifacts/tasks/<task_id>/...`, `handoffs.jsonl`, or referenced evidence, or exact `(worktree, branch/headSha)` match inside the handoff window.
  - `candidate`: same Git `repoCommonDir` (or normalized non-Git workspace root) with overlapping timestamps—strictly quarantined from confirmed totals and status.
- **Goal Contract Side-Effects (`lens_data/goals/attribution.py`)**: recognizes `[task:<task_id>]` anchors and `.agent-artifacts/` file contacts, surfaces `gitBranch` (and `headSha`), and projects verified `.agent-artifacts/evidence/` records into `verification.scriptEvidence` with `provenance: "script_evidence"`. Tampered or unverified evidence is isolated into `verification.flaggedEvidence` (`provenance: "unverified_script_evidence"`, `passed: False`) and never counted as passed.
- **Matter Candidate Discovery (`lens_data/matter_ledger/discovery.py`)**: auto-surfaces active task `spec.md`, `plan.md`, `handoffs.jsonl`, and verified `evidence/*.json` (`kind: "doc"|"evidence"`, excluding tampered evidence) as read-only candidates without touching `ledger.db`.
- **Weekly Checkup Drift Lint (`lens_data/checkup/scanners.py`)**: `scan_workspace_artifact_contracts` audits `.agent-artifacts/` symlinks, missing/invalid manifests, malformed `handoffs.jsonl` lines, tampered `outputSha256` evidence, root `AGENTS.md` > 24,000 B or combined Codex chain > 32,768 B, and `CLAUDE.md`/`.claude/CLAUDE.md`/`CLAUDE.local.md` shadowing `AGENTS.md` without `@AGENTS.md`, while excluding `.agent-artifacts` from temporary-clutter flags.

## Troubleshooting

| Symptom | Likely Cause | Fix |
| --- | --- | --- |
| Antigravity Stop hook never blocks | Hook exited non-zero (e.g. exit `2`) or emitted snake_case/unknown JSON keys (Antigravity fails open) | Ensure `.agents/hooks.json` calls `python3 ../.agent-artifacts/bin/gate.py --adapter antigravity-stop` and workspace is not in Restricted Mode. |
| Codex Stop hook silently skipped | `.codex/hooks.json` command hash is untrusted or changed after editing | Run `/hooks` in Codex inside the workspace and approve the current hash. |
| Pi settle gate never runs | Workspace or parent dir is missing from `~/.pi/agent/trust.json`, or extension hooked `agent_end` | Add trust (`sync-global --trust-pi-dir <dir> --apply`) and verify `.pi/extensions/artifact-gate.ts` hooks `agent_before_settle`. |
| Claude Code ignores `AGENTS.md` | `CLAUDE.md` or `CLAUDE.local.md` exists in CWD or an ancestor | Remove stray `CLAUDE.local.md`, add `@AGENTS.md` to `CLAUDE.md`, or configure `instructionFiles: "claude-md-and-agents-md"`. |
| Evidence rejected by gate or Backread | File was edited manually or lacks `producer: "agent-artifacts/verify"` | Re-run `./scripts/agent-artifacts verify --task <id> -- <cmd...>` and reference the new evidence path in `handoff`. |
| `git-pre-commit` blocks `.agent-artifacts/` | Workspace is in `local-exclude` mode and `.agent-artifacts/` files were force-staged | Unstage `.agent-artifacts/` (`git reset HEAD .agent-artifacts`) or switch `--git-mode` explicitly if tracking is intended. |
