# 启动 Backread

[English](../quickstart.md) · [首页](../../README.zh-CN.md)

准备 Git、Python 3.9 或更高版本、Node.js 和 npm。后端使用 Python 标准库。读取压缩的 Codex 会话还需要 `zstd`。

在仓库根目录运行一次 `npm --prefix web ci`，再选一种启动方式。

| 命令 | 用途 |
| --- | --- |
| `./scripts/dev.sh --prod` | 同一端口提供网页和 API，缺少构建产物或文件过期时重新构建。 |
| `./scripts/dev.sh` | 启动 API 和 Vite 开发服务，打开终端打印的网页地址。 |
| `./scripts/dev.sh --prod --repo /path/to/repo` | 选择另一个本地 Git 仓库。 |
| `./scripts/dev.sh --prod --mock-only` | 在源码环境查看示例数据。 |

API 和开发网页默认端口分别为 4318 和 5173。端口被占用时启动脚本可选择空闲端口。用 `--port` 或 `--web-port` 指定固定端口。

## 第一次使用

概览默认打开「近期工作」。切换到「概览 → 活动记录」（`/?view=activity`）查看注意力分诊、选中最近会话，再用左右箭头或拖动时间线检查调用。进入会话页，点同步建立可搜索的归档，把有用的那一轮关联到事项。在事项页可按需启用目标契约（或只读绑定仓库内已有 `.md`），预览并复制给外部 Agent 的交接提示，被动观测工作树、会话、用量和验证证据。修改配置前先看清所选项目。点击顶部右侧 `?` 可随时打开内置使用指南（`/guide`）。

## 目标交接 CLI

使用 `backread goal <m-xxxx>` 为 Antigravity、Claude Code、Codex、Pi 或通用 Agent 查看或生成只读交接提示。Backread 不会主动启动任务，也不会执行建议的验收命令。

```sh
./scripts/backread goal m-a1b2 --init
./scripts/backread goal m-a1b2 --agent claude --tier minimal
./scripts/backread goal m-a1b2 --path
./scripts/backread goal m-a1b2 --copy --agent codex --tier guarded
```

默认直接输出提示词而不修改文件；`--init` 幂等创建 `${XDG_DATA_HOME:-~/.local/share}/agent-lens/goals/<matter_code>.md`；`--inline` 内联目标正文供沙箱或远端 Agent 使用；`--allow-local-only` 用于显式放行 `local_only` 事项导出。

## Git 检查

运行 `./scripts/install_hooks.sh` 安装或更新本仓库的钩子。安装脚本备份原有的 Backread 钩子，遇到第三方钩子或自定义钩子路径会停止。检查需要本机已安装前端依赖和 `ast-grep`。

| 操作 | 检查范围 |
| --- | --- |
| 本地提交 | 保护路径、隐私和构建产物、Python 语法、静态规则、两套 TypeScript 类型检查及少量离线测试。 |
| 推送 | 对拟推送的代码执行构建和更广的回归测试，相同内容只检查一次。 |
| 合并或发布 | 执行 `./.harness/merge_gate.sh`，包含全部测试和浏览器冒烟检查。 |

本地提交检查暂存内容。普通文件的未暂存改动互不干扰。受保护路径还会检查未暂存和未跟踪的改动，非交互或自动化流程不能靠暂存保护文件来免检。

合并提交检查拟合并的结果。手动解决冲突后，带有 `MERGE_HEAD` 的提交仍须通过完整验收。常规快进合并通过 Git 的 `reference-transaction` 钩子检查，需使用支持该钩子的 Git。其他克隆和远程托管平台需独立配置。若本机端口或浏览器自动化不可用，完整验收仍会拦截交付。报告在 `.gate_artifacts/last_gate_report.json`，本地快速检查不会覆盖它。

## 独立安装

`./scripts/backread release:host` 会先执行完整验收，通过后才替换 `${AGENT_LENS_HOME:-~/.agent-lens}/host` 下的程序。可以传入 `--home /path/to/installation` 单独试装。在对应目录下运行 `host/bin/backread serve --repo /path/to/repo`。安装版不含示例数据。旧参数 `--skip-build` 也不能跳过验收。

| 能力 | 源码目录（`./scripts/backread`） | 独立安装（`host/bin/backread`） | 说明 |
| --- | --- | --- | --- |
| 工作台（`serve`）、`goal`、`profile`、`recent`、`usage`、`matters`、`sync-sessions`、`replay` | 支持 | 支持 | 独立安装直接使用预构建的 `web/dist`，无需 Node.js。 |
| 原生菜单栏监控（`menubar`） | 支持 | 支持 | 需 macOS 14+ 及 `swiftc`（`xcode-select --install`）；`Backread Menu Bar.command` 仅在源码目录提供。 |
| `--mock-only`、`release:host`、`./.harness/merge_gate.sh` | 支持 | 不支持 | 仅限源码目录（示例数据与验收工具不打入发布包）。 |
