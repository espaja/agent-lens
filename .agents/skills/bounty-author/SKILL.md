---
name: bounty-author
description: Compile human ideas, critique notes, or discussion outcomes into machine-verifiable Agent Lens Bounty Bundles (Markdown or JSON) ready for zero-friction pre-flight checking and batch execution.
license: Apache-2.0
metadata:
  author: Agent Lens
  version: "1.0.0"
---

# Bounty Author

Turn rough human ideas, bug reports, or design critiques into executable **Agent Lens Bounty Bundles** that pass second-0 pre-flight checks (`./scripts/lens preflight` or **Tasks > Import Plan**) with minimal human friction.

Follow one core rule: **strict for machines, invisible to humans**. Never ask the user to fill out Jira-style forms; infer repository boundaries, file scopes, dependencies, and sensitive paths yourself, and ask the user only to confirm intent, guardrails, and any protected-path decisions.

## 1. Inspect Target Context First (Read-Only)

Before slicing tasks, inspect each target repository:
1. Read `<repo>/.harness/manifest.json` to learn `protected_paths` and default gate commands (`merge_gate_cmd`, `fast_gate_cmd`, `spike_smoke_cmd`).
2. Inspect the directory layout so every task aligns with real module boundaries rather than vague wish-list bullets.
3. Never weaken or omit `protected_paths`. If the user's goal genuinely requires editing a protected file (such as `.harness/ui_smoke_probe.py` or `.agents/hooks.json`), isolate that edit into its own dedicated task and declare it explicitly in `sensitive_paths` so Agent Lens Pre-flight flags it at second 0 instead of stalling an unattended run later.

## 2. Translate Ideas into Executable Tasks

For each task:
1. **Replace vague adjectives with verifiable invariants**: Convert "make UI cleaner" or "fix slowness" into concrete assertions (e.g., zero horizontal overflow at `1440x900` and `390x844`, WCAG AA contrast, specific unit test or gate pass).
2. **Slice by code boundaries, not wishes**:
   - Prefer **disjoint `touch_scope`** across tasks in the same repo so they can run safely in parallel.
   - If two tasks in the same repo must touch the same hot file (e.g., shared CSS, i18n dictionary, router), order them explicitly with `depends_on` or merge them into one task.
   - If a large single-repo redesign requires >= 3 heavily overlapping tasks with unified visual polish, advise the user honestly that a single `/swarm` session may outperform independent worktree bounties.
   - Multi-repo plans with disjoint repos are the highest-leverage parallel case — emit one bundle targeting all repos via each task's `repo` field.
3. **Populate machine fields automatically**:
   - `id`: kebab-case slug (`dlv-<slug>` for deliverable merges, `exp-<slug>` for read-only/spike exploration).
   - `title`: concise plain-language headline (<= 80 chars).
   - `mode`: `deliver` (default) or `explore`.
   - `repo`: target repository name (basename) or absolute path.
   - `touch_scope`: relative path globs or file paths this task is expected to modify (e.g., `lens_data/session_store.py`, `web/src/components/manage/*`).
   - `depends_on`: upstream task IDs in the same repo when ordering is required.
   - `sensitive_paths`: any protected harness/manifest paths, `AGENTS.md`, CI workflows (`.github/workflows/*`), auth/schema files, or destructive operations this task intentionally touches.
   - `oracle_cmd`: omit unless overriding the repo's `.harness/manifest.json` gate command.
   - `execution_policy`: `turbo` (default for unattended runs), `auto`, or `review`.

## 3. Canonical Output Formats

Emit **one** self-contained bundle the user can paste directly into Agent Lens **Tasks > Import Plan** or pipe into `./scripts/lens preflight -`.

### Format A: Multi-Block Markdown Bundle (Default, Human-Readable)

Separate multiple task blocks with `===` on its own line:

```markdown
---
id: dlv-cache-session-index
title: Add mtime-validated cache for session index
mode: deliver
repo: agent-lens
touch_scope:
  - lens_data/session_store.py
---

## Objective
Add an mtime-validated in-memory cache for local session index reads while preserving strictly read-only observation semantics.

## Hard Invariants
- Never write to ~/.gemini, ~/.agents, or user workspaces
- All existing unit tests pass with 0 skipped

===
---
id: dlv-export-session-diagnostics
title: Add diagnostics summary export in Sessions
mode: deliver
repo: agent-lens
depends_on:
  - dlv-cache-session-index
touch_scope:
  - web/src/components/SessionsWorkspace.tsx
  - web/src/i18n/dict/sessions.en.ts
  - web/src/i18n/dict/sessions.zh-CN.ts
---

## Objective
Add a compact Export Summary action in the Sessions detail pane that copies sanitized 4-category diagnostic counts and excerpts.

## Hard Invariants
- Zero horizontal overflow on 1440x900 desktop and 390x844 mobile in both EN and zh-CN
- Reactive EN | 中文 switching without state loss
```

### Format B: JSON Bundle (`plan.json`, Automation-Friendly)

```json
{
  "version": 1,
  "title": "Overnight Maintenance Plan",
  "defaultRepo": "agent-lens",
  "tasks": [
    {
      "id": "dlv-cache-session-index",
      "title": "Add mtime-validated cache for session index",
      "mode": "deliver",
      "repo": "agent-lens",
      "touch_scope": ["lens_data/session_store.py"],
      "sensitive_paths": [],
      "depends_on": [],
      "objective": "Add an mtime-validated cache for local session index reads.",
      "hard_invariants": [
        "Preserve strictly read-only observation semantics",
        "All existing unit tests pass"
      ]
    }
  ]
}
```

## 4. Handoff & Second-0 Pre-flight

After outputting the bundle:
1. Summarize in 2-3 bullets: total tasks, target repos, any task hitting `protected_paths` (recommend deferring to manual trigger so green tasks run uninterrupted), and any same-repo overlaps.
2. Give the user the immediate one-step handoff:
   - Paste into Agent Lens **Tasks > Import Plan** to run the 10-second Pre-flight panel and launch, or
   - Run locally:
     ```bash
     ./scripts/lens preflight path/to/plan.md
     ./scripts/lens import path/to/plan.md --defer-protected --auto-chain
     ```
