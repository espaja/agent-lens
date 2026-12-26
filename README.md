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
| Overview `/` | Opens **Recent work** by default to read recent progress and open the sessions behind each change. Switch to **Activity** (`/?view=activity`) for 15-second live polling, attention triage, and tool-call traces, or **Usage** (`/?view=usage`) for local token, cost, heatmap, and quota analytics. |
| Matters `/matters` | Check the next action, inspect earlier decisions and sources, attach an optional Goal Contract (`goals/<matter_code>.md`), review four-dimension passive side-effects, open **Absorption review** (`/matters?view=intake`) to run default-reject external article/repo evaluations against a target project's live `.backread.yaml`, and copy an agent handoff. Replay citations, absorption evaluations and side-effect attributions stay separate from reviewed matters. |
| Sessions `/sessions` | Sync and search local conversations. Link a turn to a matter or inspect diagnostics. |
| Config `/manage` | Find rules, skills, hooks, plugins and MCP servers. Review scope and changes before writing. |

[Recent work](human/recent-work.md) loads on open and manual refresh, supporting local synthesis and private HTML exports. Overview → Activity polls recent events every 15 seconds while visible. The searchable archive updates when you choose Sync. Browsing and syncing do not invoke a model. Click `?` in the top bar for the in-app Guide (`/guide`). [Data sources and replay](human/architecture.md)

The previous name was Agent Lens. Existing settings, databases, `AGENT_LENS_*` variables, `scripts/lens` and the installed `agent-lens` command remain compatible. No data migration is required.

## Reference

- [Configuration](human/config-guide.md) · [Cleanup and recovery](human/health-guide.md) · [FAQ](human/faq.md)
- [Interface](DESIGN.md) · [Repository instructions](AGENTS.md)
- [Install the Git hooks](human/quickstart.md#git-checks) for fast local checks. Run `./.harness/merge_gate.sh` for full acceptance. Run `./scripts/backread --help` for CLI commands, `./scripts/backread intake --help` for external solution absorption reviews, `./scripts/backread goal <m-xxxx>` for agent goal handoffs, `./scripts/backread usage` for terminal usage stats, or `./scripts/backread menubar` (macOS 14+ with Xcode Command Line Tools; or `Backread Menu Bar.command` in a checkout) for the native macOS menu bar monitor.
