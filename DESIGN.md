# Agent Lens — Design & Architecture Specification (`DESIGN.md`)

> Single source of truth for the three-pillar **Gallery & Telemetry Workbench** redesign (`Focus`, `Sessions`, `Config`).  
> Aesthetic north star: **Andy Goldsworthy** (natural material calm, negative space as structure) × **Jim Campbell** (low-noise ambient signal & living pulse) × **Teenage Engineering / Braun / Linear** (tactile precision, micro-typography, zero boxy CRUD chrome).

---

## 1. Product First Principles

Agent Lens exists to answer **three human questions** without visual clutter:

1. **Focus (`/`) — "What needs my decision right now, and what is alive in the background?"**  
   Silence by default. Only items requiring human judgment (merge / review / unblock) receive elevated card surfaces and chromatic focal signals. Running work breathes quietly in borderless rows; completed work rests in a muted single-line archive.
2. **Sessions (`/sessions`) — "Why was this run slow, what errored or was blocked, and which Rules/Skills/MCP were woken at which step?"**  
   A precision **transcript post-mortem & Swarm lifecycle oscilloscope**. Decodes `transcript.jsonl` + all Swarm/subagent child transcripts onto a unified wall-clock timeline (`00:00 → total`) with explicit slow, idle, error, rule-block, and rule/skill/MCP wake markers, synchronized with a live **Selected Step Evidence** strip.
3. **Config (`/manage`) — "What Rules, Skills, and MCP tools are mounted in my active Project or Global Skill Library, how much context budget do they consume, and which mounted skills have zero historical invocations?"**  
   A single-scope **Project Context & Global Skill Library Workbench (B-v2)** with a searchable scope switcher, preload vs. wake-ceiling context budget telemetry, historical session hit-rate / zombie-mount badges, one-click mount/unmount/sync actions, and full-width inline document expansion.

---

## 2. Visual System & Token Discipline

All colors, font sizes, radii, shadows, and motion tokens live exclusively in `web/src/styles/tokens.css` (enforced by `tests/test_design_token_audit.py`).

### 2.1 Color Palette (Light: Warm Gallery Paper / Dark: Warm Obsidian)

| Role | Light (`:root`) | Dark (`html.dark-film`) | Notes |
| --- | --- | --- | --- |
| `--surface-canvas` | `#FAF9F6` | `#111110` | Warm museum paper / warm obsidian (chroma ≤ 4) |
| `--surface-subtle` | `#F2F1EC` | `#181816` | Quiet hairline wells & hover tracks (chroma ≤ 6) |
| `--surface-card` | `#FFFFFF` | `#1E1E1B` | Elevated focal cards & floating inspector |
| `--surface-hover` | `#EBE9E3` | `#262622` | Subtle hover tint |
| `--surface-active` | `#E3E0D8` | `#2F2E2A` | Pressed / selected tint |
| `--border-subtle` | `#E6E4DD` | `#2A2925` | 1px hairlines |
| `--border-default` | `#D0CEC5` | `#3D3C36` | Structural dividers |
| `--border-strong` | `#6B6962` | `#8C8A82` | High-contrast controls (≥ 3.0:1 UI) |
| `--text-primary` | `#181816` | `#F0EFEA` | Deep charcoal ink (≥ 14:1) |
| `--text-secondary` | `#43423D` | `#C7C5BD` | Secondary labels (≥ 8.5:1) |
| `--text-muted` | `#5B5952` | `#A5A39B` | Calm metadata (≥ 5.8:1 WCAG AA) |
| `--status-ready-ink` / `solid` | `#116D31` / `#146C2E` | `#81C995` / `#6DD58C` | Ready to merge / Active emerald |
| `--status-blocked-ink` / `solid` | `#9A4100` / `#A84700` | `#FFB870` / `#F6AD55` | Gate blocked / Slow / Drift amber |
| `--status-danger-ink` / `solid` | `#B3261E` / `#B3261E` | `#F28B82` / `#F28B82` | Error / Unresolved failure crimson |

### 2.2 Typography & Layout Rhythm
- **Typefaces**: `Inter` (UI prose) + `JetBrains Mono` (telemetry, timestamps, counts, paths, `tabular-nums`).
- **Four Canonical UI & Telemetry Sizes** (zero raw `font-size` literals outside `tokens.css`):
  - `--text-caption`: `12px` — micro overlines, metadata, matrix column headers, mono badges, topbar & rail chrome.
  - `--text-body`: `13px` — primary UI copy, table/matrix rows, rail item titles, form controls.
  - `--text-title`: `15px` — elevated card titles, session headlines, inspector titles.
  - `--text-display`: `20px` — Focus section focal headers and empty-state statements.
- **Explicit Reading Typography Scale (`Matters` & `Sessions` prose only)**:
  - `--text-reading-caption`: `13px` — reading metadata, briefing eyebrows, step timestamps, inline prose code.
  - `--text-reading-body`: `15px` — long-form briefing prose, checklist/takeaway copy, conversation transcript messages.
  - `--text-reading-title`: `17px` — briefing card headings, section headings, transcript markdown headings.
  - `--text-reading-display`: `24px` (`22px` below `960px`) — `Matters` hero & calm empty-state headings.
  - **Scope Boundary**: `--text-reading-*` tokens apply exclusively to reading-surface prose and headings in `web/src/styles/matters.css` (`/matters` briefings and `/sessions` transcripts). Telemetry views (`Focus`, `Config`) and shared chrome (topbar, left rails, filter pills, buttons) must remain on the canonical `--text-*` scale.
- **Zero-Jitter Bilingual (`EN` / `中文`)**: Topbar navigation uses fixed-width pill slots (`min-width`), `white-space: nowrap`, and balanced concise labels (`Focus / 焦点`, `Sessions / 会话`, `Config / 配置`) so toggling language causes zero horizontal shift.
- **Zero-Chrome Principle**: No nested card-inside-card boxes, no raw HTML `<select>` dropdowns in visible chrome (use custom tactile pills or command triggers; keep hidden/compact accessible pickers only where automated DOM contracts require them), no `transition: all`.

---

## 3. Three-Screen Blueprint

### 3.1 Screen 1 — `Focus` (`/`)
- **Top Bar (`[data-slot="topbar"]`)**: Borderless 48px translucent gallery bar (`backdrop-filter: blur(12px)`). Left: minimalist `Agent Lens` wordmark + subtle lens mark. Center: `Focus` (`[data-nav-tab="bounties"]`) · `Sessions` (`[data-nav-tab="sessions"]`) · `Config` (`[data-nav-tab="manage"]`) with a subtle 4px active dot under the active tab (neutral grayscale). Right: `EN / 中文` segmented toggle (`[data-locale-btn]`), subtle theme toggle, and lock indicator (`[data-metric="entry-locked"]`) *only* when `entryLocked=true`.
- **Three Attention Tiers (max-width `760px` centered gallery column, generous vertical breathing room)**:
  1. **`NEEDS YOUR DECISION`** (`READY_TO_MERGE`, `GATE_BLOCKED`, `AWAITING_TRIAGE`):
     - Elevated `#FFFFFF` card (`--shadow-elevated`), 1px `--border-subtle`, crisp status dot (emerald for `READY_TO_MERGE`, amber for `GATE_BLOCKED`), concise title + 1-line summary (total card text ≤ 160 chars), max 2 visible buttons (`Open in Antigravity ↗` or `Purge`, and `Merge ↵` for deliver mode).
     - Clicking the card headline opens the slide-over `BountyLogDrawer` (Diff / Raw Logs / Jump to Session).
  2. **`LIVE IN BACKGROUND`** (`RUNNING` / `PAUSED` / `PENDING` bounties + live Swarm sessions when on live server):
     - Borderless hairline rows directly on `#FAF9F6` paper.
     - Strictly neutral grayscale on `RUNNING` bounty cards (respecting the 0% chromatic area invariant on `running` mockState) with a breathing monochrome pulse dot, compact SVG activity waveform, elapsed time, and subtle `Inspect` trigger.
  3. **`QUIET ARCHIVE`** (`MERGED`, `PURGED`, `REVERTED`):
     - Calm muted single-line typography (`--text-muted`), clickable to inspect in drawer.
- **Floating Bottom `⌘K` Command Bar**:
  - Centered floating pill at the bottom (`Ask, launch in Antigravity, or search...` + `⌘K` keycap + `+ New Task` trigger `[data-action="new-bounty"]`).
  - Opens a unified **Launch & Command Modal** supporting:
    - **Open in Antigravity App** (100% ToS-compliant black-box launch: creates isolated git worktree + `HANDOFF.md`, launches `open -a "Antigravity" <worktree>`, and tracks the session automatically by folder).
    - **Background Headless CLI** (autonomous background worktree runner with fast/merge gates).
    - Quick navigation to any session, skill, or config cleanup action.

### 3.2 Screen 2 — `Sessions` (`/sessions`)
- **Left Rail (260px quiet borderless list)**:
  - Compact workspace filter pill + search input. **No `Show task runs (N)` toggle** — internal `probe` sessions are silently excluded; real task-linked sessions appear natively in chronological order with a subtle `↗ Task #<id>` pill.
  - Each row shows: title, unified status dot (`Live` emerald pulse / `Failed` crimson / `Completed` stone), multi-folder project label (`core-sdk + cli`), duration, and unified anomaly count (matching right pane 1-to-1).
- **Right Canvas (borderless post-mortem workspace)**:
  - **Context Overline (mono 12px)**: `PROJECT: CORE-SDK (core-sdk + cli) · SWARM (6 AGENTS) · CONTEXT 7.9% (3,165 / 40k)` + clickable `↗ Task` pill if bounty-linked + compact `Refresh` button.
  - **1-Line Diagnostic Verdict**: Synthesizes the root bottleneck immediately (e.g., `Slowest step: 7m 12s cmd in @bench-architect · 2 recovered retries · 1 rule wake`).
  - **`Lifecycle Signal Map` (upgraded `RunCardiogramModule`)**:
    - Unified wall-clock timeline (`00:00 → total`) with an activity density sparkline above and parallel Swarm/subagent tracks below (`@coordinator`, `@core-engine`, `@sdk-auditor`, `@cli-auditor`, `@bench-architect`, `@verifier`, etc. — no hard 16-child truncation).
    - Semantic markers along each track:
      - Solid charcoal bar: active tool/LLM execution
      - Soft dashed track: idle/waiting on sibling or user
      - Amber pill (`⏱ >90s cmd` / `>45s LLM`): slow bottleneck
      - Crimson `⊗`: unresolved error (muted hollow `⊘` for recovered retry)
      - Amber `⊘`: permission / rule block
      - Diamond `◆`: Rule / Skill / MCP woken at step (including boot-line rules at `00:00`)
    - Clicking any slice or marker moves a crisp vertical focus hairline across all tracks and updates the synchronized **Selected Step Evidence** strip below.
  - **`Selected Step Evidence` Strip** (2-column borderless split below the timeline):
    - **Left — Diagnosis & Active Context**: Step timestamp, agent role, duration, severity/classification, governing Rules (`GEMINI.md`, `core-sdk/AGENTS.md`), and woken Skills/MCP tools.
    - **Right — Transcript Payload & Touched Files**: Command/tool call summary, stderr/output excerpt, and clickable touched file list.
  - **Secondary Tabs**: `Timeline & Evidence` (default) · `Swarm Members` · `Changed Files` · `Loaded Config` (showing full token budget breakdown matching Antigravity Customizations).

### 3.3 Screen 3 — `Config` (`/manage`)
- **Top Scope Bar & Actions**:
  - **Searchable Scope Switcher (`[data-slot="scope-switcher-trigger"]`)**: Auto-focuses the current bound repository or most active workspace by default, with one-click switching between any single **Project Workspace** and the **Global Baseline & Skill Asset Library**.
  - **Header Controls**: Search filter pill, conditional `Cleanup (N)` drift trigger (`[data-manage-tab="health"]`, shown only when audit findings exist), `Check Updates`, `Import / Export` bundle modal, and `+ Install Skill` modal.
- **Scope Telemetry & Context Budget Strip (`[data-slot="scope-telemetry-strip"]`)**:
  - **Project Mode**: Displays project session count (with live pulse badge), preload footprint vs `40,000` budget (`Rules + Skill catalog descriptions + MCP`), full wake ceiling (`if all mounted skill bodies load`), and mount health (`0-hit` idle/zombie direct mounts highlighted with preload/body token cost).
  - **Global Library Mode**: Displays global always-on preload baseline, total custom skill library distribution (`Global` vs `Project-only` vs `Store-only unmounted`), and global MCP / Plugin / Hook counts, paired with a segmented `Rules · Skills · MCP` budget bar.
- **Single-Column Grouped Workbench & Full-Width Inline Expansion (`ManagePatchbay`)**:
  - Replaces the retired 2D multi-project matrix and 340px narrow side drawer with three calm vertical sections (`RULES`, `SKILLS` with `Active / All` or `All / Mounted / Unmounted` filters plus a collapsed host-bundled plugin group, and `MCP, PLUGINS & HOOKS`).
  - Each row shows status socket (`●` Mounted, `◎` Inherited, amber `●` Drifted, `·` Store-only), `preload / body` token split, and historical session hit-rate meter (or `Idle (0/N sessions)` badge for unused direct mounts), plus a single primary row action (`Mount` / `Unmount` / `Sync` / `Edit` / `Inspect`).
  - Expanding a row opens a full-width inline panel directly beneath it (`InlineRuleEditor` for allowlisted Markdown rule editing with `⌘S` and timestamped backup; `InlineSkillDetail` for cross-project mount pills, inline `+ Mount to project...` picker, `.git/info/exclude` helper, update/uninstall controls, and readable `SKILL.md` preview; or read-only MCP/Plugin/Hook config inspection).

---

## 4. Backend Data & Invariant Contracts (Solving All 6 Issues)

1. **Swarm Live State & Left/Right Error Parity (`lens_data/session_store.py`)**:
   - Detect live Swarm state from both session status and Swarm/child activity metadata (unrecycled/active workers, open Swarm tasks/threads, recent transcript mtime within active threshold) so running Swarm sessions stay `status: "running"` / `isLive: true` and keep polling.
   - Compute unified `errorCount`, `recoveredErrorCount`, `slowCount`, and `severityStatus` across root + all child transcripts (lifting the 16-child scan cap to 64+) so the left rail and right detail never disagree.
2. **Silent Probe Exclusion & Unified Task Links (`lens_data/session_store.py`)**:
   - Silently exclude internal `probe` sessions (`Reply with exact string OK`) from both visible lists and counts.
   - Include real `bounty_exec` sessions natively in the main session list with `linkedCardId` so the UI renders a clickable `↗ Task #<id>` pill without any confusing `Show task runs` switch.
3. **Black-Box Antigravity App Launch (`lens_data/bounty/engine.py`, `lens_data/server.py`)**:
   - Support `launchMode: "open_app" | "headless_cli"` in `POST /api/bounties`: when `open_app` is chosen, create the isolated worktree + `HANDOFF.md`, keep status valid in ledger (`AWAITING_TRIAGE` or `RUNNING`), and invoke `open_bounty_in_antigravity()` (`open -a "Antigravity" <worktree>`) with zero dependency on `ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN`.
4. **Multi-Folder & Project Context Snapshot (`lens_data/config_scanner.py`, `lens_data/session_store.py`)**:
   - Preserve multi-folder projects from `~/.gemini/config/projects/*.json` as `{ projectName, folders: [...] }`.
   - `_match_workspaces()` returns ALL matching workspace folders (`workspaceIds`, `workspaceLabels`, `mountedFolders`, `projectName`) rather than truncating to 1 longest-prefix folder.
5. **Zero-Omission Skills / Rules / MCP & Token Budget (`lens_data/config_scanner.py`, `lens_data/skill_manager.py`, `lens_data/session_store.py`)**:
   - Merge rules and skills across **all** mounted folders of a multi-folder project.
   - Expand enabled plugins in `~/.gemini/config/config.json` by scanning plugin directories (`~/.gemini/config/plugins/<name>`, `~/.gemini/antigravity/plugins/<name>`, `~/.gemini/extensions/<name>`, plus manifest/marketplace paths) for bundled `skills/*/SKILL.md` and `mcpServers` (counting tools where declared).
   - Compute `tokenBudget`: `{ rulesTokens, skillsTokens, mcpTokens, totalTokens, rulesBudget: 20000, otherBudget: 20000, totalBudget: 40000 }` using `~len(text) / 4` estimation.
6. **Pure ASCII Backend & Protected Path Integrity**:
   - Backend JSON payloads remain 100% pure ASCII; all `zh-CN` copy lives in `web/src/i18n/dict/`.
   - Zero modifications to any protected path listed in `.harness/manifest.json`.
