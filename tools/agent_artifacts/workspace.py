"""Workspace lifecycle commands: init, task create/list/activate, handoff, verify."""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import stat
import subprocess
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .schema import (
    ANTIGRAVITY_RULE_MAX_BYTES,
    ARTIFACT_DIR_NAME,
    BIN_DIR_NAME,
    CLAUDE_PLANS_DIR_NAME,
    CODEX_PROJECT_DOC_MAX_BYTES,
    EVIDENCE_DIR_NAME,
    EVIDENCE_PRODUCER,
    HANDOFFS_FILENAME,
    MANIFEST_FILENAME,
    MAX_TAIL_CHARS,
    RECOMMENDED_AGENTS_MD_MAX_BYTES,
    SCHEMA_VERSION,
    TASKS_DIR_NAME,
    VALID_AGENTS,
    VALID_GATE_MODES,
    VALID_GIT_MODES,
    VALID_STATUSES,
    append_jsonl_atomic,
    atomic_write_text,
    bounded_tail,
    compute_evidence_sha256,
    make_workspace_id,
    normalize_rel_path,
    redact_secrets,
    utc_now_compact,
    utc_now_iso,
    validate_manifest,
    validate_task_id,
)
from .templates import (
    GIT_HYBRID_GITIGNORE_HEADER,
    GIT_LOCAL_EXCLUDE_END,
    GIT_LOCAL_EXCLUDE_START,
    GIT_PRE_COMMIT_MARKER,
    format_json,
    merge_agents_md,
    merge_antigravity_hooks,
    merge_claude_settings,
    merge_codex_hooks,
    render_git_pre_commit_hook,
    render_hybrid_gitignore,
    render_pi_extension_ts,
    render_task_plan,
    render_task_spec,
)

_GIT_SCRUB_VARS = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
})

_CHAINED_PRE_COMMIT_NAME = "pre-commit.pre-agent-artifacts"


def _clean_git_env() -> Dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _GIT_SCRUB_VARS}


def run_git_ro(workspace: Path, args: Sequence[str], timeout: float = 4.0) -> Tuple[Optional[str], str]:
    """Run a strictly read-only git command in `workspace`."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace), *args],
            env=_clean_git_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip() or f"exit {proc.returncode}"
        return None, err
    return proc.stdout.decode("utf-8", errors="replace").strip(), ""


def inspect_git_repo(workspace: Path) -> Dict[str, Any]:
    """Return read-only Git metadata for `workspace` (gracefully empty if non-git)."""
    inside, err = run_git_ro(workspace, ["rev-parse", "--is-inside-work-tree"])
    if err or inside != "true":
        return {
            "isGitRepo": False,
            "toplevel": "",
            "gitDir": "",
            "repoCommonDir": "",
            "branch": "",
            "headSha": "",
            "dirtyFilesCount": 0,
        }

    toplevel_raw, _ = run_git_ro(workspace, ["rev-parse", "--show-toplevel"])
    git_dir_raw, _ = run_git_ro(workspace, ["rev-parse", "--git-dir"])
    common_raw, _ = run_git_ro(workspace, ["rev-parse", "--git-common-dir"])

    toplevel = os.path.realpath(toplevel_raw) if toplevel_raw else os.path.realpath(str(workspace))

    def _resolve_git_path(val: Optional[str]) -> str:
        if not val:
            return ""
        p = Path(val)
        if not p.is_absolute():
            p = workspace / p
        return os.path.realpath(str(p))

    git_dir = _resolve_git_path(git_dir_raw)
    common_dir = _resolve_git_path(common_raw)

    branch_raw, branch_err = run_git_ro(workspace, ["symbolic-ref", "--short", "HEAD"])
    if branch_err or not branch_raw:
        head_raw, head_err = run_git_ro(workspace, ["rev-parse", "--verify", "HEAD"])
        branch = "HEAD" if (not head_err and head_raw) else ""
    else:
        branch = branch_raw

    head_sha_raw, head_err = run_git_ro(workspace, ["rev-parse", "--verify", "HEAD"])
    head_sha = head_sha_raw if (not head_err and head_sha_raw) else ""

    dirty_count = 0
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace), "status", "--porcelain=v1", "-z"],
            env=_clean_git_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=4.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            tokens = proc.stdout.split(b"\x00")
            i = 0
            while i < len(tokens):
                tok = tokens[i]
                i += 1
                if len(tok) < 4:
                    continue
                dirty_count += 1
                xy = tok[:2].decode("ascii", errors="replace")
                if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
                    i += 1
    except (OSError, subprocess.TimeoutExpired):
        dirty_count = 0

    return {
        "isGitRepo": True,
        "toplevel": toplevel,
        "gitDir": git_dir,
        "repoCommonDir": common_dir,
        "branch": branch,
        "headSha": head_sha,
        "dirtyFilesCount": dirty_count,
    }


def _backup_file(path: Path, timestamp: str, *, dry_run: bool) -> Optional[str]:
    """Back up an existing file to `<file>.bak.<timestamp>` before modification."""
    if not path.exists() and not path.is_symlink():
        return None
    candidate = Path(f"{path}.bak.{timestamp}")
    suffix = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = Path(f"{path}.bak.{timestamp}.{suffix}")
        suffix += 1
    if not dry_run:
        candidate.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(path), str(candidate), follow_symlinks=True)
    return str(candidate)


def _read_json_dict(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return parsed


def _update_git_local_exclude(exclude_path: Path, *, enable: bool, dry_run: bool) -> str:
    """Idempotently add or remove `.agent-artifacts/` in `.git/info/exclude`."""
    existing = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
    block = f"{GIT_LOCAL_EXCLUDE_START}\n{ARTIFACT_DIR_NAME}/\n{GIT_LOCAL_EXCLUDE_END}\n"

    if GIT_LOCAL_EXCLUDE_START in existing and GIT_LOCAL_EXCLUDE_END in existing:
        start = existing.index(GIT_LOCAL_EXCLUDE_START)
        end = existing.index(GIT_LOCAL_EXCLUDE_END, start) + len(GIT_LOCAL_EXCLUDE_END)
        if end < len(existing) and existing[end] == "\n":
            end += 1
        updated = existing[:start] + (block if enable else "") + existing[end:]
        if updated == existing:
            return "unchanged"
        if not dry_run:
            atomic_write_text(exclude_path, updated)
        return "updated" if enable else "removed"

    if not enable:
        return "unchanged"

    # Also avoid duplicating if `.agent-artifacts/` is already listed manually
    lines = [ln.strip() for ln in existing.splitlines()]
    if f"{ARTIFACT_DIR_NAME}/" in lines or ARTIFACT_DIR_NAME in lines:
        return "already_present"

    sep = "" if (not existing or existing.endswith("\n")) else "\n"
    updated = existing + sep + block
    if not dry_run:
        atomic_write_text(exclude_path, updated)
    return "added"


def _update_gitattributes_union(
    gitattributes_path: Path,
    timestamp: str,
    *,
    dry_run: bool,
) -> Tuple[str, Optional[str]]:
    """Ensure `.agent-artifacts/handoffs.jsonl merge=union` is in `.gitattributes`."""
    rule = f"{ARTIFACT_DIR_NAME}/{HANDOFFS_FILENAME} merge=union"
    existing = gitattributes_path.read_text(encoding="utf-8") if gitattributes_path.is_file() else ""
    if any(ln.strip() == rule for ln in existing.splitlines()):
        return "unchanged", None
    backup = _backup_file(gitattributes_path, timestamp, dry_run=dry_run) if gitattributes_path.is_file() else None
    sep = "" if (not existing or existing.endswith("\n")) else "\n"
    updated = existing + sep + rule + "\n"
    if not dry_run:
        atomic_write_text(gitattributes_path, updated)
    return "updated", backup


def _compute_agents_md_chain_bytes(workspace: Path, git_toplevel: str) -> int:
    """Estimate combined project-doc byte size along Codex's root-to-workspace chain."""
    root = Path(git_toplevel).resolve() if git_toplevel else workspace.resolve()
    ws = workspace.resolve()
    dirs: List[Path] = []
    cur = ws
    while True:
        dirs.append(cur)
        if cur == root or cur.parent == cur:
            break
        cur = cur.parent
    dirs.reverse()
    total = 0
    for directory in dirs:
        override = directory / "AGENTS.override.md"
        agents = directory / "AGENTS.md"
        chosen = override if override.is_file() else (agents if agents.is_file() else None)
        if chosen is not None:
            try:
                total += chosen.stat().st_size
            except OSError:
                continue
    return total


def init_workspace(
    workspace_path: str | Path,
    *,
    git_mode: str = "local-exclude",
    gate_mode: str = "cli+git",
    update_agents_md: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Initialize `.agent-artifacts/`, git policy, hook adapters, and optional `AGENTS.md` block."""
    if git_mode not in VALID_GIT_MODES:
        raise ValueError(f"Invalid git_mode {git_mode!r}; expected one of {VALID_GIT_MODES}")
    if gate_mode not in VALID_GATE_MODES:
        raise ValueError(f"Invalid gate_mode {gate_mode!r}; expected one of {VALID_GATE_MODES}")

    workspace = Path(os.path.expanduser(str(workspace_path))).resolve()
    if not workspace.exists():
        if not dry_run:
            workspace.mkdir(parents=True, exist_ok=True)
    elif not workspace.is_dir():
        raise NotADirectoryError(f"Workspace path is not a directory: {workspace}")

    git_info = inspect_git_repo(workspace)
    timestamp = utc_now_compact()
    actions: List[Dict[str, str]] = []
    backups: List[str] = []
    reminders: List[str] = []
    warnings: List[str] = []

    artifact_root = workspace / ARTIFACT_DIR_NAME
    tasks_dir = artifact_root / TASKS_DIR_NAME
    evidence_dir = artifact_root / EVIDENCE_DIR_NAME
    bin_dir = artifact_root / BIN_DIR_NAME
    claude_plans_dir = artifact_root / CLAUDE_PLANS_DIR_NAME
    manifest_path = artifact_root / MANIFEST_FILENAME
    handoffs_path = artifact_root / HANDOFFS_FILENAME
    gate_dst = bin_dir / "gate.py"
    gate_src = Path(__file__).resolve().parent / "gate.py"

    # 1. Core directory structure
    for d in (artifact_root, tasks_dir, evidence_dir, bin_dir, claude_plans_dir):
        if not d.exists():
            actions.append({"action": "mkdir", "path": str(d)})
            if not dry_run:
                d.mkdir(parents=True, exist_ok=True)

    # 2. Empty handoffs.jsonl ledger (never truncate existing)
    if not handoffs_path.exists():
        actions.append({"action": "create", "path": str(handoffs_path)})
        if not dry_run:
            atomic_write_text(handoffs_path, "")

    # 3. Copy standalone gate.py into .agent-artifacts/bin/gate.py
    gate_src_text = gate_src.read_text(encoding="utf-8")
    actions.append({"action": "copy_standalone_gate", "path": str(gate_dst)})
    if not dry_run:
        atomic_write_text(gate_dst, gate_src_text, mode=0o755)

    # 4. Git tracking policy (gracefully skipped for non-git workspaces)
    hybrid_gitignore = artifact_root / ".gitignore"
    if git_info["isGitRepo"]:
        exclude_rel, exclude_err = run_git_ro(workspace, ["rev-parse", "--git-path", "info/exclude"])
        if not exclude_err and exclude_rel:
            exclude_path = Path(exclude_rel)
            if not exclude_path.is_absolute():
                exclude_path = workspace / exclude_path
        else:
            exclude_path = Path(git_info["gitDir"]) / "info" / "exclude"

        if git_mode == "local-exclude":
            status = _update_git_local_exclude(exclude_path, enable=True, dry_run=dry_run)
            actions.append({"action": f"git_exclude:{status}", "path": str(exclude_path)})
            if hybrid_gitignore.is_file():
                try:
                    if hybrid_gitignore.read_text(encoding="utf-8").startswith(GIT_HYBRID_GITIGNORE_HEADER):
                        actions.append({"action": "remove", "path": str(hybrid_gitignore)})
                        if not dry_run:
                            hybrid_gitignore.unlink()
                except OSError:
                    warnings.append(f"Could not inspect {hybrid_gitignore}")
        elif git_mode == "tracked":
            status = _update_git_local_exclude(exclude_path, enable=False, dry_run=dry_run)
            if status != "unchanged":
                actions.append({"action": f"git_exclude:{status}", "path": str(exclude_path)})
            if hybrid_gitignore.is_file():
                try:
                    if hybrid_gitignore.read_text(encoding="utf-8").startswith(GIT_HYBRID_GITIGNORE_HEADER):
                        actions.append({"action": "remove", "path": str(hybrid_gitignore)})
                        if not dry_run:
                            hybrid_gitignore.unlink()
                except OSError:
                    warnings.append(f"Could not inspect {hybrid_gitignore}")
            ga_status, ga_bak = _update_gitattributes_union(
                workspace / ".gitattributes", timestamp, dry_run=dry_run
            )
            if ga_bak:
                backups.append(ga_bak)
            actions.append({"action": f"gitattributes:{ga_status}", "path": str(workspace / ".gitattributes")})
        elif git_mode == "hybrid":
            status = _update_git_local_exclude(exclude_path, enable=False, dry_run=dry_run)
            if status != "unchanged":
                actions.append({"action": f"git_exclude:{status}", "path": str(exclude_path)})
            ga_status, ga_bak = _update_gitattributes_union(
                workspace / ".gitattributes", timestamp, dry_run=dry_run
            )
            if ga_bak:
                backups.append(ga_bak)
            actions.append({"action": f"gitattributes:{ga_status}", "path": str(workspace / ".gitattributes")})
            hybrid_text = render_hybrid_gitignore()
            if not hybrid_gitignore.is_file() or hybrid_gitignore.read_text(encoding="utf-8") != hybrid_text:
                if hybrid_gitignore.is_file():
                    bak = _backup_file(hybrid_gitignore, timestamp, dry_run=dry_run)
                    if bak:
                        backups.append(bak)
                actions.append({"action": "write_hybrid_gitignore", "path": str(hybrid_gitignore)})
                if not dry_run:
                    atomic_write_text(hybrid_gitignore, hybrid_text)
    else:
        actions.append({"action": "git_policy:skipped_non_git", "path": str(workspace)})

    # 5. CLI Hook adapters (non-destructive merge + timestamped backup)
    install_cli_hooks = gate_mode in ("cli+git", "cli-only")
    install_git_hook = gate_mode in ("cli+git", "git-only")

    if install_cli_hooks:
        # 5a. Antigravity `.agents/hooks.json`
        agy_hooks_path = workspace / ".agents" / "hooks.json"
        existing_agy = _read_json_dict(agy_hooks_path)
        merged_agy = merge_antigravity_hooks(existing_agy)
        merged_agy_text = format_json(merged_agy)
        if not agy_hooks_path.is_file() or agy_hooks_path.read_text(encoding="utf-8") != merged_agy_text:
            bak = _backup_file(agy_hooks_path, timestamp, dry_run=dry_run)
            if bak:
                backups.append(bak)
            actions.append({"action": "merge_antigravity_hooks", "path": str(agy_hooks_path)})
            if not dry_run:
                atomic_write_text(agy_hooks_path, merged_agy_text)

        # 5b. Codex `.codex/hooks.json`
        codex_hooks_path = workspace / ".codex" / "hooks.json"
        existing_codex = _read_json_dict(codex_hooks_path)
        merged_codex = merge_codex_hooks(existing_codex)
        merged_codex_text = format_json(merged_codex)
        if not codex_hooks_path.is_file() or codex_hooks_path.read_text(encoding="utf-8") != merged_codex_text:
            bak = _backup_file(codex_hooks_path, timestamp, dry_run=dry_run)
            if bak:
                backups.append(bak)
            actions.append({"action": "merge_codex_hooks", "path": str(codex_hooks_path)})
            if not dry_run:
                atomic_write_text(codex_hooks_path, merged_codex_text)
        reminders.append(
            "Codex CLI requires explicit hook hash approval: run `/hooks` inside Codex in this workspace."
        )

        # 5c. Claude Code `.claude/settings.json`
        claude_settings_path = workspace / ".claude" / "settings.json"
        existing_claude = _read_json_dict(claude_settings_path)
        merged_claude = merge_claude_settings(existing_claude)
        merged_claude_text = format_json(merged_claude)
        if not claude_settings_path.is_file() or claude_settings_path.read_text(encoding="utf-8") != merged_claude_text:
            bak = _backup_file(claude_settings_path, timestamp, dry_run=dry_run)
            if bak:
                backups.append(bak)
            actions.append({"action": "merge_claude_settings", "path": str(claude_settings_path)})
            if not dry_run:
                atomic_write_text(claude_settings_path, merged_claude_text)

        # 5d. Pi `.pi/extensions/artifact-gate.ts`
        pi_ext_path = workspace / ".pi" / "extensions" / "artifact-gate.ts"
        pi_ext_text = render_pi_extension_ts()
        if not pi_ext_path.is_file() or pi_ext_path.read_text(encoding="utf-8") != pi_ext_text:
            bak = _backup_file(pi_ext_path, timestamp, dry_run=dry_run)
            if bak:
                backups.append(bak)
            actions.append({"action": "write_pi_extension", "path": str(pi_ext_path)})
            if not dry_run:
                atomic_write_text(pi_ext_path, pi_ext_text)
        reminders.append(
            "Pi requires project trust for `.pi/extensions/`: ensure this workspace (or parent dir) is trusted in ~/.pi/agent/trust.json."
        )

    # 6. Git pre-commit hook (chaining any prior hook, backing up first)
    if install_git_hook:
        if git_info["isGitRepo"]:
            hooks_dir_rel, hooks_err = run_git_ro(workspace, ["rev-parse", "--git-path", "hooks"])
            if not hooks_err and hooks_dir_rel:
                hooks_dir = Path(hooks_dir_rel)
                if not hooks_dir.is_absolute():
                    hooks_dir = workspace / hooks_dir
            else:
                hooks_dir = Path(git_info["gitDir"]) / "hooks"

            pre_commit_path = hooks_dir / "pre-commit"
            chained_path = hooks_dir / _CHAINED_PRE_COMMIT_NAME
            has_existing = pre_commit_path.exists() or pre_commit_path.is_symlink()
            already_managed = False
            if pre_commit_path.is_file():
                try:
                    already_managed = GIT_PRE_COMMIT_MARKER in pre_commit_path.read_text(
                        encoding="utf-8", errors="replace"
                    )
                except OSError:
                    already_managed = False

            chain_name: Optional[str] = _CHAINED_PRE_COMMIT_NAME if chained_path.exists() else None
            if has_existing and not already_managed:
                bak = _backup_file(pre_commit_path, timestamp, dry_run=dry_run)
                if bak:
                    backups.append(bak)
                actions.append({"action": "chain_existing_pre_commit", "path": str(chained_path)})
                if not dry_run:
                    hooks_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(pre_commit_path), str(chained_path), follow_symlinks=True)
                    st = chained_path.stat()
                    os.chmod(chained_path, st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                chain_name = _CHAINED_PRE_COMMIT_NAME

            hook_text = render_git_pre_commit_hook(chained_hook_name=chain_name)
            if not pre_commit_path.is_file() or pre_commit_path.read_text(encoding="utf-8", errors="replace") != hook_text:
                if already_managed:
                    bak = _backup_file(pre_commit_path, timestamp, dry_run=dry_run)
                    if bak:
                        backups.append(bak)
                actions.append({"action": "write_git_pre_commit", "path": str(pre_commit_path)})
                if not dry_run:
                    atomic_write_text(pre_commit_path, hook_text, mode=0o755)
        else:
            actions.append({"action": "git_pre_commit:skipped_non_git", "path": str(workspace)})

    # 7. Optional `AGENTS.md` contract block + byte budget checks
    if update_agents_md:
        agents_md_path = workspace / "AGENTS.md"
        existing_agents = agents_md_path.read_text(encoding="utf-8") if agents_md_path.is_file() else ""
        updated_agents, changed = merge_agents_md(existing_agents)
        if changed:
            if agents_md_path.is_file():
                bak = _backup_file(agents_md_path, timestamp, dry_run=dry_run)
                if bak:
                    backups.append(bak)
            actions.append({"action": "update_agents_md", "path": str(agents_md_path)})
            if not dry_run:
                atomic_write_text(agents_md_path, updated_agents)
        agents_bytes = len(updated_agents.encode("utf-8"))
        if agents_bytes > ANTIGRAVITY_RULE_MAX_BYTES:
            warnings.append(
                f"AGENTS.md is {agents_bytes} bytes, exceeding Antigravity's {ANTIGRAVITY_RULE_MAX_BYTES} B per-file cap."
            )
        elif agents_bytes > RECOMMENDED_AGENTS_MD_MAX_BYTES:
            warnings.append(
                f"AGENTS.md is {agents_bytes} bytes (recommended < {RECOMMENDED_AGENTS_MD_MAX_BYTES} B)."
            )
        chain_bytes = (
            _compute_agents_md_chain_bytes(workspace, git_info["toplevel"])
            if not dry_run
            else agents_bytes
        )
        if chain_bytes > CODEX_PROJECT_DOC_MAX_BYTES:
            warnings.append(
                f"Combined AGENTS.md chain is {chain_bytes} bytes, exceeding Codex's {CODEX_PROJECT_DOC_MAX_BYTES} B cap."
            )

    # 8. Write manifest.json LAST so updatedAt >= init scaffolding mtimes
    now_iso = utc_now_iso()
    existing_manifest: Dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            parsed_m = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(parsed_m, dict):
                existing_manifest = parsed_m
        except (OSError, json.JSONDecodeError):
            existing_manifest = {}

    manifest: Dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "workspaceId": str(existing_manifest.get("workspaceId") or make_workspace_id(workspace)),
        "workspaceRoot": ".",
        "artifactDir": ARTIFACT_DIR_NAME,
        "gitMode": git_mode,
        "gateMode": gate_mode,
        "activeTaskId": existing_manifest.get("activeTaskId"),
        "canonicalDeliverables": (
            existing_manifest.get("canonicalDeliverables")
            if isinstance(existing_manifest.get("canonicalDeliverables"), dict)
            else {}
        ),
        "createdAt": str(existing_manifest.get("createdAt") or now_iso),
        "updatedAt": now_iso,
    }
    actions.append({"action": "write_manifest", "path": str(manifest_path)})
    if not dry_run:
        atomic_write_text(manifest_path, format_json(manifest))

    return {
        "workspace": str(workspace),
        "isGitRepo": git_info["isGitRepo"],
        "gitMode": git_mode,
        "gateMode": gate_mode,
        "dryRun": dry_run,
        "manifest": manifest,
        "actions": actions,
        "backups": backups,
        "reminders": reminders,
        "warnings": warnings,
    }


def _load_manifest(workspace: Path) -> Tuple[Path, Dict[str, Any]]:
    manifest_path = workspace / ARTIFACT_DIR_NAME / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise FileNotFoundError(
            f"Workspace is not initialized ({manifest_path} missing). Run 'agent-artifacts init' first."
        )
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    ok, reason = validate_manifest(data)
    if not ok:
        raise ValueError(f"Invalid manifest.json: {reason}")
    return manifest_path, data


def _parse_deliverable_pairs(workspace: Path, raw_pairs: Sequence[str]) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    for item in raw_pairs:
        if "=" not in item:
            raise ValueError(f"Invalid --deliverable {item!r}: expected 'key=relpath'")
        key, rel = item.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"Empty deliverable key in {item!r}")
        norm = normalize_rel_path(workspace, rel)
        parsed[key] = norm
    return parsed


def create_task(
    workspace_path: str | Path,
    task_id: str,
    *,
    title: str = "",
    deliverables: Optional[Sequence[str]] = None,
    set_active: bool = False,
) -> Dict[str, Any]:
    """Create `.agent-artifacts/tasks/<task_id>/{spec.md, plan.md, deliverables/}`."""
    workspace = Path(os.path.expanduser(str(workspace_path))).resolve()
    tid = validate_task_id(task_id)
    manifest_path, manifest = _load_manifest(workspace)

    task_dir = workspace / ARTIFACT_DIR_NAME / TASKS_DIR_NAME / tid
    if task_dir.exists():
        raise FileExistsError(f"Task '{tid}' already exists at {task_dir}")

    deliv_map = _parse_deliverable_pairs(workspace, deliverables or [])
    created_at = utc_now_iso()

    (task_dir / "deliverables").mkdir(parents=True, exist_ok=True)
    spec_path = task_dir / "spec.md"
    plan_path = task_dir / "plan.md"
    atomic_write_text(spec_path, render_task_spec(tid, title, deliv_map, created_at))
    atomic_write_text(plan_path, render_task_plan(tid, title, created_at))

    canonical = dict(manifest.get("canonicalDeliverables") or {})
    canonical.update(deliv_map)
    manifest["canonicalDeliverables"] = canonical
    if set_active or not manifest.get("activeTaskId"):
        manifest["activeTaskId"] = tid
    manifest["updatedAt"] = utc_now_iso()
    atomic_write_text(manifest_path, format_json(manifest))

    return {
        "taskId": tid,
        "title": title or tid,
        "taskDir": str(task_dir),
        "specPath": str(spec_path),
        "planPath": str(plan_path),
        "deliverablesDir": str(task_dir / "deliverables"),
        "canonicalDeliverables": deliv_map,
        "activeTaskId": manifest["activeTaskId"],
    }


def list_tasks(workspace_path: str | Path) -> Dict[str, Any]:
    """List tasks, deliverables, evidence counts, and latest handoffs."""
    workspace = Path(os.path.expanduser(str(workspace_path))).resolve()
    _, manifest = _load_manifest(workspace)
    tasks_root = workspace / ARTIFACT_DIR_NAME / TASKS_DIR_NAME
    evidence_root = workspace / ARTIFACT_DIR_NAME / EVIDENCE_DIR_NAME
    handoffs_path = workspace / ARTIFACT_DIR_NAME / HANDOFFS_FILENAME

    latest_by_task: Dict[str, Dict[str, Any]] = {}
    if handoffs_path.is_file():
        for line in handoffs_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("taskId"), str):
                latest_by_task[rec["taskId"]] = rec

    tasks: List[Dict[str, Any]] = []
    if tasks_root.is_dir():
        for entry in sorted(tasks_root.iterdir()):
            if not entry.is_dir():
                continue
            tid = entry.name
            deliv_dir = entry / "deliverables"
            deliv_files: List[str] = []
            if deliv_dir.is_dir():
                for p in sorted(deliv_dir.rglob("*")):
                    if p.is_file():
                        deliv_files.append(p.relative_to(workspace).as_posix())
            ev_dir = evidence_root / tid
            ev_count = len([p for p in ev_dir.glob("*.json") if p.is_file()]) if ev_dir.is_dir() else 0
            latest = latest_by_task.get(tid)
            tasks.append(
                {
                    "taskId": tid,
                    "isActive": manifest.get("activeTaskId") == tid,
                    "hasSpec": (entry / "spec.md").is_file(),
                    "hasPlan": (entry / "plan.md").is_file(),
                    "deliverableFiles": deliv_files,
                    "evidenceCount": ev_count,
                    "latestStatus": latest.get("status") if latest else None,
                    "latestAgent": latest.get("agent") if latest else None,
                    "latestTs": latest.get("ts") if latest else None,
                }
            )

    return {
        "workspace": str(workspace),
        "activeTaskId": manifest.get("activeTaskId"),
        "canonicalDeliverables": manifest.get("canonicalDeliverables", {}),
        "tasks": tasks,
    }


def activate_task(workspace_path: str | Path, task_id: str) -> Dict[str, Any]:
    """Set `activeTaskId` in `.agent-artifacts/manifest.json`."""
    workspace = Path(os.path.expanduser(str(workspace_path))).resolve()
    tid = validate_task_id(task_id)
    manifest_path, manifest = _load_manifest(workspace)
    task_dir = workspace / ARTIFACT_DIR_NAME / TASKS_DIR_NAME / tid
    if not task_dir.is_dir():
        raise FileNotFoundError(f"Task '{tid}' does not exist under {task_dir.parent}")
    manifest["activeTaskId"] = tid
    manifest["updatedAt"] = utc_now_iso()
    atomic_write_text(manifest_path, format_json(manifest))
    return {"workspace": str(workspace), "activeTaskId": tid}


def _prior_task_head_sha(handoffs_path: Path, task_id: str) -> str:
    if not handoffs_path.is_file():
        return ""
    last_sha = ""
    for line in handoffs_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("taskId") == task_id and isinstance(rec.get("headSha"), str):
            if rec["headSha"]:
                last_sha = rec["headSha"]
    return last_sha


def record_handoff(
    workspace_path: str | Path,
    *,
    task_id: str,
    agent: str,
    status: str,
    summary: str,
    session_id: str = "",
    deliverables: Optional[Sequence[str]] = None,
    evidence_refs: Optional[Sequence[str]] = None,
    next_owner: str = "",
    next_steps: Optional[Sequence[str]] = None,
    open_questions: Optional[Sequence[str]] = None,
    base_sha: str = "",
) -> Dict[str, Any]:
    """Atomically append one secret-redacted handoff record to `.agent-artifacts/handoffs.jsonl`."""
    workspace = Path(os.path.expanduser(str(workspace_path))).resolve()
    tid = validate_task_id(task_id)
    if agent not in VALID_AGENTS:
        raise ValueError(f"Invalid agent {agent!r}; expected one of {VALID_AGENTS}")
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status {status!r}; expected one of {VALID_STATUSES}")
    clean_summary = redact_secrets(str(summary or "").strip())
    if not clean_summary:
        raise ValueError("Handoff --summary must not be empty")

    manifest_path, manifest = _load_manifest(workspace)
    handoffs_path = workspace / ARTIFACT_DIR_NAME / HANDOFFS_FILENAME
    git_info = inspect_git_repo(workspace)

    resolved_base = base_sha.strip()
    if not resolved_base and git_info["isGitRepo"] and git_info["headSha"]:
        mb, mb_err = run_git_ro(workspace, ["merge-base", "HEAD", "@{upstream}"])
        if not mb_err and mb:
            resolved_base = mb
        else:
            resolved_base = _prior_task_head_sha(handoffs_path, tid) or git_info["headSha"]

    norm_deliverables = [normalize_rel_path(workspace, d) for d in (deliverables or []) if str(d).strip()]
    norm_evidence = [normalize_rel_path(workspace, e) for e in (evidence_refs or []) if str(e).strip()]

    now_iso = utc_now_iso()
    record: Dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "id": f"ho-{utc_now_compact()}-{secrets.token_hex(4)}",
        "ts": now_iso,
        "taskId": tid,
        "agent": agent,
        "sessionId": redact_secrets(str(session_id or "").strip()),
        "repoCommonDir": git_info["repoCommonDir"],
        "worktree": git_info["toplevel"] if git_info["isGitRepo"] else os.path.realpath(str(workspace)),
        "branch": git_info["branch"],
        "baseSha": resolved_base,
        "headSha": git_info["headSha"],
        "status": status,
        "summary": clean_summary,
        "deliverables": norm_deliverables,
        "evidenceRefs": norm_evidence,
        "nextOwner": redact_secrets(str(next_owner or "").strip()),
        "nextSteps": [redact_secrets(str(s).strip()) for s in (next_steps or []) if str(s).strip()],
        "openQuestions": [redact_secrets(str(q).strip()) for q in (open_questions or []) if str(q).strip()],
    }

    append_jsonl_atomic(handoffs_path, record)

    if not manifest.get("activeTaskId"):
        manifest["activeTaskId"] = tid
    manifest["updatedAt"] = utc_now_iso()
    atomic_write_text(manifest_path, format_json(manifest))
    return record


def run_verify(
    workspace_path: str | Path,
    *,
    task_id: str,
    command: Sequence[str],
    agent: str = "",
    session_id: str = "",
    run_cwd: Optional[str | Path] = None,
) -> Tuple[Dict[str, Any], str, int]:
    """Run a real subprocess, write tamper-evident verification JSON, and return exit code."""
    workspace = Path(os.path.expanduser(str(workspace_path))).resolve()
    tid = validate_task_id(task_id)
    cmd_list = [str(part) for part in command]
    if not cmd_list:
        raise ValueError("verify requires a command after '--'")
    if agent and agent not in VALID_AGENTS:
        raise ValueError(f"Invalid agent {agent!r}; expected one of {VALID_AGENTS}")

    _load_manifest(workspace)

    exec_cwd = Path(os.path.expanduser(str(run_cwd))).resolve() if run_cwd else workspace
    if not exec_cwd.is_dir():
        raise NotADirectoryError(f"Command working directory does not exist: {exec_cwd}")

    try:
        rel_cwd = exec_cwd.relative_to(workspace).as_posix()
        cwd_label = "." if rel_cwd in ("", ".") else rel_cwd
    except ValueError:
        cwd_label = os.path.realpath(str(exec_cwd))

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd_list,
            cwd=str(exec_cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        exit_code = int(proc.returncode)
        raw_stdout = proc.stdout.decode("utf-8", errors="replace")
        raw_stderr = proc.stderr.decode("utf-8", errors="replace")
    except OSError as exc:
        exit_code = 127
        raw_stdout = ""
        raw_stderr = f"Failed to execute command: {exc}"
    duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))

    stdout_tail = bounded_tail(redact_secrets(raw_stdout), MAX_TAIL_CHARS)
    stderr_tail = bounded_tail(redact_secrets(raw_stderr), MAX_TAIL_CHARS)
    redacted_cmd = [redact_secrets(arg) for arg in cmd_list]
    command_str = redact_secrets(shlex.join(redacted_cmd))

    git_info = inspect_git_repo(workspace)
    run_id = f"run-{utc_now_compact()}-{secrets.token_hex(4)}"
    ts_iso = utc_now_iso()

    record: Dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "runId": run_id,
        "taskId": tid,
        "ts": ts_iso,
        "producer": EVIDENCE_PRODUCER,
        "command": redacted_cmd,
        "commandStr": command_str,
        "cwd": cwd_label,
        "branch": git_info["branch"],
        "headSha": git_info["headSha"],
        "dirtyFilesCount": git_info["dirtyFilesCount"],
        "exitCode": exit_code,
        "passed": exit_code == 0,
        "durationMs": duration_ms,
        "stdoutTail": stdout_tail,
        "stderrTail": stderr_tail,
        "outputSha256": "",
        "agent": agent,
        "sessionId": redact_secrets(str(session_id or "").strip()),
    }
    record["outputSha256"] = compute_evidence_sha256(record)

    evidence_dir = workspace / ARTIFACT_DIR_NAME / EVIDENCE_DIR_NAME / tid
    evidence_path = evidence_dir / f"{run_id}.json"
    atomic_write_text(evidence_path, format_json(record))
    rel_evidence = f"{ARTIFACT_DIR_NAME}/{EVIDENCE_DIR_NAME}/{tid}/{run_id}.json"
    return record, rel_evidence, exit_code
