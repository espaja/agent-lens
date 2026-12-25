# Cleanup and recovery

[简体中文](zh/health-guide.md) · [Config](config-guide.md)

Open the issue count in Config. Check the file, scope, evidence and proposed action. An unused skill or matching rule text alone is not a reason to remove anything.

| Finding | What to check |
| --- | --- |
| Broken link or stale project | Confirm the target was removed. A disconnected disk or unavailable checkout can look missing. |
| Stale permission | Read the exact grant and target path. Check every entry before a batch change. |
| Skill link or manifest problem | Inspect the canonical directory and intended agent. A shared Claude directory can refer to the same files as Antigravity. |
| Duplicate skill | Compare source and local changes before syncing copies. Check which scope should win. |
| MCP or other configuration drift | Check the referenced executable, project and paths. Resolve advisory findings in their owning tool. |

Only findings with a supported fix offer a repair. Read the confirmation before proceeding. Keep any reported backup path. For a rule or hook, compare the backup with the current file, preserve newer edits and restore only the intended change. Refresh Config and verify the result with the owning agent. The default backup root is `~/.tmp/agent-lens-backups`.
