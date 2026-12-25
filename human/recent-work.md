# Recent work

On macOS, double-click `Backread.command` in the checkout and leave its window open. Chrome opens the local app. Under Overview → Recent work, select a project to jump to a bookmarkable section.

Read the current result alongside what remains uncertain. A comparison can separate delivery from adoption. A timeline can explain changes, and a simple update can stay in prose. Click an underlined phrase or a change with an arrow to open the full conversation at the exact turn. Page in either direction and return to the same phrase. Timeline switches the group to chronological order. The session count expands to show all cited turns by conversation. A single item can span sessions and a session can cover several items. Changed or missing sources are flagged and never silently replaced.

Activity retains tool traces and the original priorities. Reading never updates the matter ledger, attention markers or conversation archive. A reported delivery alone does not establish receipt, approval or merge.

## Read locally

In a checkout, install dependencies once with `npm --prefix web ci`. Use `./Backread.command` for the full app. Run the following commands for a separate offline copy with filtered excerpts under each change. Full conversations and configuration require the local app.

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

## Compose a reading from the same facts

An optional private `recent-work.a2ui.json` lives beside the installed plan. Use mode `0600`. Set `revision` to the SHA-256 hex digest of the exact bytes of the installed `recent-work.json`. Set `messages` to a list of A2UI 1.0 `updateComponents` messages, at most one per item, with the item ID as `surfaceId`. Loading, refreshing and changing language require no model calls. Recompose after changing the facts. Stale or invalid layouts fall back to text.

- Compose a tree from `root` using `Stack`, `Compare`, `Steps`, `Timeline`, `Fold` and `Fact`. Include each fact once. Keep `/now` and `/boundary` visible. Number `/event0` and later changes by the time of their last citation.
- Bind each fact's `text` to a path such as `{"@path":"/now"}`. Optional `marks` on the summary use separate Unicode code point ranges `[start,end)` per language and zero-based `event` and `source` indices within that item. Sort sources by time. The layout can only reference existing citations. It cannot provide URLs, actions or new facts.
- Review the meaning of each link. The client checks structure and indices, and the server checks revision and source identity. See `web/src/utils/readingLayout.ts` and `web/src/components/ReadingSurface.tsx`.
