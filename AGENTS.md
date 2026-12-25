# Backread

- Keep session discovery, diagnostics and configuration scans read-only. Never infer a successful run from missing events. Keep replay results separate from reviewed matters.
- Require explicit consent for changes to agent settings or other repositories. Check localhost requests and back up existing configuration before replacing it.
- Keep secret redaction linear (`O(N)`) and structurally identical between `lens_data/schema.py` and standalone `lens_data/live_emit.py` (zero internal package imports in `live_emit.py`). Never add client-side caching for `no-store` attention, postmortem, observer or terminal-bridge endpoints, and never replace state-machine parsers in `lens_data/command_risk.py` or `lens_data/session_store.py` with ad-hoc regexes.
- Route task execution and worktree changes through `lens_data/bounty/` using `(repo, bountyId)` composite identity. Keep fixtures behind `--mock-only` and out of releases.
- Follow [DESIGN.md](DESIGN.md) for UI changes. Reuse `useDialogSurface` and `useRovingTabs` instead of adding parallel primitives, co-locate component CSS with eagerly loaded sheets rather than lazy-route stylesheets, and avoid modifying navigation IA or adding parallel design tokens. Verify English and Simplified Chinese at 1440×900 and 390×844, including state across language changes.
- Treat `tests/` and `.harness/` as protected paths in automated loops; separate harness/test governance updates from feature or performance loops. For performance changes, verify with real cold/warm measurements (no mocked subprocess benchmarks) and never cache errors or bypass `reading_context.py` / `recent_work.py` / `replay.py` integrity checks.
- Run `./.harness/merge_gate.sh` for acceptance. The report is in `.gate_artifacts/last_gate_report.json`.
