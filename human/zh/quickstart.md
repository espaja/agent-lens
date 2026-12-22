# 快速上手指南

> [English](../quickstart.md) | **简体中文**

本指南带你快速启动 Agent Lens、接入任意本地 Git 仓库、跨多仓库调度并验证隔离任务（支持 `Desktop Native` 或 `Headless CLI`）、在 **会话（Sessions）** 中查看四色运行诊断、在 **管理（Manage）** 中安全维护技能/规则/钩子与配置清理，并随时在英文与简体中文（`EN | 中文`）之间无损切换。

## 1. 环境准备与启动

- **前置要求**：`Python 3.9+`、`Node.js 18+`（仅使用 Python 标准库作为后端，无需安装第三方 Python 包）。
- **首次安装前端依赖**（仅需执行一次）：

```bash
npm --prefix web install
```

- **执行环境预检**（`./scripts/lens doctor` 会检查 Git 仓库、`.harness/manifest.json`、`desktop_native` 桌面桥接可用性、可用编码 CLI 如 `agy` / `claude` / `codex` / `gemini`、`node` / `npm` / `ast-grep` 与 `${AGENT_LENS_HOME}/ledger.db` 的 WAL 健康状态）：

```bash
./scripts/lens doctor
```

- **启动工作台**：

```bash
# 开发模式：同时启动本机 API（127.0.0.1:4318）与 Vite 热更（127.0.0.1:5173）
# 提示：在 Antigravity 桌面端内置终端内运行，可自动解锁桌面侧边栏实时运行（Desktop Native）
./scripts/dev.sh

# 生产单端口模式：自动构建 web/dist，统一访问 http://127.0.0.1:4318
./scripts/dev.sh --prod
```

> 按 `Ctrl+C` 或关闭终端即可停止全部进程，不在后台残留守护服务。在 Antigravity 桌面端内置终端启动 `./scripts/dev.sh` 时，环境会自动提供 `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN` 与 `ANTIGRAVITY_PROJECT_ID`，`Auto` 引擎将自动选用 **Desktop Native**；在独立终端（`iTerm` / `Terminal.app`）中则自动选用 **Headless CLI**。若默认端口已被占用，`./scripts/dev.sh` 会自动切换至空闲本机端口（详见 [配置与环境变量指南](./config-guide.md)）。

---

## 2. 接入任意本地 Git 仓库

无需在业务仓中安装额外依赖，三步即可让 Agent Lens 托管任意本地 Git 仓库：

1. **在 `/path/to/your-repo` 根目录创建最小 `.harness/manifest.json`**：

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

- `protected_paths`：任务运行期间只读锁定的防篡改路径基线（若代理擅自修改，外层门禁会以退出码 `10` 拒绝放行）。
- `merge_gate_cmd`：**交付（Deliver）** 模式任务的必过验收命令（必须以 `0` 退出才可进入「可合并」状态）。
- `fast_gate_cmd` / `spike_smoke_cmd`：可选的快速校验与 **探索（Explore）** 模式冒烟命令。

2. **使用 `doctor` 检查目标仓库就绪度**：

```bash
./scripts/lens doctor --repo /path/to/your-repo
```

3. **指定目标仓库启动工作台**（也可以直接在 **任务** 页顶部的多仓库选择器中切换）：

```bash
./scripts/dev.sh --repo /path/to/your-repo
# 或生产单端口模式：
./scripts/dev.sh --prod --repo /path/to/your-repo
```

---

## 3. Agent Lens 四大工作台视图

Agent Lens 采用全视口（`100dvh`）响应式布局（桌面 `1440×900` 零外层整页滚动；移动 `390×844` 纵向堆叠且零横向溢出）。随时点击顶栏 **`EN | 中文`** 即可响应式切换界面语言，不会重置已打开的弹窗、未提交的表单内容或当前标签页（也支持 `?lang=zh-CN` 直达）。顶栏三项核心指标（**回滚率 / 决策耗时 / 废弃率**）均提供悬停或聚焦单行说明。

### 路由 `/` — `任务（Tasks）`

- **多仓库任务池**：通过顶部的仓库选择器汇总查看本机全部已发现 Git 仓库（`全部仓库`），或按单个仓库筛选。每个任务仍严格绑定单个 Git 仓库，在独立工作树（`worktrees/<taskId>`，分支 `bounty/<taskId>`）内原子执行、验证、合并与回滚。
- **批量 `导入清单` 与出发前预检（Pre-flight）**：粘贴或拖入任意上游代理生成的 Markdown 任务清单或 `plan.json`（配套 `.agents/skills/bounty-author/SKILL.md`）。发车前 1 秒自动按各仓库 `.harness/manifest.json` 检查 `repo`、`touch_scope` 与 `sensitive_paths`：命中受保护路径的任务默认延后为 `已暂停`（避免无人值守中途卡死），支持一键前置授权敏感路径，并可按需为同仓重叠范围自动排布 `depends_on` 串行依赖。
- **克制单色调紧凑卡片**：按生命周期状态（`待启动`、`运行中`、`已暂停`、`可合并`、`待分拣`、`受阻`、`已合并`、`已废弃`、`已回滚`）展示 `${AGENT_LENS_HOME}/ledger.db` 中的任务，采用 1-based 尝试计数（`尝试 1/3`）并标明所属仓库。
- **`新建任务` 弹窗（极简主表单 + 折叠高级选项）**：
  - **核心三项**：选择 **目标仓库**、填写具体 **任务目标**（空框时支持一键快捷模板）、补充可选的 **约束规则 / 硬性不变量**（每行一条）。
  - **高级选项**（默认折叠，内含合理默认值与单行说明）：**模式**（`交付` / `探索`）、**执行引擎**（`自动` / `桌面原生` / `无头 CLI`）、**执行审批策略**（`极速 Turbo` 工作树内全自动、`自动 Auto` 放行常规改动并拦截陌生命令、`审阅 Review` 执行变更命令前先确认）、**最大尝试轮数**（`1-10`）、**空闲超时**（`5m` / 默认 `15m` / `30m` / `60m`）、**硬上限时长**（默认 `120m`）、**隔离模式**（`工作树隔离` 或 `系统级沙箱`）、**前置依赖**（等待上游任务合并）、自定义校验命令及额外受保护路径。
- **生命周期控制与交互式纠偏**：
  - **`暂停` / `纠偏并继续`**：暂停运行中的任务，或向已暂停/受阻任务注入纠偏指令并在原隔离工作树内继续执行，保留既有上下文。
  - **`合并`**：在仓库级互斥锁（`repo_transition_lock`）保护下完成前置校验并线性合入目标主分支。
  - **`废弃`**：仅回收隔离的子进程组（`active_pgid`）而不影响宿主控制平面，清理临时工作树与分支并标记为 `已废弃`。
  - **`回滚`**：将已合入提交干净回退（`已合并` -> `已回滚`）。
  - **`归档失败`**：将 `受阻` 任务归档至 `IMPOSSIBLE.md` 并清理隔离工作树。
- **任务详情抽屉（`概览` | `变更` | `日志` | `时间线`）**：默认关闭以保持主看板简洁，点击卡片展开并在运行期间自动刷新：
  - **`概览`**：门禁状态横幅、逐阶段检查清单（`通过` / `失败` / `跳过`）、人工复验独立标识（`手动验证 #1`）、失败诊断摘录、**`在会话中打开`** 直达链接以及默认折叠的 `原始 GateReport JSON`。
  - **`变更`**：按文件分组的语法高亮统一 Diff（含运行中/受阻时的未跟踪新文件）、行级批注（`发送定向修复`），以及按需触发的 **视觉对比（Visual Diff）**（桌面 `1440×900` 与移动 `390×844` 截图对比，若 `0.00%` 变化或无前端文件改动则静默折叠为单行摘要）。
  - **`日志`**：按 1-based 尝试轮次切换、按流过滤（`全部` / `Stdout` / `Stderr` / `门禁` / `错误`）、关键词搜索、自动滚底及可折叠堆栈跟踪。
  - **`时间线`**：去重后的单源耗时执行时间线，清晰展示每轮尝试策略、里程碑与门禁结论。
- **保留缓存的恢复路径（`Desktop Native` 与 `Headless CLI`）**：
  - **`Desktop Native`**：门禁未通过时在第 1 次尝试后热停步，点击 **`复制修复追问`** 粘贴回原桌面侧边栏对话（**100% 保留记忆与 KV 缓存**），修复后点击 **`验证门禁`**。
  - **`Headless CLI`**：按最大尝试轮数自动重试；受阻时优先点击 **`复制 CLI 续跑`**（`agy --resume <session_id>`）保留 CLI 缓存，需要切换桌面 IDE 时使用 **`冷交接至桌面端`**（`HANDOFF.md`），修复后点击 **`验证门禁`**。

### 路由 `/sessions` — `会话（Sessions）`

- **近期运行主从视图（默认入口）**：按时间倒序展示近期运行（0 次运行的空仓库默认折叠，可按需展开），每条关联运行的真实单次结果（`已通过` / `已超时` / `执行失败` / `已完成`）独立呈现，不再被父任务的 `已合并` 状态覆盖（父状态仅作次级徽标）。
- **四色运行诊断分类**：严格区分 **错误（红）**、**超时 / 慢步（橙）**、**权限 / 规则拦截（黄）** 与 **无害 / 已恢复（中性灰）**——无害探测（如 `grep` 未命中返回 1）或后续已修复的早期报错绝不会把整个会话标红。
- **可交互 64 分片活动时间轴**：悬停任意柱条查看单行摘要；点击柱条查看记录的真实命令与精简报错片段（若日志确无命令则诚实提示「日志未记录具体命令」）；可展开并行子代理泳道，或点击 **`转为修复任务`** 直接带入失败命令、报错与所属仓库预填新建任务。
- **详情分栏（`子代理` | `改动文件` | `已加载配置`）**：
  - **`子代理`**：可扩展的 **子代理视图**，配备显式 `+` / `-` / `适应画面` 缩放按钮（禁用裸滚轮劫持）。
  - **`改动文件`**：诚实区分任务工作树变更与当前会话/子代理改动，并提供 **`查看变更`** 按钮直达对应任务的 Diff 抽屉。
  - **`已加载配置`**：按已用 / 问题 / 未用分类展示当前运行的 `RULE`、`SKILL`、`HOOK` 与 `MCP`。
- **次级 `仓库关系图` 视图**：按需切换查看全局规则与各工作区挂载的继承关系。

### 路由 `/manage` — `管理（Manage）`

采用克制的现代设置页层级：主标签为 **`技能` | `规则` | `钩子`**，下方提供次级按需入口 **`配置清理`**：

- **`技能（Skills）`**：从 GitHub 链接、`owner/repo`、`.md`/`.zip` 直链、本地路径或浏览器拖入安装技能到隔离仓 `skill-store/`，灵活配置挂载范围并支持 `agent-lens-bundle.json` 导出/导入。执行 **`覆盖并同步`** 前，明确列出有本地修改的工作区名称并标明同步方向（`规范技能库 -> 工作区副本`）与自动备份提示。
- **`规则（Rules）`**：在线查看与编辑全局 `GEMINI.md` 及各工作区 `AGENTS.md`，支持 `Cmd/Ctrl+S` 保存并在写入前自动备份旧版本。
- **`钩子（Hooks，只读）`**：只读查看全部全局与工作区钩子的触发事件、匹配器、源文件路径及完整未截断命令，支持一键 **`复制命令`**。
- **`配置清理（Config Cleanup）`**：中性计数角标，仅在存在高优先级失效 MCP 或技能遮蔽冲突时显示琥珀圆点（过期白名单授权不拉红色警报）。每条过期授权直接内联显示具体目标路径，源码预览自动定位并高亮对应行号，支持单条清理或一键 **`批量移除全部过期授权`**（含完整路径确认清单与单次时间戳备份）。

### 路由 `/guide` — `指南（Guide）`

- 内置 2 分钟交互式双语使用指南，涵盖快速开始、四色运行诊断、管理配置与技能、高级选项与快捷键速查。

---

## 4. 本地命令行速查（`./scripts/lens`）

全部任务能力均可通过 `./scripts/lens` 直接调用（内部路由至 `python3 -m lens_data.bounty`）：

```bash
# 预检 Git、manifest、Desktop Native 桥接、编码 CLI、Node/ast-grep 与 SQLite WAL 状态
./scripts/lens doctor [--repo /path/to/your-repo]

# 对 Markdown 清单、plan.json、INDEX.md 或 .bounties/ 目录执行出发前预检与批量导入
./scripts/lens preflight path/to/plan.md [--repo /path/to/your-repo] [--json]
./scripts/lens import path/to/plan.md --defer-protected --auto-chain [--dry-run] [--json]

# 启动本机服务（加 --mock-only 可启用隔离的模拟演示数据）
./scripts/lens serve --repo /path/to/your-repo --host 127.0.0.1 --port 4318

# 在独立工作树中执行任务 Markdown 规格文件（可选 auto / desktop_native / headless_cli）
./scripts/lens run --bounty .bounties/fix-parser.bounty.md [--backend auto|desktop_native|headless_cli] [--repo /path/to/your-repo]

# 刷新 .gate_artifacts/HANDOFF.md、在桌面端 Antigravity 打开工作树并输出续跑命令
./scripts/lens open --id bty-20261201-001 [--app Antigravity]

# 人工修复工作树后重新执行外层校验门禁
./scripts/lens verify --id bty-20261201-001

# 按 ID 执行合入、废弃（purge）、回退或归档失败
./scripts/lens merge --id bty-20261201-001
./scripts/lens purge --id bty-20261201-001
./scripts/lens revert --id bty-20261201-001
./scripts/lens impossible --id bty-20261201-002

# 查看实时指标或检视指定任务详情、流式日志、交接信息与 Diff
./scripts/lens metrics
./scripts/lens inspect --id bty-20261201-001

# 打包干净的宿主发布制品（自动排除模拟测试夹具与开发产物）
./scripts/lens release:host
```

---

## 5. 唯一必需校验门禁

提交或合入代码前，请统一执行仓库唯一门禁：

```bash
./.harness/merge_gate.sh
```
