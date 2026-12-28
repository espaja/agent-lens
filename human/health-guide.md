# Cleanup and recovery

[简体中文](zh/health-guide.md) · [Config](config-guide.md)

Open the issue count in Config. Check the file, scope, evidence and proposed action. An unused skill or matching rule text alone is not a reason to remove anything.

Config requests a Checkup summary first. Opening Checkup loads the details and prioritizes high-risk findings. Select Active for all findings. Expand incomplete checks for the recorded gaps. For known backup locations, only the current size is checked. Files over 512 KiB are skipped. A past read failure does not establish the size at that time. Browsing does not rescan or edit configuration.

| Finding | What to check |
| --- | --- |
| Broken link or stale project | Confirm the target was removed. A disconnected disk or unavailable checkout can look missing. |
| Stale permission | Read the exact grant and target path. Check every entry before a batch change. |
| Skill link or manifest problem | Inspect the canonical directory and intended agent. A shared Claude directory can refer to the same files as Antigravity. |
| Duplicate skill | Compare source and local changes before syncing copies. Check which scope should win. |
| MCP or other configuration drift | Check the referenced executable, project and paths. Resolve advisory findings in their owning tool. |

Only findings with a supported fix offer a repair. Read the confirmation before proceeding. Keep any reported backup path. For a rule or hook, compare the backup with the current file, preserve newer edits and restore only the intended change. Refresh Config and verify the result with the owning agent. The default backup root is `~/.tmp/agent-lens-backups`.

## Weekly Checkup

**Historical fixes and CI checks** samples up to 200 commits from each workspace HEAD. A matching fix or rollback title with one parent supplies a candidate pair. Expand **Scan scope** for unavailable histories and missing parents. These pairs do not affect cleanup counts. Preview the replay task or open **Evaluate practice** to compare the proposal with the registered project's live `.backread.yaml`. Only the proposal goes into the input. For a pending L1 rule handoff with a matching project and profile, you can opt into appending commit pairs locally. Backread runs no agent or historical code. An external reviewer must verify HEAD and measure before/after diagnostics, false positives and runtime before reporting coverage.

Without a snapshot containing historical fixes, open the weekly checkup in Config and choose **Check this repo only**. It reads the checkout bound when the server started and leaves weekly history untouched.

Open **Check a pair with the local Python rule**. Run the copied command from the Backread checkout, or run `./scripts/backread checkup guard --fix 334438a` for the local example. It parses committed Python blobs with one AST rule across all three revisions without checking out or executing older code. It looks for direct truth-value casts into nullable boolean variables guarded only by key presence. A nonempty string that says false would otherwise become true.

Run `./scripts/backread checkup guard` alone to check committed HEAD. It excludes uncommitted edits and installs no hook. With `--fix`, a diagnostic must occur before the fix and disappear in both the fix and HEAD within the 15-second budget. Copied commands pin the scan with `--expect-head`. Missing history, no Python files, parser failures and size limits remain unverified. Exit codes are 0 for satisfied conditions, 1 for unmet conditions and 2 for unverified. Match the diagnostic to the actual incident before counting coverage.

Run `./scripts/backread checkup` (or click **Run Checkup** inside Config → Health) to generate a deterministic, zero-LLM, zero-network local snapshot at `${AGENT_LENS_HOME:-~/.agent-lens}/checkup_snapshot.json`. Routine Overview and Config loads only cold-read the persisted snapshot and surface a calm reminder on Overview when the snapshot is missing or older than 7 days.

- **Scope**: Multi-agent configs (Claude Code, Codex, Antigravity, Pi), unpinned `npx`/`uvx`/remote MCP, `O(N)` digest-only credential & hidden Unicode scans, static rule drift (`Locked by` and backtick paths), runtime session evidence (`backread profile`), active workspace rot (dirty repos, stale stashes, worktrees, large temp/cache dirs, orphan dev/MCP processes), and Backread's own storage/backups. Custom office/private drift checks live strictly in `~/.config/agent-lens/settings.json` under `audit.*`.
- **Reverse Protection Lock**: Sessions, Matters, and Goal Contracts only block cleanup of active or unresolved work—they never authorize automatic deletion. Directories containing non-cache file suffixes or files modified after the last recorded session display suffix counts and latest mtime and always require manual review.
- **TOCTOU Fail-Closed Handoff**: Exporting a Decision Handoff live-verifies directory state and process identity (`bootId`, `pid`, `startUs`, command hash) before output. Any drifted target or reused PID is blocked with zero destructive commands emitted.
