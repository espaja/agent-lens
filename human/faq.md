# Frequently Asked Questions (FAQ)

> **English** | [简体中文](./zh/faq.md)

## 1. Why doesn't Agent Lens bulk-scan my local skill source repositories as "installed skills"?

Many developers maintain a local repository containing dozens of reference or third-party skills without wanting all of them loaded into Antigravity's context automatically.

- **Explicit consent**: Agent Lens treats only skills actually mounted in official discovery paths as active skills; it never bulk-scans source repositories or creates links silently.
- **Recommended workflow**: To browse and selectively install skills from a local source repo inside **Manage -> Skills**, add its path to `localSkillRoots` in `~/.config/agent-lens/settings.json` (see [Configuration & Environment Variables](./config-guide.md)). You can then explicitly pick individual skills to install into the isolated store and mount to chosen scopes.

---

## 2. Why is `.git/info/exclude` protection opt-in rather than automatic when mounting workspace skills?

Antigravity workspace skills must exist as managed real copies under `{workspace}/.agents/skills/<slug>/`. Git-tracked projects generally fall into two valid workflows:

- **Personal local mount without dirtying `git status`**: Check the `.git/info/exclude` option when confirming the mount. Agent Lens idempotently appends an exact, root-anchored ignore entry for that mounted path without touching the shared `.gitignore` or ignoring already-tracked files.
- **Shared team skill committed to the repo**: Leave the option unchecked so the mounted skill directory can be committed normally.

Keeping `.git/info/exclude` opt-in guarantees Agent Lens never alters your repository's local Git exclude file without explicit consent.

---

## 3. What do the 4 diagnostic colors in Sessions mean, and why don't `grep` exit-1 checks turn a session red?

Agent Lens classifies run events into 4 diagnostic categories so real breakages stand out without false alarms:

- **Error (red)**: Unresolved command, test, tool, or verification gate failure.
- **Timeout / Slow (amber-orange)**: Idle silence timeout, hard ceiling stall, or slow execution step.
- **Permission / Rule (yellow)**: Blocked by OS sandbox boundaries, allowlist rules, or a repository hook.
- **Benign / Recovered (neutral slate)**: Harmless non-zero probes (such as `grep` or `git diff --quiet` returning exit `1` when nothing matched) or earlier errors that later steps fixed and verified.

Benign and recovered exits never paint a session red or mark a finished run as errored. Click any bar on the **Activity Timeline** to inspect the recorded command and concise stderr excerpt, or click **`Create Fix Task`** to open `New Task` prefilled with the failing context.

---

## 4. How do I restore from automatic backups after an accidental change?

Before any write operation (rule edits, skill overwrites/upgrades, or single/batch Config Cleanup fixes), Agent Lens writes a timestamped snapshot directory inside your backup root (default `~/.tmp/agent-lens-backups/`, or your custom `paths.backupRoot` from `settings.json`; the UI feedback banner also shows and copies the exact path).

Common recovery steps:

1. **List recent backup folders**:
   ```bash
   ls -lt ~/.tmp/agent-lens-backups/ | head -n 10
   ```
2. **Restore a rule or config file** (such as `GEMINI.md`, `AGENTS.md`, `config.json`, or `skills.json`):
   Copy the original file from the backup folder back to its target location, for example:
   ```bash
   cp ~/.tmp/agent-lens-backups/<timestamp-tag>/config.json ~/.gemini/config/config.json
   ```
3. **Restore a removed symlink** (`fix-symlink`):
   Check `removed-symlink.json` inside the backup folder for `path` and `target`, then run `ln -s <target> <path>`.
4. **Restore a managed workspace skill copy** (backed up before `Canonical Store -> Workspace Copies` overwrite):
   Copy the preserved skill directory from the backup folder back into `{workspace}/.agents/skills/<slug>/`.

---

## 5. How does multi-repo task execution work in Tasks?

In **Tasks** (`/`), the repository selector lets you view all discovered local Git repositories together (`All Repos`) or filter to a single repo. When clicking **`New Task`**, pick the **Target Repo** directly from the discovered Git repo list:

- Every task still executes **atomically against one Git repository** with its own isolated worktree, verification gate, linear merge, and one-click revert.
- Arbitrary paths outside discovered local Git repositories are rejected by the backend (`403 repo_not_allowed`).

---

## 6. How do I switch between English and Simplified Chinese without losing my work?

Click **`EN | 中文`** in the top bar (or open with `?lang=zh-CN` / `?lang=en`). Agent Lens updates all views, labels, tooltips, and backend subtitles reactively in place without remounting the app — open modals, unsaved form text, active drawers, and selected tabs stay intact.

---

## 7. What should I do if GitHub skill installs or update checks hit a `403 Rate Limit`?

Unauthenticated GitHub API requests share a low hourly quota (60 requests/hour by default). Export a read-only `GITHUB_TOKEN` before launching Agent Lens to raise the limit significantly:

```bash
GITHUB_TOKEN=ghp_your_token ./scripts/dev.sh
```

Agent Lens attaches the `Authorization: Bearer` header only when calling the configured `github.apiBase` host, and never writes the token to config files or sends it to third-party hosts.

---

## 8. Which skill sources and formats are supported, and how does multi-skill discovery work?

In **Manage -> Skills -> Install Skill**, you can paste a source or upload a file directly:

- **GitHub shorthand & URLs**: `owner/repo`, `owner/repo@ref`, full repository URLs, `/tree/<ref>/<subpath>` (single or multi-skill folder), and `/blob/<ref>/<subpath>/SKILL.md` (or `SKILL.markdown`).
- **Public HTTPS direct links**: direct URLs to a single `.md` / `.markdown` file (for example `raw.githubusercontent.com`) or a `.zip` archive.
- **Local paths & browser upload**: local paths to a single `.md`/`.markdown` file, a single skill directory, a multi-skill parent directory, or a `.zip` archive — or select / drag-and-drop a `.zip`, `.md`, or `.markdown` file (up to `10 MB`) directly in the browser.

Agent Lens runs automatic 3-tier discovery and normalization:

1. **Direct skill & normalization**: A directory containing `SKILL.md` or `SKILL.markdown` installs the entire sibling folder (preserving `scripts/`, `references/`, etc.) and normalizes the entry file name to `SKILL.md` inside the isolated store so Antigravity, Claude Code, and Codex all recognize it. A standalone single `.md`/`.markdown` file is packaged cleanly into `<slug>/SKILL.md`.
2. **Multi-skill scanning (up to 3 levels deep)**: Parent directories, multi-skill GitHub repos, and `.zip` archives are scanned up to 3 levels deep. If **1 skill** is found, Agent Lens auto-locates it; if **2 or more skills** are found, a candidate checklist appears for batch installation (pre-selected when `<= 5` skills, unselected by default when `> 5`).
3. **Update & bundle continuity**: GitHub skills installed from multi-skill repos retain their exact `owner/repo/ref/subpath` metadata, so one-click upstream update checks and `agent-lens-bundle.json` export work automatically.

---

## 9. How do I install from a private or auth-gated URL, and what are the ZIP safety guardrails?

- **Private or auth-gated links**: Agent Lens intentionally avoids prompting for browser cookies or forwarding credentials to arbitrary third-party hosts (`GITHUB_TOKEN` is only sent to `github.apiBase`). If a direct link requires authentication (`HTTP 401/403`), download the `.zip` or `.md`/`.markdown` file locally and install it via **Choose File** or drag-and-drop in the **Install Skill** panel.
- **ZIP & upload safety guardrails**:
  - **Size & count limits**: Archives and browser uploads are capped at `10 MB` compressed (`25 MB` uncompressed total, up to `40` files per skill and `5 MB` per file).
  - **Path & symlink protection**: Archives with Zip Slip path traversal (`..` or absolute paths) or symlink entries are rejected automatically.
  - **Automatic cleanup**: macOS metadata (`__MACOSX/`, `.DS_Store`) is stripped automatically, and a single top-level wrapper folder (such as `repo-main/`) is unwrapped transparently during inspection.

---

## 10. How does Agent Lens handle long `/swarm` runs without timing out early, and what happens if an agent stalls?

Instead of killing long multi-step or `/swarm` runs on a short fixed wall-clock timer, Agent Lens streams runner stdout/stderr unbuffered into `<worktree>/.gate_artifacts/logs/` and monitors a **multi-signal activity heartbeat**:

- **Default limits**: **15 minutes of silence** (`idle_timeout_sec`, default `900`s) plus a **2-hour hard ceiling** (`max_timeout_sec`, default `7200`s), adjustable per task under **New Task -> Advanced Options**, task YAML frontmatter, or environment variables (`AGENT_LENS_RUNNER_IDLE_TIMEOUT` / `AGENT_LENS_RUNNER_MAX_TIMEOUT`).
- **What keeps a run alive**: Any new log output, worktree file modification, read-only Antigravity `transcript.jsonl` / `conversation_summaries.db` or Desktop `runState` update (including child `/swarm` workers while a coordinator waits), or active child process CPU resets the idle timer.
- **Smart fast-fail**: If a run truly stalls past its idle timeout, hits the hard ceiling, lacks a configured runner CLI (`exit 126/127`), or fails with a fatal auth/quota error, Agent Lens moves it straight to `Blocked` without burning remaining retry attempts.

---

## 11. How do I pause, steer, or recover a `Blocked` task without losing memory or KV cache?

- **Pause & Steer**: Click **`Pause`** on a running task, then **`Steer & Resume`** to inject targeted guidance into the resumed session while preserving the existing worktree.
- **If the task ran with `Desktop Native`**:
  1. Agent Lens stops after Attempt 1 without spawning a cold second conversation, keeping your live Desktop sidebar chat intact.
  2. Click **`Copy Fix Follow-up`** in the drawer worktree bar to copy the concise failure delta (`gateFixPrompt`) and paste it directly into **that same Desktop conversation** (**100% of conversation memory and KV cache preserved**).
  3. Once fixed inside the isolated worktree, click **`Verify Gate`** (recorded as `Verify #1` without overflowing attempts) to promote to `Ready`.
- **If the task ran with `Headless CLI`**:
  1. **Primary (KV-cache warm)**: Click **`Copy CLI Resume`** to copy `cd "<worktree>" && agy --resume <session_id>` (falling back to `agy --continue`) and continue in the exact CLI session.
  2. **Secondary fallback (switching to Desktop IDE)**: Click **`Cold Handoff to Desktop`** (or run `./scripts/lens open --id <task_id>`) to open the worktree and sync `<worktree>/.gate_artifacts/HANDOFF.md`, then use **`Copy Cold Handoff`**.
  3. Once fixed, click **`Verify Gate`** (or run `./scripts/lens verify --id <task_id>`) to re-run the outer gate and merge linearly.

---

## 12. When should I use `Desktop Native` vs. `Headless CLI`, and why is `Desktop Native` disabled in standalone terminals?

- **Use `Desktop Native` (`desktop_native`)** when you want live visibility in the Antigravity Desktop sidebar and zero-cold-handoff follow-ups in the same conversation if a gate blocks. It requires running `./scripts/dev.sh` (or `./scripts/lens`) inside **Antigravity Desktop's integrated terminal**, which injects `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`, and optionally `ANTIGRAVITY_PROJECT_ID`. Agent Lens never probes ports or bypasses authentication, so if those variables are absent (such as in `iTerm` or `Terminal.app`), **`Desktop Native`** stays disabled (with an inline explanation) and `Auto` cleanly selects **`Headless CLI`**. Run `./scripts/lens doctor` to verify the `desktop_native` check and active `defaultBackend`.
- **Use `Headless CLI` (`headless_cli`)** when working from standalone terminals (`iTerm` / `Terminal.app`), when you want unattended multi-attempt auto-retry, or when invoking a custom `AGENT_LENS_RUNNER_CMD`.
- **Execution Policy (`Turbo` / `Auto` / `Review`)**: Under **New Task -> Advanced Options**, choose `Turbo` for unattended execution inside the isolated worktree, `Auto` to gate unfamiliar shell commands, or `Review` to ask before shell mutations.
