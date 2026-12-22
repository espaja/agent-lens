# 配置清理与诊断指南

> [English](../health-guide.md) | **简体中文**

Agent Lens 内置通用的只读配置审计引擎（`lens_data/audit.py`），不硬编码任何个人目录或项目名，共覆盖 **7 类检查（8 条子规则）**：其中 **5 项支持带自动备份的一键安全清理**（含过期白名单授权的批量移除），**3 项涉及人工判断，需要你确认后手动处理**。

你可以在工作台的 **管理 -> 配置清理**（位于主标签 `技能 | 规则 | 钩子` 下方的次级按需入口，仅在存在高优先级失效 MCP 或技能遮蔽冲突时亮起琥珀圆点）中实时查看并清理，也可以在终端执行只读命令检查：

```bash
python3 -m lens_data.audit --json
```

---

## 1. 全量检查与处理决策表

| 编号 | 诊断分类（`category`） | 检查项与触发条件 | 修复方式 | 一键动作（`fixAction`）与备份行为 |
| --- | --- | --- | --- | --- |
| 1 | `dangling_symlink` | **悬空软链**：用户目录常见点文件软链（含 `audit.extraDotfileLinks`）、全局技能/配置目录，以及各工作区与子目录 `.agents/`、`.claude/` 下指向不存在目标的软链 | **一键清理** | `remove_dangling_symlink`：将原软链路径与指向目标写入 `removed-symlink.json` 备份后移除失效软链 |
| 2 | `stale_project` | **过期项目记录**：`~/.gemini/config/projects/*.json` 中 `folderUri` 指向的本地目录已不存在 | **一键清理** | `remove_stale_project`：先复制原 JSON 至备份目录，再移除该过期元数据文件 |
| 3 | `stale_permission` | **过期白名单授权**：`~/.gemini/config/config.json` 中 `userSettings.globalPermissionGrants.allow` 引用了一次性 `brain/*/scratch/` 目录、已不存在的本地文件/可执行命令路径，或已归档目录（`workspaces.archivedDirNames`）。每条记录内联展示具体目标条目与 1-based 行号 | **单条或一键批量清理** | `remove_stale_permission`（单条）或 `remove_stale_permissions_batch`（存在 `>= 2` 条过期授权时可点击 **批量移除全部过期授权**，调用 `POST /api/health/fix-batch`）：先完整备份 `config.json`（批量同时生成 `removed-grants.json`），二次复检每条确已过期后原子移除 |
| 4a | `manifest_path_error` | **全局 `skills.json` 未展开 `~` 路径**：`~/.gemini/config/skills.json` 中出现 `~` 或 `~/`，Antigravity 不展开波浪号会导致条目静默失效 | **一键修复** | `fix_manifest_tilde_path`：先备份 `skills.json`，再原子展开为当前用户的绝对路径 |
| 4b | `manifest_path_error` | **工作区 `skills.json` 越界路径**：工作区或子目录 `.agents/skills.json` 中的路径指向工作区根目录之外，会被 Antigravity 拒绝加载 | **手动处理** | 需手动移除越界条目，并在「管理 -> 技能」中重新勾选该工作区以生成托管实体副本 |
| 5 | `symlink_skill_ignored` | **软链技能被忽略**：全局 `~/.agents/skills/` 或工作区/子目录 `.agents/skills/` 下存在指向有效 `SKILL.md` 的目录软链（全局若已在 `skills.json` 中声明则会跳过） | **一键修复** | `migrate_skill_symlink_to_manifest`：全局转为 `skills.json` 绝对父路径 + `include_only`（若 `~/.claude/skills` 桥接指向 `~/.agents/skills` 则保留原软链供 Claude Code 复用）；工作区/子目录备份后转换为托管实体副本 |
| 6 | `broken_mcp` | **失效 MCP 服务** *（高优先级）*：`~/.gemini/config/mcp_config.json` 或 `~/.gemini/antigravity/mcp_config.json` 中 MCP 服务的绝对路径启动命令或入口脚本（`.js`/`.mjs`/`.cjs`/`.py`/`.sh`）不存在 | **手动处理** | 请确认对应工具是否已移动或卸载，随后手动修正 `mcp_config.json` 中的路径 |
| 7 | `skill_shadow_conflict` | **技能遮蔽冲突** *（高优先级）*：同一技能 `slug` 同时出现在全局 `~/.agents/skills/` 与某个工作区 `.agents/skills/` 中，且最终解析目录不同，可能导致工作区静默覆盖全局版本 | **手动处理** | 前往「管理 -> 技能」核对两个来源，决定保留统一版本还是按项目刻意覆写 |

> 说明：`POST /api/health/fix` 与 `POST /api/health/fix-batch` 均强制执行本机回环 CSRF 校验、显式确认（批量移除要求 `confirm: true`）与白名单动作限制，并在写入前复检每条目标的路径与过期状态（绝不会误删有效工作区授权或有效软链）。

---

## 2. 修改前全透明确认、定位行号预览与回滚

在改动任何配置文件之前，**管理 -> 配置清理** 会在确认框中完整展示受影响配置文件路径、目标授权条目、源码行号与自动备份路径：

- **自动定位到出错行号**：展开 **技术细节与源文件** 时，系统会自动按目标行号请求局部片段（`GET /api/preview?...&startLine=<n>`），自动滚动并高亮对应行号，而不再只截取前 20 行。
- **自动时间戳备份**：所有单条清理、批量移除过期授权、规则保存与技能覆盖/更新前，都会先在备份目录（默认 `~/.tmp/agent-lens-backups/`，可通过 `paths.backupRoot` 自定义）创建带时间戳与动作标签的子目录：
  - `fix-symlink`：保存 `removed-symlink.json`（含 `path` 与 `target`，可用 `ln -s <target> <path>` 还原）
  - `fix-project`：保存被移除前的原项目 `.json` 文件（复制回 `~/.gemini/config/projects/` 即可还原）
  - `fix-permission`：保存修改前的完整 `config.json`（复制回 `~/.gemini/config/config.json` 即可还原）
  - `fix-permissions-batch`：为本次批量清理保存一份完整 `config.json` 以及记录全部已移除条目的 `removed-grants.json`
  - `fix-manifest-tilde`：保存修改前的完整 `skills.json`
  - `migrate-<slug>`：保存迁移前的清单副本与 `migrated-symlink.json`

清理完成后，界面反馈条会直接展示并支持一键复制本次备份的完整路径，随时可回滚。

---

## 3. 已知边界与注意事项

1. **远端 `ssh` 命令不误报**：`stale_permission` 遇到以 `ssh ` 开头或包含 ` ssh ` 的命令白名单时，会主动跳过本地路径校验，避免将远端服务器路径误判为本机缺失文件。
2. **相对命令名不做强制解析**：`broken_mcp` 仅校验以 `/` 开头的绝对启动命令与绝对入口脚本路径，对依赖 `PATH` 查找的相对命令（如 `npx`、`uvx`、`node`）不误报；但如果其参数中包含不存在的绝对脚本路径仍会被检出。
3. **Claude 桥接目录自动去重**：当 `~/.claude/skills` 或 `{workspace}/.claude/skills` 本身是指向同级 `.agents/skills` 的有效桥接软链时，悬空软链扫描会自动去重，且全局技能迁移会保留供 Claude Code 复用的软链。
4. **按需文件预览**：在「管理 -> 配置清理」中，关联配置文件预览默认折叠，点击展开后才按只读白名单读取有界行片段。
