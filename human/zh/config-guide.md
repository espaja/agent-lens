# 配置

[English](../config-guide.md) · [首页](../../README.zh-CN.md)

在配置页选择全局库或项目，按文件、规则正文、技能名或 Hook 命令搜索。在规则或 Hooks 下勾选「包括其他项目」可扩大范围。编辑前看清路径。内容相同的文件可能服务于不同的 Agent。

| 类型 | 来源与操作 |
| --- | --- |
| 规则 | 全局 Gemini、Claude 和 Codex 指令，项目中的 `AGENTS.md`、`AGENTS.override.md`、`GEMINI.md`、`CLAUDE.md`、`.claude/CLAUDE.md` 及 `.agents/rules/` 下的 Markdown。可逐个查看或编辑。 |
| 技能 | 查看已挂载的技能和技能库。Codex 内置技能和插件缓存单独列为只读，缓存不代表启用。安装前预览来源，应用前核对 Agent 和全局、项目或子目录范围。 |
| Hooks | 查看事件、匹配条件、路径和命令。支持 Claude 和 Gemini 设置、Antigravity 配置、`.agents/hooks.json`、`.codex/hooks.json` 等 JSON 文件。保存前预览新命令。 |
| 插件与 MCP | 查看本地适配器能读取的配置。 |

编辑 Hook 时 Backread 不执行命令。下次匹配事件发生时，对应 Agent 可能执行新命令。脱敏命令、符号链接和不支持的条目只读。保存后留意备份路径。

## 工作台设置

从[示例](../examples/settings.example.json)选取需要的字段，写入 `~/.config/agent-lens/settings.json`。[settings.py](../../lens_data/settings.py) 定义默认值。优先级从高到低为命令行参数、环境变量、JSON 和默认值。端口或根目录改变后请重启。

| 字段 | 用途 |
| --- | --- |
| `paths.codeRoot`、`workspaces.scanDirs` | 发现项目的根目录和匹配模式。默认范围以外的仓库需要单独指定。 |
| `workspaces.archivedDirNames`、`subdirMaxDepth`、`domainRules` | 排除目录、子目录技能扫描深度和项目标签。 |
| `paths.storeDir`、`paths.backupRoot` | 已安装技能库和配置备份目录，请与技能挂载目录分开。 |
| `localSkillRoots` | 本地技能源目录。仅有源文件不代表已安装。 |
| `server.host`、`server.port`、`server.webPort` | 本机 API 和开发网页地址。请让 API 监听本机回环地址。 |
| `observability` | 结构化日志级别、文件/标准错误输出开关、轮转上限、慢请求阈值（`slowRequestMs`）以及默认关闭的纯本地统计开关（`telemetryEnabled`）。 |
| `limits`、`audit`、`github` | 预览和诊断上限、额外检查与 GitHub 客户端选项。 |

路径可用 `AGENT_LENS_CODE_ROOT`、`AGENT_LENS_STORE_DIR`、`AGENT_LENS_BACKUP_ROOT` 覆盖。服务地址可用 `AGENT_LENS_HOST`、`AGENT_LENS_PORT`、`AGENT_LENS_WEB_PORT` 覆盖。可观测性可用 `AGENT_LENS_LOG_LEVEL`、`AGENT_LENS_LOG_FILE`、`AGENT_LENS_LOG_STDERR`、`AGENT_LENS_LOG_FORMAT`（`text` 或 `json`）、`AGENT_LENS_SLOW_REQUEST_MS`、`AGENT_LENS_TELEMETRY` 以及命令行参数 `--log-level`、`--no-log-file`、`--telemetry`、`--no-telemetry` 覆盖。运行时状态目录可用 `AGENT_LENS_HOME` 覆盖。GitHub 凭据通过环境变量提供，不要写入配置示例。
