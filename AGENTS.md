# Backread

- Keep session discovery, diagnostics and configuration scans read-only. Never infer a successful run from missing events. Keep replay results separate from reviewed matters.
- Require explicit consent for changes to agent settings or other repositories. Check localhost requests and back up existing configuration before replacing it.
- Route task execution and worktree changes through `lens_data/bounty/`. Keep fixtures behind `--mock-only` and out of releases.
- Follow [DESIGN.md](DESIGN.md) for UI changes. Verify English and Simplified Chinese at 1440×900 and 390×844, including state across language changes.
- Run `./.harness/merge_gate.sh` for acceptance. The report is in `.gate_artifacts/last_gate_report.json`.
