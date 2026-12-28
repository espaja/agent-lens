# Backread

[English](README.md)

在一个本地工作台里查看多个编程 Agent。先看手头的事和下一步，再定位报错的调用，查清项目用了哪些规则和 Hook。

```sh
npm --prefix web ci
./scripts/dev.sh --prod
```

打开终端打印的地址，通常是 [localhost:4318](http://127.0.0.1:4318/?lang=zh-CN)。默认英文，点「中文」切换。[安装与其他启动方式](human/zh/quickstart.md)

| 页面 | 可以做什么 |
| --- | --- |
| 概览 `/` | 直接问“这次会话做了什么？”在时间轴上点一轮，展开调用，或追问“哪些命令失败了？”下方保留「近期工作」（`/?view=recent`）、「活动记录」和「用量统计」。 |
| 事项 `/matters` | 选择下一步，核对决定的出处，在「学习计划」（`/matters?view=learning`）复测一个问题。可绑定目标契约（`goals/<matter_code>.md`）查看副作用。「借鉴评估」（`/matters?view=intake`）对照已注册项目的实时 `.backread.yaml`，交接前核对要采纳、排除和验证的内容。 |
| 会话 `/sessions` | 先看用时、轮次、工具调用和关联资源。点开 Skill、规则、MCP 或插件核对记录。需要原话时再展开对话，也可搜索或把某一轮关联到事项。 |
| 配置 `/manage` | 核对资源配置在哪里、日志证明了什么。在体检（`/manage?view=checkup`）按问题筛选，或把历史回归防护方案带到借鉴评估中核对。 |
| 指南 `/guide` | 按功能或函数名找到已有实现，查看源码、复核改动或了解本地服务在处理什么。 |

其他页面可点「提问」或按 `/` 原地提问。已选会话会直接带入，没有选中时会请你指定。提问按需组合内置视图，只读本机记录，不会启动 Agent、重新体检或改配置。[示例与边界](human/zh/quickstart.md#直接问会话)

[近期工作](human/zh/recent-work.md)在打开或手动刷新时读取本地会话，支持本机整理和离线 HTML 导出。概览中的「活动记录」在页面可见时每 15 秒读取最近事件。可搜索的对话归档在点击同步时更新。浏览和同步都不会调用模型。点击顶部 `?` 可打开内置使用指南（`/guide`）。[数据来源与回放](human/zh/architecture.md)

项目原名 Agent Lens。保留已有的配置、数据库、`AGENT_LENS_*` 环境变量、`scripts/lens` 和安装版 `agent-lens` 命令，无需迁移数据。

## 按需找回决定与安排审查

用 `./scripts/backread workflow status` 检查 Codex、Antigravity、Pi 和 Claude Code 的默认全局规则。用 `./scripts/backread workflow enable` 预览，加上 `--apply` 后写入。也可只选部分 Agent，例如 `enable codex pi --apply`。用 `disable --apply` 移除托管指引，保留其他编辑和备份。客户端重新加载规则后生效。状态检查只核对文件。

对功能类工作，启用后的规则会要求主助手先找出相关决定、踩过的坑和源码位置。可以在可信仓库运行 `./scripts/backread workflow auto --host codex --topic "学习 复测"` 查看，只用简短、非敏感的关键词。自动查询只读项目记录和符合条件的本地事项。新会话通常不用手动跑 brief，需要用户原话和提交时可[另查](human/zh/architecture.md#改动前查什么)。

日常任务直接处理。遇到大范围审查、多种故障假设、可独立验收的交付或高影响改动时，主 Agent 可以通过宿主原生工具委派只读子任务，沿用已有提供方和权限。主 Agent 负责分工、独立复核关键结论和统一写入。宿主模型用量可能增加。Backread 自身不启动 Agent、不调度后台任务、不扩大权限。用户明确要求单独完成时，按用户要求执行。

例如 `./scripts/backread workflow review risk --scope` 会读取可信仓库的 Git 元数据。主 Agent 可以通过 `--workers` 选择 0 到 3 名审查者。24 小时内，在同一目录和会话执行返回的 `close` 命令，逐项提供子任务结果、主检查和独立复核。范围变化时重验受影响的部分，附上新标记和结果。验收失败或工具不可用时传入 `--blocked`。证据缺失或有阻塞时会返回非零退出码。`accounted` 只表示已交代各项结果，仍需明确报告发现的问题及失败项。

Codex 根据本机日志核对直属子会话 ID 或路径及非空完成事件。其他宿主由主 Agent 报告子任务结果。检查结论由主 Agent 提供。范围标记仅提示可能的变化，不覆盖忽略项、子模块内部及分支已提交的改动。是否调用取决于宿主遵循规则的情况，不安装强制停止钩子。

## 参考

- [配置](human/zh/config-guide.md) · [清理与恢复](human/zh/health-guide.md) · [常见问题](human/zh/faq.md)
- [界面设计](DESIGN.md) · [仓库规则](AGENTS.md)
- [安装 Git 钩子](human/zh/quickstart.md#git-检查)启用快速提交检查。用 `./.harness/merge_gate.sh` 执行完整验收。用 `./scripts/backread --help` 查看命令，用 `./scripts/backread checkup --help` 运行确定性每周环境与 AI 治理体检，用 `./scripts/backread intake --help` 运行外部方案借鉴评估，用 `./scripts/backread goal <m-xxxx>` 生成目标交接提示，用 `./scripts/backread usage` 查看终端用量，用 `./scripts/backread menubar`（需 macOS 14+ 与 Xcode 命令行工具；源码目录也可双击 `Backread Menu Bar.command`）单独启动菜单栏。macOS 本机服务默认会自动拉起菜单栏，仅需网页时可加 `--no-menubar`。
