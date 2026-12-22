# Agent Lens

> **English** | [简体中文](./README.zh-CN.md)

[![CI Gate](https://img.shields.io/badge/Gate-merge__gate.sh-2A5D44)](#5-verification--release-gate)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B%20stdlib-4A4E54)](https://www.python.org/)
[![React 19](https://img.shields.io/badge/Frontend-React%2019%20%2B%20Vite-4A4E54)](https://react.dev/)

A local-first engineering workbench for orchestrating isolated Git worktree tasks, debugging AI coding sessions, and managing workspace skills, rules, hooks, and MCP configurations — with zero third-party Python dependencies and a reactive `EN | 中文` interface.

### Why Agent Lens

- **Isolated Git worktrees & fail-closed gates**: Run AI coding agents inside atomic single-repo `bounty/<id>` worktrees protected by immutable manifest paths, streaming disk logs, activity-heartbeat timeouts, and deterministic linear merge or revert.
- **Dual-engine execution with cache-preserving recovery**: Launch runs directly in Antigravity Desktop's sidebar (`Desktop Native`, replying in the same conversation via `Copy Fix Follow-up` to preserve 100% memory & KV cache) or run unattended multi-attempt sessions from standalone terminals (`Headless CLI`, resuming via `Copy CLI Resume` / `agy --resume` with optional `Cold Handoff to Desktop`).
- **Read-only session debugging & safe config management**: Inspect 4-category run diagnostics, interactive Activity Timelines, Subagent Graphs, and Loaded Config strictly read-only, while maintaining Skills, Rules, Hooks, and Config Cleanup with timestamped backups and localhost CSRF checks.

### Matters and conversations

Open **Sessions** and choose the refresh icon, or run `./scripts/lens sync-sessions`. Use `--dry-run` for an inventory. Agent Lens reads Codex (including archived and compressed files), Claude, Pi, Antigravity desktop and CLI, CodeM, and T3 Code. Dated summaries saved by Trae CN are grouped by conversation and labeled separately. They do not contain the original exchange. Compressed Codex logs require `zstd`. The private conversation archive lives in `$XDG_DATA_HOME/agent-lens/conversations.db`, defaulting to `~/.local/share/agent-lens`. It stores redacted conversation text, with previous versions of changed records backed up locally. Native transcripts remain untouched. The archive is separate from the cloud brief.

Search questions and responses, then use **Link to matter** on the relevant turn. Choose an existing matter, start a new one, or save a note to the inbox. **Automated** separates background conversations. **Run details** opens the existing diagnostics view.

In **Matters**, check the next step and its reason before opening the evidence. Use **Chats → Add web chat** to record a conclusion, optional URL and date. This saves a local note without fetching the page. For reviewed bilingual updates, use `./scripts/lens write-card --dry-run` and the [matter-sync contract](.agents/skills/matter-sync/SKILL.md). An edit to one field invalidates only its previous translation. Original notes remain accessible in the timeline.

---

## 1. Quick Start

```bash
# 1. Install frontend dependencies once (requires Python 3.9+ and Node.js 18+)
npm --prefix web install

# 2. Verify local prerequisites (Git, manifest, Desktop Native bridge, coding CLI, Node, SQLite WAL ledger)
./scripts/lens doctor

# 3. Start development mode (127.0.0.1:4318 backend + 127.0.0.1:5173 Vite dev server)
# Tip: Run inside Antigravity Desktop's terminal to enable live Desktop Native sidebar runs
./scripts/dev.sh

# Or start single-port production mode (builds web/dist and serves at http://127.0.0.1:4318)
./scripts/dev.sh --prod
```

### Onboarding Any Local Git Repository

Point Agent Lens at any local Git repository by adding a minimal `.harness/manifest.json` at its root:

1. **Create `.harness/manifest.json`** in `/path/to/your-repo`:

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

> `protected_paths` defines a monotonic tamper floor locked against agent edits during task runs; `merge_gate_cmd` is the single command that must exit `0` before a task reaches `Ready`.

2. **Run preflight diagnostics**:

```bash
./scripts/lens doctor --repo /path/to/your-repo
```

3. **Launch against your repository** (or switch repositories directly from the multi-repo selector in **Tasks**):

```bash
./scripts/dev.sh --repo /path/to/your-repo
# Single-port production mode:
./scripts/dev.sh --prod --repo /path/to/your-repo
```

For full walkthroughs and workflow details, see **[Quick Start](human/quickstart.md)** (or [快速上手指南](human/zh/quickstart.md)).

---

## 2. Core Workbench Capabilities

### Tasks (`/`) — Multi-Repo Task Pool & Dual-Engine Runner

- **Multi-Repo Pool with Atomic Isolation**: Browse tasks across all discovered local Git repositories (`All Repos`) or filter to one project. Every task executes atomically inside its own isolated Git worktree (`bounty/<id>`) bound to a single repository.
- **Batch `Import Plan` & Second-0 Pre-flight**: Paste or drop a multi-task Markdown Bounty Bundle or `plan.json` authored by any upstream agent (using the bundled [`bounty-author`](.agents/skills/bounty-author/SKILL.md) skill). Before launching, Agent Lens cross-checks every task's `repo`, `touch_scope`, and `sensitive_paths` against each repository's `.harness/manifest.json` — flagging protected-path hits to defer as `Paused` (preventing mid-run overnight stalls), allowing one-click pre-authorization of sensitive paths, and detecting same-repo hot-file overlaps with automatic `depends_on` serialization.
- **Simple `New Task` Modal**: Leads with **Target Repo**, **Objective**, and **Guardrails** (with starter templates when empty), keeping **Mode** (`Deliver` / `Explore`), **Execution Engine**, **Execution Policy**, **Max Attempts**, timeouts, isolation mode, and upstream dependencies in collapsed **Advanced Options**.
- **Dual-Engine Execution (`desktop_native` & `headless_cli`)**: Select `Auto`, `Desktop Native`, or `Headless CLI` per task or via `./scripts/lens run --backend ...`:
  - **`Desktop Native`**: Inside Antigravity Desktop's terminal (`ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`), launches runs via loopback `ConversationService` (`AGENT_LENS_DESKTOP_MODEL=pro`) directly in the Desktop sidebar. Runs the outer gate when the turn completes (`RUN_STATE_IDLE`) and offers **`Copy Fix Follow-up`** on `Blocked` to continue in the same conversation with 100% memory & KV cache intact.
  - **`Headless CLI`**: Runs unattended multi-attempt sessions (`Attempt 1..N`) in standalone terminals. On `Blocked`, prioritizes **`Copy CLI Resume`** (`agy --resume <session_id>`) to keep CLI KV cache, with **`Cold Handoff to Desktop`** (`.gate_artifacts/HANDOFF.md`) as an optional IDE handoff before re-checking via **`Verify Gate`** (`./scripts/lens verify`).
- **Streaming Disk Logs & Activity-Heartbeat Timeouts**: Runner output, transcript milestones, and gate logs stream unbuffered (`PYTHONUNBUFFERED=1`) to `<worktree>/.gate_artifacts/logs/`. Tasks enforce a configurable **15-minute idle silence timeout** (`idle_timeout_sec`) and **2-hour hard ceiling** (`max_timeout_sec`); any log output, worktree edit, transcript update, or active child CPU resets the idle timer, while non-retryable fatal errors fail fast to `Blocked`.
- **Closed-by-Default Detail Drawer**: Primary task cards remain compact and monochrome. Clicking a task opens four structured tabs:
  - **`Overview`**: Gate status summary, per-stage checklist, inline failure diagnostics, **`Open in Sessions`** link, and collapsed raw `GateReport` JSON.
  - **`Diff`**: File-grouped syntax-highlighted unified diff (including untracked files while running or blocked), inline line annotations, and quiet on-demand **`Visual Diff`** (desktop `1440×900` & mobile `390×844`, collapsed when `0.00%` or non-UI).
  - **`Logs`**: Per-attempt streaming log viewer with stream filters (`All` / `Stdout` / `Stderr` / `Gate` / `Errors`), search, and auto-follow.
  - **`Timeline`**: Attempt-by-attempt execution transcript showing resume strategy, milestones, duration, exit classification, and gate verdicts.

### Matters (`/matters`)

Read the next step, the reason it matters now and the completion condition. Review suggestions separately from work that needs attention. Open a conversation at the supporting turn or add a web note without sharing its contents.

### Sessions (`/sessions`)

Search the local archive by question or answer. Open a turn and link it to one or more matters. Select **Run details** for these diagnostics.

- **Master-Detail Recent Runs & 4-Category Diagnostics**: Inspects local Antigravity transcripts strictly read-only with true per-run outcomes (`Passed`, `Timed out`, `Failed`, `Completed`) and 4-category signal classification: **Error**, **Timeout / Slow**, **Permission / Rule**, and **Benign / Recovered**.
- **Interactive Activity Timeline**: Click any slice in the 64-slice **Activity Timeline** to inspect the recorded command text and concise stderr excerpt, expand parallel subagent lanes, or click **`Create Fix Task`** to prefill `New Task` with the failing context and repository.
- **Deep-Dive Views & Workspace Map**: Switch between **Subagent Graph** (explicit `+` / `-` / `Fit` zoom controls), **Changed Files** (with direct `View Diff` jump), **Loaded Config** (`RULE`, `SKILL`, `HOOK`, `MCP`), and the secondary **Workspace Map** topology view.

### Manage (`/manage`) — Calm Settings & Config Center

- **Skills, Rules & Hooks**: Install and project **Skills** through isolated `skill-store/` (with portable bundles and explicit overwrite previews), edit global `GEMINI.md` and workspace `AGENTS.md` **Rules** with automatic timestamped backups, and inspect read-only **Hooks** with full untruncated commands, matchers, and trigger events.
- **On-Demand Config Cleanup**: Flags broken MCP servers and shadowed skills calmly, displays stale allowlist grant paths inline with line-targeted file previews, and supports single-item fixes or batch **`Remove All Stale Grants`** guarded by a confirmation checklist, single timestamped backup, and localhost CSRF checks.

### Guide (`/guide`) — Built-In Interactive Reference

- Built-in interactive bilingual (`EN | 中文`) quickstart covering workflows, 4-category run diagnostics, config management, advanced options, and keyboard shortcuts.

---

## 3. Architecture Overview

Agent Lens separates **strictly read-only observation** from a **single task execution control plane**:

| Surface / Module | Role | Key Guarantees |
| --- | --- | --- |
| **Tasks (`/`)** | Full-viewport (`100dvh`) monochrome multi-repo task workbench | Compact cards with live monochrome heartbeats, simple `New Task` modal + collapsed Advanced Options, inline pause/steer/merge/discard/revert controls, and closed-by-default detail drawer |
| **Matters (`/matters`)** | Goals, next steps and evidence | `lens_data/matter_ledger/` validates edits and preserves earlier events and references |
| **Sessions (`/sessions`)** | Conversation search and diagnostics | `lens_data/session_archive.py` imports redacted messages into a separate local database. Native sources remain read-only |
| **Manage (`/manage`)** | Controlled Skills, Rules, Hooks & Config Cleanup center | Projects skills via `skill-store/`, edits rules with timestamped backups, inspects read-only hooks, and runs Config Cleanup (`/api/health/fix`) with localhost CSRF validation |
| **Guide (`/guide`)** | Interactive bilingual user guide | Concise in-app reference for workflows, diagnostics, config safety, and shortcuts |
| **Task Control Plane (`lens_data/bounty/`)** | SQLite WAL ledger (`${AGENT_LENS_HOME}/ledger.db`) & isolated Git worktree engine | Serializes transitions under `repo_transition_lock`, reaps only the isolated child process group (`active_pgid`) on purge, enforces `.harness/manifest.json` monotonic tamper protection, and isolates `mock_fixtures.py` behind `--mock-only` |

The UI defaults to concise English with reactive **`EN | 中文`** switching (preserving open modals, form state, and active tabs) across desktop (`1440×900`, zero outer page scroll) and mobile (`390×844`, zero horizontal overflow).

---

## 4. CLI & Operations (`./scripts/lens`)

Every workbench action maps directly to `./scripts/lens` (`python3 -m lens_data.bounty`):

```bash
./scripts/lens doctor [--repo /path/to/your-repo]
./scripts/lens preflight <plan.md|plan.json|INDEX.md|.bounties/|-> [--repo /path/to/your-repo] [--json]
./scripts/lens import <plan.md|plan.json|INDEX.md|.bounties/|-> [--defer-protected] [--auto-chain] [--paused-only] [--dry-run] [--json]
./scripts/lens serve [--repo /path/to/your-repo --host 127.0.0.1 --port 4318 --mock-only]
./scripts/lens run --bounty <path/to/task.md> [--backend auto|desktop_native|headless_cli] [--repo /path/to/your-repo]
./scripts/lens open --id <bounty_id> [--app Antigravity]
./scripts/lens verify --id <bounty_id>
./scripts/lens merge --id <bounty_id>
./scripts/lens purge --id <bounty_id>
./scripts/lens revert --id <bounty_id>
./scripts/lens impossible --id <bounty_id>
./scripts/lens metrics
./scripts/lens inspect --id <bounty_id>
./scripts/lens release:host
```

---

## 5. Verification & Release Gate

`./.harness/merge_gate.sh` is the single required validation gate for this repository:

```bash
./.harness/merge_gate.sh
```

It runs fail-closed checks across anti-tamper protected paths, repository hygiene (zero caches, DBs, runtime `.bounties/` specs, PII, or personal host paths), `ast-grep` policy rules, non-vacuous TypeScript (`tsconfig.app.json` + `tsconfig.node.json`) + Vite bundle checks, the Python `tests/` suite (`0` skipped), and Playwright dual-viewport (`1440×900` & `390×844`) bilingual (`en` & `zh-CN`) UI smoke verification — emitting canonical camelCase `GateReport` JSON to `.gate_artifacts/last_gate_report.json`.

---

## 6. Documentation Map

- **Human Guides**: [Quick Start](human/quickstart.md) · [Configuration & Env Vars](human/config-guide.md) · [Architecture](human/architecture.md) · [Health & Diagnostics](human/health-guide.md) · [FAQ](human/faq.md)
- **简体中文文档**: [快速上手](human/zh/quickstart.md) · [配置与环境变量](human/zh/config-guide.md) · [架构与读写边界](human/zh/architecture.md) · [健康诊断手册](human/zh/health-guide.md) · [常见问题](human/zh/faq.md)
- **Agent Contract**: [`AGENTS.md`](AGENTS.md)
