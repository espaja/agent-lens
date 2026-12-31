# Configuration

[简体中文](zh/config-guide.md) · [Home](../README.md)

Use Config to select the global library or a project. Search by file, rule text, skill name or hook command. In Rules or Hooks, **Include other projects** widens the list. Check the path before editing. Identical content in separate files may apply to different agents.

| Item | Sources and actions |
| --- | --- |
| Rules | Global Gemini, Claude and Codex instructions. Project `AGENTS.md`, `AGENTS.override.md`, `GEMINI.md`, `CLAUDE.md`, `.claude/CLAUDE.md` and Markdown in `.agents/rules/`. Inspect or edit individual files. |
| Skills | Inspect mounted skills and the library. Codex built-ins and cached plugin skills appear in a separate read-only list. Cached files may be inactive. Preview a source before installing. Check the agent and global, project or subdirectory scope before applying. |
| Hooks | Inspect event, matcher, path and command. Supported JSON files include Claude settings, Gemini settings, Antigravity configuration, `.agents/hooks.json` and `.codex/hooks.json`. Review the replacement command before saving. |
| Plugins and MCP | Inspect the configuration reported by the local adapters. |

Backread does not run commands when you edit a hook. Its agent may run the new command on the next matching event. Redacted commands, links and unsupported entries are read-only. Check the backup path after saving.

## Workbench settings

Use only the keys you need from [settings.example.json](examples/settings.example.json) in `~/.config/agent-lens/settings.json`. The defaults live in [settings.py](../lens_data/settings.py). CLI arguments take precedence over environment variables, then JSON and defaults. Restart for changes to ports or roots.

| Key | Purpose |
| --- | --- |
| `paths.codeRoot`, `workspaces.scanDirs` | Base directory and patterns for finding projects. Include repositories outside the default layout explicitly. |
| `workspaces.archivedDirNames`, `subdirMaxDepth`, `domainRules` | Exclusions, nested skill discovery depth and project labels. |
| `paths.storeDir`, `paths.backupRoot` | Installed skill store and configuration backups. Keep these separate from skill mounts. |
| `localSkillRoots` | Local source directories. A source alone is not an installation. |
| `server.host`, `server.port`, `server.webPort` | Local API and development server addresses. Keep the API on loopback. |
| `observability` | Structured log level, file/stderr toggles, rotation limits, slow-request threshold (`slowRequestMs`), and opt-in local-only telemetry (`telemetryEnabled`). |
| `limits`, `audit`, `github` | Preview and diagnostic limits, extra checks and GitHub client options. |

Path overrides are `AGENT_LENS_CODE_ROOT`, `AGENT_LENS_STORE_DIR` and `AGENT_LENS_BACKUP_ROOT`. Server overrides are `AGENT_LENS_HOST`, `AGENT_LENS_PORT` and `AGENT_LENS_WEB_PORT`. Observability overrides are `AGENT_LENS_LOG_LEVEL`, `AGENT_LENS_LOG_FILE`, `AGENT_LENS_LOG_STDERR`, `AGENT_LENS_LOG_FORMAT` (`text` or `json`), `AGENT_LENS_SLOW_REQUEST_MS` and `AGENT_LENS_TELEMETRY`, plus server CLI flags `--log-level`, `--no-log-file`, `--telemetry` and `--no-telemetry`. Runtime state directory override is `AGENT_LENS_HOME`. Supply GitHub credentials through the environment. Keep secrets out of settings examples.
