# Where the data comes from

[简体中文](zh/architecture.md) · [Home](../README.md)

| View | Reader | When it changes |
| --- | --- | --- |
| Overview · Recent work (`/`) | `reading_context.py`, `recent_work.py` | On load and manual refresh |
| Overview · Activity (`/?view=activity`) | `activity.py`, `attention.py`, and the matter list | Every 15 seconds while visible, or on refresh |
| Overview · Usage (`/?view=usage`) | `usage_stats.py` | On load and manual refresh (incremental local cache) |
| Conversation search (`/sessions`) | `session_archive.py` | Sync imports changed local records |
| Diagnostics (`/sessions`) | `session_store.py`, `external_sessions.py` | On load and refresh. Polls every three seconds while a session reports running |
| Matters (`/matters`) | `matter_ledger/http_api.py`, `goals/` | Recorded edits, links, optional goal contracts and passive side-effects |
| Config (`/manage`) | `config_scanner.py`, `audit.py`, `skill_manager.py` | Inventory loads first. Usage follows separately |

The local server is `lens_data/server.py`. The React views under `web/src/components/` render structured data. Tool output never becomes executable UI.

## Coverage

Overview → Activity (`/?view=activity`) reads up to 60 recent sessions from Codex, Claude Code, Pi and Antigravity desktop or CLI. It reads at most the last 512 KiB per available JSONL file and displays up to 32 events. Last turn reads the selected local conversation on demand without importing it. The last observed event cannot establish that a process is still running. A reply following an error does not prove a fix. Diagnostics can cover a different interval and classify benign probes separately.

Sync also reads supported Claude desktop sessions, CodeM and T3 Code. Trae CN entries are dated summaries. Codex archives can include compressed files. A session can exist in only one view. Browsing never updates native transcripts.

## Storage

- Runtime state under `${AGENT_LENS_HOME:-~/.agent-lens}/` holds the usage analytics cache (`usage_cache_v1.sqlite`), the opt-in live observer inbox (`live_inbox/`), and the Goal Contract observation database (`goals.db`). Optional price overrides live at `~/.config/agent-lens/usage_pricing.json`. Any legacy `ledger.db` in `${AGENT_LENS_HOME:-~/.agent-lens}/` from earlier versions is left untouched and never written to.
- The default matter database, conversation archive, managed goal contracts and frozen replays live under `${XDG_DATA_HOME:-~/.local/share}/agent-lens/` as `ledger.db`, `conversations.db`, `goals/<matter_code>.md` and `blind/`. Matter policy can override the matter database path.
- Linked turns come from explicit references. A replay citation identifies a source used by a particular run. It does not update a matter. Web chat notes store the supplied text and optional URL locally.

## Goal contracts and passive side-effects

Each matter can bind at most one active Goal Contract (`0..1`), either a managed Markdown file at `${XDG_DATA_HOME:-~/.local/share}/agent-lens/goals/<matter_code>.md` or a read-only binding to an existing `.md` file inside an allowed Git repository. Binding authority, repository scope, soft budget thresholds and revision history live in `${AGENT_LENS_HOME:-~/.agent-lens}/goals.db`; Markdown expresses goal intent only and never grants local command execution authority.

Backread observes four passive side-effect dimensions across external agents without spawning runs or executing `verify_cmd`:

- **Git and native worktrees**: inspects `git worktree list --porcelain -z` against the binding's baseline snapshot and distinguishes worktree diffs from session-recorded edits.
- **Sessions and anomalies**: tracks confirmed, linked (`[goal:<code>]` / worktree), observed (file contact) and weak-signal candidate sessions; stops expanding automatic attribution windows once a matter is resolved.
- **Usage and cost**: joins local usage records by `(provider, session_id)`, keeps candidate sessions out of confirmed budget totals, and reports unpriced tokens explicitly as unknown rather than `$0`.
- **Passive verification evidence**: extracts observed test/check commands and exit codes from attributed sessions and displays any suggested verification command with static risk analysis for manual copy only.

Confirming or dismissing a candidate side-effect, acknowledging a soft alert, or editing a managed goal contract updates `goals.db` (and managed Markdown) only; it never mutates reviewed entries in `matter_ledger`. Matters marked `local_only` block external prompt export unless explicitly confirmed. Open unacknowledged goal alerts project read-only into Overview → Activity (`/api/attention`) without creating `goals.db` when unused.

## Historical replay

```sh
./scripts/backread replay --project Example --until 2026-01-31T23:59:59Z
./scripts/backread replay --project Example --until 2026-01-31T23:59:59Z --resume --goals
```

The first command freezes local input and extracts evidence. The second groups the same capture by goal. Use a new `--directory` for another experiment. The UI reads the default directory. A frozen run can omit evidence or combine several changes in one batch. Review the original turn before relying on a conclusion.

Only an explicit `--codex-model MODEL` requests cloud inference through the signed-in Codex CLI. Obtain permission before sharing excerpts. Redaction and optional `LENS_REPLAY_REDACT_WORDS` aliases cannot guarantee anonymity. Filtered batches are recorded as gaps. Matching checkpoints can be reused with `--resume`.
