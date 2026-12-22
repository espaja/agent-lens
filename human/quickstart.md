# Quick Start

> **English** | [简体中文](./zh/quickstart.md)

Get Agent Lens running locally, onboard any local Git repository, run and verify isolated coding tasks across multiple repositories (`Desktop Native` or `Headless CLI`), inspect 4-category run diagnostics in **Sessions**, manage Skills, Rules, Hooks, and Config Cleanup in **Manage**, and switch seamlessly between English and Simplified Chinese (`EN | 中文`).

## 1. Prerequisites & Launch

- **Requirements**: `Python 3.9+` and `Node.js 18+` (zero third-party Python packages; pure standard library backend).
- **First-time frontend setup**:

```bash
npm --prefix web install
```

- **Run preflight checks** (`./scripts/lens doctor` verifies Git status, `.harness/manifest.json`, `desktop_native` bridge availability, coding CLI availability such as `agy` / `claude` / `codex` / `gemini`, `node` / `npm` / `ast-grep`, and `${AGENT_LENS_HOME}/ledger.db` WAL health):

```bash
./scripts/lens doctor
```

- **Start the workbench**:

```bash
# Development mode: loopback API (127.0.0.1:4318) + Vite HMR (127.0.0.1:5173)
# Tip: Run inside Antigravity Desktop's terminal to unlock live Desktop Native sidebar runs
./scripts/dev.sh

# Single-port production mode: builds web/dist if needed and serves at http://127.0.0.1:4318
./scripts/dev.sh --prod
```

> Press `Ctrl+C` or close your terminal to stop both processes cleanly with zero lingering background daemons. Running `./scripts/dev.sh` inside Antigravity Desktop's integrated terminal automatically exposes `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`, and `ANTIGRAVITY_PROJECT_ID` so `Auto` engine mode uses **Desktop Native**; standalone terminals (`iTerm` / `Terminal.app`) automatically use **Headless CLI**. If the default port is busy, `./scripts/dev.sh` selects an open loopback port (see [Configuration & Environment Variables](./config-guide.md)).

---

## 2. Onboarding Any Local Git Repository

Agent Lens can orchestrate tasks for any discovered local Git repository without installing dependencies inside it:

1. **Add a minimal `.harness/manifest.json`** at the root of `/path/to/your-repo`:

```json
{
  "protected_paths": [
    ".harness/manifest.json",
    "tests/"
  ],
  "merge_gate_cmd": "npm test",
  "fast_gate_cmd": "npm run lint",
  "spike_smoke_cmd": "npm run build"
}
```

- `protected_paths`: Monotonic read-only paths locked against edits during task runs (the outer gate fails closed with exit `10` if any protected path is modified).
- `merge_gate_cmd`: Required verification command for `Deliver` tasks (must exit `0` to reach `Ready`).
- `fast_gate_cmd` / `spike_smoke_cmd`: Optional lighter checks for fast hooks and `Explore` tasks.

2. **Verify readiness with `doctor`**:

```bash
./scripts/lens doctor --repo /path/to/your-repo
```

3. **Launch against your repository** (or switch repositories directly from the multi-repo selector in **Tasks**):

```bash
./scripts/dev.sh --repo /path/to/your-repo
# Or single-port production mode:
./scripts/dev.sh --prod --repo /path/to/your-repo
```

---

## 3. Agent Lens Workbench Views

Agent Lens renders a full-viewport (`100dvh`) bilingual workbench (`1440x900` desktop with zero outer page scroll; `390x844` mobile stacked with zero horizontal overflow). Toggle **EN | 中文** in the top bar at any time without losing open modals, unsaved form text, or active tabs (you can also deep-link via `?lang=zh-CN`). Top-bar metrics (**Revert Rate**, **Decision Time**, **Discard Rate**) each provide a 1-line explanation on hover or focus.

### Route `/` — `Tasks`

- **Multi-Repo Task Pool**: View tasks across all discovered local Git repositories (`All Repos`) or filter to a single project. Every task still executes atomically inside its own isolated Git worktree (`worktrees/<taskId>` on branch `bounty/<taskId>`) bound to one repository.
- **Batch `Import Plan` & Second-0 Pre-flight**: Paste or drop a Markdown Bounty Bundle or `plan.json` authored by any upstream agent (using `.agents/skills/bounty-author/SKILL.md`). Before launching, Agent Lens cross-checks `repo`, `touch_scope`, and `sensitive_paths` against each repository's `.harness/manifest.json` — defaulting protected-path tasks to `Paused` (so unattended runs never stall midway), allowing one-click pre-authorization of sensitive paths, and optionally chaining overlapping same-repo tasks via `depends_on`.
- **Compact Monochrome Task Cards**: Displays active and historical tasks stored in `${AGENT_LENS_HOME}/ledger.db` (default `~/.agent-lens/ledger.db`) by lifecycle state (`Pending`, `Running`, `Paused`, `Ready`, `Triage`, `Blocked`, `Merged`, `Discarded`, `Reverted`) with 1-based attempt progress (`Attempt 1/3`) and subtle repo attribution.
- **`New Task` Modal (Simple Front + Collapsed Advanced Options)**:
  - **Front-and-center**: Pick **Target Repo**, enter the concrete **Objective** (with one-click starter templates when empty), and add optional one-per-line **Guardrails / Hard Invariants**.
  - **Advanced Options** (collapsed by default with sensible defaults and 1-line hints): **Mode** (`Deliver` vs. `Explore`), **Execution Engine** (`Auto`, `Desktop Native`, `Headless CLI`), **Execution Policy** (`Turbo` unattended inside worktree, `Auto` gating unfamiliar shell commands, or `Review` asking before shell mutations), **Max Attempts** (`1-10`), **Idle Timeout** (`5m` / `15m` default / `30m` / `60m`), **Hard Ceiling** (`120m` default), **Isolation Mode** (`Best-effort worktree` or `OS-enforced sandbox`), **Depends on** upstream task dependencies, custom verify command, and extra protected paths.
- **Bounded Lifecycle & Interactive Steering**:
  - **`Pause` / `Steer & Resume`**: Pause a running task or inject steering instructions into a paused/blocked task while keeping its existing isolated worktree and warm session context.
  - **`Merge`**: Runs preflight checks and merges verified changes linearly into the target base branch under `repo_transition_lock`.
  - **`Discard`**: Reaps only the isolated child process group (`active_pgid`) without harming the host control plane, cleans up the isolated worktree/branch, and marks the task `Discarded`.
  - **`Revert`**: Cleanly reverts a previously merged commit (`Merged` -> `Reverted`).
  - **`Archive Failed`**: Archives a `Blocked` task to `IMPOSSIBLE.md` and cleans up its isolated worktree.
- **Task Detail Drawer (`Overview` | `Diff` | `Logs` | `Timeline`)**: Closed by default to keep the board uncluttered; opens on click with live refresh while `Running`:
  - **`Overview`**: Gate status summary, per-stage checklist (`Passed` / `Failed` / `Skipped`), distinct `Verify #N` tagging for manual verifications, inline failure diagnostics, **`Open in Sessions`** direct deep-link, and collapsed `Raw GateReport JSON`.
  - **`Diff`**: File-grouped syntax-highlighted unified diff (including untracked files while running/blocked) with inline line annotations (`Send Targeted Fix`) plus on-demand **Visual Diff** (desktop `1440x900` & mobile `390x844` before/after comparison, collapsed quietly when `0.00%` or no UI files changed).
  - **`Logs`**: 1-based attempt selector, stream filter (`All`, `Stdout`, `Stderr`, `Gate`, `Errors`), search, auto-follow, and collapsible stack traces.
  - **`Timeline`**: Deduplicated attempt-by-attempt execution timeline with single-source duration, strategy, milestones, and gate verdicts.
- **Cache-Preserving Recovery (`Desktop Native` vs. `Headless CLI`)**:
  - **`Desktop Native`**: Stops on Attempt 1 if the gate blocks — click **`Copy Fix Follow-up`** and paste into the same Desktop conversation (**100% memory & KV cache preserved**), then click **`Verify Gate`**.
  - **`Headless CLI`**: Auto-retries up to `Max Attempts`; on `Blocked`, click **`Copy CLI Resume`** (`agy --resume <session_id>`) to keep CLI KV cache, or **`Cold Handoff to Desktop`** (`HANDOFF.md`) if switching to the Desktop IDE, then click **`Verify Gate`**.

### Route `/sessions` — `Sessions`

- **Recent Runs Master-Detail (Default View)**: Lists recent runs sorted by recency (empty `0 runs` repos collapsed by default behind a toggle) with true per-run outcomes (`Passed`, `Timed out`, `Failed`, `Completed`) separated from parent task status (`Merged` shown only as a secondary badge).
- **4-Category Run Diagnostics**: Distinguishes **Error** (red), **Timeout / Slow** (amber-orange), **Permission / Rule** (yellow), and **Benign / Recovered** (neutral slate — harmless `grep` exit-1 probes or later-fixed errors never paint a session red).
- **Interactive 64-Slice Activity Timeline**: Hover any bar for a 1-line summary, click to inspect the recorded command text and concise stderr excerpt (or an honest notice when logs omitted the command), expand parallel subagent lanes, or click **`Create Fix Task`** to open `New Task` prefilled with the failing context and repo.
- **Deep-Dive Tabs (`Subagents` | `Changed Files` | `Loaded Config`)**:
  - **`Subagents`**: Scalable **Subagent Graph** with explicit `+` / `-` / `Fit` zoom controls (no scroll-wheel hijacking).
  - **`Changed Files`**: Honest attribution distinguishing task worktree diffs vs. current-session and subagent edits, plus a **`View Diff`** deep-link straight to that task's diff drawer.
  - **`Loaded Config`**: Active, anomalous, and unused `RULE`, `SKILL`, `HOOK`, and `MCP` entries.
- **Secondary `Workspace Map` View**: Switch to the spatial workspace topology on demand to inspect global vs. workspace inheritance.

### Route `/manage` — `Manage`

Organized like a calm settings surface with primary tabs **`Skills` | `Rules` | `Hooks`** and an on-demand **`Config Cleanup`** utility row:

- **`Skills`**: Install skills from GitHub links, `owner/repo`, direct `.md`/`.zip` URLs, local paths, or browser drag-and-drop into isolated `skill-store/`, mount scopes safely, and export/import portable `agent-lens-bundle.json` bundles. Before `Overwrite & Sync`, Agent Lens lists the exact workspaces with local edits and clearly states the overwrite direction (`Canonical Store -> Workspace Copies`) with automatic backups.
- **`Rules`**: Inspect and edit global `GEMINI.md` and workspace `AGENTS.md` files with `Cmd/Ctrl+S` save and automatic timestamped backups.
- **`Hooks` (Read-Only)**: Inspect every configured global and workspace hook trigger event, matcher, source file, and full untruncated command with one-click **`Copy Command`**.
- **`Config Cleanup`**: Secondary utility row showing neutral count pills (amber indicator only for high-severity broken MCP servers or shadowed skills). Displays each stale allowlist grant path inline, jumps file previews straight to the offending line number, and supports both single-item safe fixes and batch **`Remove All Stale Grants`** with an explicit confirmation checklist and a single timestamped backup.

### Route `/guide` — `Guide`

- Built-in `< 2-minute` interactive bilingual user guide covering Quick Start, 4-Color Run Diagnostics, Managing Agent Config, and Advanced Options & Keyboard Shortcuts.

---

## 4. Local CLI Reference (`./scripts/lens`)

Every task operation is also available via `./scripts/lens` (forwarding to `python3 -m lens_data.bounty`):

```bash
# Check Git, manifest, Desktop Native bridge, coding CLI, Node/ast-grep, and SQLite WAL readiness
./scripts/lens doctor [--repo /path/to/your-repo]

# Run second-0 preflight or batch-import a Markdown bundle, plan.json, INDEX.md, or .bounties/ directory
./scripts/lens preflight path/to/plan.md [--repo /path/to/your-repo] [--json]
./scripts/lens import path/to/plan.md --defer-protected --auto-chain [--dry-run] [--json]

# Start local server (pass --mock-only to enable isolated mock fixtures)
./scripts/lens serve --repo /path/to/your-repo --host 127.0.0.1 --port 4318

# Execute a task Markdown spec in an isolated git worktree (auto, desktop_native, or headless_cli)
./scripts/lens run --bounty .bounties/fix-parser.bounty.md [--backend auto|desktop_native|headless_cli] [--repo /path/to/your-repo]

# Refresh .gate_artifacts/HANDOFF.md, open the worktree in Desktop Antigravity, and print resume commands
./scripts/lens open --id bty-20261201-001 [--app Antigravity]

# Re-run the outer verification gate after manual edits in the worktree
./scripts/lens verify --id bty-20261201-001

# Merge, discard (purge), revert, or archive a task by ID
./scripts/lens merge --id bty-20261201-001
./scripts/lens purge --id bty-20261201-001
./scripts/lens revert --id bty-20261201-001
./scripts/lens impossible --id bty-20261201-002

# Inspect live metrics or a specific task's ledger row, logs, handoff, & diff
./scripts/lens metrics
./scripts/lens inspect --id bty-20261201-001

# Stage a clean host release bundle (excluding mock fixtures & test artifacts)
./scripts/lens release:host
```

---

## 5. Required Verification Gate

Before committing or merging changes in Agent Lens, run the single canonical gate:

```bash
./.harness/merge_gate.sh
```
