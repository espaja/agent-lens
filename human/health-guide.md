# Config Cleanup & Diagnostics Guide

> **English** | [简体中文](./zh/health-guide.md)

Agent Lens includes a universal, read-only configuration audit engine (`lens_data/audit.py`) with zero hardcoded personal paths or project names. It runs **7 categories (8 sub-rules)**: **5 support one-click safe fixes with automatic backups** (including batch removal for stale allowlist grants), while **3 require human judgment and manual action**.

Inspect and clean up items on demand in **Manage -> Config Cleanup** (tucked quietly below the primary `Skills | Rules | Hooks` tabs; an amber dot appears only on high-severity broken MCP servers or shadowed skills), or run a read-only CLI check from your terminal:

```bash
python3 -m lens_data.audit --json
```

---

## 1. Diagnostic Rules & Action Matrix

| # | Category (`category`) | Check & Trigger Condition | Resolution | One-Click Action (`fixAction`) & Backup Behavior |
| --- | --- | --- | --- | --- |
| 1 | `dangling_symlink` | **Dangling symlinks**: Broken symlinks in common home dotfiles (including `audit.extraDotfileLinks`), global skill/config directories, and workspace or subdirectory `.agents/` and `.claude/` directories | **One-click fix** | `remove_dangling_symlink`: Records original path and target in `removed-symlink.json` inside the backup directory, then removes the broken symlink |
| 2 | `stale_project` | **Stale project entries**: `~/.gemini/config/projects/*.json` entries whose `folderUri` points to a local directory that no longer exists | **One-click fix** | `remove_stale_project`: Copies the original JSON file into the backup directory, then removes the stale metadata file |
| 3 | `stale_permission` | **Stale global allowlist grants**: Entries in `~/.gemini/config/config.json` under `userSettings.globalPermissionGrants.allow` referencing ephemeral `brain/*/scratch/` paths, missing local files/executables, or archived directories (`workspaces.archivedDirNames`). Each finding includes its exact target entry inline and 1-based line number | **One-click single or batch fix** | `remove_stale_permission` (single) or `remove_stale_permissions_batch` (**Remove All Stale Grants** via `POST /api/health/fix-batch` when `>= 2` stale grants exist): Backs up the full `config.json` (plus `removed-grants.json` for batch), re-verifies every entry is still stale, and atomically removes only those entries |
| 4a | `manifest_path_error` | **Unexpanded `~` path in global `skills.json`**: `~/.gemini/config/skills.json` contains `~` or `~/`, which Antigravity does not expand and therefore silently ignores | **One-click fix** | `fix_manifest_tilde_path`: Backs up `skills.json`, then atomically expands `~` to the current user's absolute path |
| 4b | `manifest_path_error` | **Out-of-root path in workspace `skills.json`**: A workspace or subdirectory `.agents/skills.json` points outside the workspace root, which Antigravity rejects | **Manual fix** | Manually remove the out-of-root entry, then re-select the workspace in **Manage -> Skills** to create a managed real copy |
| 5 | `symlink_skill_ignored` | **Symlinked skill ignored by Antigravity**: A directory symlink pointing to a valid `SKILL.md` exists under global `~/.agents/skills/` or workspace/subdirectory `.agents/skills/` (global entries already declared in `skills.json` are skipped) | **One-click fix** | `migrate_skill_symlink_to_manifest`: Global symlinks migrate to `skills.json` absolute parent + `include_only` (preserving the original symlink for Claude Code if `~/.claude/skills` bridges to `~/.agents/skills`); workspace/subdirectory symlinks are backed up and converted into managed real copies |
| 6 | `broken_mcp` | **Broken MCP server** *(high priority)*: An MCP server in `~/.gemini/config/mcp_config.json` or `~/.gemini/antigravity/mcp_config.json` references a missing absolute command binary or entry script (`.js`/`.mjs`/`.cjs`/`.py`/`.sh`) | **Manual fix** | Verify whether the tool moved or was uninstalled, then update the path in `mcp_config.json` |
| 7 | `skill_shadow_conflict` | **Shadowed skill** *(high priority)*: The same skill `slug` exists in both global `~/.agents/skills/` and a workspace `.agents/skills/` resolving to different real directories, allowing the workspace copy to silently shadow the global skill | **Manual fix** | Compare both sources in **Manage -> Skills** and decide whether to consolidate on one version or keep an intentional project override |

> **Safety note**: Both `POST /api/health/fix` and `POST /api/health/fix-batch` enforce localhost CSRF validation, require explicit confirmation (`confirm: true` for batch removal), restrict mutations to registered allowlisted actions, and re-verify every target's path and staleness immediately before writing (live workspace grants and valid symlinks are never touched).

---

## 2. Pre-Mutation Transparency, Line-Targeted Previews & Rollback

Before modifying any config file, **Manage -> Config Cleanup** shows the exact affected file path, target grant entry, source line number, and backup destination inside the confirmation callout:

- **Line-targeted source preview**: Expanding **Technical Details & Source File** requests the slice centered on the offending `line` (`GET /api/preview?...&startLine=<n>`) and automatically scrolls to and highlights that exact line instead of truncating at lines 1–20.
- **Automatic timestamped backups**: Before every single fix, batch stale-grant cleanup, rule save, or skill sync/update, Agent Lens writes a timestamped, action-tagged folder inside `paths.backupRoot` (default `~/.tmp/agent-lens-backups/`):
  - `fix-symlink`: Stores `removed-symlink.json` (`path` and `target`; restore via `ln -s <target> <path>`)
  - `fix-project`: Stores the original project `.json` file (copy back to `~/.gemini/config/projects/`)
  - `fix-permission`: Stores the complete pre-edit `config.json` (copy back to `~/.gemini/config/config.json`)
  - `fix-permissions-batch`: Stores one complete pre-edit `config.json` alongside `removed-grants.json` listing every removed allowlist entry
  - `fix-manifest-tilde`: Stores the complete pre-edit `skills.json`
  - `migrate-<slug>`: Stores the pre-migration manifest copy alongside `migrated-symlink.json`

After a fix finishes, the feedback banner displays and lets you copy the exact backup path for instant rollback.

---

## 3. Known Boundaries & Caveats

1. **Remote `ssh` commands are not falsely flagged**: When `stale_permission` encounters a whitelisted command starting with `ssh ` or containing ` ssh `, it skips local path checks so remote server paths are not treated as missing local files.
2. **Relative command names are left alone**: `broken_mcp` validates only absolute binaries (starting with `/`) and absolute script arguments. Commands resolved via `PATH` (such as `npx`, `uvx`, `node`) are not falsely flagged, though missing absolute script paths passed in their arguments are still caught.
3. **Claude bridge directories are deduplicated automatically**: When `~/.claude/skills` or `{workspace}/.claude/skills` is a valid bridge symlink pointing to the sibling `.agents/skills`, dangling-symlink checks deduplicate it automatically and global skill migration preserves symlinks shared with Claude Code.
4. **On-demand file previews**: In **Manage -> Config Cleanup**, file previews stay collapsed until expanded and only read bounded line ranges through the read-only path allowlist.
