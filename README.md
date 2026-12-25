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
| Overview `/` | Read recent work and open the sessions behind each change. Switch to Activity to inspect priorities and tool calls, or Usage (`/?view=usage`) for local token, cost, heatmap, and quota analytics. |
| Matters `/matters` | Check the next action, inspect earlier decisions and sources, and copy a handoff. Replay citations stay separate from reviewed matters. |
| Sessions `/sessions` | Sync and search local conversations. Link a turn to a matter or inspect diagnostics. |
| Config `/manage` | Find rules, skills, hooks, plugins and MCP servers. Review scope and changes before writing. |
| Tasks `/tasks` | Run work in isolated Git worktrees and review checks, logs and diffs before merging. |

[Recent work](human/recent-work.md) supports local synthesis and private HTML exports. Overview reads recent events while open. The searchable archive updates when you choose Sync. Browsing and syncing do not invoke a model. [Data sources and replay](human/architecture.md)

The previous name was Agent Lens. Existing settings, databases, `AGENT_LENS_*` variables, `scripts/lens` and the installed `agent-lens` command remain compatible. No data migration is required.

## Reference

- [Configuration](human/config-guide.md) · [Cleanup and recovery](human/health-guide.md) · [FAQ](human/faq.md)
- [Interface](DESIGN.md) · [Repository instructions](AGENTS.md)
- [Install the Git hooks](human/quickstart.md#git-checks) for fast local checks. Run `./.harness/merge_gate.sh` for full acceptance. Run `./scripts/backread --help` for CLI commands, `./scripts/backread usage` for terminal usage stats, or `./scripts/backread menubar` (or `Backread Menu Bar.command`) for the native macOS menu bar monitor.
