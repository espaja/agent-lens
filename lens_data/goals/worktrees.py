"""Read-only three-layer Git worktree identity, baseline snapshots, and diff summaries.

Uses `git worktree list --porcelain -z` (full 40-char SHA, handles detached, bare,
locked, and prunable entries) and distinguishes git errors from empty lists.
"""

from __future__ import annotations

import json
import os
import pathlib
import secrets
import sqlite3
import subprocess
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .db import utc_now_iso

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


def _clean_git_env() -> Dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _GIT_SCRUB_VARS}


def _run_git_ro(
    repo_dir: str,
    args: Sequence[str],
    *,
    timeout: float = 3.0,
) -> Tuple[Optional[bytes], str]:
    """Run a strictly read-only git command, returning (stdout_bytes, error_str)."""
    if not repo_dir or not os.path.isdir(repo_dir):
        return None, "repo_missing"
    try:
        proc = subprocess.run(
            ["git", "-C", repo_dir, *args],
            env=_clean_git_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, "git_timeout"
    except OSError as exc:
        return None, f"git_os_error:{type(exc).__name__}"
    if proc.returncode != 0:
        err_txt = proc.stderr.decode("utf-8", errors="replace").strip()[:160]
        return None, f"git_error:{err_txt or proc.returncode}"
    return proc.stdout, ""


def resolve_repo_common_dir(repo_dir: str) -> Tuple[str, str]:
    """Resolve Layer-1 logical repository identity via `git rev-parse --git-common-dir`."""
    raw, err = _run_git_ro(repo_dir, ["rev-parse", "--git-common-dir"])
    if err or raw is None:
        return "", err or "git_common_dir_failed"
    val = raw.decode("utf-8", errors="replace").strip()
    if not val:
        return "", "git_common_dir_empty"
    p = pathlib.Path(val)
    if not p.is_absolute():
        p = pathlib.Path(repo_dir) / p
    return os.path.realpath(str(p)), ""


def parse_worktree_porcelain_z(raw_stdout: bytes) -> List[Dict[str, Any]]:
    """Parse NUL-delimited `git worktree list --porcelain -z` output accurately.

    Preserves full 40-character HEAD SHAs, spaces in paths, detached/bare/locked/prunable flags.
    """
    if not raw_stdout:
        return []
    tokens = raw_stdout.split(b"\x00")
    entries: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None

    def _flush() -> None:
        nonlocal cur
        if cur is not None and cur.get("worktreePath"):
            entries.append(cur)
        cur = None

    for tok in tokens:
        if not tok:
            _flush()
            continue
        text = tok.decode("utf-8", errors="replace")
        if text.startswith("worktree "):
            _flush()
            raw_p = text[len("worktree ") :]
            real_p = os.path.realpath(raw_p) if os.path.exists(raw_p) else raw_p
            cur = {
                "worktreePath": real_p,
                "rawPath": raw_p,
                "headSha": "",
                "branch": "",
                "detached": False,
                "bare": False,
                "locked": False,
                "lockReason": "",
                "prunable": False,
                "prunableReason": "",
            }
            continue
        if cur is None:
            continue
        if text.startswith("HEAD "):
            cur["headSha"] = text[len("HEAD ") :].strip()
        elif text.startswith("branch "):
            br = text[len("branch ") :].strip()
            cur["branch"] = br[len("refs/heads/") :] if br.startswith("refs/heads/") else br
        elif text == "detached":
            cur["detached"] = True
        elif text == "bare":
            cur["bare"] = True
        elif text == "locked":
            cur["locked"] = True
        elif text.startswith("locked "):
            cur["locked"] = True
            cur["lockReason"] = text[len("locked ") :].strip()
        elif text == "prunable":
            cur["prunable"] = True
        elif text.startswith("prunable "):
            cur["prunable"] = True
            cur["prunableReason"] = text[len("prunable ") :].strip()

    _flush()
    return entries


def inspect_repo_worktrees(repo_dir: str) -> Tuple[str, List[Dict[str, Any]], str]:
    """Return `(repo_common_dir, worktrees, error)` for a git repository."""
    common_dir, err_c = resolve_repo_common_dir(repo_dir)
    if err_c:
        return "", [], err_c
    raw, err_w = _run_git_ro(repo_dir, ["worktree", "list", "--porcelain", "-z"])
    if err_w or raw is None:
        return common_dir, [], err_w or "git_worktree_list_failed"
    return common_dir, parse_worktree_porcelain_z(raw), ""


def _read_status_porcelain_z(wt_path: str) -> Tuple[List[str], List[str], List[str], str]:
    """Return `(staged_files, unstaged_files, untracked_files, error)` for a worktree."""
    raw, err = _run_git_ro(wt_path, ["status", "--porcelain", "-z"])
    if err or raw is None:
        return [], [], [], err or "git_status_failed"
    staged: List[str] = []
    unstaged: List[str] = []
    untracked: List[str] = []
    tokens = raw.split(b"\x00")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok or len(tok) < 3:
            continue
        rec = tok.decode("utf-8", errors="replace")
        xy = rec[:2]
        rel = rec[3:] if len(rec) > 3 else ""
        # Renames/copies consume an additional NUL-terminated original-path token
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            i += 1
        if not rel:
            continue
        if xy == "??":
            untracked.append(rel)
        else:
            if xy[0] not in (" ", "?"):
                staged.append(rel)
            if xy[1] not in (" ", "?"):
                unstaged.append(rel)
    return sorted(set(staged)), sorted(set(unstaged)), sorted(set(untracked)), ""


def _read_diff_numstat(wt_path: str, base_head_sha: str) -> Tuple[int, int, List[str], str]:
    """Compute read-only additions, deletions, and changed files relative to base_head_sha."""
    args = ["diff", "--numstat", base_head_sha] if base_head_sha else ["diff", "--numstat", "HEAD"]
    raw, err = _run_git_ro(wt_path, args)
    if err or raw is None:
        if base_head_sha:
            # Fallback to working tree diff if base commit was rebased/GC'd
            raw, err = _run_git_ro(wt_path, ["diff", "--numstat"])
        if err or raw is None:
            return 0, 0, [], err or "git_diff_failed"
    adds = 0
    dels = 0
    files: List[str] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        if parts[0].isdigit():
            adds += int(parts[0])
        if parts[1].isdigit():
            dels += int(parts[1])
        rel = parts[2].strip()
        if rel:
            files.append(rel)
    return adds, dels, sorted(set(files)), ""


def _count_commits_since_base(wt_path: str, base_head_sha: str, current_head_sha: str) -> int:
    if not base_head_sha or not current_head_sha or base_head_sha == current_head_sha:
        return 0
    raw, err = _run_git_ro(wt_path, ["rev-list", "--count", f"{base_head_sha}..HEAD"])
    if err or raw is None:
        return 0
    txt = raw.decode("utf-8", errors="replace").strip()
    return int(txt) if txt.isdigit() else 0


def ensure_initial_observation_windows(
    conn: sqlite3.Connection,
    binding_id: str,
    allowed_repos: Sequence[str],
) -> None:
    """Record initial three-layer worktree baseline snapshots when a binding is created."""
    now_iso = utc_now_iso()
    seen_common: Set[str] = set()
    for repo in allowed_repos:
        common_dir, wts, err = inspect_repo_worktrees(repo)
        if err or not common_dir or common_dir in seen_common:
            continue
        seen_common.add(common_dir)
        for wt in wts:
            if wt.get("bare"):
                continue
            wt_path = str(wt.get("worktreePath") or "")
            if not wt_path:
                continue
            staged, unstaged, untracked, _st_err = _read_status_porcelain_z(wt_path)
            baseline_dirty = sorted(set([*staged, *unstaged, *untracked]))
            conn.execute(
                """
                INSERT OR IGNORE INTO observation_windows(
                    window_id, binding_id, repo_common_dir, worktree_path,
                    base_head_sha, base_branch, baseline_dirty_json,
                    started_at, ended_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    f"ow-{secrets.token_hex(6)}",
                    binding_id,
                    common_dir,
                    wt_path,
                    str(wt.get("headSha") or ""),
                    str(wt.get("branch") or ""),
                    json.dumps(baseline_dirty, ensure_ascii=False, separators=(",", ":")),
                    now_iso,
                    now_iso,
                ),
            )
    conn.commit()


def _repo_name_from_common_dir(common_dir: str, fallback_wt: str) -> str:
    p = pathlib.Path(common_dir) if common_dir else pathlib.Path(fallback_wt)
    if p.name == ".git" and p.parent.name:
        return p.parent.name
    return p.name or "repo"


def _normalize_rel_matches(
    wt_path: str,
    changed_files: Sequence[str],
    session_edited_paths: Sequence[str],
) -> List[str]:
    """Cross-reference worktree changed files against paths explicitly edited in attributed sessions."""
    if not changed_files or not session_edited_paths:
        return []
    wt_real = os.path.realpath(wt_path).rstrip(os.sep)
    edited_rels: Set[str] = set()
    for raw_p in session_edited_paths:
        s = str(raw_p or "").strip().replace("\\", "/")
        if not s:
            continue
        if os.path.isabs(s):
            rp = os.path.realpath(s) if os.path.exists(s) else s
            if rp.startswith(wt_real + os.sep):
                edited_rels.add(rp[len(wt_real) + 1 :].replace("\\", "/"))
            elif s.startswith(wt_path.rstrip("/") + "/"):
                edited_rels.add(s[len(wt_path.rstrip("/")) + 1 :])
        else:
            edited_rels.add(s.lstrip("./"))
    return sorted(f for f in changed_files if f in edited_rels)


def snapshot_and_diff_worktrees(
    conn: sqlite3.Connection,
    *,
    binding_id: str,
    allowed_repos: Sequence[str],
    freeze_windows: bool = False,
    session_edited_paths: Sequence[str] = (),
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Inspect all allowed repos' native worktrees, update observation windows, and return git projection."""
    now_iso = utc_now_iso()
    source_errors: Dict[str, str] = {}
    live_by_path: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    seen_common: Set[str] = set()

    for repo in allowed_repos:
        common_dir, wts, err = inspect_repo_worktrees(repo)
        if err:
            source_errors[f"git:{pathlib.Path(repo).name or repo}"] = err
            continue
        if common_dir in seen_common:
            continue
        seen_common.add(common_dir)
        for wt in wts:
            if wt.get("bare"):
                continue
            wp = str(wt.get("worktreePath") or "")
            if wp:
                live_by_path[wp] = (common_dir, wt)

    existing_rows = conn.execute(
        "SELECT * FROM observation_windows WHERE binding_id = ? ORDER BY started_at ASC",
        (binding_id,),
    ).fetchall()
    known_paths = {str(r["worktree_path"]) for r in existing_rows}

    # Register newly discovered worktrees while binding window is open
    if not freeze_windows:
        for wp, (common_dir, wt) in live_by_path.items():
            if wp in known_paths:
                conn.execute(
                    "UPDATE observation_windows SET last_seen_at = ? WHERE binding_id = ? AND worktree_path = ?",
                    (now_iso, binding_id, wp),
                )
            else:
                staged, unstaged, untracked, _ = _read_status_porcelain_z(wp)
                baseline_dirty = sorted(set([*staged, *unstaged, *untracked]))
                conn.execute(
                    """
                    INSERT OR IGNORE INTO observation_windows(
                        window_id, binding_id, repo_common_dir, worktree_path,
                        base_head_sha, base_branch, baseline_dirty_json,
                        started_at, ended_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (
                        f"ow-{secrets.token_hex(6)}",
                        binding_id,
                        common_dir,
                        wp,
                        str(wt.get("headSha") or ""),
                        str(wt.get("branch") or ""),
                        json.dumps(baseline_dirty, ensure_ascii=False, separators=(",", ":")),
                        now_iso,
                        now_iso,
                    ),
                )
    else:
        conn.execute(
            "UPDATE observation_windows SET ended_at = COALESCE(ended_at, ?) WHERE binding_id = ?",
            (now_iso, binding_id),
        )
    conn.commit()

    all_rows = conn.execute(
        "SELECT * FROM observation_windows WHERE binding_id = ? ORDER BY started_at ASC",
        (binding_id,),
    ).fetchall()

    results: List[Dict[str, Any]] = []
    total_files = 0
    total_adds = 0
    total_dels = 0

    for row in all_rows:
        wp = str(row["worktree_path"])
        common_dir = str(row["repo_common_dir"])
        base_head = str(row["base_head_sha"] or "")
        base_branch = str(row["base_branch"] or "")
        try:
            baseline_dirty = json.loads(str(row["baseline_dirty_json"] or "[]"))
            if not isinstance(baseline_dirty, list):
                baseline_dirty = []
        except (ValueError, TypeError):
            baseline_dirty = []

        live_pair = live_by_path.get(wp)
        if live_pair is None or not os.path.isdir(wp):
            results.append(
                {
                    "windowId": str(row["window_id"]),
                    "repoCommonDir": common_dir,
                    "repoName": _repo_name_from_common_dir(common_dir, wp),
                    "worktreePath": wp,
                    "branch": base_branch,
                    "baseBranch": base_branch,
                    "headSha": base_head,
                    "baseHeadSha": base_head,
                    "detached": False,
                    "bare": False,
                    "locked": False,
                    "prunable": False,
                    "state": "gone",
                    "error": "",
                    "commitsSinceBase": 0,
                    "stagedFiles": [],
                    "unstagedFiles": [],
                    "untrackedCount": 0,
                    "baselineDirtyCount": len(baseline_dirty),
                    "baselineDirtyFiles": baseline_dirty,
                    "additions": 0,
                    "deletions": 0,
                    "changedFiles": [],
                    "worktreeChangedFiles": [],
                    "sessionMatchedFiles": [],
                    "startedAt": str(row["started_at"]),
                    "lastSeenAt": str(row["last_seen_at"]),
                }
            )
            continue

        _cdir, wt_info = live_pair
        head_sha = str(wt_info.get("headSha") or "")
        cur_branch = str(wt_info.get("branch") or "")
        staged, unstaged, untracked, st_err = _read_status_porcelain_z(wp)
        adds, dels, diff_files, diff_err = _read_diff_numstat(wp, base_head)
        commits_since = _count_commits_since_base(wp, base_head, head_sha)
        all_changed = sorted(set([*diff_files, *staged, *unstaged, *untracked]))
        matched_session_files = _normalize_rel_matches(wp, all_changed, session_edited_paths)

        err_msg = st_err or diff_err
        state = "error" if err_msg else "present"
        if state == "present":
            total_files += len(all_changed)
            total_adds += adds
            total_dels += dels

        results.append(
            {
                "windowId": str(row["window_id"]),
                "repoCommonDir": common_dir,
                "repoName": _repo_name_from_common_dir(common_dir, wp),
                "worktreePath": wp,
                "branch": cur_branch,
                "baseBranch": base_branch,
                "headSha": head_sha,
                "baseHeadSha": base_head,
                "detached": bool(wt_info.get("detached")),
                "bare": bool(wt_info.get("bare")),
                "locked": bool(wt_info.get("locked")),
                "prunable": bool(wt_info.get("prunable")),
                "state": state,
                "error": err_msg,
                "commitsSinceBase": commits_since,
                "stagedFiles": staged,
                "unstagedFiles": unstaged,
                "untrackedCount": len(untracked),
                "baselineDirtyCount": len(baseline_dirty),
                "baselineDirtyFiles": baseline_dirty,
                "additions": adds,
                "deletions": dels,
                "changedFiles": all_changed,
                "worktreeChangedFiles": all_changed,
                "sessionMatchedFiles": matched_session_files,
                "startedAt": str(row["started_at"]),
                "lastSeenAt": str(row["last_seen_at"]),
            }
        )

    return (
        {
            "worktrees": results,
            "totalFilesChanged": total_files,
            "totalAdditions": total_adds,
            "totalDeletions": total_dels,
        },
        source_errors,
    )
