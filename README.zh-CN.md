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
| 概览 `/` | 默认打开「近期工作」，查看进展并点击会话数核对原文；切换到「活动记录」（`/?view=activity`）可每 15 秒轮询并查看注意力分诊与工具调用；切换到「用量统计」（`/?view=usage`）查看本机 Token、成本、热力图与配额进度。 |
| 事项 `/matters` | 核对下一步、历史决定和来源，可选绑定目标契约（`goals/<matter_code>.md`）并查看四维被动副作用证据，打开「吸收裁决」（`/matters?view=intake`）对照目标仓库实时 `.backread.yaml` 对外部文章或代码仓执行默认拒收评估，并复制给外部 Agent 的交接提示。回放引用、吸收账本与副作用归因均与正式事项分开。 |
| 会话 `/sessions` | 同步、搜索本机对话，把某一轮关联到事项，或查看诊断。 |
| 配置 `/manage` | 找到规则、技能、Hook、插件和 MCP 服务，核对作用范围后再修改。 |

[近期工作](human/zh/recent-work.md)在打开或手动刷新时读取本地会话，支持本机整理和离线 HTML 导出。概览中的「活动记录」在页面可见时每 15 秒读取最近事件。可搜索的对话归档在点击同步时更新。浏览和同步都不会调用模型。点击顶部 `?` 可打开内置使用指南（`/guide`）。[数据来源与回放](human/zh/architecture.md)

项目原名 Agent Lens。保留已有的配置、数据库、`AGENT_LENS_*` 环境变量、`scripts/lens` 和安装版 `agent-lens` 命令，无需迁移数据。

## 让 Agent 自行判断何时拆分任务

用 `./scripts/backread workflow status` 检查 Codex、Antigravity、Pi 和 Claude Code 的默认全局规则。用 `./scripts/backread workflow enable` 预览，加上 `--apply` 后写入。也可只选部分 Agent，例如 `enable codex pi --apply`。用 `disable --apply` 移除托管指引，保留其他编辑和备份。客户端重新加载规则后生效。状态检查只核对文件。

日常任务直接处理。遇到大范围审查、多种故障假设、可独立验收的交付或高影响改动时，主 Agent 可以通过宿主原生工具委派只读子任务，沿用已有提供方和权限。主 Agent 负责分工、独立复核关键结论和统一写入。宿主模型用量可能增加。Backread 自身不启动 Agent、不调度后台任务、不扩大权限。用户明确要求单独完成时，按用户要求执行。

例如 `./scripts/backread workflow review risk --scope` 会读取可信仓库的 Git 元数据。主 Agent 可以通过 `--workers` 选择 0 到 3 名审查者。24 小时内，在同一目录和会话执行返回的 `close` 命令，逐项提供子任务结果、主检查和独立复核。范围变化时重验受影响的部分，附上新标记和结果。验收失败或工具不可用时传入 `--blocked`。证据缺失或有阻塞时会返回非零退出码。`accounted` 只表示已交代各项结果，仍需明确报告发现的问题及失败项。

Codex 根据本机日志核对直属子会话 ID 或路径及非空完成事件。其他宿主由主 Agent 报告子任务结果。检查结论由主 Agent 提供。范围标记仅提示可能的变化，不覆盖忽略项、子模块内部及分支已提交的改动。是否调用取决于宿主遵循规则的情况，不安装强制停止钩子。

## 参考

- [配置](human/zh/config-guide.md) · [清理与恢复](human/zh/health-guide.md) · [常见问题](human/zh/faq.md)
- [界面设计](DESIGN.md) · [仓库规则](AGENTS.md)
- [安装 Git 钩子](human/zh/quickstart.md#git-检查)启用快速提交检查。用 `./.harness/merge_gate.sh` 执行完整验收。用 `./scripts/backread --help` 查看命令，用 `./scripts/backread checkup --help` 运行确定性每周环境与 AI 治理体检，用 `./scripts/backread intake --help` 运行外部方案吸收裁决，用 `./scripts/backread goal <m-xxxx>` 生成目标交接提示，用 `./scripts/backread usage` 查看终端用量，用 `./scripts/backread menubar`（需 macOS 14+ 与 Xcode 命令行工具；源码目录也可双击 `Backread Menu Bar.command`）启动原生 macOS 顶部菜单栏监控。
