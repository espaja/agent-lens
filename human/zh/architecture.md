# 架构与读写边界

> [English](../architecture.md) | **简体中文**

本文说明 Agent Lens 如何将 **严格只读的本地可观测** 与 **单一 SQLite WAL 任务执行平面**、**受控配置写入** 清晰隔离。

## 1. 读写边界与控制平面解耦

Agent Lens 严格划分两条执行边界：

- **观测路径严格只读**：扫描配置目录、读取 Antigravity 会话索引（`conversation_summaries.db` 使用只读不可变模式）与流式读取 `brain/` 对话记录，绝不修改任何会话数据。`session_store.py` 通过 `.git` 的 `gitdir:` 指针、历史 Antigravity 工作树路径以及 Desktop Native 任务标签/标题（`bounty:<id>` / `[<id>]`），将工作树与桌面原生任务会话准确归属回主代码仓和对应卡片（支持 `/sessions?bounty=<id>` 精准直达）。
- **单一任务执行平面（`lens_data/bounty/`）**：全部隔离任务运行、工作树（`worktrees/<taskId>`，分支 `bounty/<taskId>`）、线性合入、废弃（`purge`）、暂停/纠偏/续跑与回滚（`revert`），均通过 SQLite WAL 模式的 `${AGENT_LENS_HOME}/ledger.db`（默认 `~/.agent-lens/ledger.db`）并在 `repo_transition_lock` 互斥锁保护下统一编排。多仓库列表支持按本机已发现 Git 仓库汇总（`?repo=all` 或 `?repo=<abs_path>`），同时每个任务仍严格在单个已校验 Git 仓库内原子执行。
- **配置修改严格显式受控**：技能投影、规则编辑、单条配置清理（`/api/health/fix`）与批量移除过期白名单授权（`/api/health/fix-batch`）仅在用户显式确认后通过 `127.0.0.1` 本机回环接口执行，强制校验 CSRF 请求头，并在写入 `~/.gemini/` 或工作区 `.agents/` 前自动创建时间戳备份快照。

```mermaid
flowchart LR
    subgraph ReadOnly["只读观测源（绝不修改）"]
        DB["conversation_summaries.db (只读)"]
        BRAIN["brain/ 会话记录与产物"]
        NATIVE["官方配置、钩子与技能目录"]
    end

    subgraph Server["本机服务 127.0.0.1:4318"]
        SCAN["config_scanner / session_store / audit"]
        MGR["skill_manager (回环 CSRF + 自动备份)"]
        BOUNTY["lens_data/bounty/ (ledger.db WAL + worktrees)"]
    end

    subgraph WriteTargets["显式确认后的受控目标"]
        STORE["隔离技能仓 skill-store/"]
        CONFIG["~/.gemini/config/ 与工作区 .agents/"]
        WT["隔离任务工作树与目标 baseBranch"]
        BACKUP["时间戳备份目录"]
    end

    DB --> SCAN
    BRAIN --> SCAN
    NATIVE --> SCAN
    SCAN --> UI["Agent Lens 双语前端工作台 (EN / zh-CN)"]
    UI -- "用户显式确认" --> MGR
    UI -- "任务运行 / 暂停 / 纠偏 / 合入 / 废弃 / 回滚" --> BOUNTY
    MGR --> BACKUP
    MGR --> STORE
    MGR --> CONFIG
    BOUNTY --> WT
```

### 安全边界一览

- **仅限本机回环**：服务默认绑定 `127.0.0.1:4318`，拒绝非本机来源的写请求。
- **已发现仓库白名单校验**：多仓库任务创建与查询会严格校验 `repoPath` 是否属于本机已发现的真实 Git 仓库（含 `.git`），越界路径一律返回 HTTP `403`（`repo_not_allowed`）。
- **官方受控 Desktop Native 桥接（零端口探测）**：`desktop_runner.py` 仅读取官方环境变量中的本机回环地址 `ANTIGRAVITY_LS_ADDRESS`（严格校验 `127.0.0.1` / `localhost` / `[::1]`）、`ANTIGRAVITY_CSRF_TOKEN`（绝不写入日志、持久化存储或错误回显）及可选 `ANTIGRAVITY_PROJECT_ID`，回环通信自动绕过代理环境变量，绝不做端口扫描或越权绕过。
- **敏感文件预览拦截**：文件预览接口（`GET /api/preview?path=...&lines=...&startLine=...`）仅放行已允许的配置与工作区根目录，自动拦截 `.env*`、SSH 私钥、`*secret*`、`*credential*`、`token.json` 等凭据路径及 `.ssh` / `.aws` / `.gnupg` / `.kube` 目录。
- **Mock 夹具严格隔离**：`lens_data/bounty/mock_fixtures.py` 被 `scripts/release_host.sh` 排除在宿主发布包之外，仅当显式传入 `--mock-only` 启动服务时才可访问。
- **源码仓库零污染**：不会将外部技能源码仓直接批量扫描为“已安装技能”，避免未授权技能静默进入代理上下文。

---

## 2. 技能三层投影架构

通过 Agent Lens 安装的外部技能统一存放于隔离仓库 `~/.local/share/agent-lens/skill-store/<slug>/`（可通过 `paths.storeDir` 自定义），绝不直接落盘在 `~/.agents/` 或 `~/.gemini/` 下。只有在用户勾选对应作用域并点击保存后，才会按各代理实测生效的规范进行投影：

```mermaid
flowchart TD
    STORE["隔离技能仓库 (~/.local/share/agent-lens/skill-store/<slug>/)"]

    STORE -- "Antigravity 全局挂载" --> AG_GLOBAL["~/.gemini/config/skills.json\n绝对父路径 + include_only 白名单"]
    STORE -- "Antigravity 工作区 / 子目录挂载" --> AG_WS["{workspace}/.agents/skills/<slug>/\n托管实体副本 + .agent-lens-managed.json"]
    STORE -- "Claude Code 挂载" --> CLAUDE["~/.claude/skills/<slug>\n或 {workspace}/.claude/skills/<slug>（软链）"]
    STORE -- "Codex 挂载" --> CODEX["~/.codex/skills/<slug>（软链）\n工作区复用 .agents/skills/<slug>"]
```

**为什么三种作用域采用不同投影方式？**

1. **Antigravity 全局使用 `skills.json` 清单**：Antigravity 目录扫描器会跳过目录软链，且不会展开清单中的 `~` 波浪号路径；因此全局挂载统一写入绝对父路径配合 `include_only: ["<slug>"]`，既精准生效又避免把整个隔离仓库全部扫入。
2. **Antigravity 工作区使用托管实体副本**：Antigravity 会拒绝工作区清单指向工作区根目录之外的路径，也会忽略工作区越界目录软链；因此在工作区（或子目录）内生成实体副本，并写入 `.agent-lens-managed.json` 标记（记录来源路径与校验哈希）。一键升级时，Agent Lens 会自动同步全部托管副本；若副本在项目内被人工改过，覆盖同步前会明确列出受影响工作区名称、标明同步方向（`规范技能库 -> 工作区副本`）并在确认后先自动备份本地改动。
3. **Claude Code 与 Codex 使用软链**：两者均原生支持技能目录软链，直接软链投影即可与隔离仓库保持同步且零冗余复制。

---

## 3. 会话遥测提纯、四色诊断分类与规则继承

在 Antigravity 运行时，规则按 **全局底座 + 当前工作区**（`~/.gemini/GEMINI.md` + `{workspace}/AGENTS.md` + 按需技能/钩子/插件/MCP）叠加生效。`/sessions` 在内存中基于文件 `mtime` 缓存实时提纯真实遥测（后端返回纯英文/ASCII 结构化数据，前端按当前语言响应式本地化）：

1. **三路会话分流（`session_store.py`）**：
   - **`human`**：真实人工 IDE / CLI 对话，默认展示在「近期运行」列表中并计入工作区会话总数。
   - **`bounty_exec`**：隔离任务工作树执行会话，默认折出日常列表，可通过任务抽屉中的 **`在会话中打开`** 直达（`/sessions?bounty=<id>&session=<sid>`）。每条关联运行均保留其真实的单次结果（`passed`、`timed_out`、`blocked`），不会被父任务的 `MERGED` 状态覆盖。
   - **`probe`**：自动化探测会话，默认隐藏（`?includeSystem=1` 可恢复全部系统记录）。
2. **四色诊断分类器（`session_store.py`）**：
   - 将命令/工具/门禁事件准确归类为 **`error`**（未恢复的非零失败）、**`timeout`**（空闲/硬上限超时或慢步）、**`permission`**（沙箱、白名单或钩子拦截）以及 **`benign`**（无害 exit-1 探测如 `grep` 未命中，或后续已被通过的测试/门禁修复的早期报错）。无害/已恢复事件绝不会将会话标红。
3. **`SessionDetailResponse` 实时遥测**：
   - **`cardiogram`**：重采样为 `64` 根柱条（`bars[]`）与 1:1 对应的可交互 `slices[]`（携带真实命令文本、`cmdRecorded` 标记及精简 `stderrExcerpt`），提取诊断事件标记（`spikes[]`），并映射并行子代理泳道（`swimlanes[]`）。
   - **`equipment` 与 `equipmentCounts`**：将 `RULE`、`SKILL`、`HOOK`（`scan_configured_hooks()` 返回完整未截断 `command` 及 ASCII `commandSummary`）与 `MCP` 归类为 `anomaly` / `active` / `idle`。
   - **`deliverables` 与 `worktreeDiffSummary`**：通过 `difflib.SequenceMatcher` 计算真实 `+add/-del` 行数，区分当前会话改动与同级子代理/其他轮次改动（`attributionKind`、`actor`），并将 `.tmp/` 与 `/scratch/` 临时草稿折叠进 `tmpFiles`。

---

## 4. 双引擎任务执行平面与有界活性保障

`lens_data/bounty/` 是工作台接口（`/api/bounties/*`）与命令行工具（`./scripts/lens`）共享的唯一执行编排平面，在统一的 SQLite WAL 台账与 fail-closed 外层门禁下支持双引擎调度：

```mermaid
flowchart LR
    CREATE["创建并执行任务\nPOST /api/bounties"] --> LEDGER["SQLite WAL ledger.db\n(PENDING -> RUNNING / PAUSED)"]
    LEDGER -- "desktop_native\nConversationService 本机回环" --> WT["隔离工作树\nworktrees/{taskId} (bounty/{taskId})"]
    LEDGER -- "headless_cli\nProcessGroupRunner + active_pgid" --> WT
    WT -- "单调防篡改基线\n+ ./.harness/merge_gate.sh" --> READY["READY_TO_MERGE\n+ GateReport JSON"]
    READY -- "repo_transition_lock\nmerge / revert" --> BASE["目标仓 baseBranch\n(MERGED / REVERTED)"]
    LEDGER -- "废弃（回收 active_pgid 或归档对话）\n或重试耗尽 / impossible" --> CLEAN["工作树清理与终态收敛"]
```

- **执行引擎解析（`execution_backend`）**：支持 `auto`（默认）、`desktop_native` 或 `headless_cli`，台账持久化解析后的具体引擎（`executionBackend`）。显式指定 `desktop_native` 但桌面服务不可达时，快速返回 HTTP `503`（`desktop_native_unavailable`）。
- **执行策略与隔离模式**：支持 `execution_policy`（`turbo` / `auto` / `review`）、`isolation_mode`（`best_effort` 工作树隔离 / `os_enforced` 系统级沙箱）、DAG `depends_on` 前置依赖以及交互式 `pause` / `steer` / `resume` 控制。
- **桌面原生引擎（`lens_data/bounty/desktop_runner.py`）**：
  - 使用 Python 标准库发起本机回环 Connect HTTP+JSON 调用（`CreateConversation` 默认使用 `AGENT_LENS_DESKTOP_MODEL=pro`，`GetConversation`，以及废弃时尽力归档对话而不删除记录）。
  - 采用无竞态回合状态机（`LAUNCHING -> AWAITING_TURN_START -> RUNNING_TURN -> 稳定 RUN_STATE_IDLE`），实时流式落盘 `transcript.jsonl`，并在回合结束后比对主仓 `git status --porcelain` 检测越界改动（`worktree_boundary_violation`）。
  - 外层门禁受阻时采用单轮热停步（`GATE_BLOCKED`），生成精简增量诊断 `gateFixPrompt`（`复制修复追问`），在**同一条桌面对话**中 100% 保留记忆与 KV 缓存。
- **无头 CLI 引擎（`lens_data/bounty/runner.py`）**：
  - 在隔离进程组（`active_pgid`）内执行 `scripts/bounty_runner.sh`，支持多轮自动重试（界面统一展示 1-based `尝试 1/3`、`尝试 2/3`…，底层保持 0-based `BOUNTY_STRIKE` 兼容）。
  - 受阻时优先提供 `复制 CLI 续跑`（`agy --resume <session_id>`）保留 CLI 缓存，次选 `冷交接至桌面端`（`HANDOFF.md`）。
- **TOCTOU 串行化、落盘流式日志与活跃心跳**：全部状态变更在 `repo_transition_lock` 内原子提交；日志无缓冲写入 `<worktree>/.gate_artifacts/logs/`，默认执行 **15 分钟静默空闲超时**（`idle_timeout_sec`）+ **2 小时硬上限**（`max_timeout_sec`）。
- **单调防篡改基线与标准 `GateReport`**：`.harness/manifest.json` 中的 `protected_paths` 构成不可削弱的安全底线（`merge_protected_paths`），`./.harness/stage1_hook.sh` 与 `./.harness/merge_gate.sh` 均 fail-closed 并输出规范化 camelCase `GateReport` JSON 至 `.gate_artifacts/last_gate_report.json`。

---

## 5. 代码目录速览

| 目录 | 职责说明 |
| --- | --- |
| `lens_data/` | 零第三方依赖的 Python 标准库后端：统一配置（`settings.py`）、数据契约（`schema.py`）、来源判定（`origin.py`）、只读配置与完整钩子扫描（`config_scanner.py`）、健康审计（`audit.py`）、只读会话存储与四色诊断分类（`session_store.py`）、受控写入与批量清理管理（`skill_manager.py`）、本机服务（`server.py`）以及双引擎任务控制平面（`bounty/`：`models.py`、`ledger.py`、`engine.py`、`runner.py`、`desktop_runner.py`、`sandbox.py`、`mock_fixtures.py`） |
| `web/` | 基于 React + TypeScript + Vite 与设计令牌校验 CSS 的双语（`EN` / `zh-CN`）单视口 `100dvh` Agent Lens 工作台（`App.tsx`、`BountyHall`、`BountyLogDrawer`、`SessionsWorkspace`、`ManageView`、`GuideView`、响应式 `i18n/`） |
| `scripts/` | 自动识别关联工作树的启动脚本（`dev.sh`）、任务命令行入口（`lens`）与宿主发布脚本（`release_host.sh`） |
| `.harness/` | 仓库统一校验体系：`merge_gate.sh`、`stage1_hook.sh`、`manifest.json`、`rules/`（`ast-grep`）、`ui_smoke_probe.py` 与 `verify_loop_e2e.sh` |
| `tests/` | 基于临时隔离目录的单元测试与集成测试（`0` skipped），覆盖控制平面、尝试计数精度、多仓库任务、四色诊断、配置清理、设计令牌与前后端契约一致性 |
| `human/` | 面向人类用户的使用指南、配置手册与 FAQ（英文主文档 + `human/zh/` 简体中文镜像） |
