# 多 Agent 统一产物协议与操作指南

[English](../unified-artifacts.md) · [架构说明](architecture.md) · [配置指南](config-guide.md) · [首页](../../README.zh-CN.md)

在同一项目中切换使用 Google Antigravity、OpenAI Codex、Claude Code 和 Pi 时，各工具默认维护各自私有的计划、对话日志与草稿目录。缺少共享工作区契约时，并行或接力执行的 Agent 容易各自派生竞争副本（例如 `.tmp/*-v2`、`.tmp/*-v3`、私有 `brain/` 草稿目录以及 `~/.codex/visualizations/` 快照），导致权威产物悄然分叉并过时。

多 Agent 统一产物方案通过严格的**读写分离**解决这一问题：

1. **写入侧（便携独立工具包）**：`./scripts/agent-artifacts`（`python3 -m tools.agent_artifacts`）在 Git 或非 Git 工作区初始化自包含的 `<workspace>/.agent-artifacts/` 契约、零外部依赖的独立守门脚本（`.agent-artifacts/bin/gate.py`）以及面向 4 个 CLI 的薄 Hook 适配层。
2. **读取侧（Backread 只读关联）**：Backread（`lens_data/workspace_artifacts.py`）被动发现 `.agent-artifacts/` 并将其与 4 个 CLI 的原生会话日志关联，不改动目标工作区、不拉起任务，也绝不改写正式 `matter_ledger` 中的已审阅结论。

配套跨 Agent 技能文件位于 [SKILL.md](../../tools/agent_artifacts/skill/SKILL.md)，可通过 `sync-global --apply` 安装到 `~/.agents/skills/unified-artifacts/SKILL.md`。

## 为什么采用读写分离（以及为何通信协议无法替代本地文件契约）

- **写入侧只统一高信噪比产物**：人类主导的规格说明（`spec.md`）、按任务隔离的可变计划（`plan.md`）、权威交付物、仅追加的 `handoffs.jsonl` 交接台账以及脚本生成的验证证据。即使 Backread 未运行或 Agent 处于沙箱环境，目标工作区仍可通过 `.agent-artifacts/bin/gate.py` 确定性守门。
- **读取侧保留各工具原生存储**：原始对话、记忆、`brain/` 运行目录和可视化产物继续留在原生位置（`~/.gemini/antigravity{,-cli}/brain/`、`~/.codex/sessions/`、`~/.claude/projects/`、`~/.pi/agent/sessions/`）。Backread 按显式 ID、文件接触记录、工作树/分支/提交指纹与时间窗口进行只读关联。
- **为什么 MCP、MCP Apps、A2A 和 ACP 无法替代仓库内本地产物**：

| 协议 | 通信方向与定位 | 为何不能替代 `.agent-artifacts/` |
| --- | --- | --- |
| **MCP**（Model Context Protocol，AAIF） | 纵向 Agent ↔ 工具/资源 JSON-RPC | 负责暴露工具与资源，不定义工作区产物目录、Git 跟踪策略或跨 CLI 交接台账。 |
| **MCP Apps**（`SEP-1865`、`ui://`、`text/html;profile=mcp-app`） | 面向 MCP 工具结果的双层沙箱 iframe 交互界面 | 定位为无状态临时界面展示，不是本地持久化与验真协议。 |
| **A2A**（Agent2Agent，AAIF） | 横向 Agent ↔ Agent 的 HTTP/JSON-RPC 任务委派与 Agent Card | 面向跨框架/远端编排传递不透明线上传输产物，不构成 Git 或非 Git 本地工作区契约。 |
| **ACP**（Agent Client Protocol，Zed + JetBrains，如 `agy acp`） | 编辑器/IDE ↔ 本地 Agent 子进程的 stdio JSON-RPC | 面向单会话 IDE 交互流式传输 diff、计划和权限，并非跨 CLI 落盘持久状态。 |

锚定在 `<workspace>/.agent-artifacts/` 的纯文本可审查文件配合确定性本地守门脚本，是 4 个 CLI 都能稳定读写的最小持久层。

## 经实证验证的 4-CLI 兼容矩阵

下表基于本机二进制实测与官方/内置文档核验：**Antigravity** CLI `1.6.4` / 桌面端 `2.43.1`、**Codex** CLI `0.180.0` / 桌面端 `26.1218.51550`、**Claude Code** v2.1.277+ 官方文档、**Pi** `1.11.0`（`@earendil-works/pi-coding-agent`，扩展加载器兼容旧 `@mariozechner/*` 导入别名）。

| 维度 | Antigravity（`1.6.4` / App `2.43.1`） | Codex（`0.180.0` / App `26.1218.51550`） | Claude Code（`v2.1.277+`） | Pi（`1.11.0`，`@earendil-works/pi-coding-agent`） |
| --- | --- | --- | --- | --- |
| **指令发现与优先级** | 向上累计加载至 `.git`/`.jj` 根（`AGENTS.md`、`GEMINI.md`、`.agents/{AGENTS,GEMINI}.md`、`.agents/rules/*.md`）+ 全局 `~/.gemini/GEMINI.md` 与 `~/.gemini/config/`；按真实路径去重，不向工作区根下层子目录递归。 | 全局 `$CODEX_HOME/{AGENTS.override.md, AGENTS.md}` + 项目根→当前目录（每目录最多 1 个）：`AGENTS.override.md` > `AGENTS.md` > `project_doc_fallback_filenames`（默认 `[]`）。 | 通过 `cc-plugin-agents-md@builtin` 原生读取 `AGENTS.md`（默认 `instructionFiles: "claude-md-or-agents-md"`），**前提是**当前目录及祖先目录**不存在任何** `CLAUDE.md`、`.claude/CLAUDE.md` 或 `CLAUDE.local.md`。全局 `~/.claude/CLAUDE.md` 与 `.claude/rules/*.md` 照常加载。 | 全局 `~/.pi/agent/` + 祖先目录根→当前目录（**每目录仅首命中**，按真实路径去重；linked worktree 优先覆盖主仓）：`AGENTS.override.md` > `AGENTS.md` > `AGENTS.MD` > `CLAUDE.md` > `CLAUDE.MD`。上下文文件加载不要求项目信任。 |
| **指令体积上限** | 单文件硬上限 **`24,000` 字节**（展开 `@[label](path)` 后按行截断）+ 聚合常驻预算 **`20,000` Token**（`defaultRulesBudget`，超限降级为路径指针）。 | 项目链合并上限 **`32,768` 字节（32 KiB）**（`project_doc_max_bytes`，超限告警并截断，可在 `config.toml` 调整）。 | 软告警 **200 行 / 40K 字符**（`/status`）；硬跳过 **4 MiB**。Edit/Write 拒绝穿透符号链接写入。 | 无硬编码字节上限（原样注入 `<project_context>`，仅受模型上下文窗口约束）。 |
| **原生计划与 `plansDirectory`** | **不支持。**按产品隔离在 `~/.gemini/antigravity/brain/<id>/`（桌面端）与 `~/.gemini/antigravity-cli/brain/<id>/`（CLI）。 | **不支持。**计划位于 `~/.codex/plans/`，桌面端可视化产物位于 `~/.codex/visualizations/`。 | **唯一支持 `plansDirectory` 的 CLI**（默认 `~/.claude/plans/`；未配置时 `init` 会设为 `.agent-artifacts/claude-plans`）。 | **不支持。**仅支持配置 `sessionDir`，无内置计划目录。 |
| **Stop / 收尾 Hook 配置** | `.agents/hooks.json`（受限模式下禁用），顶层**按 Hook 名建键**，**`Stop` 为扁平数组**（无 matcher 包装）。进程工作目录为 `.agents/` 而非仓库根。 | `.codex/hooks.json`（`hooks` 特性为 `stable true`），结构 `{"hooks":{"Stop":[{"hooks":[...]}]}}`。**受 `/hooks` 哈希信任门控**，修改命令后哈希失效需重新确认。 | `.claude/settings.json`（`hooks.Stop`，结构与 Codex 一致）。默认限制连续阻断上限 8 次（`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP`）。 | `.pi/extensions/artifact-gate.ts`（需在 `~/.pi/agent/trust.json` 授予项目信任）。必须挂载 **`agent_before_settle`**，**禁止**使用 `agent_end`。 |
| **阻断协议与循环保护** | 输入输出均为**严格 camelCase protojson**（`cwd`、`conversationId`、`continuationActive`）。**失败放行警告**：非零退出码（含退出码 `2`）、非法 JSON 或未知字段均会 **fail-open**！阻断必须**退出码 `0`** 且输出 `{"decision":"continue","reason":"..."}`。 | **snake_case** stdin（`cwd`、`session_id`、`turn_id`、`stop_hook_active`）。通过**退出码 `0`** + `{"decision":"block","reason":"..."}`（或退出码 `2` + stderr）阻断。项目级 `.codex/config.toml` 中的旧版 `notify` 会被忽略。 | **snake_case** stdin（`cwd`、`session_id`、`stop_hook_active`）。通过**退出码 `0`** + `{"decision":"block","reason":"..."}`（或退出码 `2` + stderr）阻断。 | 进程内 TypeScript 返回对象：`gate.py --adapter pi-settle` 非零退出（退出码 `2`）时返回 `{ entries: [...event.entries, { type: "custom_message", customType: "artifact-gate", content, display: false }], continue: true }`；通过 `agent_start` 重置 `continuedThisRun` 防止死循环。 |

### 工具包内建的关键跨端避坑设计

1. **单一守门内核 + 薄适配层**：不要让 Antigravity 与 Codex/Claude 复用同一份原始 Hook JSON。`init` 将全部校验逻辑固化在独立的 `.agent-artifacts/bin/gate.py`，再生成各端薄适配配置（`antigravity-stop`、`codex-stop`、`claude-stop`、`pi-settle`、`git-pre-commit`）。
2. **Claude Code 的 `CLAUDE.md` / `CLAUDE.local.md` 遮蔽陷阱**：在 Claude Code v2.1.277+ 中，只要当前目录或祖先目录新增了个人 `CLAUDE.local.md`，就会静默停用 `AGENTS.md`，除非 `CLAUDE.md` 导入了 `@AGENTS.md`，或在 `~/.claude/settings.json` 将 `pluginConfigs["cc-plugin-agents-md@builtin"].options.instructionFiles` 设为 `"claude-md-and-agents-md"`。
3. **不能依赖 `plansDirectory` 做四端统一**：仅 Claude Code 支持该配置，Codex、Antigravity 和 Pi 均不支持。跨端统一只能锚定在 `<workspace>/.agent-artifacts/`、`AGENTS.md` 与确定性守门脚本。
4. **Pi 必须使用 `agent_before_settle` 而非 `agent_end`**：`agent_end` 触发于重试、压缩与排队任务之前；在 `agent_before_settle` 守门并加单轮续跑保护，才能既不错过真实收尾又避免无限循环。
5. **指令体积红线**：将全局规则控制在 **1.5–3 KiB**、仓库根 `AGENTS.md` 控制在 **8 KiB 以内**，即可同时为 Antigravity 24,000 B 单文件上限和 Codex 32,768 B 合并链上限留足安全余量。

## 工作区目录结构与策略

```text
<workspace>/
  AGENTS.md                               # 可选精简契约块（< 1.5 KiB）
  .agent-artifacts/
    manifest.json                         # schemaVersion: 1、activeTaskId、canonicalDeliverables、模式配置
    handoffs.jsonl                        # 仅追加（O_APPEND）、线性 O(N) 脱敏的单行 JSON 台账
    tasks/
      <task_id>/                          # 合法正则：^[a-z0-9][a-z0-9._-]{0,63}$
        spec.md                           # 人类主导的范围与验收约束
        plan.md                           # 按任务隔离的可变计划（原地更新）
        deliverables/                     # 按任务归档的交付物目录
    evidence/
      <task_id>/
        <run_id>.json                     # 脚本生成的验真证据（producer + 15 字段 outputSha256）
    bin/
      gate.py                             # 零外部依赖的纯标准库 Python 守门脚本
    claude-plans/                         # 可选 Claude Code plansDirectory 目标目录
```

- **证据防篡改校验（`outputSha256`）**：`verify` 对紧凑 UTF-8 JSON（`sort_keys=True`、`separators=(",", ":")`）的精确 15 个规范字段计算 SHA-256 十六进制摘要：`schemaVersion`、`runId`、`taskId`、`ts`、`producer`、`command`、`cwd`、`branch`、`headSha`、`dirtyFilesCount`、`exitCode`、`passed`、`durationMs`、`stdoutTail`、`stderrTail`，并固定 `producer: "agent-artifacts/verify"`。`gate.py` 与 Backread 都会重算该哈希，拒绝手写伪造或被篡改的证据。
- **Git 跟踪模式（`--git-mode`）**：
  - `local-exclude` *（默认）*：将 `.agent-artifacts/` 追加到 `.git/info/exclude`，不污染 `.gitignore` 与提交记录；`git-pre-commit` 会阻止误暂存 `.agent-artifacts/`。
  - `tracked`：将 `.agent-artifacts/` 纳入 Git 跟踪，并在 `.gitattributes` 写入 `.agent-artifacts/handoffs.jsonl merge=union`。
  - `hybrid`：仅跟踪 `manifest.json`、`handoffs.jsonl` 与 `tasks/*/spec.md`，通过 `.agent-artifacts/.gitignore` 排除 `deliverables/`、`tasks/*/deliverables/`、`evidence/`、`bin/` 与 `claude-plans/`。
  - **非 Git 工作区**：自动跳过 `.git/info/exclude`、`.gitattributes` 和 `pre-commit` 安装，直接以 `.agent-artifacts/manifest.json` 作为工作区锚点。
- **守门模式（`--gate-mode`）**：`cli+git` *（默认，安装 4 个 CLI 适配层并串联 `.git/hooks/pre-commit`）*、`cli-only` *（适合非 Git 工作区）* 或 `git-only`。
- **并发单写纪律**：并行代码修改遵循 **1 个任务 = 1 个 Git worktree/分支**，可变计划按 `tasks/<task_id>/plan.md` 隔离，交接状态统一写入仅追加的 `handoffs.jsonl`。

## 运维操作手册（可直接复制执行）

在 `agent-lens` 仓库根目录运行 `./scripts/agent-artifacts`（或 `python3 -m tools.agent_artifacts`）。

### 1. 本机与工作区只读体检（`doctor`）

只读检查已安装 CLI 版本、全局规则副本漂移、Codex 过期 `[[skills.config]]` 路径、Pi `trust.json` 覆盖范围、Claude 遮蔽风险、`AGENTS.md` 字节预算及 `.agent-artifacts/` 钩子健康度（零写入）：

```sh
./scripts/agent-artifacts doctor
./scripts/agent-artifacts doctor --workspace ~/code/work/phi/PhiLog --json
```

### 2. 安全收敛全局规则与跨端技能（`sync-global`）

`sync-global` 默认以 **dry-run 演练模式** 运行，不加 `--apply` 不会修改任何文件。传入 `--apply` 后，会先为每个将被替换的文件创建带时间戳的备份（可用 `--backup-dir` 指定备份目录），再将全局规则收敛到 `~/.agents/AGENTS.md`（若现有文件存在内容分叉而非完全一致或严格超集，会拒绝静默覆盖），将 `~/.claude/CLAUDE.md`、`~/.codex/AGENTS.md`、`~/.gemini/GEMINI.md`、`~/.pi/agent/AGENTS.md` 软链指向该源文件，并将 [SKILL.md](../../tools/agent_artifacts/skill/SKILL.md)（或 `--skill-source`）安装到 `~/.agents/skills/unified-artifacts/SKILL.md`。

```sh
# 1. 先预览演练计划（零写入）
./scripts/agent-artifacts sync-global \
  --source ~/.agents/AGENTS.md \
  --prune-codex-stale-skills \
  --trust-pi-dir ~/code/work

# 2. 核对计划后显式执行（写入前自动备份）
./scripts/agent-artifacts sync-global \
  --source ~/.agents/AGENTS.md \
  --prune-codex-stale-skills \
  --trust-pi-dir ~/code/work \
  --apply
```

### 3. 初始化 Git 与非 Git 工作区（`init`）

合并已有 Hook 或配置文件前，工具会先备份为 `<file>.bak.<timestamp>`。加上 `--update-agents-md` 会幂等地向 `<workspace>/AGENTS.md` 写入精简（< 1.5 KiB）的 `<!-- agent-artifacts:start --> ... <!-- agent-artifacts:end -->` 契约块，并检查 Antigravity / Codex 字节上限。

**Git 工作区示例**（如 `~/code/work/phi/PhiLog`）：

```sh
# 先演练预览
./scripts/agent-artifacts init ~/code/work/phi/PhiLog \
  --git-mode local-exclude \
  --gate-mode cli+git \
  --update-agents-md \
  --dry-run

# 正式初始化
./scripts/agent-artifacts init ~/code/work/phi/PhiLog \
  --git-mode local-exclude \
  --gate-mode cli+git \
  --update-agents-md
```

**非 Git 工作区示例**（如 `~/code/work/work-ops`）：

```sh
# 先演练预览
./scripts/agent-artifacts init ~/code/work/work-ops \
  --gate-mode cli-only \
  --update-agents-md \
  --dry-run

# 正式初始化（自动跳过 Git exclude 与 pre-commit）
./scripts/agent-artifacts init ~/code/work/work-ops \
  --gate-mode cli-only \
  --update-agents-md
```

配合第 4 步为任务声明权威交付物路径后，各 Agent 都会原地更新同一份权威文件，不再反复产生 `.tmp/*-v2`/`-v3` 目录分叉。

### 4. 日常多 Agent 交接工作流（`task` → `verify` → `handoff` → `gate`）

```sh
# 创建并激活任务，声明权威交付物路径
./scripts/agent-artifacts task create sa8775-manual \
  --workspace ~/code/work/phi/PhiLog \
  --title "SA8775 developer manual unification" \
  --deliverable manual=platforms/sa8775/sa8775-developer-guide.html \
  --set-active

# 查看任务列表或切换当前活跃任务
./scripts/agent-artifacts task list --workspace ~/code/work/phi/PhiLog
./scripts/agent-artifacts task activate sa8775-manual --workspace ~/code/work/phi/PhiLog

# 执行真实校验命令并生成防篡改证据 JSON
./scripts/agent-artifacts verify \
  --workspace ~/code/work/phi/PhiLog \
  --task sa8775-manual \
  --agent codex \
  -- python3 -m unittest

# 追加原子交接记录，引用刚生成的证据文件
./scripts/agent-artifacts handoff \
  --workspace ~/code/work/phi/PhiLog \
  --task sa8775-manual \
  --agent codex \
  --status ready_for_handoff \
  --summary "Updated canonical manual sections and verified checks." \
  --deliverable platforms/sa8775/sa8775-developer-guide.html \
  --evidence .agent-artifacts/evidence/sa8775-manual/<run_id>.json \
  --next-owner antigravity \
  --next-step "Verify rendered layout and publish export"

# 手动运行守门检查（平时由 CLI Stop 或 Git pre-commit 自动调用）
./scripts/agent-artifacts gate \
  --workspace ~/code/work/phi/PhiLog \
  --adapter cli \
  --require-evidence
```

纯只读轮次不会触发无意义打扰；存在实质性改动时，`gate` 会校验交接记录时效、JSONL 格式与脱敏安全、`evidenceRefs`（`producer`、`outputSha256`、`passed == true`），并对 `.tmp/*-v2`/`-v3` 类分叉目录发出告警。

### 5. 初始化后的手动信任步骤

以下两款 CLI 在执行工作区 Hook/扩展前需要显式授予信任：

- **Codex CLI（`0.180.0`）**：在已初始化的工作区启动 Codex，运行 `/hooks` 并批准 `.codex/hooks.json`。Codex 按命令哈希绑定信任，此后只要修改过 Hook 命令，就必须再次运行 `/hooks` 批准，否则 Hook 会静默跳过。
- **Pi（`1.11.0`）**：在 Pi 中交互信任该工作区或其上级目录（如 `~/code/work`），或执行 `./scripts/agent-artifacts sync-global --trust-pi-dir ~/code/work --apply` 更新 `~/.pi/agent/trust.json`，`.pi/extensions/artifact-gate.ts` 才会生效。
- **Antigravity**：确认工作区未处于受限模式（Restricted Mode 会禁用工作区 `.agents/hooks.json`）。
- **Claude Code**：若工作区同时存在 `CLAUDE.md` 或 `CLAUDE.local.md`，请在 `CLAUDE.md` 中加入 `@AGENTS.md`，或在 `~/.claude/settings.json` 将 `pluginConfigs["cc-plugin-agents-md@builtin"].options.instructionFiles` 设为 `"claude-md-and-agents-md"`。

### 6. Backread 只读关联与治理集成

Backread 使用 `O_NOFOLLOW`、有界读取、线性 `O(N)` 脱敏（`scrub_sensitive_text`）及仅缓存有效解析结果的 `parse_cache` 被动读取 `.agent-artifacts/`：

- **只读 HTTP 接口（`lens_data/server.py` + `lens_data/workspace_artifacts.py`）**：
  - `GET /api/workspace-artifacts?workspace=<path>` 返回解析后的 `manifest.json`、任务规格/计划/交付物清单、`handoffs.jsonl`（宽容解析并报告 `diagnostics.malformedLines`）、证据完整性标记以及关联后的 4-CLI 会话。
  - 强制执行 Backread 工作区路径白名单、拦截敏感路径、`POST` 返回 `405`，且响应固定携带 `Cache-Control: no-store`。
- **严格分层会话归因**：
  - `linked`：`handoffs.jsonl` 中显式匹配 `sessionId`，或会话轮次带有 `[task:<task_id>]` / `[goal:<m-xxxx>]` 锚点。
  - `observed`：会话的 `files_read`/`files_modified` 接触了 `.agent-artifacts/tasks/<task_id>/...`、`handoffs.jsonl` 或引用证据，或在交接时间窗内精确匹配 `(worktree, branch/headSha)`。
  - `candidate`：命中同一 Git `repoCommonDir`（或规范化非 Git 工作区根）且时间窗重叠——严格隔离，绝不混入已确认统计与状态。
- **目标契约被动副作用（`lens_data/goals/attribution.py`）**：识别 `[task:<task_id>]` 锚点与 `.agent-artifacts/` 文件接触、补齐 `gitBranch`（及 `headSha`），并将经校验的 `.agent-artifacts/evidence/` 记录投影到 `verification.scriptEvidence` 且标记 `provenance: "script_evidence"`；篡改或未通过校验的证据隔离在 `verification.flaggedEvidence`（`provenance: "unverified_script_evidence"`、`passed: False`），绝不计为通过。
- **事项候选自动发现（`lens_data/matter_ledger/discovery.py`）**：自动将活跃任务的 `spec.md`、`plan.md`、`handoffs.jsonl` 与有效 `evidence/*.json`（`kind: "doc"|"evidence"`，排除被篡改证据）呈现为只读候选来源，不触碰 `ledger.db`。
- **每周体检漂移巡检（`lens_data/checkup/scanners.py`）**：`scan_workspace_artifact_contracts` 检测 `.agent-artifacts/` 符号链接、缺失或非法 `manifest.json`、损坏的 `handoffs.jsonl` 行、被篡改的 `outputSha256` 证据、超过 24,000 B 的根 `AGENTS.md` 或超过 32,768 B 的 Codex 合并指令链，以及缺少 `@AGENTS.md` 导致的 `CLAUDE.md`/`.claude/CLAUDE.md`/`CLAUDE.local.md` 遮蔽风险，同时不会将 `.agent-artifacts` 误报为临时杂物目录。

## 常见问题排查

| 现象 | 常见原因 | 处理方法 |
| --- | --- | --- |
| Antigravity 的 Stop Hook 从不阻断 | 脚本返回了非零退出码（如退出码 `2`）或输出了 snake_case/未知 JSON 字段（Antigravity 会 fail-open） | 确认 `.agents/hooks.json` 调用 `python3 ../.agent-artifacts/bin/gate.py --adapter antigravity-stop`，且未处于受限模式。 |
| Codex 的 Stop Hook 静默跳过 | `.codex/hooks.json` 的命令哈希尚未授权或编辑后失效 | 在工作区内启动 Codex 运行 `/hooks` 并重新批准当前哈希。 |
| Pi 收尾守门不触发 | 工作区或上级目录不在 `~/.pi/agent/trust.json` 中，或误挂到了 `agent_end` | 添加信任目录（`sync-global --trust-pi-dir <dir> --apply`），并确认 `.pi/extensions/artifact-gate.ts` 监听 `agent_before_settle`。 |
| Claude Code 忽略了 `AGENTS.md` | 当前目录或祖先目录存在 `CLAUDE.md` 或 `CLAUDE.local.md` | 删除多余的 `CLAUDE.local.md`、在 `CLAUDE.md` 中写入 `@AGENTS.md`，或配置 `instructionFiles: "claude-md-and-agents-md"`。 |
| 证据文件被守门脚本或 Backread 拒绝 | 文件被手工修改，或缺少 `producer: "agent-artifacts/verify"` | 重新运行 `./scripts/agent-artifacts verify --task <id> -- <cmd...>`，并在 `handoff` 中引用新的证据路径。 |
| `git-pre-commit` 拦截了 `.agent-artifacts/` | 当前为 `local-exclude` 模式但强制暂存了 `.agent-artifacts/` 下文件 | 取消暂存（`git reset HEAD .agent-artifacts`），或明确切换为所需的 `--git-mode`。 |
