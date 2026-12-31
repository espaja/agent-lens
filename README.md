# Backread

[简体中文](README.zh-CN.md)

Backread brings local coding agents into one workbench. See what to resume, trace a failed call and find the rule or hook behind a project.

```sh
npm --prefix web ci
./scripts/dev.sh --prod
```

Open the address printed by the server, usually [localhost:4318](http://127.0.0.1:4318/). Add `?lang=zh-CN` for Simplified Chinese. [Setup and other launch modes](human/quickstart.md)

| View | What you can do |
| --- | --- |
| Overview `/` | Ask about local AI coding records. Select a recent session for a review, or enter a question first to ask about that session. The actions below the input open **Recent work** (`/?view=recent`), **Activity** or **Usage**. |
| Matters `/matters` | Check the latest conclusion and next action. Open **Findings**, **Evidence** or **Sessions** to read a source, or practice a question in the learning plan (`/matters?view=learning`). Attach a Goal Contract (`goals/<matter_code>.md`) to inspect side-effects. **Review practices** (`/matters?view=intake`) checks outside ideas against a registered project’s live `.backread.yaml`. Preview what to accept, leave out and verify before handing it off. |
| Sessions `/sessions` | See the agent, dates, elapsed time, requests and recorded usage. Select a period to read the exchanges. Check skills, related matters, **Run details** or the **Transcript** in place. Search hits and citations open the original turn. |
| Config `/manage` | Select a project and category to inspect rules, skill sources, hooks, plugins, context estimates or observers. Filter findings in Checkup (`/manage?view=checkup`) or send a historical regression proposal to Review practices for local inspection. |
| Guide `/guide` | Find an existing feature by name or symbol, inspect its source, review changed files and see what the local server is handling. |

Use **Look up records** or press `/` on another page to ask in place. Backread uses the selected session or asks you to choose. Questions combine built-in local views. They cannot start an agent, rescan or edit settings. [Examples and limits](human/quickstart.md#ask-about-a-session)

[Recent work](human/recent-work.md) loads on open and manual refresh, supporting local synthesis and private HTML exports. Overview → Activity polls recent events every 15 seconds while visible. The searchable archive updates when you choose Sync. Search and sync run without a model. Session review uses a compatible on-device model when installed to summarize nearby turns. Summaries stay on this computer. Click `?` in the top bar for the in-app Guide (`/guide`). [Data sources and replay](human/architecture.md)

The previous name was Agent Lens. Existing settings, databases, `AGENT_LENS_*` variables, `scripts/lens` and the installed `agent-lens` command remain compatible. No data migration is required.

## Adaptive workflow advice

Run `./scripts/backread workflow status` to inspect the default Codex, Antigravity, Pi and Claude Code rules. Preview with `./scripts/backread workflow enable`, then add `--apply` to opt in. Specify agent names such as `enable codex pi --apply` for a subset. Use `disable --apply` to remove the managed instructions while retaining unrelated edits and backups. Changes apply when the client reloads its instructions. Status checks files only.

On feature work, the enabled rule asks the lead to look up a few relevant decisions, known pitfalls and source files before editing. Try `./scripts/backread workflow auto --host codex --topic "learning retest"` in a trusted checkout. Use only short, non-sensitive terms. This advice reads project notes and eligible local matters. For conversation excerpts and commits, request [a deeper lookup](human/architecture.md#what-to-check-before-editing) separately. A new session normally needs no manual brief.

Routine work stays inline. For broad reviews, competing causes, independent deliverables or high-impact changes, the lead asks the host to run bounded read-only subagents using its existing provider and permissions. The lead chooses scopes, checks important findings independently and remains the sole writer. Host model usage can increase. Backread itself never launches agents, schedules jobs or grants tool permissions. An explicit opt-out takes priority.

For example, `./scripts/backread workflow review risk --scope` inspects Git metadata in a trusted checkout. The lead can choose `--workers 0` through `3`. Use the returned `close` invocation in the same directory and thread within 24 hours. Report each worker, primary check and distinct cross-check. For drift, repeat affected checks and supply the new stamp and result. Use `--blocked` for failed gates or unavailable tools. Missing evidence and blockers return nonzero. `accounted` describes coverage only. Review findings and failing checks still need explicit reporting.

Codex verifies direct native child IDs or paths and nonempty turn completion against local logs. The other hosts report their own worker results. Check descriptions are self-reported. Scope stamps only signal likely changes and exclude ignored files, submodule internals and committed branch diffs. Host compliance is instruction-based. No stop hook is installed.

## Reference

- [Configuration](human/config-guide.md) · [Cleanup and recovery](human/health-guide.md) · [FAQ](human/faq.md)
- [Interface](DESIGN.md) · [Repository instructions](AGENTS.md)
- [Install the Git hooks](human/quickstart.md#git-checks) for fast local checks. Run `./.harness/merge_gate.sh` for full acceptance. Run `./scripts/backread --help` for CLI commands, `./scripts/backread checkup --help` for deterministic weekly environment & AI governance checkups, `./scripts/backread intake --help` for external practice reviews, `./scripts/backread goal <m-xxxx>` for agent goal handoffs, `./scripts/backread usage` for terminal usage stats, or `./scripts/backread menubar` (macOS 14+ with Xcode Command Line Tools; or `Backread Menu Bar.command` in a checkout) to run the native monitor independently. Local macOS servers also start it automatically. Pass `--no-menubar` for a web-only launch.
