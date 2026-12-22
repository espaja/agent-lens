# 常见问题 FAQ

> [English](../faq.md) | **简体中文**

## 1. 为什么不批量扫描我本机的技能源仓库作为“已安装技能”？

许多开发者会在本机维护一个汇总几十个参考技能或第三方技能的源码仓库，但并不希望其中所有技能都自动进入 Antigravity 的上下文。

- **显式授权原则**：Agent Lens 仅将官方发现路径中实际挂载的技能视为“已生效技能”，不会擅自批量扫描你的技能源仓库或静默建立链接。
- **正确用法**：如果你希望在「管理 -> 技能」中方便地按需安装本机源仓库里的某几个技能，可在 `~/.config/agent-lens/settings.json` 中配置 `localSkillRoots`（见 [配置与环境变量指南](./config-guide.md)），再由你在界面上显式选择具体技能安装到隔离仓并挂载到指定作用域。

---

## 2. 挂载工作区技能时，为什么 `.git/info/exclude` 保护是可选（opt-in）而非默认改写？

Antigravity 工作区技能需要以托管实体副本的形式落在 `{workspace}/.agents/skills/<slug>/`。对于使用 Git 管理的项目，不同团队有两种合理诉求：

- **个人本地挂载、不想污染 `git status`**：在挂载确认时勾选写入 `.git/info/exclude`，Agent Lens 会仅针对该挂载路径幂等追加精确的根锚定忽略规则，不修改团队共享的 `.gitignore`，也不会忽略已被 Git 跟踪的文件。
- **团队共享、希望随仓库提交**：不勾选该选项即可，挂载后的技能目录可直接纳入正常 Git 提交。

保持可选（opt-in）确保 Agent Lens 不会在未经你明确同意的情况下修改 `.git/info/exclude`。

---

## 3. 会话页中的四种诊断颜色分别代表什么？为什么 `grep` 退出码 1 不会把整个会话标红？

Agent Lens 将运行事件划分为 4 类诊断，让真实故障一目了然且减少误报：

- **错误（红）**：未恢复的命令、测试、工具或门禁验证失败。
- **超时 / 慢步（橙）**：空闲静默超时、硬上限卡死或单步耗时显著偏高。
- **权限 / 规则拦截（黄）**：被系统沙箱边界、白名单授权策略或仓库钩子拦截。
- **无害 / 已恢复（中性灰）**：无害的非零探测（如 `grep` 或 `git diff --quiet` 未命中返回 `1`），或早期报错已被后续步骤修复并通过验证。

无害与已恢复事件绝不会把会话标红或误判为异常结束。点击 **活动时间轴** 任意柱条即可查看真实命令与精简报错片段，也可点击 **`转为修复任务`** 自动带入失败上下文预填新建任务。

---

## 4. 误操作后如何从自动备份中恢复？

Agent Lens 在执行任何写入操作（规则编辑保存、技能覆盖/升级、单条或批量配置清理）前，都会在备份目录自动创建带时间戳的快照目录（默认 `~/.tmp/agent-lens-backups/`，若在 `settings.json` 中修改了 `paths.backupRoot` 则以自定义路径为准；界面反馈条也会直接展示并支持复制路径）。

常见恢复步骤：

1. **查看最近备份目录**：
   ```bash
   ls -lt ~/.tmp/agent-lens-backups/ | head -n 10
   ```
2. **恢复规则或配置文件**（如 `GEMINI.md`、`AGENTS.md`、`config.json`、`skills.json`）：
   直接将备份子目录中的原文件复制回目标路径即可，例如：
   ```bash
   cp ~/.tmp/agent-lens-backups/<时间戳-标签>/config.json ~/.gemini/config/config.json
   ```
3. **恢复已移除的软链**（`fix-symlink`）：
   查看备份目录中的 `removed-symlink.json` 获取 `path` 与 `target`，执行 `ln -s <target> <path>` 还原。
4. **恢复工作区托管技能副本**（执行 `规范技能库 -> 工作区副本` 覆盖前已自动备份）：
   将备份目录中保留的旧技能目录复制回 `{workspace}/.agents/skills/<slug>/` 即可。

---

## 5. 任务页的多仓库支持是如何工作的？

在 **任务（Tasks）**（`/`）页面顶部，仓库选择器可以汇总展示全部本机已发现 Git 仓库（`全部仓库`），或按单个仓库筛选。点击 **`新建任务`** 时直接从已发现仓库列表选择 **目标仓库**：

- 每个任务仍**严格绑定单个 Git 仓库原子执行**，拥有独立工作树、验证门禁、线性合入与一键回滚。
- 后端会严格校验目标路径属于已发现的本机 Git 仓库，越界路径一律返回 `403 repo_not_allowed`。

---

## 6. 如何在不丢失当前输入或弹窗状态的情况下切换中英文？

点击顶栏 **`EN | 中文`**（或通过 `?lang=zh-CN` / `?lang=en` 打开）。Agent Lens 会原地响应式刷新全部视图、说明与后端子标题，不会卸载重绘页面——已打开的弹窗、未保存的表单草稿、详情抽屉与当前标签页全部完好保留。

---

## 7. 从 GitHub 安装技能或检测上游更新时遇到限流（403 Rate Limit）怎么办？

未认证调用 GitHub API 的匿名配额较低（默认每小时 60 次）。只需在启动前导出只读权限的 `GITHUB_TOKEN` 环境变量即可大幅提升配额：

```bash
GITHUB_TOKEN=ghp_你的令牌 ./scripts/dev.sh
```

Agent Lens 仅在请求所配置的 `github.apiBase` 主机时附加 `Authorization: Bearer` 请求头，不会把令牌写入配置文件或发送至第三方主机。

---

## 8. 支持哪些技能安装来源与格式？多技能仓库或压缩包如何自动发现？

在「管理 -> 技能 -> 安装技能」面板中，你可以直接粘贴来源或上传文件：

- **GitHub 简写与完整链接**：支持 `owner/repo`、`owner/repo@ref`，以及完整仓库地址、`/tree/<ref>/<subpath>`（单技能或多技能目录）、`/blob/<ref>/<subpath>/SKILL.md`（或 `SKILL.markdown`）。
- **公开 HTTPS 直链**：支持指向单个 `.md` / `.markdown` 文件（如 `raw.githubusercontent.com`）或 `.zip` 压缩包的直链。
- **本地路径与浏览器上传**：支持本地单个 `.md`/`.markdown` 文件、单技能目录、多技能父目录或 `.zip` 压缩包，也支持在界面直接点击「选择文件」或拖入 `.zip` / `.md` / `.markdown` 文件（上限 `10 MB`）。

Agent Lens 会按三级规则自动发现并规范化：

1. **单技能识别与规范化**：包含 `SKILL.md` 或 `SKILL.markdown` 的目录会完整安装同级目录（保留 `scripts/`、`references/` 等文件），并在隔离仓库内统一规范为 `SKILL.md`，确保 Antigravity、Claude Code 与 Codex 都能正常识别；独立单文件 `.md`/`.markdown` 会自动整理为 `<slug>/SKILL.md`。
2. **多技能扫描（最多 3 层深度）**：对父目录、多技能 GitHub 仓库及多技能 `.zip` 压缩包向下扫描最多 3 层。仅命中 **1 个技能** 时自动定位；命中 **2 个及以上技能** 时展示候选清单支持批量安装（`<= 5` 个默认全选，`> 5` 个默认不选，方便按需勾选）。
3. **更新检测与配置包延续**：从多技能 GitHub 仓库安装的技能会保留精确的 `owner/repo/ref/subpath` 元数据，因此一键上游更新检测与 `agent-lens-bundle.json` 导出均可自动生效。

---

## 9. 私有或需要鉴权的链接怎么安装？ZIP 上传有哪些安全护栏？

- **私有或需鉴权的链接**：Agent Lens 不会索取浏览器 Cookie，也不会向任意第三方主机转发凭据（`GITHUB_TOKEN` 仅发送给配置的 `github.apiBase`）。如果直链返回 `HTTP 401/403` 或需要登录权限，请先在本地下载对应的 `.zip` 或 `.md`/`.markdown` 文件，再在「安装技能」面板点击「选择文件」或直接拖入安装。
- **ZIP 与上传安全护栏**：
  - **体积与数量限制**：压缩包与浏览器上传上限为 `10 MB`（解压后总大小上限 `25 MB`，单个技能最多 `40` 个文件、单文件上限 `5 MB`）。
  - **路径与软链防护**：自动拦截 Zip Slip 路径穿越（含 `..` 或绝对路径）及压缩包内的符号链接条目。
  - **自动清理与解包**：自动忽略 `__MACOSX/` 与 `.DS_Store` 等系统元数据；若 `.zip` 外层仅包裹了一层顶层目录（如 `repo-main/`），预检时会自动剥离识别内部技能。

---

## 10. 长时 `/swarm` 任务为什么不会被短超时误杀？真正卡死时会怎么处理？

Agent Lens 不使用容易误杀多步代理或 `/swarm` 任务的固定短超时，而是以无缓冲方式将执行器输出实时写入 `<worktree>/.gate_artifacts/logs/`，并持续监测 **多信号活跃心跳**：

- **默认阈值**：**15 分钟静默空闲超时**（`idle_timeout_sec`，默认 `900` 秒）+ **2 小时硬上限**（`max_timeout_sec`，默认 `7200` 秒）；可在 **新建任务 -> 高级选项**、任务 YAML frontmatter 或环境变量（`AGENT_LENS_RUNNER_IDLE_TIMEOUT` / `AGENT_LENS_RUNNER_MAX_TIMEOUT`）中按需调整。
- **哪些进展会续期心跳**：只要日志字节持续增长、工作树文件发生变化、只读 Antigravity `transcript.jsonl` / `conversation_summaries.db` 或桌面 `runState` 有更新（含协调器等待期间的子代理 `/swarm` 进展）或子进程组仍在消耗 CPU，空闲计时器就会自动重置。
- **智能快速失败**：如果进程确实在空闲窗口内完全卡死、触达硬上限、缺少可用编码 CLI（退出码 `126`/`127`）或遇到致命鉴权/配额异常，Agent Lens 会直接将其置为 `受阻`，不再白白消耗剩余重试次数。

---

## 11. 如何暂停、纠偏或在 `受阻` 后不丢失记忆与 KV 缓存恢复任务？

- **暂停与纠偏**：在运行中的任务上点击 **`暂停`**，随后点击 **`纠偏并继续`** 注入定向指导并在原隔离工作树内继续运行。
- **使用 `Desktop Native` 运行的任务**：
  1. 门禁失败后系统会在第 1 次尝试后热停步，不会另起冷启动新对话，原桌面侧边栏对话保持完整。
  2. 在抽屉工作树栏点击 **`复制修复追问`** 复制精简失败增量（`gateFixPrompt`），直接粘贴回**同一条桌面对话**即可继续修复（**100% 保留对话记忆与 KV 缓存**）。
  3. 在隔离工作树中修完后，点击 **`验证门禁`**（独立记为 `手动验证 #1`，不溢出尝试计数）即可晋级为 `可合并`。
- **使用 `Headless CLI` 运行的任务**：
  1. **首选（保留 CLI KV 缓存）**：点击 **`复制 CLI 续跑`** 一键复制 `cd "<worktree>" && agy --resume <session_id>`（无精确 ID 时回退为 `agy --continue`），直接续跑原 CLI 会话。
  2. **备选回退（切换桌面端 IDE）**：点击 **`冷交接至桌面端`**（或执行 `./scripts/lens open --id <task_id>`）打开工作树并刷新 `<worktree>/.gate_artifacts/HANDOFF.md`，再使用 **`复制冷交接`**。
  3. 修复完成后点击 **`验证门禁`**（或执行 `./scripts/lens verify --id <task_id>`）复验并线性合入主分支。

---

## 12. 什么时候该选 `Desktop Native` 还是 `Headless CLI`？为什么独立终端里 `Desktop Native` 不可选？

- **选用 `Desktop Native`（`desktop_native`）**：当你希望在 Antigravity 桌面侧边栏实时观察运行过程，并在门禁受阻时于同一对话内无缝追问、避免冷交接时最适合。它需要在 **Antigravity 桌面端内置终端** 中启动 `./scripts/dev.sh`（或 `./scripts/lens`），由桌面端自动注入 `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN` 与可选 `ANTIGRAVITY_PROJECT_ID`。Agent Lens 绝不做端口探测或绕过鉴权，因此在 `iTerm`、`Terminal.app` 等独立终端缺少上述变量时，**`Desktop Native`** 会保持禁用并展示行内说明，`Auto` 自动选择 **`Headless CLI`**。可执行 `./scripts/lens doctor` 查看 `desktop_native` 预检项与当前 `defaultBackend`。
- **选用 `Headless CLI`（`headless_cli`）**：适合独立终端（`iTerm` / `Terminal.app`）、需要无人值守多轮自动重试，或使用自定义 `AGENT_LENS_RUNNER_CMD` 脚本的场景。
- **执行审批策略（`极速 Turbo` / `自动 Auto` / `审阅 Review`）**：在 **新建任务 -> 高级选项** 中按需选择——`极速` 在隔离工作树内全自动执行，`自动` 拦截陌生命令，`审阅` 在执行变更类命令前先询问确认。
