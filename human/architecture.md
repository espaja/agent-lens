# Architecture & Read/Write Boundaries

> **English** | [简体中文](./zh/architecture.md)

This document explains how Agent Lens separates strictly read-only local observability from its single SQLite WAL task execution plane and controlled configuration writes.

## 1. Read/Write Boundaries & Control Plane Separation

Agent Lens cleanly separates two planes:

- **Strictly read-only observation**: Scanning config directories, reading Antigravity's session index (`conversation_summaries.db` opened in read-only immutable mode), and streaming `brain/` transcripts never modify session data. `session_store.py` resolves linked git worktrees (via `.git` `gitdir:` pointers), historical Antigravity worktree paths, and Desktop Native task tags/titles (`bounty:<id>` / `[<id>]`) back to their parent repository and task card so sessions stay attributed to the right workspace and `/sessions?bounty=<id>` deep-link.
- **Single task execution plane (`lens_data/bounty/`)**: All isolated task runs, worktrees (`worktrees/<taskId>` on branch `bounty/<taskId>`), linear merges, discards (`purge`), pause/steer/resume cycles, and reverts are orchestrated through `${AGENT_LENS_HOME}/ledger.db` (SQLite WAL mode, defaulting to `~/.agent-lens/ledger.db`) under `repo_transition_lock`. Multi-repo task listing aggregates discovered local Git repos (`?repo=all` or `?repo=<abs_path>`), while every task still executes atomically against exactly one validated Git repository.
- **Controlled configuration writes**: Skill projections, rule edits, single health fixes (`/api/health/fix`), and batch stale-grant cleanup (`/api/health/fix-batch`) execute only upon explicit user confirmation via `127.0.0.1` loopback HTTP requests with CSRF validation and automatic timestamped backups before mutating `~/.gemini/` or workspace `.agents/`.

```mermaid
flowchart LR
    subgraph ReadOnly["Read-Only Observation Sources (Never Modified)"]
        DB["conversation_summaries.db (read-only)"]
        BRAIN["brain/ transcripts and artifacts"]
        NATIVE["Official config, hook, and skill paths"]
    end

    subgraph Server["Local Server 127.0.0.1:4318"]
        SCAN["config_scanner / session_store / audit"]
        MGR["skill_manager (loopback CSRF + auto-backup)"]
        BOUNTY["lens_data/bounty/ (ledger.db WAL + worktrees)"]
    end

    subgraph WriteTargets["Controlled Targets (Explicit Consent)"]
        STORE["Isolated skill store skill-store/"]
        CONFIG["~/.gemini/config/ and workspace .agents/"]
        WT["Isolated task worktrees & target baseBranch"]
        BACKUP["Timestamped backup directory"]
    end

    DB --> SCAN
    BRAIN --> SCAN
    NATIVE --> SCAN
    SCAN --> UI["Agent Lens Web Workbench (EN / zh-CN)"]
    UI -- "Explicit user confirmation" --> MGR
    UI -- "Task run / pause / steer / merge / discard / revert" --> BOUNTY
    MGR --> BACKUP
    MGR --> STORE
    MGR --> CONFIG
    BOUNTY --> WT
```

### Security Boundaries at a Glance

- **Loopback only**: The server binds to `127.0.0.1:4318` by default and rejects write requests from non-local origins.
- **Validated target repo allowlist**: Multi-repo task creation and listing strictly validate every `repoPath` against discovered local Git repositories (containing `.git`) and reject arbitrary paths with HTTP `403` (`repo_not_allowed`).
- **Sanctioned Desktop Native bridge (zero port probing)**: `desktop_runner.py` connects only to the documented loopback `ANTIGRAVITY_LS_ADDRESS` (`127.0.0.1` / `localhost` / `[::1]`) using `ANTIGRAVITY_CSRF_TOKEN` (never logged, stored, or echoed in reports) and optional `ANTIGRAVITY_PROJECT_ID`, bypassing proxy env vars on loopback and never probing ports or bypassing auth.
- **Sensitive preview blocking**: The file preview endpoint (`GET /api/preview?path=...&lines=...&startLine=...`) allows only approved config and workspace roots, automatically blocking `.env*`, SSH private keys, `*secret*`, `*credential*`, `token.json`, and `.ssh` / `.aws` / `.gnupg` / `.kube` directories.
- **Mock isolation**: Test fixtures in `lens_data/bounty/mock_fixtures.py` are excluded from `scripts/release_host.sh` bundles and unreachable unless the server is booted explicitly with `--mock-only`.
- **Zero source-repo pollution**: External skill source repositories are never bulk-scanned as "installed skills", preventing unauthorized skills from silently entering agent context.

---

## 2. Three-Tier Skill Projection Architecture

External skills installed through Agent Lens live in an isolated store at `~/.local/share/agent-lens/skill-store/<slug>/` (customizable via `paths.storeDir`) and are never dropped directly into `~/.agents/` or `~/.gemini/`. Only after you select target scopes and save does Agent Lens project each skill according to each agent's verified loading rules:

```mermaid
flowchart TD
    STORE["Isolated Skill Store (~/.local/share/agent-lens/skill-store/<slug>/)"]

    STORE -- "Antigravity Global" --> AG_GLOBAL["~/.gemini/config/skills.json\nAbsolute parent path + include_only allowlist"]
    STORE -- "Antigravity Workspace / Subdir" --> AG_WS["{workspace}/.agents/skills/<slug>/\nManaged real copy + .agent-lens-managed.json"]
    STORE -- "Claude Code" --> CLAUDE["~/.claude/skills/<slug>\nor {workspace}/.claude/skills/<slug> (symlink)"]
    STORE -- "Codex" --> CODEX["~/.codex/skills/<slug> (symlink)\nWorkspace reuses .agents/skills/<slug>"]
```

**Why do these scopes use different projection mechanisms?**

1. **Antigravity Global uses the `skills.json` manifest**: Antigravity's directory scanner skips directory symlinks and does not expand `~` in manifest paths. Global mounts therefore write an absolute parent directory paired with `include_only: ["<slug>"]`, loading only the selected skills without pulling in the entire isolated store.
2. **Antigravity Workspaces use managed real copies**: Antigravity rejects workspace manifests pointing outside the workspace root and ignores out-of-root directory symlinks. Agent Lens therefore writes a real copy inside `{workspace}/.agents/skills/<slug>/` (or a subdirectory) tagged with `.agent-lens-managed.json` (recording source path and content hash). During one-click upgrades, managed copies sync automatically; if a copy was manually edited in place, Agent Lens lists the exact modified workspaces, states the sync direction (`Canonical Store -> Workspace Copies`), and backs up local edits before requiring confirmation.
3. **Claude Code & Codex use symlinks**: Both natively resolve symlinked skill directories, so direct symlinks keep them in sync with the isolated store without duplicating files.

---

## 3. Session Telemetry Distillation, 4-Category Diagnostics & Rule Inheritance

At runtime in Antigravity, rules compose as **Global Foundation + Active Workspace** (`~/.gemini/GEMINI.md` + `{workspace}/AGENTS.md` + on-demand skills/hooks/plugins/MCP). Agent Lens distills real transcript and config data on the fly (`mtime`-cached in memory, pure English/ASCII backend payloads localized reactively on the frontend) inside `/sessions`:

1. **Three-Way Session Stream Partitioning (`session_store.py`)**:
   - **`human`**: Real human IDE and CLI sessions shown by default in **Recent Runs** and counted toward workspace totals.
   - **`bounty_exec`**: Isolated task worktree execution sessions folded out of the default human list, yet directly inspectable via **`Open in Sessions`** deep-links (`/sessions?bounty=<id>&session=<sid>`). Each linked run preserves its own per-attempt outcome (`passed`, `timed_out`, `blocked`) instead of being overwritten by the parent task's `MERGED` status.
   - **`probe`**: Automated probe sessions, hidden by default (`?includeSystem=1` restores all system records).
2. **4-Category Run Diagnostic Classifier (`session_store.py`)**:
   - Classifies command/tool/gate events into **`error`** (unresolved non-zero failures), **`timeout`** (idle/ceiling timeouts or slow steps), **`permission`** (sandbox, allowlist, or hook denials), and **`benign`** (harmless exit-1 probes such as `grep` misses or earlier errors subsequently resolved by passing runs). Benign/recovered events never mark a session as errored.
3. **Real-Data Telemetry on `SessionDetailResponse`**:
   - **`cardiogram`**: Resamples step telemetry into `64` bars (`bars[]`) paired 1:1 with interactive `slices[]` carrying real command text (`cmdRecorded` + scrubbed `stderrExcerpt`), clusters diagnostic markers (`spikes[]`), and maps parallel subagent tracks into `swimlanes[]`.
   - **`equipment` & `equipmentCounts`**: Classifies `RULE`, `SKILL`, `HOOK` (`scan_configured_hooks()` returning full untruncated `command` alongside ASCII `commandSummary`), and `MCP` entries into `anomaly`, `active`, and `idle`.
   - **`deliverables` & `worktreeDiffSummary`**: Computes `+add/-del` deltas via `difflib.SequenceMatcher`, separates current-session edits from sibling subagent or retry edits (`attributionKind`, `actor`), and folds ephemeral `.tmp/` / `/scratch/` writes into `tmpFiles`.

---

## 4. Dual-Engine Task Execution Plane & Bounded Liveness

`lens_data/bounty/` serves as the sole orchestration plane across both UI (`/api/bounties/*`) and CLI (`./scripts/lens`), supporting two execution backends behind one SQLite WAL ledger and one fail-closed outer gate:

```mermaid
flowchart LR
    CREATE["Create & Run Task\nPOST /api/bounties"] --> LEDGER["SQLite WAL ledger.db\n(PENDING -> RUNNING / PAUSED)"]
    LEDGER -- "desktop_native\nConversationService loopback" --> WT["Isolated worktree\nworktrees/{taskId} (bounty/{taskId})"]
    LEDGER -- "headless_cli\nProcessGroupRunner + active_pgid" --> WT
    WT -- "Monotonic tamper floor\n+ ./.harness/merge_gate.sh" --> READY["READY_TO_MERGE\n+ GateReport JSON"]
    READY -- "repo_transition_lock\nmerge / revert" --> BASE["Target repo baseBranch\n(MERGED / REVERTED)"]
    LEDGER -- "discard (reaps active_pgid / archives chat)\nor retries exhausted / impossible" --> CLEAN["Cleaned worktree & terminal state"]
```

- **Backend resolution (`execution_backend`)**: Specs and requests accept `auto` (default), `desktop_native`, or `headless_cli`, while the ledger persists the concrete resolved engine (`executionBackend`). Under `auto`, Agent Lens checks `AGENT_LENS_EXECUTION_BACKEND`, keeps custom `AGENT_LENS_RUNNER_CMD` hooks on `headless_cli`, and otherwise probes `ConversationService.ListConversations` (`desktop_native` if reachable inside Antigravity Desktop's terminal, else `headless_cli`). Requesting `desktop_native` when unavailable fails fast with HTTP `503` (`desktop_native_unavailable`).
- **Execution policy & isolation**: Supports `execution_policy` (`turbo` / `auto` / `review`) and `isolation_mode` (`best_effort` git worktree or `os_enforced` OS-level sandbox), plus DAG `depends_on` task dependencies and interactive `pause` / `steer` / `resume` controls.
- **Desktop Native engine (`lens_data/bounty/desktop_runner.py`)**:
  - Uses Python stdlib Connect HTTP+JSON (`CreateConversation` with `AGENT_LENS_DESKTOP_MODEL`, default `pro`, `GetConversation`, and best-effort `UpdateConversation({"archived": True})` on discard — never deleting transcripts).
  - Drives a race-free turn state machine (`LAUNCHING -> AWAITING_TURN_START -> RUNNING_TURN -> settled RUN_STATE_IDLE`), live-tailing `transcript.jsonl` into `<worktree>/.gate_artifacts/logs/strike-0.runner.stdout.log` and checking main-repo `git status --porcelain` to catch worktree boundary violations without mutating the main repo.
  - Uses a single-turn warm stop on gate failure (`GATE_BLOCKED`) and generates `gateFixPrompt` (`Copy Fix Follow-up`) so you reply in **that same Desktop conversation** with **100% memory & KV cache preserved**.
- **Headless CLI engine (`lens_data/bounty/runner.py`)**:
  - Executes `scripts/bounty_runner.sh` (`agy -p` or custom `AGENT_LENS_RUNNER_CMD`) inside an isolated process group (`active_pgid`) for unattended multi-attempt auto-retry (1-based `Attempt 1/3`, `Attempt 2/3`, ... while keeping internal 0-based `BOUNTY_STRIKE` compatibility).
  - On `GATE_BLOCKED`, prioritizes `Copy CLI Resume` (`agy --resume <session_id>`) to keep CLI KV cache, with `Cold Handoff to Desktop` (`HANDOFF.md`) as secondary fallback.
- **TOCTOU serialization, streaming logs & activity heartbeat**: Mutating operations serialize under `repo_transition_lock` using atomic status-checked SQLite updates. Logs stream unbuffered (`PYTHONUNBUFFERED=1`) into `<worktree>/.gate_artifacts/logs/`, monitored by a **15-minute idle silence timeout** (`idle_timeout_sec`) and **2-hour hard ceiling** (`max_timeout_sec`).
- **Monotonic tamper floor & canonical `GateReport`**: Protected paths in `.harness/manifest.json` form an unbypassable floor (`merge_protected_paths`). Both `./.harness/stage1_hook.sh` and `./.harness/merge_gate.sh` fail closed and emit canonical camelCase `GateReport` JSON to `.gate_artifacts/last_gate_report.json`.

---

## 5. Codebase Directory Overview

| Directory | Responsibility |
| --- | --- |
| `lens_data/` | Zero-dependency Python standard-library backend: settings (`settings.py`), schemas (`schema.py`), origin detection (`origin.py`), read-only config/hook scanner (`config_scanner.py`), health audit (`audit.py`), read-only session store & 4-category classifier (`session_store.py`), controlled write & batch cleanup manager (`skill_manager.py`), HTTP server (`server.py`), and the dual-engine task control plane (`bounty/`: `models.py`, `ledger.py`, `engine.py`, `runner.py`, `desktop_runner.py`, `sandbox.py`, `mock_fixtures.py`) |
| `web/` | Bilingual (`EN` / `zh-CN`) single-viewport `100dvh` Agent Lens workbench built with React, TypeScript, Vite, and token-audited CSS (`App.tsx`, `BountyHall`, `BountyLogDrawer`, `SessionsWorkspace`, `ManageView`, `GuideView`, reactive `i18n/`) |
| `scripts/` | Worktree-aware launcher (`dev.sh`), task CLI wrapper (`lens`), and host packager (`release_host.sh`) |
| `.harness/` | Canonical verification harness: `merge_gate.sh`, `stage1_hook.sh`, `manifest.json`, `rules/` (`ast-grep`), `ui_smoke_probe.py`, and `verify_loop_e2e.sh` |
| `tests/` | Isolated temp-directory unit/integration suites (`0` skipped) covering control plane, attempt accuracy, multi-repo tasks, 4-category diagnostics, config cleanup, design tokens, and cross-stack contract parity |
| `human/` | Human-facing guides, configuration reference, and FAQ (English primary + `human/zh/` Simplified Chinese mirror) |
