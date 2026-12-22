"""Mid-run pause checkpoints, ephemeral git tree snapshots, human steering, and zero-loss resume context."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from .models import utc_now_iso

_GIT_LOCAL_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_SUPER_PREFIX",
)


def _clean_git_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_LOCAL_ENV}
    if extra:
        env.update(extra)
    return env


def _git_out(wt: pathlib.Path, args: List[str], env: Dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(wt), *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15.0)


def capture_worktree_tree_sha(worktree_path: pathlib.Path) -> Tuple[str, List[str], Dict[str, int]]:
    """Capture an exact git tree SHA (including untracked non-ignored files) without touching real `.git/index`."""
    empty_stat = {"filesChanged": 0, "additions": 0, "deletions": 0}
    if not worktree_path.is_dir():
        return "", [], empty_stat
    tmp_fd, tmp_idx = tempfile.mkstemp(prefix="lens-idx-")
    os.close(tmp_fd)
    try:
        os.unlink(tmp_idx)
    except OSError:
        tmp_idx = tmp_idx
    env = _clean_git_env({"GIT_INDEX_FILE": tmp_idx})
    try:
        _git_out(worktree_path, ["read-tree", "HEAD"], env)
        _git_out(worktree_path, ["add", "-A"], env)
        tree_proc = _git_out(worktree_path, ["write-tree"], env)
        tree_sha = tree_proc.stdout.strip() if tree_proc.returncode == 0 else ""
        numstat_proc = _git_out(worktree_path, ["diff", "--cached", "--numstat", "HEAD"], env)
        changed_files: List[str] = []
        adds = dels = 0
        if numstat_proc.returncode == 0:
            for line in numstat_proc.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) < 3:
                    continue
                if parts[2].strip():
                    changed_files.append(parts[2].strip())
                if parts[0].isdigit():
                    adds += int(parts[0])
                if parts[1].isdigit():
                    dels += int(parts[1])
        return tree_sha, changed_files, {"filesChanged": len(changed_files), "additions": adds, "deletions": dels}
    except (OSError, subprocess.SubprocessError):
        return "", [], empty_stat
    finally:
        try:
            if os.path.exists(tmp_idx):
                os.unlink(tmp_idx)
        except OSError:
            tmp_idx = ""


def capture_worktree_checkpoint(
    ledger: Any, repo_hash: str, bounty_id: str, *,
    strike: int, phase: str, session_id: str, base_commit: str,
    worktree_path: Optional[pathlib.Path], runner_stdout_tail: str = "",
    runner_stderr_tail: str = "", steering_note: str = "", reason: str = "",
) -> Dict[str, Any]:
    tree_sha, changed_files, diff_stat = capture_worktree_tree_sha(worktree_path) if (worktree_path and worktree_path.is_dir()) else ("", [], {"filesChanged": 0, "additions": 0, "deletions": 0})
    now = utc_now_iso()
    eff_phase = str(phase or "paused")
    with ledger._tx_immediate() as conn:
        cur = conn.execute(
            """INSERT INTO bounty_checkpoints (
                repo_hash, bounty_id, strike, phase, session_id, base_commit,
                worktree_tree_sha, diff_stat_json, changed_files_json,
                runner_stdout_tail, runner_stderr_tail, steering_note, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                repo_hash, bounty_id, int(strike), eff_phase, str(session_id or ""), str(base_commit or ""),
                tree_sha, json.dumps(diff_stat, ensure_ascii=False), json.dumps(changed_files, ensure_ascii=False),
                str(runner_stdout_tail or "")[-4000:], str(runner_stderr_tail or "")[-4000:],
                str(steering_note or "")[:4000], str(reason or "")[:400], now,
            ),
        )
        cp_id = int(cur.lastrowid or 0)
    return {
        "checkpointId": cp_id, "bountyId": bounty_id, "strike": int(strike), "phase": eff_phase,
        "sessionId": str(session_id or ""), "baseCommit": str(base_commit or ""), "worktreeTreeSha": tree_sha,
        "diffStat": diff_stat, "changedFiles": changed_files, "steeringNote": str(steering_note or ""),
        "reason": str(reason or ""), "createdAt": now, "resumedAt": None,
    }


def _format_checkpoint(row: Dict[str, Any]) -> Dict[str, Any]:
    def _load(key: str, default: Any) -> Any:
        try:
            val = json.loads(str(row.get(key) or ""))
            return val if isinstance(val, type(default)) else default
        except (ValueError, TypeError):
            return default
    return {
        "checkpointId": int(row["checkpoint_id"]), "bountyId": str(row["bounty_id"]),
        "strike": int(row["strike"]), "phase": str(row["phase"]),
        "sessionId": str(row.get("session_id") or ""), "baseCommit": str(row.get("base_commit") or ""),
        "worktreeTreeSha": str(row.get("worktree_tree_sha") or ""),
        "diffStat": _load("diff_stat_json", {}), "changedFiles": _load("changed_files_json", []),
        "runnerStdoutTail": str(row.get("runner_stdout_tail") or ""), "runnerStderrTail": str(row.get("runner_stderr_tail") or ""),
        "steeringNote": str(row.get("steering_note") or ""), "reason": str(row.get("reason") or ""),
        "createdAt": str(row["created_at"]), "resumedAt": row.get("resumed_at") or None,
    }


def get_latest_checkpoint(ledger: Any, repo_hash: str, bounty_id: str) -> Optional[Dict[str, Any]]:
    with ledger._connect() as conn:
        row = conn.execute(
            "SELECT * FROM bounty_checkpoints WHERE repo_hash = ? AND bounty_id = ? ORDER BY checkpoint_id DESC LIMIT 1",
            (repo_hash, bounty_id),
        ).fetchone()
    return _format_checkpoint(dict(row)) if row is not None else None


def mark_checkpoint_resumed(ledger: Any, repo_hash: str, bounty_id: str, *, checkpoint_id: int, steering_note: str = "") -> None:
    now = utc_now_iso()
    with ledger._tx_immediate() as conn:
        if steering_note:
            conn.execute(
                "UPDATE bounty_checkpoints SET resumed_at = ?, steering_note = ? WHERE repo_hash = ? AND bounty_id = ? AND checkpoint_id = ?",
                (now, str(steering_note)[:4000], repo_hash, bounty_id, int(checkpoint_id)),
            )
        else:
            conn.execute(
                "UPDATE bounty_checkpoints SET resumed_at = ? WHERE repo_hash = ? AND bounty_id = ? AND checkpoint_id = ?",
                (now, repo_hash, bounty_id, int(checkpoint_id)),
            )


def compute_manual_delta_since_pause(worktree_path: pathlib.Path, paused_tree_sha: str) -> Dict[str, Any]:
    empty = {"hasManualEdits": False, "changedFiles": [], "diffStat": "", "diffSnippet": ""}
    if not worktree_path.is_dir() or not paused_tree_sha:
        return empty
    cur_sha, _f, _s = capture_worktree_tree_sha(worktree_path)
    if not cur_sha or cur_sha == paused_tree_sha:
        return empty
    env = _clean_git_env()
    try:
        names = [ln.strip() for ln in _git_out(worktree_path, ["diff", "--name-only", paused_tree_sha, cur_sha], env).stdout.splitlines() if ln.strip()]
        stat = _git_out(worktree_path, ["diff", "--stat", paused_tree_sha, cur_sha], env).stdout.strip()[:1200]
        patch = _git_out(worktree_path, ["diff", "--unified=2", paused_tree_sha, cur_sha], env).stdout.strip()[:4000]
        return {"hasManualEdits": bool(names), "changedFiles": names, "diffStat": stat, "diffSnippet": patch}
    except (OSError, subprocess.SubprocessError):
        return empty


def build_seamless_resume_context(
    worktree_path: Optional[pathlib.Path], checkpoint: Optional[Dict[str, Any]], *,
    steering_note: str = "", gate_diagnostics: str = "", annotation_feedback: str = "",
) -> Tuple[str, Dict[str, Any]]:
    sections: List[str] = []
    manual_delta: Dict[str, Any] = {"hasManualEdits": False, "changedFiles": [], "diffStat": "", "diffSnippet": ""}
    if checkpoint is not None:
        cp_lines = ["## Preserved Pause Checkpoint", f"- Paused at strike: {checkpoint.get('strike', 0)} (phase: {checkpoint.get('phase', 'paused')})"]
        if checkpoint.get("sessionId"):
            cp_lines.append(f"- Prior session ID: {checkpoint['sessionId']}")
        if checkpoint.get("reason"):
            cp_lines.append(f"- Pause reason: {checkpoint['reason']}")
        if checkpoint.get("changedFiles"):
            cp_lines.append(f"- Files already modified before pause: {', '.join(str(f) for f in checkpoint['changedFiles'][:20])}")
        sections.append("\n".join(cp_lines))
        if worktree_path is not None and checkpoint.get("worktreeTreeSha"):
            manual_delta = compute_manual_delta_since_pause(worktree_path, str(checkpoint["worktreeTreeSha"]))
            if manual_delta["hasManualEdits"]:
                dl = ["## Human Manual Edits Applied During Pause (Preserve These Changes)", f"- Edited files: {', '.join(manual_delta['changedFiles'][:20])}"]
                if manual_delta["diffStat"]:
                    dl.append(manual_delta["diffStat"])
                if manual_delta["diffSnippet"]:
                    dl.append("```diff\n" + manual_delta["diffSnippet"] + "\n```")
                sections.append("\n".join(dl))
    for heading, body in (("## Human Steering Instructions\n", str(steering_note or "").strip()), ("", str(annotation_feedback or "").strip()), ("## Prior Gate Diagnostics\n", str(gate_diagnostics or "").strip()[:3000])):
        if body:
            sections.append(heading + body)
    combined = "\n\n".join(sections).strip()
    if combined and worktree_path is not None and worktree_path.is_dir():
        art_dir = worktree_path / ".gate_artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)
        try:
            (art_dir / "STEERING.md").write_text(combined + "\n", encoding="utf-8")
        except OSError:
            art_dir = art_dir
    return combined, manual_delta
