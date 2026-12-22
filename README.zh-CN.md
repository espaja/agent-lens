# Agent Lens

> [English](./README.md) | **简体中文**

[![CI Gate](https://img.shields.io/badge/Gate-merge__gate.sh-2A5D44)](#5-校验与发布门禁)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B%20stdlib-4A4E54)](https://www.python.org/)
[![React 19](https://img.shields.io/badge/Frontend-React%2019%20%2B%20Vite-4A4E54)](https://react.dev/)

零第三方 Python 依赖的本地优先工程工作台，用于编排隔离 Git 工作树任务、诊断 AI 编码会话并安全管理技能、规则、钩子与 MCP 配置，原生支持响应式 `EN | 中文` 双语界面。

### 为什么选择 Agent Lens

- **隔离 Git 工作树与 fail-closed 门禁校验**：让 AI 编码代理在单仓库原子的 `bounty/<id>` 隔离工作树中开发，受不可篡改清单路径保护，具备落盘实时流式日志、活跃心跳超时机制以及确定性的线性合并与一键回滚。
- **双引擎执行与缓存复用恢复**：在 Antigravity 桌面端内置终端运行 `Desktop Native`，直接在桌面侧边栏启动对话并通过 `复制修复追问` 在同一对话继续修复（100% 保留记忆与 KV 缓存）；在独立终端运行无人值守的多轮 `Headless CLI`，优先通过 `复制 CLI 续跑`（`agy --resume`）保留会话缓存，并支持按需 `冷交接至桌面端`。
- **只读会话诊断与受控配置管理**：严格只读检视四色运行诊断、交互式活动时间轴、子代理视图与已加载配置；同时带自动时间戳备份与本机回环 CSRF 校验地维护技能、规则、钩子与配置清理。

### 事项与本地对话

进入**会话**，点击刷新图标，或运行 `./scripts/lens sync-sessions`。加上 `--dry-run` 可以只清点来源。支持 Codex（含归档和压缩文件）、Claude、Pi、Antigravity 桌面端和命令行、CodeM、T3 Code。Trae CN 单独保存的摘要按对话合并，并标明缺少原文。读取 Codex 压缩包需要 `zstd`。脱敏后的对话保存在 `$XDG_DATA_HOME/agent-lens/conversations.db`，默认目录为 `~/.local/share/agent-lens`。更新前在本机备份有变化的记录，原始文件保持只读。对话正文不随云端摘要导出。

搜索提问和回答，在相应轮次点击**关联事项**。可以选择已有事项、新建事项，或暂存到待归属列表。后台对话单独放在**自动记录**，原有诊断功能在**运行详情**里。

在**事项**中先看下一步和原因，需要时打开原对话。通过**对话 → 补录网页对话**填写结论，可选填链接和日期。仅保存本地笔记，不会访问网页。整理双语事项时使用 `./scripts/lens write-card --dry-run` 和 [matter-sync 写入规范](.agents/skills/matter-sync/SKILL.md)。单独编辑某一项后，该字段的旧译文自动失效。原始记录可以在进展中展开查看。

---

## 1. 快速上手

```bash
# 1. 首次安装前端依赖（仅需一次；需 Python 3.9+ 与 Node.js 18+）
npm --prefix web install

# 2. 运行环境预检（检查 Git、manifest、Desktop Native 桥接、编码 CLI、Node 与 SQLite WAL 台账）
./scripts/lens doctor

# 3. 启动开发模式（本机后端 127.0.0.1:4318 + Vite 前端 127.0.0.1:5173）
# 提示：在 Antigravity 桌面端内置终端运行可启用桌面侧边栏实时运行（Desktop Native）
./scripts/dev.sh

# 或启动单端口生产模式（自动构建 web/dist 并统一服务于 http://127.0.0.1:4318）
./scripts/dev.sh --prod
```

### 接入任意本地 Git 仓库

只需在任意本地 Git 仓库根目录添加一个精简的 `.harness/manifest.json` 即可接入：

1. **在 `/path/to/your-repo` 创建 `.harness/manifest.json`**：

```json
{
  "protected_paths": [
    ".harness/manifest.json",
    "tests/"
  ],
  "merge_gate_cmd": "npm test",
  "fast_gate_cmd": "npm run lint",
  "spike_smoke_cmd": "npm run build"
}
```

> `protected_paths` 构成任务运行期间只读锁定的防篡改路径基线；`merge_gate_cmd` 是任务进入 `可合并` 状态前必须以退出码 `0` 通过的唯一验收命令。

2. **对目标仓库执行预检诊断**：

```bash
./scripts/lens doctor --repo /path/to/your-repo
```

3. **指定目标仓库启动工作台**（也可直接在 **任务** 页顶部的多仓库选择器中切换）：

```bash
./scripts/dev.sh --repo /path/to/your-repo
# 单端口生产模式：
./scripts/dev.sh --prod --repo /path/to/your-repo
```

完整界面说明与操作流程请阅读 **[快速上手指南](human/zh/quickstart.md)**（或 [Quick Start](human/quickstart.md)）。

---

## 2. 核心工作台能力

### 任务（`/`）— 多仓库任务池与双引擎执行器

- **多仓库任务池与单仓原子隔离**：汇总查看全部已发现本地 Git 仓库的任务（`全部仓库`）或按单仓库筛选。每个任务严格绑定单个仓库，在独立的 `bounty/<id>` Git 工作树中原子执行、验证、合并与回滚。
- **批量 `导入清单` 与出发前预检（Pre-flight）**：粘贴或拖入由任意上游代理生成的 Markdown 任务清单或 `plan.json`（配套跨平台 [`bounty-author`](.agents/skills/bounty-author/SKILL.md) 技能）。发车前 1 秒自动按目标仓库 `.harness/manifest.json` 校验每项任务的 `repo`、`touch_scope` 与 `sensitive_paths`：对命中受保护门禁路径的任务默认延后为 `已暂停`（避免无人值守中途卡死），支持一键前置授权非门禁敏感路径，并识别同仓热点文件重叠以自动排布 `depends_on` 串行波次。
- **极简 `新建任务` 弹窗**：主界面仅呈现 **目标仓库**、**任务目标**（空框提供快捷模板）与 **约束规则**；将 **模式**（`交付` / `探索`）、**执行引擎**、**执行策略**、**最大尝试轮数**、超时配置、隔离模式与前置依赖收纳在默认折叠的 **高级选项** 中。
- **双引擎执行（`desktop_native` 与 `headless_cli`）**：支持按任务或通过 `./scripts/lens run --backend ...` 选择 `自动`、`Desktop Native` 或 `Headless CLI`：
  - **`Desktop Native`**：在 Antigravity 桌面端内置终端中（自动注入 `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN`）经回环 `ConversationService`（默认 `AGENT_LENS_DESKTOP_MODEL=pro`）直接在桌面侧边栏发起对话；回合结束（`RUN_STATE_IDLE`）后自动跑外层门禁，受阻时通过 **`复制修复追问`** 在同一对话继续修复，100% 保留上下文与 KV 缓存。
  - **`Headless CLI`**：在独立终端运行无人值守的多轮自动重试（`尝试 1..N`）。受阻时优先提供 **`复制 CLI 续跑`**（`agy --resume <session_id>`）保留 CLI 缓存，按需提供 **`冷交接至桌面端`**（`.gate_artifacts/HANDOFF.md`），修复后点击 **`验证门禁`**（`./scripts/lens verify`）复验放行。
- **落盘流式日志与活跃心跳超时**：执行器输出、轨迹里程碑与门禁日志以无缓冲方式（`PYTHONUNBUFFERED=1`）实时写入 `<worktree>/.gate_artifacts/logs/`。任务采用可配置的 **15 分钟空闲静默超时**（`idle_timeout_sec`）与 **2 小时硬上限**（`max_timeout_sec`），日志输出、工作树变更、会话轨迹更新或子进程 CPU 活跃均会自动续期，不可重试的致命异常则快速转入 `受阻`。
- **默认关闭的详情抽屉**：主看板卡片保持紧凑单色调排版，点击任务展开四大页签：
  - **`概览`**：门禁状态摘要、逐阶段检查清单、失败诊断摘录、**`在会话中打开`** 跳转链接及默认折叠的原始 `GateReport` JSON。
  - **`变更`**：按文件分组的语法高亮统一 Diff（含运行中与受阻时的未跟踪新文件）、行级批注，以及按需展开的 **`视觉对比（Visual Diff）`**（桌面 `1440×900` 与移动 `390×844`，`0.00%` 变化或非前端改动时静默折叠）。
  - **`日志`**：按尝试轮次切换的流式日志查看器，支持按流过滤（`全部` / `Stdout` / `Stderr` / `门禁` / `错误`）、搜索与自动滚底。
  - **`轨迹`**：按尝试轮次串联的执行时间线，展示续跑策略、关键里程碑、耗时、退出分类与门禁结论。

### 事项（`/matters`）

先看下一步、原因和完成条件。需要处理的事项和待确认建议分开显示。可跳到对应的对话轮次，也可以手动补录网页讨论结论。

### 会话（`/sessions`）

搜索本地提问和回答，把同一轮对话关联到一个或多个事项。选择**运行详情**可查看以下诊断信息。

- **主从式近期运行与四色诊断分类**：严格只读解析本地 Antigravity 会话记录，独立呈现真实单次运行结果（`已通过`、`已超时`、`执行失败`、`已完成`），并通过四色分类区分 **错误**、**超时 / 慢步**、**权限 / 规则** 与 **无害 / 已恢复**。
- **交互式活动时间轴**：点击 64 分片 **活动时间轴** 中的任意柱条即可查看真实执行命令与精简 stderr 报错片段、展开并行子代理泳道，或点击 **`转为修复任务`** 直接带入失败上下文与目标仓库预填新建任务。
- **深度分栏与仓库关系图**：按需切换 **子代理视图**（显式 `+` / `-` / `适应画面` 缩放控制）、**改动文件**（支持 `查看变更` 直达 Diff 抽屉）、**已加载配置**（`RULE`、`SKILL`、`HOOK`、`MCP`）以及次级 **仓库关系图** 拓扑视图。

### 管理（`/manage`）— 克制现代配置中心

- **技能、规则与钩子**：经隔离 `skill-store/` 安全安装与投影 **技能**（支持便携导出/导入及覆盖前差异预览）、带自动时间戳备份编辑全局 `GEMINI.md` 与工作区 `AGENTS.md` **规则**，并只读查看全部 **钩子** 的完整未截断命令、匹配器与触发事件。
- **按需配置清理**：以克制方式标示失效 MCP 与技能遮蔽冲突，内联展示过期白名单授权路径并支持直达对应行号的文件预览，提供单条修复或带确认清单、单次时间戳备份与本机回环 CSRF 保护的 **`批量移除全部过期授权`**。

### 指南（`/guide`）— 内置交互式双语速查

- 内置 `EN | 中文` 双语交互指南，涵盖快速上手、四色运行诊断、配置管理、高级选项与快捷键速查。

---

## 3. 架构概览

Agent Lens 将 **严格只读可观测** 与 **单一任务执行控制平面** 清晰解耦：

| 视图 / 模块 | 职责说明 | 关键保证 |
| --- | --- | --- |
| **任务（`/`）** | 全视口（`100dvh`）单色调多仓库任务工作台 | 紧凑任务卡片与单色调实时心跳、极简 `新建任务` + 折叠高级选项、行内暂停/纠偏/合并/废弃/回滚控制以及默认关闭的详情抽屉 |
| **事项（`/matters`）** | 目标、下一步与依据 | `lens_data/matter_ledger/` 校验新增和修改的内容，保留历史记录和引用 |
| **会话（`/sessions`）** | 对话检索与运行诊断 | `lens_data/session_archive.py` 将脱敏后的消息存入单独的本地数据库，对原始会话只读 |
| **管理（`/manage`）** | 受控技能、规则、钩子与配置清理中心 | 经 `skill-store/` 投影技能、自动备份编辑规则、只读查看钩子，并经本机回环 CSRF 校验执行配置清理（`/api/health/fix`） |
| **指南（`/guide`）** | 内置交互式双语使用指南 | 聚焦操作流程、运行诊断、配置安全与快捷键的内置速查页 |
| **任务控制平面（`lens_data/bounty/`）** | SQLite WAL 台账（`${AGENT_LENS_HOME}/ledger.db`）与隔离 Git 工作树引擎 | 通过 `repo_transition_lock` 串行化状态变更、`purge` 时仅回收隔离的子进程组（`active_pgid`）、强制 `.harness/manifest.json` 单调防篡改保护，并将 `mock_fixtures.py` 严格隔离在 `--mock-only` 之后 |

界面默认采用精简英文并支持响应式 **`EN | 中文`** 无损切换（保留已打开弹窗、表单输入与当前页签），在桌面端（`1440×900`，零外层整页滚动）与移动端（`390×844`，零横向溢出）均通过双语校验。

---

## 4. 命令行入口（`./scripts/lens`）

工作台每项操作均直接对应本地 `./scripts/lens` CLI（`python3 -m lens_data.bounty`）：

```bash
./scripts/lens doctor [--repo /path/to/your-repo]
./scripts/lens preflight <plan.md|plan.json|INDEX.md|.bounties/|-> [--repo /path/to/your-repo] [--json]
./scripts/lens import <plan.md|plan.json|INDEX.md|.bounties/|-> [--defer-protected] [--auto-chain] [--paused-only] [--dry-run] [--json]
./scripts/lens serve [--repo /path/to/your-repo --host 127.0.0.1 --port 4318 --mock-only]
./scripts/lens run --bounty <path/to/task.md> [--backend auto|desktop_native|headless_cli] [--repo /path/to/your-repo]
./scripts/lens open --id <bounty_id> [--app Antigravity]
./scripts/lens verify --id <bounty_id>
./scripts/lens merge --id <bounty_id>
./scripts/lens purge --id <bounty_id>
./scripts/lens revert --id <bounty_id>
./scripts/lens impossible --id <bounty_id>
./scripts/lens metrics
./scripts/lens inspect --id <bounty_id>
./scripts/lens release:host
```

---

## 5. 校验与发布门禁

`./.harness/merge_gate.sh` 是本仓库唯一必需的校验门禁：

```bash
./.harness/merge_gate.sh
```

门禁以 fail-closed 模式依次执行受保护路径防篡改校验、仓库卫生扫描（禁止缓存、数据库、运行时 `.bounties/` 文件、隐私数据或个人宿主路径入库）、`ast-grep` 结构规则、非空 `tsconfig.app.json` + `tsconfig.node.json` 类型检查与 Vite 打包、Python `tests/` 全量测试（`0` skipped）以及 Playwright 双视口（`1440×900` 与 `390×844`）双语（`en` 与 `zh-CN`）UI 冒烟测试，并向 `.gate_artifacts/last_gate_report.json` 输出规范化的 camelCase `GateReport` JSON。

---

## 6. 文档导航

- **简体中文文档**: [快速上手](human/zh/quickstart.md) · [配置与环境变量](human/zh/config-guide.md) · [架构与读写边界](human/zh/architecture.md) · [健康诊断手册](human/zh/health-guide.md) · [常见问题](human/zh/faq.md)
- **Human Guides**: [Quick Start](human/quickstart.md) · [Configuration & Env Vars](human/config-guide.md) · [Architecture](human/architecture.md) · [Health & Diagnostics](human/health-guide.md) · [FAQ](human/faq.md)
- **代理规范**: [`AGENTS.md`](AGENTS.md)
