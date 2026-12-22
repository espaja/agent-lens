# Agent Lens Repository Rules

## Control Plane & Architecture

- **Single Execution Plane**: `lens_data/bounty/` (backed by `${AGENT_LENS_HOME}/ledger.db` in SQLite WAL mode) is the sole orchestrator for bounty runs, isolated worktrees, linear merges, purges, and reverts.
- **Read-Only Observation**: Session inspection (`lens_data/session_store.py`, `lens_data/config_scanner.py`, `lens_data/audit.py`) reads local files and native configs strictly read-only.
- **Explicit Consent & Skill Projection**: Never edit `~/.gemini/`, `~/.agents/`, or user repos without explicit confirmation; writes require localhost CSRF checks and timestamped backups.
- **Mock Isolation**: Mock fixtures (`lens_data/bounty/mock_fixtures.py`) are excluded from production host releases (`scripts/release_host.sh`) and are unreachable unless the server is explicitly booted with `--mock-only`.

## UI & Viewport Constraints

- **Agent Lens Bilingual UI**: Keep the `Agent Lens` full-viewport (`100dvh`, no outer page scroll) plain-language workbench defaulting to concise English with first-class `zh-CN` support, reactive `EN | 中文` switching without state loss, and compact monochrome task cards with raw logs/diffs isolated in the closed-by-default drawer.
- **Responsive Viewports**: Verify desktop (`1440×900`) and mobile (`390×844`) viewports in both `en` and `zh-CN` with zero horizontal overflow, zero overlapping nodes, and zero unreplaced placeholder tokens.

## Canonical Gate

- **`./.harness/merge_gate.sh` is the sole required gate**: All hooks and E2E verification scripts delegate to `./.harness/merge_gate.sh` without duplicating commands.
- `./.harness/merge_gate.sh` enforces anti-tamper checks, repo hygiene (zero caches/DBs/PII/retired legacy paths), `ast-grep` policy rules across `lens_data/` and `web/src/`, non-vacuous TypeScript typecheck + Vite build, non-vacuous Python `tests/` suite (0 skipped), dual-viewport UI smoke (`1440×900` & `390×844`), and emits canonical camelCase `GateReport` JSON to `.gate_artifacts/last_gate_report.json`.
