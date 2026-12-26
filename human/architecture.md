# Where the data comes from

[简体中文](zh/architecture.md) · [Home](../README.md)

| View | Reader | When it changes |
| --- | --- | --- |
| Overview · Recent work (`/`) | `reading_context.py`, `recent_work.py` | On load and manual refresh |
| Overview · Activity (`/?view=activity`) | `activity.py`, `attention.py`, and the matter list | Every 15 seconds while visible, or on refresh |
| Overview · Usage (`/?view=usage`) | `usage_stats.py` | On load and manual refresh (incremental local cache) |
| Conversation search (`/sessions`) | `session_archive.py` | Sync imports changed local records |
| Diagnostics (`/sessions`) | `session_store.py`, `external_sessions.py` | On load and refresh. Polls every three seconds while a session reports running |
| Matters (`/matters`) | `matter_ledger/http_api.py` | Recorded edits, links and updates |
| Config (`/manage`) | `config_scanner.py`, `audit.py`, `skill_manager.py` | Inventory loads first. Usage follows separately |
| Tasks (`/tasks`) | `bounty/` | Task runs and worktree operations |

The local server is `lens_data/server.py`. The React views under `web/src/components/` render structured data. Tool output never becomes executable UI.

## Coverage

Overview → Activity (`/?view=activity`) reads up to 60 recent sessions from Codex, Claude Code, Pi and Antigravity desktop or CLI. It reads at most the last 512 KiB per available JSONL file and displays up to 32 events. Last turn reads the selected local conversation on demand without importing it. The last observed event cannot establish that a process is still running. A reply following an error does not prove a fix. Diagnostics can cover a different interval and classify benign probes separately.

Sync also reads supported Claude desktop sessions, CodeM and T3 Code. Trae CN entries are dated summaries. Codex archives can include compressed files. A session can exist in only one view. Browsing never updates native transcripts.

## Storage

- Tasks use `${AGENT_LENS_HOME:-~/.agent-lens}/ledger.db` and isolated worktrees (each task can carry an optional `matterCode` reference without mutating reviewed matters).
- Usage analytics caches incremental summaries in `${AGENT_LENS_HOME:-~/.agent-lens}/usage_cache_v1.sqlite` and reads optional price overrides from `~/.config/agent-lens/usage_pricing.json`.
- The default matter database, conversation archive and frozen replays are `ledger.db`, `conversations.db` and `blind/` under `${XDG_DATA_HOME:-~/.local/share}/agent-lens/`. These are separate from task storage. Matter policy can override the database path.
- Linked turns come from explicit references. A replay citation identifies a source used by a particular run. It does not update a matter. Web chat notes store the supplied text and optional URL locally.

## Historical replay

```sh
./scripts/backread replay --project Example --until 2026-01-31T23:59:59Z
./scripts/backread replay --project Example --until 2026-01-31T23:59:59Z --resume --goals
```

The first command freezes local input and extracts evidence. The second groups the same capture by goal. Use a new `--directory` for another experiment. The UI reads the default directory. A frozen run can omit evidence or combine several changes in one batch. Review the original turn before relying on a conclusion.

Only an explicit `--codex-model MODEL` requests cloud inference through the signed-in Codex CLI. Obtain permission before sharing excerpts. Redaction and optional `LENS_REPLAY_REDACT_WORDS` aliases cannot guarantee anonymity. Filtered batches are recorded as gaps. Matching checkpoints can be reused with `--resume`.
