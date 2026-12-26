# 数据从哪里来

[English](../architecture.md) · [首页](../../README.zh-CN.md)

| 页面 | 读取代码 | 何时更新 |
| --- | --- | --- |
| 概览 · 近期工作（`/`） | `reading_context.py`、`recent_work.py` | 打开或手动刷新时读取 |
| 概览 · 活动记录（`/?view=activity`） | `activity.py`、`attention.py` 和事项列表 | 页面可见时每 15 秒更新，也可手动刷新 |
| 概览 · 用量统计（`/?view=usage`） | `usage_stats.py` | 打开或手动刷新时读取（增量本地缓存） |
| 对话搜索（`/sessions`） | `session_archive.py` | 点击同步后导入有变化的本地记录 |
| 诊断（`/sessions`） | `session_store.py`、`external_sessions.py` | 打开或刷新时读取，有会话报告运行中时每 3 秒轮询 |
| 事项（`/matters`） | `matter_ledger/http_api.py`、`goals/` | 记录修改、会话关联、可选目标契约与被动副作用证据 |
| 配置（`/manage`） | `config_scanner.py`、`audit.py`、`skill_manager.py` | 先显示清单，再补充使用情况 |

本地服务入口是 `lens_data/server.py`。前端 `web/src/components/` 下的 React 组件读取结构化数据。工具输出不会作为界面代码执行。

## 读取范围

概览中的「活动记录」（`/?view=activity`）读取最近最多 60 个 Codex、Claude Code、Pi 和 Antigravity 桌面或 CLI 会话。每个可用的 JSONL 文件只读取末尾 512 KiB，展示最多 32 条事件。「最近问答」只在点击时读取所选对话，不写入归档。最后一次调用不能证明进程仍在运行。报错后收到回复也不能证明问题解决。诊断页可能覆盖更长的时间，并单独识别无害的探测命令。

同步还支持部分 Claude 桌面会话、CodeM 和 T3 Code。Trae CN 提供按日期保存的摘要。Codex 归档可读取压缩文件。不同页面能看到的会话可能有差异。浏览不会修改原生会话。

## 存储位置

- `${AGENT_LENS_HOME:-~/.agent-lens}/` 保存运行时状态，包括用量统计的增量缓存（`usage_cache_v1.sqlite`）、可选实时观测队列（`live_inbox/`）以及目标契约观测数据库（`goals.db`）。可选价格覆盖配置位于 `~/.config/agent-lens/usage_pricing.json`。早期版本遗留在该目录下的 `ledger.db` 会保持原样，不再写入。
- 事项库、对话归档、受管目标契约与历史回放默认放在 `${XDG_DATA_HOME:-~/.local/share}/agent-lens/` 下，分别对应 `ledger.db`、`conversations.db`、`goals/<matter_code>.md` 和 `blind/`。事项策略可以覆盖事项库路径。
- 关联轮次来自明确记录的引用。回放引用只说明该次运行使用了某条来源，不会更新正式事项。网页对话笔记只在本地保存填写的内容和可选链接。

## 目标契约与被动副作用

每个事项最多绑定 1 个当前目标契约（`0..1`）：既可在 `${XDG_DATA_HOME:-~/.local/share}/agent-lens/goals/<matter_code>.md` 创建受管 Markdown，也可只读绑定允许仓库内已有的 `.md` 文件。绑定权限、仓库范围、软预算阈值与契约修订记录保存在 `${AGENT_LENS_HOME:-~/.agent-lens}/goals.db`；Markdown 仅表达意图，绝不授予本机命令执行权限。

Backread 以完全只读的方式从外部 Agent 观测四维副作用证据，不主动拉起任务，也绝不执行 `verify_cmd`：

- **Git 与原生工作树**：通过 `git worktree list --porcelain -z` 对照绑定基线快照，明确区分工作树差异与会话记录的编辑文件。
- **会话与异常**：区分已确认、已关联（`[goal:<code>]` 或工作树）、接触观测与弱信号候选会话；事项标记完成后自动停止扩大归因窗口并保留历史证据。
- **用量与成本**：按 `(provider, session_id)` 关联本机用量，候选会话不计入已确认预算，未定价 Token 明确标注为未知而非 `$0`。
- **被动验证证据**：从归因会话中提取已观测到的测试或检查命令与退出码，并将建议验收命令连同静态风险分析仅提供复制，不直接执行。

确认或忽略候选副作用、确认软阈值告警或编辑受管目标契约仅更新 `goals.db`（及受管 Markdown），绝不改写正式 `matter_ledger` 中的已审阅结论。标记为 `local_only` 的事项默认禁止导出外部提示词，需显式确认后方可导出。未确认的目标告警会只读投影到概览 → 活动记录（`/api/attention`），未启用时不会创建 `goals.db`。

## 历史回放

```sh
./scripts/backread replay --project Example --until 2026-01-31T23:59:59Z
./scripts/backread replay --project Example --until 2026-01-31T23:59:59Z --resume --goals
```

第一条命令冻结本地输入并提取证据，第二条按目标归并同一批材料。另做实验时用新的 `--directory`，界面读取默认目录。回放可能遗漏证据，也可能把同批的多次变化合成一次。重要结论请回到原始轮次核对。

只有显式添加 `--codex-model MODEL` 才会通过已登录的 Codex CLI 请求云端推理。发送摘录前需获许可。脱敏和可选的 `LENS_REPLAY_REDACT_WORDS` 别名无法保证匿名。被过滤的批次会标记为缺口。`--resume` 可以复用匹配的检查点。
