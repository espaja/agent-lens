# Run Backread

[简体中文](zh/quickstart.md) · [Home](../README.md)

Use Git, Python 3.9 or newer, Node.js and npm. The backend uses the Python standard library. Compressed Codex transcripts require `zstd`.

From the checkout, run `npm --prefix web ci` once. Pick one launch mode.

| Command | Use |
| --- | --- |
| `./scripts/dev.sh --prod` | Serve the built UI and API together. Builds missing or stale web assets. |
| `./scripts/dev.sh` | Run the API and Vite development server. Open the printed web address. |
| `./scripts/dev.sh --prod --repo /path/to/repo` | Select another local Git repository. |
| `./scripts/dev.sh --prod --mock-only` | Inspect sample data in a source checkout. |

Default API and development ports are 4318 and 5173. The launcher can select free ports. Specify `--port` or `--web-port` to require a particular port.

## macOS menu bar

On macOS 14 or newer, starting a local server with `Backread.command`, `./scripts/dev.sh` or `./scripts/backread serve` also starts a menu bar monitor. The first build needs the Xcode Command Line Tools. The web app remains available if the monitor cannot start. Mock, SSH, CI and isolated home launches skip it. Use `--no-menubar` for one launch or set `AGENT_LENS_NO_MENUBAR=1`.

The Backread icon shows the number of active local sessions when space permits. On a quiet day, the popover shows a single **No reminders** line, up to three recent sessions and a usage summary. Click a session for its latest recorded turn. Expand the summary to change the period or inspect quotas. **Open usage** carries the period, currency and language into the browser and preserves your saved browser defaults. Use the gear for display options.

The menu bar and Usage check recent task evidence for Antigravity. Opening the app or viewing an empty conversation is insufficient. After five minutes without evidence a task leaves the live list. A long, quiet job may still be running in the original app.

An exclamation bubble counts sessions with a permission or input request under **Needs your input**, once per session. Backread waits at least six seconds before showing a request. After three minutes the request moves to the gray **Needs verification** section and stops contributing to the badge. Click either entry to read the original turn. Respond in the agent app. A matching result or end event removes the entry on the next check. A quiet icon alone cannot confirm that everything was handled.

Each request needing input has its own turn link. Older requests start collapsed behind a count. When only unverified requests remain, the popover previews one, prioritizing command warnings. Expand the group to see the first six. Choose **Show more** to load up to twelve more at a time. Larger groups have a search field for title, project, agent, tool or turn. Search leaves incoming requests visible. Click the top heading to jump back to them, or **Collapse** to return to the summary. Reopening the popover clears the search. **Activity** opens the web queue, including history and diagnostics.

If an observer misses an end signal, Backread can still clear the reminder from the menu bar, Attention and Ignored when the original conversation confirms that exact request ended. A tool starting, a similar command or a later reply leaves the request under **Needs verification**. The next request in the session is checked independently.

In **Overview → Activity**, each waiting request has its own **View turn** button. Select the title to check the evidence. Activity keeps pending requests and important warnings visible even if they fall outside your filters. Expand **Needs verification** or **For review** for lower-priority records. If these are the only reminders, you see the first one immediately. **Other activity** (**Other** on narrow screens) contains routine updates.

Matters with a blocker or a follow-up due appear before recent sessions. Other suggestions appear under **Pick up where you left off** below the sessions. Use **Filter** beside recent sessions to narrow them by agent or error history. Select a session with errors to see the cause, exit code and any matching retry. **Recent calls** opens the call strip.

A successful retry applies to that command alone. If the outcome is unclear, open **View turn** to check what the agent delivered. **Back to activity** restores the filters and selected error. If something is missing, **Copy follow-up** prepares a question to paste into the original session. It sends nothing and runs no commands.

If the agent still needs you, open **History & health → Recently auto-cleared** (**Cleared** on narrow screens). The list covers the past 24 hours across workspaces, measured from the matching log entry. Expand a record to check the request time, clearance time and reason. Choose **Restore for review** there or on the original turn to return just this reminder to **Needs verification** without a badge.

Backread keeps a small local clearance record without conversation text, session titles or commands. If the original log is deleted or changed, the list still shows when and why the reminder was cleared. An unavailable turn has no link. An existing bookmark can still restore the reminder without opening another turn. **Check again** can reopen the original once it passes verification. Backread cannot reconstruct a clearance if the source disappeared before the service first verified it.

The same log evidence cannot immediately clear a restored reminder. A new matching result can. Once the observer confirms the end, the request leaves the recovery list. The 24-hour limit applies to history. A reminder you restored stays under **Needs verification** after that window ends.

When history expires, Backread discards the clearance record. If the original log is missing and the observer still has only an opening event, Activity can show that old event again under **Needs verification** with its original time. It has no badge or turn link.

Choose **Ignore once** on a gray request in the menu bar, Activity or the original turn. Backread hides only that reminder, even after a restart. You have 10 seconds to undo. The agent still needs your decision if it is waiting. New requests in the same session can still alert you.

On the web, **Overview → Activity** offers **Bulk ignore** when at least two unverified permission or input requests match the filters. Check individual requests or select the number shown, then choose **Ignore selected**. Newly loaded and incoming requests start unchecked, even in the same turn. Changing filters clears checks outside the new scope. **Cancel** leaves reminders unchanged.

Backread skips requests that ended or changed before saving. **Undo** is available for 10 seconds and restores only requests this batch actually hid that are still eligible.

After the 10-second undo window, open **Overview → Activity → History & health → Ignored** on the web. Find the original workspace, turn and time, then select **Restore**. The reminder returns to **Needs verification** without raising the badge. When the original can be verified, the confirmation links to it. Requests leave the list automatically when a matching end event arrives.

If the end event never arrives, choose **Remove…** beside the ignored reminder. Check the agent, workspace, turn, tool and time before choosing **Remove permanently**. This cannot be undone. It leaves the original conversation and the agent’s request untouched. New requests in that session can still alert you. With five or more ignored reminders, search the list or select **Oldest first** to find earlier requests.

Permission and input alerts require the corresponding local observer. Check **Config → Hooks**. For Codex, review and trust the installed hooks in **Settings → Hooks** or `/hooks`. **Recent questions** shows short-lived log entries without changing the icon. Failures, loops and goal alerts stay in **Overview → Activity**.

One monitor follows the most recently started local server, including its selected ports. Stopping that server closes its monitor. Quitting the monitor leaves the server running. Run `./scripts/backread menubar` for standalone monitoring or `./scripts/backread menubar --stop` to quit it.

## Is the agent still waiting?

Open **Overview → Activity → History & health → Observer health** or **Config → Hooks**. Expand **View evidence** for an agent to see what Backread could match. Activity links to the original turn only while that exact request is still in Attention.

| Diagnosis | What to do |
| --- | --- |
| May need you | A recent request matches its conversation. Check the dialog in the agent app. Backread cannot see it directly. |
| Needs verification | The request is old or the evidence is ambiguous. A long wait alone says nothing about a lost callback. |
| Progress recorded | Execution started, a result just arrived or this agent normally ends the observation later. Wait for the next check. |
| Result only in log | The conversation records an outcome, but no matching observer end was found after 60 seconds. Check the hook setup if the pattern repeats. |

**View evidence** shows when a matching log entry cleared the reminder. The 60-second grace period applies only to checking observer delivery. Configuration and delivery are checked separately. An idle agent may have no samples. A diagnostic never approves a request, changes a badge or installs a hook.

## First visit

Use the gear in the top bar for language and appearance. On Overview, select a recent session to open its review. To ask about a session, enter a question before choosing it. The actions below the question open recent work, activity and usage.

The review summarizes each request and how the assistant responded. Select a period on the timeline to see only the replies recorded in it. Replies that continued after midnight stay with the original request. Select a summary for its **Transcript** or a call count for **Run details**. Switch back to **Review** to keep your place. **Continuous reading** opens the full conversation. Search results and citations go directly to their original turn.

On a Mac with the [local model](architecture.md) installed, summaries appear as you scroll and are saved on your computer. The first turn can take a few seconds. A summary can miss details. Open the original to verify it, even while generation is pending or unavailable.

When a session records context compactions, the total appears beside the session dates. Select the count to see the affected turns and times. Select a day for its own count. A missing count does not establish that the agent never compacted its context.

Select the count on a turn or a specific time to compare each compaction. For Codex, the compaction request input, the first context estimate afterward and the next model input are three separate token readings. Search for a request by keyword or turn number to check its original wording across those events. You can copy the request and read matching local replies. An encrypted summary may contain decisions that have no visible copy. A text match alone cannot establish whether the agent followed a request.

Session span includes gaps between turns. Recorded time may include pauses during a turn. Model requests are deduplicated usage records. One user request can trigger many of them. A dash means data is missing, and ≥ marks a lower bound. Estimated costs use local prices. A reply does not establish that a tool succeeded.

Hover over a skill, focus it with the keyboard or tap it for a description. Backread can suggest an active matter with a matching project or title. Choose **Link** to associate the session. Opening or dismissing the suggestion leaves the matter unchanged.

### Ask about a session

Ask “What happened in this session?” on the home page or press `/` from a selected session. If the browser has no session ID, pick the conversation by title, timestamp or ID. A link to `/?view=run&session=<encoded-session-id>` opens the timeline directly. Use the full discovery ID including its provider prefix, for example `codex%3A` followed by the UUID.

- Select a turn and ask “How many MCP calls?” or “Which commands failed?” Ask about the whole session to reset the range. Compare two turns with “Compare turns 3 and 4”.
- Open a call for its recorded result and parent or children. One wrapper can contain several actions. Never add the two totals. Missing receipts remain unknown. Read and context evidence are separate from calls.
- Use “Which checks were incomplete?” for the saved findings, or “Why is Config slow?” for fresh request timings. Timing includes transfer and decoding. It excludes rendering. Questions never start a scan.

English and Simplified Chinese questions select a limited set of local views. They do not call a language model. The history of up to twelve questions lives in this view. Quotes labeled Reply or Update reflect what the assistant said. Verify a turn with **Read source** when available.

### Browse the records

Open **Recent work** at `/?view=recent`. In **Activity** (`/?view=activity`), inspect requests that need attention or select a session to check a call. In **Usage**, pick cost, requests or tokens to change the chart and ranking together. Choose a model, workspace or agent to narrow the records. Select a request to see details in its row. Back to usage restores your filters and page, and selects the same request if it is still on that page.

Use **Sync** in Sessions to update the searchable archive. In Matters, read the current findings, check the history or open a source under **Sessions**. **Back to matters** restores your place. An optional Goal Contract lets you prepare a handoff and observe worktree changes. In Config, check the project before editing and use the source selector to distinguish active skills from cached files. Open `?` in the top bar for the Guide (`/guide`).

## Find existing work and check the evidence

Open `?` and look up a feature or function such as `record_practice`. Inspect the decision, counterexample and current source, or open the feature. **Review changes** shows which edited files match a note and what still needs inspection. **Live activity** shows the local server, reminder worker and up to five of its latest 16 completed requests. Status and health checks are excluded. Reading a Checkup snapshot starts no scan. This view cannot establish whether an agent is running.

In **Config → Checkup**, choose **Evaluate practice** to bring the regression proposal into Matters. Select a registered target or register its project profile. Review the input locally. Opening the draft never sends it to a model.

In Sessions, Codex groups events by input, so a long task can have several follow-ups. Keep outer calls separate from inner actions. Commands belong to the turn that started them, with exits reported separately. Rule context, skill reads and script requests have separate counts. A recorded plugin ID takes precedence over today's catalog. The latter only establishes a link. Filter by an exit, wrapper or resource, then select a turn to verify its original text. Opening a Codex session for review reads up to 512 MiB of the decompressed log. Standard diagnostics read up to 64 MiB. Missing receipts, transformed results and truncation can leave counts incomplete.

## Start learning from a work question

Use **Link to matter → Save for practice** on a conversation turn. Or add a topic in **Matters → Learning plan**, choose a method and link a project. Write your explanation or describe where you got stuck. Compare with previous answers, then record the help you used. Requesting history early or editing after reviewing it disables the unaided grade for that attempt. Self-assessment never closes a matter.

The first save can schedule tomorrow's review. You can opt out. A retry counts toward the preceding method only for consecutive attempts on the same matter with identical question text on a later local date. Answers remain in the local ledger and its backups, outside general matter lists, handoffs and sync output.

If the [workflow rule](../README.md#adaptive-workflow-advice) is enabled, the lead normally retrieves useful project notes as needed. For original user excerpts and commits, run `./scripts/backread brief --topic intake` in the checkout. Use `./scripts/backread brief --changes` to select [review notes](architecture.md#what-to-check-before-editing) by changed path. Neither command runs historical code.

## Goal handoff CLI

Use `backread goal <m-xxxx>` to inspect or generate read-only handoff prompts for Antigravity, Claude Code, Codex, Pi or Generic agents. Backread never launches runs or executes suggested verification commands.

```sh
./scripts/backread goal m-a1b2 --init
./scripts/backread goal m-a1b2 --agent claude --tier minimal
./scripts/backread goal m-a1b2 --path
./scripts/backread goal m-a1b2 --copy --agent codex --tier guarded
```

Default invocation prints the prompt without modifying files; `--init` idempotently creates `${XDG_DATA_HOME:-~/.local/share}/agent-lens/goals/<matter_code>.md`; `--inline` embeds the Markdown body for sandboxed agents; `--allow-local-only` explicitly overrides the `local_only` matter guard.

## Git checks

Run `./scripts/install_hooks.sh` in a checkout to install or update the repository hooks. The installer backs up its previous hooks and refuses to replace unrelated hooks or custom hook paths. The checks use local web dependencies and `ast-grep`.

| Operation | Checks |
| --- | --- |
| Local commit | Check protected paths, privacy and artifacts, Python syntax, static rules, both TypeScript projects and a small offline test suite. |
| Push | Build the proposed trees and run broader regression tests. Identical trees are checked once. |
| Merge or host release | Run `./.harness/merge_gate.sh` with the complete test suite and browser smoke checks. |

Local checks read the staged tree. Ordinary unstaged edits stay out of the check. Protected paths are also checked for unstaged or untracked changes. Non-interactive or automated runs cannot grant themselves an exemption by staging a protected edit.

For a merge commit, the hooks check the proposed result. A manual retry with `MERGE_HEAD` also requires full verification. Standard fast-forwards use Git’s prepared reference updates. They need a Git version with the `reference-transaction` hook. A Git host or another checkout needs its own enforcement. When loopback binding or browser automation is unavailable, full acceptance remains incomplete and blocks delivery. See `.gate_artifacts/last_gate_report.json`. Local checks leave that report intact.

## Standalone installation

`./scripts/backread release:host` runs full acceptance, then installs the verified build under `${AGENT_LENS_HOME:-~/.agent-lens}/host`. To try a separate install, pass `--home /path/to/installation`. Start `host/bin/backread serve --repo /path/to/repo` under that directory. The release excludes sample fixtures. The legacy `--skip-build` option cannot skip verification.

| Capability | Source checkout (`./scripts/backread`) | Installed host (`host/bin/backread`) | Notes |
| --- | --- | --- | --- |
| Workbench (`serve`), `goal`, `profile`, `recent`, `usage`, `matters`, `sync-sessions`, `replay` | Yes | Yes | Installed host serves prebuilt `web/dist` without Node.js. |
| Native menu bar (`menubar`) | Yes | Yes | Requires macOS 14+ and `swiftc` (`xcode-select --install`). `Backread Menu Bar.command` is checkout-only. |
| `--mock-only`, `release:host`, `./.harness/merge_gate.sh` | Yes | No | Source-checkout only (mock fixtures and acceptance harness are excluded from releases). |
