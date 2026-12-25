"""Isolated git worktree sandbox, read-only locking, anti-tamper checks, and linear git ops."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import secrets
import shutil
import stat
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .models import BountyError
from .runner import ProcessGroupRunner

_LOGGER = logging.getLogger(__name__)
_WORKTREE_EXCLUDE_ENTRIES = (".gate_artifacts/", ".agents/hooks.json", "web/node_modules")
_PRESERVED_SANDBOX_PATHS = (".gate_artifacts", ".agents/hooks.json", "web/node_modules")
_HOOKS_PAYLOAD: Dict[str, object] = {
    "stage1-gate": {
        "enabled": True,
        "Stop": [{
            "type": "command",
            "command": 'cd "$(git rev-parse --show-toplevel)" && { ./.harness/stage1_hook.sh; rc=$?; if [ "$rc" -eq 10 ] || [ "$rc" -eq 20 ]; then exit 0; fi; exit "$rc"; }',
            "timeout": 60,
        }],
    }
}
_GIT_LOCAL_ENV_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_SUPER_PREFIX",
    "BOUNTY_STEERING_FILE", "AGENT_LENS_NO_RESUME",
    "BOUNTY_HANDOFF_ACK_FILE", "BOUNTY_HANDOFF_ACK_TOKEN",
)
_MAX_DIFF_CHARS, _MAX_UNTRACKED_FILE_BYTES, _MAX_FILE_PATCH_CHARS = 200_000, 128_000, 48_000
_DIFF_GIT_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")


@dataclass(frozen=True)
class WorktreeInfo:
    repo_root: pathlib.Path
    worktree_path: pathlib.Path
    branch_name: str
    base_commit: str
    hooks_path: pathlib.Path
    node_modules_linked: bool


def _clean_git_env() -> Dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _GIT_LOCAL_ENV_VARS}


def _run_git(cwd: pathlib.Path, args: Sequence[str], *, timeout_sec: float = 30.0, check: bool = False) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(["git", "-C", str(cwd), *args], env=_clean_git_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", timeout=timeout_sec)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BountyError("git_error", f"Git command failed ({' '.join(args)}): {exc}", status_code=500) from exc
    if check and proc.returncode != 0:
        raise BountyError("git_command_failed", f"git {' '.join(args)} failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[:400]}", status_code=500)
    return proc


def _git_identity_flags(cwd: pathlib.Path) -> List[str]:
    flags: List[str] = []
    for k, default in (("user.name", "Backread"), ("user.email", "backread@localhost")):
        p = _run_git(cwd, ["config", "--get", k])
        if p.returncode != 0 or not p.stdout.strip():
            flags.extend(["-c", f"{k}={default}"])
    return flags


def _is_within_dir(target: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        tr, rr = os.path.realpath(str(target)), os.path.realpath(str(root)).rstrip(os.sep)
        return tr == rr or tr.startswith(rr + os.sep)
    except OSError:
        return False


def _chmod_write(path: pathlib.Path, *, enable: bool) -> None:
    if path.is_symlink():
        return
    try:
        mode = stat.S_IMODE(os.lstat(path).st_mode)
        new_mode = (mode | stat.S_IWUSR) if enable else (mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
        if new_mode != mode:
            os.chmod(path, new_mode)
    except FileNotFoundError:
        if enable:
            return
        raise
    except OSError as exc:
        code = "chmod_unlock_failed" if enable else "chmod_lock_failed"
        raise BountyError(code, f"Failed to change write permissions on {path}: {exc}", status_code=500) from exc


def lock_protected_paths(worktree_path: pathlib.Path, protected_paths: Sequence[str]) -> List[pathlib.Path]:
    locked: List[pathlib.Path] = []
    for rel in protected_paths:
        target = worktree_path / rel.rstrip("/")
        if not target.exists() or target.is_symlink() or not _is_within_dir(target, worktree_path):
            continue
        if target.is_file():
            _chmod_write(target, enable=False)
            locked.append(target)
        elif target.is_dir():
            for dp_s, _, fns in os.walk(str(target), topdown=False, followlinks=False):
                dp = pathlib.Path(dp_s)
                for fn in fns:
                    _chmod_write(dp / fn, enable=False)
                _chmod_write(dp, enable=False)
            locked.append(target)
    return locked


def unlock_protected_paths(worktree_path: pathlib.Path, protected_paths: Sequence[str]) -> None:
    if not worktree_path.exists():
        return
    for rel in protected_paths:
        target = worktree_path / rel.rstrip("/")
        if not target.exists() or target.is_symlink() or not _is_within_dir(target, worktree_path):
            continue
        if target.is_file():
            _chmod_write(target, enable=True)
        elif target.is_dir():
            unlock_worktree_all(target)


def unlock_worktree_all(worktree_path: pathlib.Path) -> None:
    if not worktree_path.exists():
        return
    _chmod_write(worktree_path, enable=True)
    for dp_s, _, fns in os.walk(str(worktree_path), topdown=True, followlinks=False):
        dp = pathlib.Path(dp_s)
        _chmod_write(dp, enable=True)
        for fn in fns:
            _chmod_write(dp / fn, enable=True)


def _ensure_worktree_git_excludes(worktree_path: pathlib.Path) -> None:
    proc = _run_git(worktree_path, ["rev-parse", "--git-path", "info/exclude"])
    if proc.returncode != 0 or not proc.stdout.strip():
        return
    ep = pathlib.Path(proc.stdout.strip())
    if not ep.is_absolute():
        ep = (worktree_path / ep).resolve()
    ep.parent.mkdir(parents=True, exist_ok=True)
    lines = ep.read_text(encoding="utf-8", errors="replace").splitlines() if ep.is_file() else []
    existing = {ln.strip() for ln in lines}
    if (adds := [e for e in _WORKTREE_EXCLUDE_ENTRIES if e not in existing]):
        prefix = "" if (not lines or lines[-1] == "") else "\n"
        with ep.open("a", encoding="utf-8") as fh:
            fh.write(prefix + "\n".join(adds) + "\n")


def _write_worktree_hooks(worktree_path: pathlib.Path) -> pathlib.Path:
    hp = worktree_path / ".agents" / "hooks.json"
    hp.parent.mkdir(parents=True, exist_ok=True)
    hp.write_text(json.dumps(_HOOKS_PAYLOAD, indent=2) + "\n", encoding="utf-8")
    return hp


def _is_injected_sandbox_hooks(hooks_path: pathlib.Path) -> bool:
    if not hooks_path.is_file() or hooks_path.is_symlink():
        return False
    try:
        return json.loads(hooks_path.read_text(encoding="utf-8")) == _HOOKS_PAYLOAD
    except (OSError, ValueError) as exc:
        _LOGGER.debug("Unable to parse hooks file %s: %s", hooks_path, exc)
        return False


def _path_exists_in_commit(cwd: pathlib.Path, commit: str, rel_path: str) -> bool:
    return _run_git(cwd, ["cat-file", "-e", f"{commit}:{rel_path}"]).returncode == 0


def restore_legacy_injected_hooks(worktree_path: pathlib.Path, base_commit: str) -> bool:
    if not base_commit or not worktree_path.is_dir() or not _path_exists_in_commit(worktree_path, base_commit, ".agents/hooks.json"):
        return False
    hp = worktree_path / ".agents" / "hooks.json"
    if not _is_injected_sandbox_hooks(hp) or _run_git(worktree_path, ["diff", "--quiet", base_commit, "--", ".agents/hooks.json"]).returncode == 0:
        return False
    for p in (hp.parent, hp):
        if p.exists():
            _chmod_write(p, enable=True)
    _run_git(worktree_path, ["checkout", base_commit, "--", ".agents/hooks.json"], check=True)
    return True


def _unlink_node_modules_symlink(worktree_path: pathlib.Path) -> None:
    if (wt_nm := worktree_path / "web" / "node_modules").is_symlink():
        wt_nm.unlink()


def _link_repo_node_modules(repo_root: pathlib.Path, worktree_path: pathlib.Path) -> bool:
    repo_nm, wt_web = repo_root / "web" / "node_modules", worktree_path / "web"
    wt_nm = wt_web / "node_modules"
    if repo_nm.is_dir() and wt_web.is_dir() and not wt_nm.exists() and not wt_nm.is_symlink():
        os.symlink(str(repo_nm), str(wt_nm))
        return True
    return wt_nm.is_symlink()


def resolve_gate_base_ref(worktree_path: pathlib.Path, base_commit: str) -> str:
    clean_base = str(base_commit or "").strip()
    if not clean_base:
        return "HEAD"
    if worktree_path.is_dir():
        hp = _run_git(worktree_path, ["rev-parse", "HEAD"])
        if hp.returncode == 0 and hp.stdout.strip() == clean_base:
            return "HEAD"
    return clean_base


def _finalize_worktree(repo_root: pathlib.Path, wt: pathlib.Path, branch: str, base: str, mode: str, protected_paths: Sequence[str], *, attach: bool) -> WorktreeInfo:
    _ensure_worktree_git_excludes(wt)
    nm_linked = _link_repo_node_modules(repo_root, wt)
    hc = wt / ".agents" / "hooks.json"
    if _path_exists_in_commit(wt, base, ".agents/hooks.json"):
        if attach:
            restore_legacy_injected_hooks(wt, base)
        hooks_path = hc
    else:
        if attach and hc.exists():
            _chmod_write(hc.parent, enable=True)
            _chmod_write(hc, enable=True)
        hooks_path = _write_worktree_hooks(wt)
    (wt / ".gate_artifacts").mkdir(parents=True, exist_ok=True)
    if mode == "deliver" and protected_paths:
        try:
            lock_protected_paths(wt, protected_paths)
        except BaseException:
            unlock_worktree_all(wt)
            raise
    return WorktreeInfo(repo_root, wt, branch, base, hooks_path, nm_linked)


def prepare_worktree(*, repo_root: pathlib.Path, agent_lens_home: pathlib.Path, repo_hash: str, bounty_id: str, mode: str, protected_paths: Sequence[str]) -> WorktreeInfo:
    base_commit = _run_git(repo_root, ["rev-parse", "HEAD"], check=True).stdout.strip()
    branch_name = f"bounty/{mode}/{bounty_id}"
    wt = agent_lens_home / "worktrees" / repo_hash / bounty_id
    wt.parent.mkdir(parents=True, exist_ok=True)
    if wt.exists():
        unlock_worktree_all(wt)
        _unlink_node_modules_symlink(wt)
        _run_git(repo_root, ["worktree", "remove", "--force", str(wt)])
        if wt.exists():
            shutil.rmtree(wt)
    _run_git(repo_root, ["worktree", "prune"])
    if _run_git(repo_root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"]).returncode == 0:
        _run_git(repo_root, ["branch", "-D", branch_name])
    _run_git(repo_root, ["worktree", "add", "-b", branch_name, str(wt), base_commit], check=True)
    return _finalize_worktree(repo_root, wt, branch_name, base_commit, mode, protected_paths, attach=False)


def attach_existing_worktree(*, repo_root: pathlib.Path, worktree_path: pathlib.Path, branch_name: str, base_commit: str, mode: str, protected_paths: Sequence[str]) -> WorktreeInfo:
    if not worktree_path.is_dir():
        raise BountyError("worktree_missing", f"Isolated worktree is no longer on disk: {worktree_path}", status_code=409)
    chk = _run_git(worktree_path, ["rev-parse", "--is-inside-work-tree"])
    if chk.returncode != 0 or chk.stdout.strip().lower() != "true":
        raise BountyError("worktree_invalid", f"Directory is not a valid git worktree: {worktree_path}", status_code=409)
    eff_base = base_commit.strip() or _run_git(worktree_path, ["rev-parse", "HEAD"], check=True).stdout.strip()
    eff_branch = branch_name.strip() or ((p.stdout.strip() if (p := _run_git(worktree_path, ["rev-parse", "--abbrev-ref", "HEAD"])).returncode == 0 else ""))
    return _finalize_worktree(repo_root, worktree_path, eff_branch, eff_base, mode, protected_paths, attach=True)


def verify_no_protected_tamper(worktree_path: pathlib.Path, base_commit: str, protected_paths: Sequence[str]) -> Tuple[bool, List[str]]:
    path_args = [p.rstrip("/") for p in protected_paths if p.strip()]
    if not path_args:
        return True, []
    ignored = {".gate_artifacts"} | (set() if _path_exists_in_commit(worktree_path, base_commit, ".agents/hooks.json") else {".agents/hooks.json"})
    offending: List[str] = []
    for cmd in (
        ["diff", "--name-only", base_commit, "--", *path_args],
        ["diff", "--cached", "--name-only", base_commit, "--", *path_args],
        ["diff", "--name-only", f"{base_commit}..HEAD", "--", *path_args],
        ["ls-files", "--others", "--exclude-standard", "--", *path_args],
        ["ls-files", "--others", "--ignored", "--exclude-standard", "--", *path_args],
    ):
        for ln in _run_git(worktree_path, cmd).stdout.splitlines():
            norm = ln.strip().replace("\\", "/")
            if norm and norm not in ignored and not norm.startswith(".gate_artifacts/"):
                offending.append(norm)
    unique = sorted(set(offending))
    return not unique, unique


def _is_preserved_sandbox_path(rel_norm: str) -> bool:
    return any(rel_norm == keep or rel_norm.startswith(keep + "/") for keep in _PRESERVED_SANDBOX_PATHS)


def restore_protected_paths_to_base(worktree_path: pathlib.Path, base_commit: str, protected_paths: Sequence[str]) -> List[str]:
    path_args = [p.strip().replace("\\", "/").rstrip("/") for p in protected_paths if p.strip()]
    if not path_args or not worktree_path.is_dir():
        return []
    ok_before, offending = verify_no_protected_tamper(worktree_path, base_commit, path_args)
    if ok_before:
        return []
    unlock_protected_paths(worktree_path, path_args)
    if (hp := _run_git(worktree_path, ["rev-parse", "HEAD"])).returncode == 0 and hp.stdout.strip() != base_commit:
        _run_git(worktree_path, ["reset", "--soft", base_commit])
    for flag in (["ls-files", "--others", "--exclude-standard", "-z", "--", *path_args], ["ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", *path_args]):
        if (proc := _run_git(worktree_path, flag)).returncode != 0 or not proc.stdout:
            continue
        for raw_rel in proc.stdout.split("\0"):
            rel = raw_rel.strip().replace("\\", "/").lstrip("./").rstrip("/")
            if not rel or _is_preserved_sandbox_path(rel) or not _is_within_dir(target := worktree_path / rel, worktree_path):
                continue
            try:
                if target.is_symlink() or target.is_file():
                    _chmod_write(target, enable=True)
                    target.unlink()
                elif target.is_dir():
                    unlock_worktree_all(target)
                    shutil.rmtree(target)
            except (OSError, BountyError):
                continue
    for rel in path_args:
        if _path_exists_in_commit(worktree_path, base_commit, rel):
            _run_git(worktree_path, ["reset", "-q", base_commit, "--", rel])
            _run_git(worktree_path, ["checkout", base_commit, "--", rel])
    if not (worktree_path / ".agents" / "hooks.json").is_file():
        if _path_exists_in_commit(worktree_path, base_commit, ".agents/hooks.json"):
            _run_git(worktree_path, ["checkout", base_commit, "--", ".agents/hooks.json"])
        else:
            _write_worktree_hooks(worktree_path)
    lock_protected_paths(worktree_path, path_args)
    return offending


def clean_ignored_worktree_artifacts(worktree_path: pathlib.Path, *, protected_paths: Sequence[str] = ()) -> List[str]:
    if not worktree_path.is_dir():
        return []
    proc = _run_git(worktree_path, ["ls-files", "--others", "--ignored", "--exclude-standard", "-z"], check=True)
    if not proc.stdout:
        return []
    removed, failed, cand_dirs = [], [], []
    wt_res = pathlib.Path(os.path.realpath(str(worktree_path)))
    for raw_entry in proc.stdout.split("\0"):
        rel = raw_entry.strip().replace("\\", "/").lstrip("./").rstrip("/")
        if not rel or _is_preserved_sandbox_path(rel):
            continue
        target = worktree_path / rel
        if (not target.exists() and not target.is_symlink()) or (not target.is_symlink() and not _is_within_dir(target, worktree_path)):
            continue
        try:
            if target.parent.exists():
                _chmod_write(target.parent, enable=True)
            if target.is_symlink() or target.is_file():
                _chmod_write(target, enable=True)
                target.unlink()
            elif target.is_dir():
                unlock_worktree_all(target)
                shutil.rmtree(target)
            removed.append(rel)
            cand_dirs.append(target.parent)
        except (OSError, BountyError):
            failed.append(rel)
    if failed:
        raise BountyError("ignored_cleanup_failed", f"Unable to remove gitignored artifacts before gating: {', '.join(sorted(set(failed))[:10])}", status_code=500, extra={"paths": sorted(set(failed))})

    keep_dirs = {".agents", ".gate_artifacts", "web"} | {p.strip().replace("\\", "/").rstrip("/") for p in protected_paths if p.strip()}
    seen: set[str] = set()
    for start in sorted(cand_dirs, key=lambda p: len(p.parts), reverse=True):
        cur = start
        while (ck := str(cur_real := pathlib.Path(os.path.realpath(str(cur))))) not in seen and cur_real != wt_res:
            seen.add(ck)
            try:
                rel_d = cur_real.relative_to(wt_res).as_posix()
                if rel_d in keep_dirs or _is_preserved_sandbox_path(rel_d) or not cur.is_dir() or cur.is_symlink() or any(cur.iterdir()):
                    break
                _chmod_write(cur.parent, enable=True)
                cur.rmdir()
                cur = cur.parent
            except (ValueError, OSError, BountyError):
                break
    return removed


def commit_worktree_changes(*, worktree_path: pathlib.Path, base_commit: str, bounty_id: str, mode: str, title: str) -> str:
    _unlink_node_modules_symlink(worktree_path)
    hf = worktree_path / ".agents" / "hooks.json"
    if _path_exists_in_commit(worktree_path, base_commit, ".agents/hooks.json"):
        if _run_git(worktree_path, ["diff", "--quiet", base_commit, "--", ".agents/hooks.json"]).returncode != 0:
            for p in (hf.parent, hf):
                if p.exists():
                    _chmod_write(p, enable=True)
            _run_git(worktree_path, ["checkout", base_commit, "--", ".agents/hooks.json"])
    elif hf.exists() or hf.is_symlink():
        for p in (hf.parent, hf):
            if p.exists():
                _chmod_write(p, enable=True)
        hf.unlink()
        if hf.parent.is_dir() and not any(hf.parent.iterdir()):
            hf.parent.rmdir()
    _run_git(worktree_path, ["reset", "--soft", base_commit], check=True)
    _run_git(worktree_path, ["add", "-A"], check=True)
    for excl in (".gate_artifacts", ".agents/hooks.json", "web/node_modules"):
        _run_git(worktree_path, ["reset", "-q", "--", excl])
    if _run_git(worktree_path, ["diff", "--cached", "--quiet"]).returncode == 1:
        _run_git(worktree_path, [*_git_identity_flags(worktree_path), "commit", "--no-verify", "-m", f"bounty({mode}/{bounty_id}): {title}"], check=True)
    return _run_git(worktree_path, ["rev-parse", "HEAD"], check=True).stdout.strip()


def merge_worktree_to_repo(
    *, repo_root: pathlib.Path, worktree_path: pathlib.Path, branch_name: str, head_commit: str, base_commit: str,
    protected_paths: Sequence[str] = (), agent_lens_home: Optional[pathlib.Path] = None, repo_hash: Optional[str] = None,
    bounty_id: str = "", verify_rebased_fn: Optional[Callable[[pathlib.Path, str, str], None]] = None,
    gate_cmd: Optional[str] = None, gate_timeout_sec: float = 300.0,
) -> str:
    unlock_protected_paths(worktree_path, protected_paths)
    unlock_worktree_all(worktree_path)
    if not head_commit or head_commit == base_commit:
        raise BountyError("nothing_to_merge", "Bounty worktree has no commit changes to merge.", status_code=409)
    repo_head = _run_git(repo_root, ["rev-parse", "HEAD"], check=True).stdout.strip()
    id_flags = _git_identity_flags(repo_root)

    if repo_head == base_commit:
        ff = _run_git(repo_root, [*id_flags, "merge", "--ff-only", head_commit])
        if ff.returncode != 0:
            raise BountyError("merge_failed", f"Fast-forward merge failed: {(ff.stderr or ff.stdout).strip()[:400]}", status_code=409)
    else:
        suffix = secrets.token_hex(4)
        safe_id = (bounty_id or worktree_path.name or "bounty").replace("/", "-")
        tmp_branch = f"bounty/merge-verify/{safe_id}-{suffix}"
        tmp_wt = (agent_lens_home / "worktrees" / repo_hash if (agent_lens_home and repo_hash) else worktree_path.parent) / f".merge-verify-{safe_id}-{suffix}"
        tmp_wt.parent.mkdir(parents=True, exist_ok=True)
        try:
            _run_git(repo_root, ["worktree", "add", "-b", tmp_branch, str(tmp_wt), repo_head], check=True)
            _ensure_worktree_git_excludes(tmp_wt)
            cp = _run_git(tmp_wt, [*id_flags, "cherry-pick", head_commit])
            if cp.returncode != 0:
                _run_git(tmp_wt, ["cherry-pick", "--abort"])
                raise BountyError("merge_conflict", f"Linear cherry-pick conflict: {(cp.stderr or cp.stdout).strip()[:400]}", status_code=409)
            rebased = _run_git(tmp_wt, ["rev-parse", "HEAD"], check=True).stdout.strip()
            parents = _run_git(tmp_wt, ["rev-list", "--parents", "-n", "1", rebased], check=True).stdout.strip().split()
            if len(parents) != 2 or parents[1] != repo_head:
                raise BountyError("non_linear_merge", f"Expected 1-parent rebased commit on {repo_head[:8]}, got: {' '.join(parents)}", status_code=500)
            ok_t, offending = verify_no_protected_tamper(tmp_wt, repo_head, protected_paths)
            if not ok_t:
                raise BountyError("merge_anti_tamper", f"Rebased commit modifies protected paths: {', '.join(offending)}", status_code=409)
            _link_repo_node_modules(repo_root, tmp_wt)
            (tmp_wt / ".gate_artifacts").mkdir(parents=True, exist_ok=True)
            clean_ignored_worktree_artifacts(tmp_wt, protected_paths=protected_paths)
            if protected_paths:
                lock_protected_paths(tmp_wt, protected_paths)
            if verify_rebased_fn is not None:
                verify_rebased_fn(tmp_wt, repo_head, rebased)
            elif gate_cmd and gate_cmd.strip():
                gate_env = {**os.environ, "BOUNTY_ID": safe_id, "BOUNTY_MODE": "deliver", "GATE_BASE_REF": resolve_gate_base_ref(tmp_wt, repo_head), "GATE_PROTECTED_PATHS": json.dumps(list(protected_paths)), "AGENT_LENS_NONINTERACTIVE": "1", "AGENT_LENS_REPO": str(repo_root), "PYTHONDONTWRITEBYTECODE": "1"}
                res = ProcessGroupRunner().run_shell(gate_cmd, cwd=tmp_wt, env=gate_env, timeout_sec=gate_timeout_sec)
                if res.exit_code != 0 or res.timed_out:
                    raise BountyError("merge_rebase_gate_failed", f"Rebased commit failed merge gate (exit {res.exit_code}): {(res.stderr or res.stdout).strip()[:300]}", status_code=409)
            if _run_git(repo_root, ["rev-parse", "HEAD"], check=True).stdout.strip() != repo_head:
                raise BountyError("merge_head_moved", "Target repository HEAD advanced during merge re-verification; please retry Merge.", status_code=409)
            ff = _run_git(repo_root, [*id_flags, "merge", "--ff-only", rebased])
            if ff.returncode != 0:
                raise BountyError("merge_failed", f"Fast-forward merge of verified rebased commit failed: {(ff.stderr or ff.stdout).strip()[:400]}", status_code=409)
        finally:
            purge_worktree(repo_root=repo_root, worktree_path=tmp_wt, branch_name=tmp_branch, protected_paths=protected_paths)

    merge_sha = _run_git(repo_root, ["rev-parse", "HEAD"], check=True).stdout.strip()
    if len((po := _run_git(repo_root, ["rev-list", "--parents", "-n", "1", merge_sha], check=True).stdout.strip()).split()) > 2:
        raise BountyError("non_linear_merge", f"Expected 1-parent linear merge commit, got: {po}", status_code=500)
    purge_worktree(repo_root=repo_root, worktree_path=worktree_path, branch_name=branch_name, protected_paths=protected_paths)
    return merge_sha


def purge_worktree(*, repo_root: pathlib.Path, worktree_path: pathlib.Path, branch_name: str, protected_paths: Sequence[str] = ()) -> None:
    if worktree_path.exists():
        unlock_protected_paths(worktree_path, protected_paths)
        unlock_worktree_all(worktree_path)
        _unlink_node_modules_symlink(worktree_path)
        _run_git(repo_root, ["worktree", "remove", "--force", str(worktree_path)])
        if worktree_path.exists():
            unlock_worktree_all(worktree_path)
            shutil.rmtree(worktree_path)
    _run_git(repo_root, ["worktree", "prune"])
    if branch_name and _run_git(repo_root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"]).returncode == 0:
        _run_git(repo_root, ["branch", "-D", branch_name])


def revert_merge_commit(repo_root: pathlib.Path, merge_commit_sha: str) -> str:
    proc = _run_git(repo_root, [*_git_identity_flags(repo_root), "revert", "--no-edit", merge_commit_sha])
    if proc.returncode != 0:
        _run_git(repo_root, ["revert", "--abort"])
        raise BountyError("revert_failed", f"git revert --no-edit {merge_commit_sha} failed: {(proc.stderr or proc.stdout).strip()[:400]}", status_code=409)
    return _run_git(repo_root, ["rev-parse", "HEAD"], check=True).stdout.strip()


def _render_untracked_file_diff(worktree_path: pathlib.Path, rel_path: str) -> str:
    target = worktree_path / rel_path
    if not target.exists() or target.is_dir() or target.is_symlink() or not _is_within_dir(target, worktree_path):
        return ""
    try:
        raw = target.read_bytes()
    except OSError:
        return ""
    header = f"diff --git a/{rel_path} b/{rel_path}\nnew file mode 100644\n"
    if not raw:
        return header
    if b"\x00" in raw[:8192]:
        return header + f"Binary files /dev/null and b/{rel_path} differ\n"
    note = "\n... (file preview truncated)" if len(raw) > _MAX_UNTRACKED_FILE_BYTES else ""
    lines = raw[:_MAX_UNTRACKED_FILE_BYTES].decode("utf-8", errors="replace").splitlines()
    if not lines:
        return header
    body = "\n".join(f"+{ln}" for ln in lines)
    return f"{header}--- /dev/null\n+++ b/{rel_path}\n@@ -0,0 +1,{len(lines)} @@\n{body}{note}\n"


def list_untracked_worktree_files(worktree_path: pathlib.Path) -> List[str]:
    if not worktree_path.is_dir():
        return []
    proc = _run_git(worktree_path, ["ls-files", "--others", "--exclude-standard", "-z"])
    if proc.returncode != 0 or not proc.stdout:
        return []
    return sorted({rel for r in proc.stdout.split("\0") if (rel := r.strip().replace("\\", "/").lstrip("./").rstrip("/")) and not _is_preserved_sandbox_path(rel)})


def get_bounty_diff(*, repo_root: pathlib.Path, worktree_path: Optional[pathlib.Path], base_commit: str, head_commit: str, merge_commit_sha: Optional[str]) -> str:
    diff_text = ""
    if worktree_path is not None and worktree_path.is_dir() and base_commit:
        if (p := _run_git(worktree_path, ["diff", base_commit])).returncode == 0:
            diff_text = p.stdout
        if (blocks := [b for rel in list_untracked_worktree_files(worktree_path) if (b := _render_untracked_file_diff(worktree_path, rel))]):
            diff_text += ("\n" if diff_text and not diff_text.endswith("\n") else "") + "".join(blocks)
    elif merge_commit_sha:
        if (p := _run_git(repo_root, ["show", "--format=", "--patch", merge_commit_sha])).returncode == 0:
            diff_text = p.stdout
    elif head_commit and base_commit and head_commit != base_commit:
        if (p := _run_git(repo_root, ["diff", f"{base_commit}..{head_commit}"])).returncode == 0:
            diff_text = p.stdout
    return diff_text[:_MAX_DIFF_CHARS] + "\n... (diff truncated)\n" if len(diff_text) > _MAX_DIFF_CHARS else diff_text


def build_diff_summary(diff_text: str, *, base_commit: str = "", head_commit: str = "") -> Dict[str, Any]:
    truncated = "... (diff truncated)" in (diff_text or "")
    if not diff_text or not diff_text.strip():
        return {"baseCommit": str(base_commit or ""), "headCommit": str(head_commit or ""), "filesChanged": 0, "totalAdditions": 0, "totalDeletions": 0, "truncated": truncated, "files": []}
    blocks: List[List[str]] = []
    cur: List[str] = []
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            if cur:
                blocks.append(cur)
            cur = [line]
        elif cur:
            cur.append(line)
    if cur:
        blocks.append(cur)

    files: List[Dict[str, Any]] = []
    tot_add = tot_del = 0
    for lines in blocks:
        m = _DIFF_GIT_HEADER_RE.match(lines[0])
        a_path, b_path = (m.group(1).strip('"'), m.group(2).strip('"')) if m else ("", "")
        change_type, is_binary, adds, dels, r_from, r_to = "modified", False, 0, 0, None, None
        for ln in lines[1:]:
            if ln.startswith("new file mode "):
                change_type = "added"
            elif ln.startswith("deleted file mode "):
                change_type = "deleted"
            elif ln.startswith("rename from "):
                r_from, change_type = ln[12:].strip(), "renamed"
            elif ln.startswith("rename to "):
                r_to, change_type = ln[10:].strip(), "renamed"
            elif ln.startswith("--- /dev/null") and change_type == "modified":
                change_type = "added"
            elif ln.startswith("+++ /dev/null") and change_type == "modified":
                change_type = "deleted"
            elif ln.startswith(("Binary files ", "GIT binary patch")):
                is_binary = True
            elif ln.startswith("+") and not ln.startswith("+++ "):
                adds += 1
            elif ln.startswith("-") and not ln.startswith("--- "):
                dels += 1
        if change_type == "renamed":
            old_path, path = r_from or a_path or None, r_to or b_path or a_path
        elif change_type == "deleted":
            old_path, path = a_path or None, a_path or b_path
        else:
            path = b_path or a_path
            old_path = a_path if (a_path and a_path != path and change_type != "added") else None
        patch_str = "\n".join(lines) + "\n"
        if len(patch_str) > _MAX_FILE_PATCH_CHARS:
            patch_str, truncated = patch_str[:_MAX_FILE_PATCH_CHARS] + "\n... (patch truncated)\n", True
        tot_add += adds
        tot_del += dels
        files.append({"path": path, "oldPath": old_path, "changeType": change_type, "additions": adds, "deletions": dels, "isBinary": is_binary, "patch": patch_str})
    return {"baseCommit": str(base_commit or ""), "headCommit": str(head_commit or ""), "filesChanged": len(files), "totalAdditions": tot_add, "totalDeletions": tot_del, "truncated": truncated, "files": files}
