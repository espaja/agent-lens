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

## 参考

- [配置](human/zh/config-guide.md) · [清理与恢复](human/zh/health-guide.md) · [常见问题](human/zh/faq.md)
- [界面设计](DESIGN.md) · [仓库规则](AGENTS.md)
- [安装 Git 钩子](human/zh/quickstart.md#git-检查)启用快速提交检查。用 `./.harness/merge_gate.sh` 执行完整验收。用 `./scripts/backread --help` 查看命令，用 `./scripts/backread intake --help` 运行外部方案吸收裁决，用 `./scripts/backread goal <m-xxxx>` 生成目标交接提示，用 `./scripts/backread usage` 查看终端用量，用 `./scripts/backread menubar`（需 macOS 14+ 与 Xcode 命令行工具；源码目录也可双击 `Backread Menu Bar.command`）启动原生 macOS 顶部菜单栏监控。
