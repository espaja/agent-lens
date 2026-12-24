# Recent work

Open Overview → Recent work. Choose a group to see current progress and what remains unconfirmed. History orders changes by evidence date. The session count opens the cited turns by conversation. A single item may span sessions and one session may cover several items. Each citation shows an excerpt of the question and final response. The app offers an archive link only if the archived text matches.

Activity retains tool traces and the original priorities. Reading never updates the matter ledger, attention markers or conversation archive. A reported delivery alone does not establish receipt, approval or merge.

## Read locally

In a checkout, install dependencies once with `npm --prefix web ci`. Then run the following commands.

```sh
./scripts/backread recent
./scripts/backread recent --export "$HOME/Backread.html"
open -a "Google Chrome" "$HOME/Backread.html"
```

Without an installed synthesis, the page shows visible recent sessions from the last seven local calendar days. Refresh rechecks the original turns. Later activity from the last seven days is listed separately, with earlier links where available. Refresh keeps the previous conclusions. HTML exports are frozen. Pass `--replace` to overwrite a snapshot.

## Update the account

1. Run `./scripts/backread recent --prepare "$HOME/Backread-sources.json"` outside the output locations used by Git. Check `diagnostics`, then read the local `candidates` in chronological order. Filtering can omit relevant text and may leave private details. Keep this packet on the device.
2. Write a separate plan with the packet's `version`, `start`, `end`, a `projects` array and a `refs` object. For each used candidate, copy its `ref` under its original ID in `refs`. Leave out the excerpts and unused IDs.
3. Run `./scripts/backread recent --plan "$HOME/Backread-plan.json"`. To replace an existing plan, add `--replace`. Backread preserves one previous version in `recent-work.previous.json`. The default path is `~/.local/share/agent-lens/recent-work.json` and respects `XDG_DATA_HOME`.

| Level | Required fields |
| --- | --- |
| `projects[]` | Stable `id`, `title`, brief `summary` and `items` |
| `items[]` | Stable `id`, `title`, supported `now`, unconfirmed `boundary` and `events` |
| `events[]` | `text` describing a change and a nonempty `refs` array of candidate IDs |

Use objects with both `zh-CN` and `en` for every copy field. Group changes by shared outcome. A matching project or date alone is insufficient. The import checks session, turn, timestamp and content. Review the interpretation separately. To exercise the full flow with temporary data, run `python3 -B scripts/check_recent_work.py --mock-only`.

Reading, preparing and exporting use no network or model. Both source packets and snapshots contain private information. Files are created with mode `0600`. Keep them out of repositories and shared folders.
