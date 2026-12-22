# 配置与环境变量指南

> [English](../config-guide.md) | **简体中文**

Agent Lens 无需修改源码即可适配任意本机目录结构、端口与备份路径。所有配置统一由 `lens_data/settings.py` 加载，支持 **4 级优先级覆盖** 与配置文件热重载（按文件 `mtime` 缓存，保存 `~/.config/agent-lens/settings.json` 后无需重启即自动生效）。

## 1. 配置优先级

由高到低依次生效：

```text
命令行参数（CLI） > 环境变量 > ~/.config/agent-lens/settings.json > 内置默认值
```

- 配置文件为纯可选：不存在时全部使用内置默认值。
- 仅需填写你要覆盖的局部字段，其余字段会自动与内置默认值深度合并。
- 完全向后兼容旧版顶层 `localSkillRoots` 字段。

---

## 2. 配置文件结构（`~/.config/agent-lens/settings.json`）

可以直接复制 [settings.example.json](../examples/settings.example.json) 到 `~/.config/agent-lens/settings.json` 按需精简。

### `paths`：核心路径

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `paths.codeRoot` | `"~/code"` | 默认代码根目录，用于回退扫描与展示路径缩写 |
| `paths.storeDir` | `"~/.local/share/agent-lens/skill-store"` | 外部技能隔离仓库路径（严禁指向 `~/.agents/` 或 `~/.gemini/`） |
| `paths.backupRoot` | `"~/.tmp/agent-lens-backups"` | 规则编辑、技能升级与配置清理前自动留存时间戳备份快照的根目录 |

### `workspaces`：工作区扫描与分组

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `workspaces.scanDirs` | `["~/code/learning", "~/code/person/*", "~/code/work/*", "~/code/work/*/*"]` | 工作区扫描路径模板（支持 `~`、`{codeRoot}` 占位符与通配符 `*`；父级容器目录仅在包含 `.git`、`AGENTS.md`、`GEMINI.md` 或 `.agents` 时才会识别为工作区）。发现的 Git 仓库同时构成 **任务** 页的多仓库白名单 |
| `workspaces.domainRules` | 见下方默认规则 | 工作区领域标签匹配数组，每项为 `{ "match": "...", "label": "..." }`，按顺序匹配工作区相对路径或目录名 |
| `workspaces.archivedDirNames` | `["_archive", "archive", "archived", ".archive"]` | 归档目录名列表；命中后跳过工作区扫描，同时作为 `stale_permission` 配置清理的过期目录判定依据 |
| `workspaces.subdirMaxDepth` | `2` | 工作区子目录技能（`{workspace}/{subdir}/.agents/skills`）的最大递归扫描深度 |

默认 `workspaces.domainRules`：

```json
[
  { "match": "agent-lens", "label": "本地空间可观察工作台" },
  { "match": "learning", "label": "写作与方案空间" },
  { "match": "learning/*", "label": "写作与方案空间" },
  { "match": "person/*", "label": "个人工具与实验空间" },
  { "match": "work/*", "label": "工程研发仓库" }
]
```

### `localSkillRoots`：本地技能源目录（顶层数组）

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `localSkillRoots` | `[]` | 可选的本地技能源仓库目录列表（如 `["~/code/person/my-skills"]`），用于在「管理 -> 技能」安装或查重时发现本地源技能，**不会被误扫为已安装技能** |

### `audit`：配置清理扩展项

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `audit.extraDotfileLinks` | `[]` | 追加到 `dangling_symlink` 检查与一键修复白名单中的额外点文件软链路径（内置已覆盖 `~/.gitconfig`、`~/.claude/CLAUDE.md`、`~/.codex/AGENTS.md`、`~/.gemini/GEMINI.md`） |
| `audit.localPathPrefixes` | `["/Users/", "/home/", "/Volumes/", "/tmp/", "/var/", "/opt/", "/etc/"]` | `stale_permission` 用于识别本机绝对路径的前缀列表（支持外接卷 `/Volumes/` 等） |

### `server`：本机服务地址与端口

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `server.host` | `"127.0.0.1"` | 后端 API 监听地址（安全建议保持本机回环 `127.0.0.1`） |
| `server.port` | `4318` | 后端 API 与 `--prod` 单端口模式监听端口 |
| `server.webPort` | `5173` | 开发模式下 Vite 前端开发服务器监听端口 |

### `github`：上游技能安装与更新检测

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `github.apiBase` | `"https://api.github.com"` | GitHub API 基础地址（兼容企业自建地址） |
| `github.timeoutSec` | `15` | GitHub API 单次请求超时秒数 |

### `limits`：性能与响应上限

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `limits.snapshotSessions` | `40` | 快照接口默认返回的近期根会话条数 |
| `limits.maxSnapshotSessions` | `500` | 快照接口允许请求的最大会话条数上限 |
| `limits.previewLines` | `100` | 文件预览接口（`GET /api/preview`，支持 `startLine` 起始行偏移）默认读取行数 |
| `limits.maxPreviewLines` | `500` | 预览接口允许请求的最大行数上限 |
| `limits.gitTimeoutSec` | `5` | 本机 `git` 子进程探测（如 `.git/info/exclude` 检查）的超时秒数 |

---

## 3. 环境变量一览

环境变量会覆盖 `settings.json` 中的对应字段，适合临时切换端口或注入敏感令牌：

| 环境变量 | 对应配置项 | 说明 |
| --- | --- | --- |
| `AGENT_LENS_CODE_ROOT` | `paths.codeRoot` | 临时覆盖代码根目录 |
| `AGENT_LENS_STORE_DIR` | `paths.storeDir` | 临时覆盖外部技能隔离仓库路径 |
| `AGENT_LENS_BACKUP_ROOT` | `paths.backupRoot` | 临时覆盖自动备份目录 |
| `AGENT_LENS_HOME` | `~/.agent-lens` | 覆盖任务控制平面状态根目录（包含 `ledger.db`、隔离 `worktrees/` 与 `locks/`） |
| `AGENT_LENS_EXECUTION_BACKEND` | `auto` | 当任务规格或请求使用 `execution_backend: auto` 时，强制指定默认具体执行引擎（`desktop_native` 或 `headless_cli`） |
| `AGENT_LENS_DESKTOP_MODEL` | `pro` | `desktop_native` 模式调用 Antigravity 桌面 `CreateConversation` 时使用的模型别名（默认 `pro`） |
| `ANTIGRAVITY_LS_ADDRESS` | *（桌面内置终端注入）* | 本机 Antigravity `ConversationService` 的回环地址 `host:port`（严格校验 `127.0.0.1` / `localhost` / `[::1]`，绝不做端口探测） |
| `ANTIGRAVITY_CSRF_TOKEN` | *（桌面内置终端注入）* | 调用 `ConversationService` 所需的 `x-antigravity-csrf-token` 校验令牌（由桌面内置终端自动注入；绝不写入日志、落盘或错误回显） |
| `ANTIGRAVITY_PROJECT_ID` | *（桌面内置终端注入）* | 可选项目 ID，作为 `projectId` 传入 `CreateConversation`，使桌面原生任务挂载到当前桌面项目下 |
| `AGENT_LENS_RUNNER_CMD` | `<repo>/scripts/bounty_runner.sh` | 覆盖 `headless_cli` 模式下隔离工作树内调用的编码代理执行脚本（未设置时自动回退至内置 `bounty_runner.sh`；配置自定义脚本时 `auto` 会保持走 `headless_cli`） |
| `AGENT_LENS_RUNNER_IDLE_TIMEOUT` | `900`（15 分钟） | 执行器默认静默空闲超时秒数；可按任务通过 YAML `idle_timeout_sec` 或界面预设覆盖 |
| `AGENT_LENS_RUNNER_MAX_TIMEOUT` | `7200`（2 小时） | 单轮尝试默认硬时间上限秒数；可按任务通过 YAML `max_timeout_sec` 或界面高级选项覆盖 |
| `AGENT_LENS_GATE_TIMEOUT` | `600`（10 分钟） | 外层校验门禁（`merge_gate_cmd` / `spike_smoke_cmd` / 自定义校验命令）的超时秒数 |
| `AGENT_LENS_NO_RESUME` | — | 瞬时执行错误自动重试时由引擎设为 `1`，避免 `--continue` 继续附着到异常中断的上一轮会话 |
| `AGENT_LENS_HOST` | `server.host` | 覆盖后端监听地址 |
| `AGENT_LENS_PORT` | `server.port` | 覆盖后端监听端口 |
| `AGENT_LENS_WEB_PORT` | `server.webPort` | 覆盖前端开发端口（Vite 同样兼容 `LENS_WEB_PORT` 与代理地址 `LENS_API_URL`） |
| `GITHUB_TOKEN` | — | 可选的 GitHub 个人访问令牌（PAT），用于提升安装与更新检测限额；仅在请求所配置的 `github.apiBase` 主机时附加 `Authorization: Bearer` 请求头，绝不向其他主机泄露 |

---

## 4. 界面语言、任务规格字段与预检诊断

- **双语界面（`EN | 中文`）**：点击顶栏切换按钮即可原地响应式切换，不丢失已打开弹窗、未提交表单或当前标签页；也可通过 `?lang=zh-CN` / `?lang=en` 直达，偏好自动保存在浏览器 `localStorage`（`tp-lens-locale`）。
- **任务 Markdown frontmatter**：支持 `execution_backend: auto | desktop_native | headless_cli`、`execution_policy: turbo | auto | review`、`isolation_mode: best_effort | os_enforced`、`depends_on: [...]`、`max_strikes`、`idle_timeout_sec` 与 `max_timeout_sec`。当桌面桥接不可用却显式要求 `desktop_native` 时，接口会在创建工作树前快速返回 HTTP `503`（`desktop_native_unavailable`）。
- **环境预检（`./scripts/lens doctor`）**：输出包含 `desktop_native` 检查项以及 `desktopNativeAvailable`、`desktopProjectId`、`defaultBackend`，方便确认当前终端会自动走 Antigravity 桌面原生还是 `headless_cli`。

---

## 5. 命令行参数覆盖示例

命令行参数拥有最高优先级：

```bash
# 指定外部 Git 仓库与自定义端口启动生产单端口模式
./scripts/dev.sh --prod --repo /path/to/your-repo --host 127.0.0.1 --port 4320

# 对外部 Git 仓库执行环境预检（含 desktop_native 桥接与 defaultBackend 状态）
./scripts/lens doctor --repo /path/to/your-repo

# 显式指定执行引擎运行任务（auto | desktop_native | headless_cli）
./scripts/lens run --bounty .bounties/fix-parser.bounty.md --backend desktop_native --repo /path/to/your-repo

# 即使在 Antigravity 桌面内置终端内也强制走 Headless CLI，或覆盖桌面默认模型
AGENT_LENS_EXECUTION_BACKEND=headless_cli ./scripts/dev.sh
AGENT_LENS_DESKTOP_MODEL=pro ./scripts/dev.sh

# 直接运行后端服务并覆盖代码目录与技能隔离仓
python3 -m lens_data.server \
  --host 127.0.0.1 \
  --port 4320 \
  --code-root ~/workspace \
  --store-dir ~/.local/share/agent-lens/skill-store

# 带 GitHub 令牌启动，避免匿名限流
GITHUB_TOKEN=ghp_xxx ./scripts/dev.sh
```
