# Configuration & Environment Variables

> **English** | [简体中文](./zh/config-guide.md)

Agent Lens adapts to any local directory layout, port, or backup path without editing source code. All settings are loaded by `lens_data/settings.py` with **4-level precedence** and automatic hot reload (`mtime`-cached — saving `~/.config/agent-lens/settings.json` takes effect immediately without restarting).

## 1. Precedence Order

From highest to lowest priority:

```text
CLI arguments > Environment variables > ~/.config/agent-lens/settings.json > Built-in defaults
```

- The config file is completely optional; built-in defaults apply when it does not exist.
- Only specify the fields you want to override; everything else is deep-merged with built-in defaults.
- Fully backward-compatible with the legacy top-level `localSkillRoots` key.

---

## 2. Config File Reference (`~/.config/agent-lens/settings.json`)

Copy [settings.example.json](./examples/settings.example.json) to `~/.config/agent-lens/settings.json` and trim it to the keys you want to customize.

### `paths`: Core Paths

| Key | Default | Description |
| --- | --- | --- |
| `paths.codeRoot` | `"~/code"` | Default code root used for fallback workspace scanning and compact path display |
| `paths.storeDir` | `"~/.local/share/agent-lens/skill-store"` | Isolated store for externally installed skills (never point this at `~/.agents/` or `~/.gemini/`) |
| `paths.backupRoot` | `"~/.tmp/agent-lens-backups"` | Root directory for automatic timestamped backups before rule edits, skill upgrades, and Config Cleanup fixes |

### `workspaces`: Workspace Scanning & Grouping

| Key | Default | Description |
| --- | --- | --- |
| `workspaces.scanDirs` | `["~/code/learning", "~/code/person/*", "~/code/work/*", "~/code/work/*/*"]` | Workspace discovery glob templates (supports `~`, `{codeRoot}`, and `*`; parent container directories are recognized as workspaces when they contain `.git`, `AGENTS.md`, `GEMINI.md`, or `.agents`). Discovered Git repos also populate the multi-repo allowlist in **Tasks** |
| `workspaces.domainRules` | See default rules below | Ordered list of `{ "match": "...", "label": "..." }` rules matching a workspace's relative path or folder name to a domain badge |
| `workspaces.archivedDirNames` | `["_archive", "archive", "archived", ".archive"]` | Directory names skipped during workspace scanning and treated as stale targets by the `stale_permission` cleanup check |
| `workspaces.subdirMaxDepth` | `2` | Maximum recursion depth when scanning subdirectory skills (`{workspace}/{subdir}/.agents/skills`) |

Built-in default `workspaces.domainRules` (matching `lens_data/settings.py` and `settings.example.json`; replace with any labels you prefer):

```json
[
  { "match": "agent-lens", "label": "本地空间可观察工作台" },
  { "match": "learning", "label": "写作与方案空间" },
  { "match": "learning/*", "label": "写作与方案空间" },
  { "match": "person/*", "label": "个人工具与实验空间" },
  { "match": "work/*", "label": "工程研发仓库" }
]
```

### `localSkillRoots`: Local Skill Source Repositories (Top-Level Array)

| Key | Default | Description |
| --- | --- | --- |
| `localSkillRoots` | `[]` | Optional list of local skill source directories (for example `["~/code/person/my-skills"]`) used to discover and deduplicate installable skills in **Manage -> Skills**; **never bulk-scanned as installed skills** |

### `audit`: Config Cleanup Diagnostic Extensions

| Key | Default | Description |
| --- | --- | --- |
| `audit.extraDotfileLinks` | `[]` | Extra dotfile symlink paths appended to the `dangling_symlink` check and fix allowlist (built-in defaults already cover `~/.gitconfig`, `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, and `~/.gemini/GEMINI.md`) |
| `audit.localPathPrefixes` | `["/Users/", "/home/", "/Volumes/", "/tmp/", "/var/", "/opt/", "/etc/"]` | Absolute path prefixes recognized as local paths by `stale_permission` (including external volumes under `/Volumes/`) |

### `server`: Local Server Host & Ports

| Key | Default | Description |
| --- | --- | --- |
| `server.host` | `"127.0.0.1"` | Backend API bind address (keep on loopback `127.0.0.1` for security) |
| `server.port` | `4318` | Backend API port and `--prod` single-port listener |
| `server.webPort` | `5173` | Vite frontend dev-server port in development mode |

### `github`: Upstream Skill Installs & Update Checks

| Key | Default | Description |
| --- | --- | --- |
| `github.apiBase` | `"https://api.github.com"` | GitHub API base URL (supports GitHub Enterprise hosts) |
| `github.timeoutSec` | `15` | Per-request timeout in seconds for GitHub API calls |

### `limits`: Performance & Response Caps

| Key | Default | Description |
| --- | --- | --- |
| `limits.snapshotSessions` | `40` | Default number of recent root sessions returned by the snapshot endpoint |
| `limits.maxSnapshotSessions` | `500` | Maximum number of sessions a snapshot request may ask for |
| `limits.previewLines` | `100` | Default number of lines returned by the file preview endpoint (`GET /api/preview`, also supporting `startLine` offset) |
| `limits.maxPreviewLines` | `500` | Maximum number of lines allowed by the preview endpoint |
| `limits.gitTimeoutSec` | `5` | Timeout in seconds for local `git` subprocess probes (such as `.git/info/exclude` checks) |

---

## 3. Environment Variables

Environment variables override matching keys in `settings.json`, making them ideal for temporary port changes or injecting credentials:

| Variable | Setting Key | Description |
| --- | --- | --- |
| `AGENT_LENS_CODE_ROOT` | `paths.codeRoot` | Temporarily override the code root directory |
| `AGENT_LENS_STORE_DIR` | `paths.storeDir` | Temporarily override the isolated skill store path |
| `AGENT_LENS_BACKUP_ROOT` | `paths.backupRoot` | Temporarily override the automatic backup root |
| `AGENT_LENS_HOME` | `~/.agent-lens` | Override the task control-plane root directory (`ledger.db`, isolated `worktrees/`, and `locks/`) |
| `AGENT_LENS_EXECUTION_BACKEND` | `auto` | Override the default concrete execution engine (`desktop_native` or `headless_cli`) whenever a task spec or request uses `execution_backend: auto` |
| `AGENT_LENS_DESKTOP_MODEL` | `pro` | Model alias passed to Antigravity Desktop `CreateConversation` in `desktop_native` mode (defaults to `pro`) |
| `ANTIGRAVITY_LS_ADDRESS` | *(Desktop terminal)* | Loopback `host:port` of the local Antigravity `ConversationService`, automatically injected inside Antigravity Desktop's terminal (strictly validated to `127.0.0.1` / `localhost` / `[::1]`; never port-probed) |
| `ANTIGRAVITY_CSRF_TOKEN` | *(Desktop terminal)* | Loopback CSRF token sent as `x-antigravity-csrf-token` to `ConversationService` (automatically injected inside Antigravity Desktop's terminal; never logged, persisted, or echoed in reports) |
| `ANTIGRAVITY_PROJECT_ID` | *(Desktop terminal)* | Optional project ID passed as `projectId` to `CreateConversation` so Desktop Native runs attach to the active Desktop project |
| `AGENT_LENS_RUNNER_CMD` | `<repo>/scripts/bounty_runner.sh` | Override the `headless_cli` coding agent runner script executed inside each isolated task worktree (auto-defaults to the bundled `bounty_runner.sh` when unset; setting a custom command keeps `auto` resolution on `headless_cli`) |
| `AGENT_LENS_RUNNER_IDLE_TIMEOUT` | `900` (15m) | Default idle silence timeout in seconds before a quiet runner is stopped; overridden per task by YAML `idle_timeout_sec` or UI presets |
| `AGENT_LENS_RUNNER_MAX_TIMEOUT` | `7200` (2h) | Default hard runtime ceiling in seconds per attempt; overridden per task by YAML `max_timeout_sec` or UI Advanced Options |
| `AGENT_LENS_GATE_TIMEOUT` | `600` (10m) | Timeout in seconds for running the outer verification gate (`merge_gate_cmd` / `spike_smoke_cmd` / custom verify command) |
| `AGENT_LENS_NO_RESUME` | — | Set automatically to `1` on transient runner retries so the runner starts a clean turn instead of attaching `--continue` to a failed turn |
| `AGENT_LENS_HOST` | `server.host` | Override the backend bind address |
| `AGENT_LENS_PORT` | `server.port` | Override the backend API port |
| `AGENT_LENS_WEB_PORT` | `server.webPort` | Override the Vite dev port (Vite also accepts fallback `LENS_WEB_PORT` and proxy target `LENS_API_URL`) |
| `GITHUB_TOKEN` | — | Optional GitHub personal access token (PAT) to raise rate limits for skill installs and update checks; sent as `Authorization: Bearer` **only** to the configured `github.apiBase` host and never forwarded elsewhere |

---

## 4. UI Language, Task Spec Fields & Preflight Diagnostics

- **Bilingual UI (`EN | 中文`)**: Switch interactively from the top bar without remounting or losing open modals/form text, or open directly with `?lang=zh-CN` / `?lang=en`. The preference is persisted in browser `localStorage` (`tp-lens-locale`).
- **Task Markdown frontmatter**: Specs support `execution_backend: auto | desktop_native | headless_cli`, `execution_policy: turbo | auto | review`, `isolation_mode: best_effort | os_enforced`, `depends_on: [...]`, `max_strikes`, `idle_timeout_sec`, and `max_timeout_sec`. Requesting `desktop_native` when the Desktop bridge is unreachable fails fast with HTTP `503` (`desktop_native_unavailable`).
- **Preflight check (`./scripts/lens doctor`)**: Reports `desktop_native` status along with `desktopNativeAvailable`, `desktopProjectId`, and `defaultBackend` so you can confirm whether the current shell will auto-dispatch to Antigravity Desktop or `headless_cli`.

---

## 5. CLI Override Examples

CLI flags carry the highest precedence:

```bash
# Start single-port production mode against an external Git repository
./scripts/dev.sh --prod --repo /path/to/your-repo --host 127.0.0.1 --port 4320

# Run preflight doctor check (includes desktop_native bridge & defaultBackend check)
./scripts/lens doctor --repo /path/to/your-repo

# Dispatch a task with an explicit execution backend (auto | desktop_native | headless_cli)
./scripts/lens run --bounty .bounties/fix-parser.bounty.md --backend desktop_native --repo /path/to/your-repo

# Force Headless CLI even inside Antigravity Desktop's terminal, or pick a Desktop model
AGENT_LENS_EXECUTION_BACKEND=headless_cli ./scripts/dev.sh
AGENT_LENS_DESKTOP_MODEL=pro ./scripts/dev.sh

# Run the backend directly with custom code root and isolated skill store
python3 -m lens_data.server \
  --host 127.0.0.1 \
  --port 4320 \
  --code-root ~/workspace \
  --store-dir ~/.local/share/agent-lens/skill-store

# Start with a GitHub token to avoid anonymous rate limits
GITHUB_TOKEN=ghp_xxx ./scripts/dev.sh
```
