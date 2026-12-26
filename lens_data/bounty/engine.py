"""Outer Zero-Trust Gate Loop engine, terminal operations, and CLI entrypoint."""

from __future__ import annotations

import argparse
import contextlib
import copy
import dataclasses
import fcntl
import json
import logging
import os
import pathlib
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import unquote, urlparse

from .checkpoint import build_seamless_resume_context, capture_worktree_checkpoint, capture_worktree_tree_sha, get_latest_checkpoint, mark_checkpoint_resumed, save_checkpoint_steering_draft, to_public_checkpoint_dto, validate_steering_note
from .circuit_breaker import CircuitBreakerMonitor, CircuitBreakerTrip, _normalize_error_signature
from .dag import _detect_cycle, are_all_dependencies_satisfied, find_ready_downstream, get_dag_status, idempotent_replay, propagate_upstream_failure, topological_order, validate_and_insert_dependencies
from .desktop_runner import ConversationServiceClient, ConversationServiceError, is_desktop_native_available, run_desktop_native_turn
from .inbox import close_attention_items_for_bounty, compute_attention_revision, compute_bounty_row_revision, create_attention_item, list_attention_inbox, resolve_inbox_batch
from .leases import LeaseHandle, claim_lease, fenced_update_bounty, release_lease, renew_lease
from .ledger import BountyConflictError, BountyLedger, build_heartbeat_from_row, sanitize_summary_line
from .linkage import add_review_annotation, build_linkage_payload, collect_and_inject_annotations, dismiss_review_annotation, invalidate_linkage_cache, list_review_annotations, record_evidence_links, resolve_injected_annotations
from .models import (
    BountyError, BountyNotFoundError, BountyParseError, BountySpec, CONCRETE_EXECUTION_BACKENDS,
    DEFAULT_EXECUTION_POLICY, DEFAULT_GATE_TIMEOUT_SEC, DEFAULT_IDLE_TIMEOUT_SEC, DEFAULT_MAX_TIMEOUT_SEC,
    ExploreMergeForbiddenError, GateReport, InvalidStateError, LeaseContentionError, LeaseFencedError,
    MAX_ALLOWED_TIMEOUT_SEC, MAX_BOUNTY_STRIKES, RevertRateLockedError, VALID_DEPENDENCY_POLICIES,
    VALID_EXECUTION_BACKENDS, VALID_EXECUTION_POLICIES, VALID_ISOLATION_MODES, VALID_MODES,
    compute_repo_hash, generate_bounty_id, load_manifest, merge_protected_paths, parse_bounty_file,
    parse_iso_ts, resolve_agent_lens_home, resolve_repo_root, sanitize_bounty_id, sanitize_matter_code, utc_now_iso, write_bounty_file,
)
from .os_sandbox import SandboxPolicy, can_apply_seatbelt, is_seatbelt_available, verify_no_escaping_symlinks, wrap_command_with_seatbelt
from .runner import (
    CommandResult,
    ProcessGroupRunner,
    ensure_safe_worktree_artifacts_dir,
    pid_is_alive,
    read_log_file_tail,
    safe_write_worktree_artifact,
)
from .sandbox import (
    WorktreeInfo, _clean_git_env, _ensure_worktree_git_excludes, _git_identity_flags, _is_within_dir,
    _link_repo_node_modules, _path_exists_in_commit, _run_git, _write_worktree_hooks, attach_existing_worktree,
    build_diff_summary, clean_ignored_worktree_artifacts, commit_worktree_changes, get_bounty_diff,
    list_untracked_worktree_files, lock_protected_paths, merge_worktree_to_repo, prepare_worktree,
    purge_worktree, resolve_gate_base_ref, restore_legacy_injected_hooks, restore_protected_paths_to_base,
    revert_merge_commit, unlock_protected_paths, unlock_worktree_all, verify_no_protected_tamper,
)

_LOGGER = logging.getLogger(__name__)
_MAX_LOG_CHARS, _MAX_DIAGNOSTICS_CHARS = 120_000, 8_000
_ANTIGRAVITY_APP_SUBDIRS = ("antigravity-cli", "antigravity", "antigravity-ide")
_FATAL_AUTH_QUOTA_PATTERNS = (
    "401 unauthorized", "403 forbidden", "not logged in", "login required", "authentication required",
    "authentication failed", "invalid api key", "invalid_api_key", "quota exhausted", "insufficient_quota",
    "exceeded your current quota", "billing hard limit", "api key not valid",
)
_MERGE_GATE_STAGES = (
    ("anti_tamper", "Anti-Tamper"), ("repo_hygiene", "Repo Hygiene"), ("ast_grep", "AST-Grep Policy"),
    ("typecheck", "TypeScript Check"), ("vite_build", "Vite Build"), ("unit_tests", "Python Unit Tests"), ("ui_smoke", "UI Smoke Probe"),
)
_FS_WALK_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", ".mypy_cache", ".ruff_cache", ".vite"})
_TIMEOUT_AFTER_SEC_RE = re.compile(r"\bafter\s+(\d+(?:\.\d+)?)\s*s\b", re.IGNORECASE)
_GATE_SUMMARY_PREFIXES = ("[strike", "[attempt", "[manual_verify]", "[merge_rebase_gate]")


@dataclass
class _ActiveBountyRun:
    cancel_event: threading.Event = field(default_factory=threading.Event)
    done_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    active_proc: Optional[subprocess.Popen] = None
    active_pgid: Optional[int] = None
    stop_mode: str = ""
    lease_handle: Optional[LeaseHandle] = None
    tripped_verdict: Optional[CircuitBreakerTrip] = None


_ACTIVE_RUNS_LOCK = threading.Lock()
_ACTIVE_RUNS: Dict[Tuple[str, str], _ActiveBountyRun] = {}
_REPO_LOCKS_GUARD = threading.Lock()
_REPO_THREAD_LOCKS: Dict[Tuple[str, str], threading.Lock] = {}
_PERF_CACHE_LOCK = threading.Lock()
_REPO_ROOT_CACHE: Dict[str, Tuple[Tuple[int, int, int], pathlib.Path, str, Tuple[int, int]]] = {}
_BOUNTIES_LIST_CACHE: Dict[Tuple[str, str], Tuple[Tuple[int, int, int, int, int], Dict[str, Any]]] = {}
_INBOX_CACHE: Dict[Tuple[str, str], Tuple[Tuple[int, int, int, int, int], Dict[str, Any]]] = {}
_INSPECT_CACHE: Dict[Tuple[str, str, str], Tuple[Any, float, bool, Tuple[str, ...], Dict[str, Any]]] = {}
_VISUAL_PROBE_AVAIL_CACHE: Dict[Tuple[str, Tuple[int, int]], Tuple[float, Tuple[bool, Optional[str]]]] = {}
_PREFLIGHT_CACHE: Dict[Any, Tuple[float, Dict[str, Any]]] = {}
_MAX_PERF_CACHE_ENTRIES = 256
_INSPECT_WT_CACHE_TTL_SEC, _VISUAL_PROBE_CACHE_TTL_SEC, _PREFLIGHT_CACHE_TTL_SEC = 2.0, 10.0, 3.0


def _fast_stat_pair(path_obj: Optional[pathlib.Path]) -> Tuple[int, int]:
    if path_obj is None:
        return 0, 0
    try:
        st = os.stat(str(path_obj))
        return int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        return 0, 0


def cached_resolve_repo_root(repo: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    start = pathlib.Path(repo).expanduser() if repo is not None and str(repo).strip() else pathlib.Path.cwd()
    try:
        probe_real = os.path.realpath(str(start if start.is_dir() else start.parent))
        p_st = os.stat(probe_real)
        probe_sig = (int(p_st.st_dev), int(p_st.st_ino), int(p_st.st_mtime_ns))
    except OSError:
        return resolve_repo_root(repo)
    with _PERF_CACHE_LOCK:
        hit = _REPO_ROOT_CACHE.get(probe_real)
    if hit is not None and hit[0] == probe_sig:
        try:
            g_st = os.stat(hit[2])
            if (int(g_st.st_dev), int(g_st.st_ino)) == hit[3]:
                return hit[1]
        except OSError:
            _LOGGER.debug("Cached git entry disappeared for %s", probe_real)
    resolved = resolve_repo_root(repo)
    git_str = str(resolved / ".git")
    try:
        g_st = os.stat(git_str)
        with _PERF_CACHE_LOCK:
            if len(_REPO_ROOT_CACHE) >= _MAX_PERF_CACHE_ENTRIES:
                _REPO_ROOT_CACHE.clear()
            _REPO_ROOT_CACHE[probe_real] = (probe_sig, resolved, git_str, (int(g_st.st_dev), int(g_st.st_ino)))
    except OSError:
        _LOGGER.debug("Could not stat git entry %s", git_str)
    return resolved


def invalidate_bounty_read_caches(repo_hash: Optional[str] = None, bounty_id: Optional[str] = None) -> None:
    invalidate_linkage_cache(repo_hash=repo_hash, bounty_id=bounty_id)
    with _PERF_CACHE_LOCK:
        _PREFLIGHT_CACHE.clear()
        if repo_hash is None:
            _BOUNTIES_LIST_CACHE.clear()
            _INBOX_CACHE.clear()
            _INSPECT_CACHE.clear()
            return
        for c in (_BOUNTIES_LIST_CACHE, _INBOX_CACHE):
            for k in [k for k in c if k[1] == repo_hash]:
                c.pop(k, None)
        for k in [k for k in _INSPECT_CACHE if k[1] == repo_hash and (bounty_id is None or k[2] == bounty_id)]:
            _INSPECT_CACHE.pop(k, None)


def _worktree_inspect_sig(wt_path: Optional[pathlib.Path], tracked_files: Sequence[str] = ()) -> Optional[Tuple[Any, ...]]:
    if wt_path is None:
        return None
    try:
        wt_st = os.stat(str(wt_path))
    except OSError:
        return None
    git_dir: Optional[pathlib.Path] = None
    ge = wt_path / ".git"
    try:
        if ge.is_dir():
            git_dir = ge
        elif ge.is_file() and (raw := ge.read_text(encoding="utf-8", errors="replace").strip()).lower().startswith("gitdir:"):
            gd = pathlib.Path(raw.split(":", 1)[1].strip())
            git_dir = gd if gd.is_absolute() else (wt_path / gd).resolve()
    except OSError:
        git_dir = None
    return (
        int(wt_st.st_mtime_ns),
        _fast_stat_pair(git_dir / "index") if git_dir else (0, 0),
        _fast_stat_pair(git_dir / "HEAD") if git_dir else (0, 0),
        _fast_stat_pair(wt_path / ".gate_artifacts" / "logs"),
        tuple((rel, *_fast_stat_pair(wt_path / rel)) for rel in tracked_files[:32]),
    )


def _visual_artifacts_dir_sig(home_dir: pathlib.Path, repo_hash: str, clean_id: str) -> Tuple[int, int]:
    art = home_dir / "artifacts" / repo_hash / clean_id
    dm, _ = _fast_stat_pair(art)
    mm, ms = _fast_stat_pair(art / "manifest.json")
    return dm, mm ^ ms


def _cached_visual_probe_availability(resolved_repo: pathlib.Path) -> Tuple[bool, Optional[str]]:
    key = (str(resolved_repo), _fast_stat_pair(resolved_repo / ".harness" / "manifest.json"))
    now = time.monotonic()
    with _PERF_CACHE_LOCK:
        if (hit := _VISUAL_PROBE_AVAIL_CACHE.get(key)) is not None and (now - hit[0]) < _VISUAL_PROBE_CACHE_TTL_SEC:
            return hit[1]
    avail, reason = False, None
    try:
        from . import visual as _vm
        fn = getattr(_vm, "check_visual_probe_availability", None) or getattr(_vm, "is_visual_probe_available", None)
        if callable(fn):
            res = fn(resolved_repo)
            if isinstance(res, tuple) and len(res) >= 2:
                avail, reason = bool(res[0]), str(res[1]).strip() or None
            else:
                avail = bool(res)
    except (ImportError, OSError, BountyError) as exc:
        _LOGGER.debug("Visual probe unavailable: %s", exc)
    with _PERF_CACHE_LOCK:
        if len(_VISUAL_PROBE_AVAIL_CACHE) >= _MAX_PERF_CACHE_ENTRIES:
            _VISUAL_PROBE_AVAIL_CACHE.clear()
        _VISUAL_PROBE_AVAIL_CACHE[key] = (now, (avail, reason))
    return avail, reason


@contextlib.contextmanager
def repo_transition_lock(home_dir: pathlib.Path, repo_hash: str) -> Iterator[None]:
    with _REPO_LOCKS_GUARD:
        tlock = _REPO_THREAD_LOCKS.setdefault((str(home_dir), repo_hash), threading.Lock())
    lf = home_dir / "locks" / f"{repo_hash}.lock"
    lf.parent.mkdir(parents=True, exist_ok=True)
    with tlock, lf.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _active_ids_for_repo(repo_hash: str) -> List[str]:
    with _ACTIVE_RUNS_LOCK:
        return [bid for (rh, bid), r in _ACTIVE_RUNS.items() if rh == repo_hash and not r.done_event.is_set()]


def _register_active_run(repo_hash: str, bounty_id: str) -> _ActiveBountyRun:
    with _ACTIVE_RUNS_LOCK:
        r = _ActiveBountyRun()
        _ACTIVE_RUNS[(repo_hash, bounty_id.lower())] = r
        return r


def _get_active_run(repo_hash: str, bounty_id: str) -> Optional[_ActiveBountyRun]:
    with _ACTIVE_RUNS_LOCK:
        return _ACTIVE_RUNS.get((repo_hash, bounty_id.lower()))


def _finish_active_run(repo_hash: str, bounty_id: str, run_obj: _ActiveBountyRun) -> None:
    run_obj.done_event.set()
    with _ACTIVE_RUNS_LOCK:
        if _ACTIVE_RUNS.get((repo_hash, bounty_id.lower())) is run_obj:
            _ACTIVE_RUNS.pop((repo_hash, bounty_id.lower()), None)
    invalidate_bounty_read_caches(repo_hash=repo_hash, bounty_id=bounty_id)


def _signal_pgid(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except PermissionError:
        try:
            os.kill(pgid, sig)
        except OSError:
            return
    except OSError:
        return


def _pgid_is_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_process_group(pgid: Optional[int], proc: Optional[subprocess.Popen] = None, *, grace_sec: float = 1.5) -> bool:
    target = pgid if pgid is not None else (proc.pid if proc is not None else None)
    if target is None:
        return False
    _signal_pgid(target, signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, grace_sec)
    while True:
        if (proc is None or proc.poll() is not None) and not _pgid_is_alive(target):
            return False
        if (rem := deadline - time.monotonic()) <= 0:
            break
        time.sleep(min(0.04, rem))
    _signal_pgid(target, signal.SIGKILL)
    if proc is not None:
        try:
            proc.kill()
        except OSError:
            return True
    kd = time.monotonic() + 1.0
    while _pgid_is_alive(target) and time.monotonic() < kd:
        time.sleep(0.02)
    return True


def _format_elapsed_compact(seconds: float) -> str:
    tot = max(0, int(seconds))
    if tot < 60:
        return f"{tot}s"
    m, s = divmod(tot, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, rm = divmod(m, 60)
    return f"{h}h {rm:02d}m"


def _parse_ps_cputime(raw: str) -> float:
    text = raw.strip()
    if not text:
        return 0.0
    days, text = (int(text.split("-", 1)[0]), text.split("-", 1)[1]) if "-" in text and text.split("-", 1)[0].isdigit() else (0, text)
    parts = text.split(":")
    try:
        if len(parts) == 3:
            return days * 86400.0 + int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])
        return (days * 86400.0 + int(parts[0]) * 60.0 + float(parts[1])) if len(parts) == 2 else float(parts[0])
    except ValueError:
        return 0.0


def _resolve_gemini_dir(gemini_dir: Optional[pathlib.Path] = None) -> pathlib.Path:
    if gemini_dir is not None:
        return gemini_dir.expanduser()
    env_d = os.environ.get("AGENT_LENS_GEMINI_DIR", "").strip()
    return pathlib.Path(env_d).expanduser() if env_d else (pathlib.Path.home() / ".gemini")


def _uri_or_path_to_realpath(raw: str) -> Optional[str]:
    text = str(raw or "").strip()
    if text.startswith("file://"):
        text = unquote(urlparse(text).path)
    if not text:
        return None
    try:
        return os.path.realpath(text).rstrip(os.sep)
    except OSError:
        return text.rstrip(os.sep)


def _parse_workspace_uri_field(raw: Any) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    s = str(raw).strip()
    if s.startswith("["):
        try:
            if isinstance(arr := json.loads(s), list):
                return [str(x) for x in arr if x]
        except (json.JSONDecodeError, ValueError):
            return [s]
    return [s] if s else []


def _is_default_bounty_runner_cmd(cmd: str, *, agent_lens_home: Optional[pathlib.Path] = None) -> bool:
    if not (cleaned := (cmd or "").strip()):
        return False
    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        tokens = cleaned.split()
    if len(tokens) != 1:
        return False
    try:
        target_real = os.path.realpath(tokens[0])
    except OSError:
        target_real = tokens[0]
    cands = (
        pathlib.Path(__file__).resolve().parent.parent.parent / "scripts" / "bounty_runner.sh",
        resolve_agent_lens_home(agent_lens_home) / "host" / "scripts" / "bounty_runner.sh",
    )
    return any(target_real == os.path.realpath(str(c)) for c in cands)


def resolve_execution_backend(
    requested: Optional[str] = None, *, runner_cmd_arg: Optional[str] = None, proc_runner_arg: Any = None,
    env: Optional[Mapping[str, str]] = None, desktop_available: Optional[bool] = None, agent_lens_home: Optional[pathlib.Path] = None,
) -> str:
    req = str(requested or "auto").strip() or "auto"
    if req not in VALID_EXECUTION_BACKENDS:
        raise BountyParseError(f"executionBackend must be one of {VALID_EXECUTION_BACKENDS}, got {requested!r}.")
    if req in CONCRETE_EXECUTION_BACKENDS:
        return req
    if (isinstance(runner_cmd_arg, str) and runner_cmd_arg.strip()) or proc_runner_arg is not None:
        return "headless_cli"
    src_env = os.environ if env is None else env
    if (ov := str(src_env.get("AGENT_LENS_EXECUTION_BACKEND") or "").strip()) in CONCRETE_EXECUTION_BACKENDS:
        return ov
    if (erc := str(src_env.get("AGENT_LENS_RUNNER_CMD") or "").strip()) and not _is_default_bounty_runner_cmd(erc, agent_lens_home=agent_lens_home):
        return "headless_cli"
    avail = is_desktop_native_available(env=src_env)[0] if desktop_available is None else bool(desktop_available)
    return "desktop_native" if avail else "headless_cli"


def _snapshot_git_porcelain(repo_root: pathlib.Path) -> set[str]:
    p = _run_git(repo_root, ["status", "--porcelain"])
    return {ln.rstrip("\r\n") for ln in p.stdout.splitlines() if ln.strip()} if p.returncode == 0 else set()


def _worktree_has_any_changes(worktree_path: pathlib.Path, base_commit: str) -> bool:
    if not worktree_path.is_dir():
        return False
    hp = _run_git(worktree_path, ["rev-parse", "HEAD"])
    if hp.returncode == 0 and hp.stdout.strip() and base_commit and hp.stdout.strip() != base_commit:
        return True
    sp = _run_git(worktree_path, ["status", "--porcelain"])
    if sp.returncode != 0:
        return False
    return any(
        rel and not rel.startswith(".gate_artifacts") and rel not in (".agents/hooks.json", "web/node_modules")
        for ln in sp.stdout.splitlines() if ln.strip() and (rel := (ln[3:].strip().replace("\\", "/") if len(ln) > 3 else ""))
    )


def _discover_antigravity_session_info(worktree_path: pathlib.Path, *, session_id: Optional[str] = None, gemini_dir: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    gdir, explicit_sid = _resolve_gemini_dir(gemini_dir), (str(session_id or "").strip() or None)
    try:
        wt_real = os.path.realpath(str(worktree_path)).rstrip(os.sep)
    except OSError:
        wt_real = str(worktree_path).rstrip(os.sep)
    best_sid, best_sub, best_rank = explicit_sid, "", (-1, -1, -1.0)
    matched_roots: Dict[str, Tuple[str, float]] = {}
    ch_by_par: Dict[str, List[Tuple[str, str]]] = {}
    db_paths: List[pathlib.Path] = []

    for sub_idx, sub in enumerate(_ANTIGRAVITY_APP_SUBDIRS):
        dbp = gdir / sub / "conversation_summaries.db"
        if not dbp.is_file():
            continue
        db_paths.append(dbp)
        con: Optional[sqlite3.Connection] = None
        try:
            con = sqlite3.connect(f"file:{dbp}?mode=ro&immutable=1", uri=True)
            cols = {str(r[1]) for r in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
            if "conversation_id" not in cols or "workspace_uris" not in cols:
                continue
            scols = [c for c in ("conversation_id", "workspace_uris", "last_modified_time", "parent_conversation_id") if c in cols]
            for rrow in con.execute(f"SELECT {', '.join(scols)} FROM conversation_summaries").fetchall():
                rec = dict(zip(scols, rrow))
                if not (cid := str(rec.get("conversation_id") or "").strip()):
                    continue
                pid = str(rec.get("parent_conversation_id") or "").strip()
                if pid:
                    ch_by_par.setdefault(pid, []).append((cid, sub))
                ts = parse_iso_ts(str(rec.get("last_modified_time") or "")) or 0.0
                if explicit_sid is not None and cid == explicit_sid:
                    if cid not in matched_roots or ts >= matched_roots[cid][1]:
                        matched_roots[cid] = (sub, ts)
                    best_sub = best_sub or sub
                    continue
                if not any((ur := _uri_or_path_to_realpath(u)) and (ur == wt_real or ur.startswith(wt_real + os.sep)) for u in _parse_workspace_uri_field(rec.get("workspace_uris"))):
                    continue
                rank = (1 if not pid else 0, -sub_idx, ts)
                if explicit_sid is None and rank > best_rank:
                    best_rank, best_sid, best_sub = rank, cid, sub
                if cid not in matched_roots or ts >= matched_roots[cid][1]:
                    matched_roots[cid] = (sub, ts)
        except sqlite3.Error:
            continue
        finally:
            if con is not None:
                con.close()

    tpaths, seen_t, rel_ids = [], set(), []
    def _add_tp(cid: str, sub: str) -> None:
        if cid not in rel_ids:
            rel_ids.append(cid)
        tp = gdir / sub / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if str(tp) not in seen_t and tp.is_file():
            seen_t.add(str(tp))
            tpaths.append(tp)

    if best_sid:
        rel_ids.append(best_sid)
        for sub in ("antigravity", "antigravity-ide", "antigravity-cli"):
            _add_tp(best_sid, sub)
            if tpaths and not best_sub:
                best_sub = sub
        for ccid, csub in ch_by_par.get(best_sid, []):
            _add_tp(ccid, csub)
    for cid, (sub, _) in matched_roots.items():
        _add_tp(cid, sub)
    return {"session_id": best_sid, "app_subdir": best_sub, "related_ids": rel_ids, "transcript_paths": tpaths, "db_paths": db_paths}


def _discover_antigravity_session_id(worktree_path: pathlib.Path, *, gemini_dir: Optional[pathlib.Path] = None) -> Optional[str]:
    sid = _discover_antigravity_session_info(worktree_path, gemini_dir=gemini_dir).get("session_id")
    return str(sid) if sid else None


class _MultiSignalActivityProbe:
    def __init__(self, worktree_path: pathlib.Path, *, gemini_dir: Optional[pathlib.Path] = None) -> None:
        self.worktree_path, self.gemini_dir = worktree_path, gemini_dir
        self._git_index_path = self._resolve_worktree_git_index()
        self._last_fs_sig = self._snapshot_worktree_fs()
        self._last_tr_sig = self._snapshot_transcripts()
        self._last_cpu_mono = self._last_cpu_tot = 0.0

    def _resolve_worktree_git_index(self) -> Optional[pathlib.Path]:
        ge = self.worktree_path / ".git"
        if ge.is_dir():
            return ge / "index"
        if ge.is_file():
            try:
                for ln in ge.read_text(encoding="utf-8", errors="replace").splitlines():
                    if ln.strip().lower().startswith("gitdir:"):
                        gd = pathlib.Path(ln.split(":", 1)[1].strip())
                        return (gd if gd.is_absolute() else (self.worktree_path / gd).resolve()) / "index"
            except OSError:
                return None
        return None

    def _snapshot_worktree_fs(self) -> Tuple[int, int, int]:
        max_m, cnt, sz = 0, 0, 0
        if self._git_index_path is not None:
            im, isz = _fast_stat_pair(self._git_index_path)
            max_m, sz = max(max_m, im), sz + isz
        if not self.worktree_path.is_dir():
            return max_m, cnt, sz
        logs_real = os.path.realpath(str(self.worktree_path / ".gate_artifacts" / "logs"))
        for dp, dns, fns in os.walk(str(self.worktree_path), topdown=True, followlinks=False):
            dpr = os.path.realpath(dp)
            if dpr == logs_real or dpr.startswith(logs_real + os.sep):
                dns[:] = []
                continue
            dns[:] = [d for d in dns if d not in _FS_WALK_SKIP_DIRS and not (dp == str(self.worktree_path / ".gate_artifacts") and d == "logs")]
            for fn in fns:
                try:
                    st = os.lstat(os.path.join(dp, fn))
                except OSError:
                    continue
                cnt += 1
                max_m = max(max_m, int(st.st_mtime_ns))
                sz += int(st.st_size)
        return max_m, cnt, sz

    def _snapshot_transcripts(self) -> Tuple[int, int]:
        info = _discover_antigravity_session_info(self.worktree_path, gemini_dir=self.gemini_dir)
        paths = list(info.get("transcript_paths") or []) + (list(info.get("db_paths") or []) if info.get("session_id") else [])
        max_m = tot_b = 0
        for p in paths:
            pm, pb = _fast_stat_pair(p)
            max_m, tot_b = max(max_m, pm), tot_b + pb
        return max_m, tot_b

    def _probe_child_cpu(self, pgid: int) -> bool:
        if (now := time.monotonic()) - self._last_cpu_mono < 5.0:
            return False
        self._last_cpu_mono = now
        try:
            proc = subprocess.run(["ps", "-o", "pid=,cputime=", "-g", str(pgid)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            return False
        if proc.returncode != 0 or not proc.stdout.strip():
            return False
        tot = sum(_parse_ps_cputime(p[1]) for ln in proc.stdout.splitlines() if len(p := ln.strip().split()) >= 2)
        if tot > self._last_cpu_tot + 0.02:
            self._last_cpu_tot = tot
            return True
        self._last_cpu_tot = max(self._last_cpu_tot, tot)
        return False

    def __call__(self, pgid: int, _elapsed_sec: float) -> Optional[str]:
        if (fs := self._snapshot_worktree_fs()) != self._last_fs_sig:
            self._last_fs_sig = fs
            return "worktree_fs"
        if (tr := self._snapshot_transcripts()) != self._last_tr_sig:
            self._last_tr_sig = tr
            return "transcript"
        return "child_cpu" if self._probe_child_cpu(pgid) else None


def _run_cancellable_shell(
    cmd: str, *, cwd: pathlib.Path, env: Mapping[str, str], timeout_sec: float, active_run: _ActiveBountyRun,
    on_pgid_change: Optional[Callable[[Optional[int]], None]] = None, is_cancelled_fn: Optional[Callable[[], bool]] = None,
    stdout_path: Optional[pathlib.Path] = None, stderr_path: Optional[pathlib.Path] = None,
    idle_timeout_sec: Optional[float] = None, max_timeout_sec: Optional[float] = None,
    activity_probe_fn: Optional[Callable[[int, float], Optional[str]]] = None,
    on_heartbeat: Optional[Callable[[Dict[str, Any]], None]] = None,
    sandbox_policy: Optional[SandboxPolicy] = None, sandbox_profile_dir: Optional[pathlib.Path] = None,
) -> CommandResult:
    def _is_c() -> bool:
        return active_run.cancel_event.is_set() or (is_cancelled_fn is not None and is_cancelled_fn())

    def _on_start(proc: subprocess.Popen, pgid: int) -> None:
        with active_run.lock:
            active_run.active_proc, active_run.active_pgid = proc, pgid

    def _on_pgid(pgid: Optional[int]) -> None:
        if pgid is None:
            with active_run.lock:
                active_run.active_proc = active_run.active_pgid = None
        if on_pgid_change is not None:
            on_pgid_change(pgid)

    kw = dict(cwd=cwd, env=env, timeout_sec=timeout_sec, stdout_path=stdout_path, stderr_path=stderr_path, idle_timeout_sec=idle_timeout_sec, max_timeout_sec=max_timeout_sec, activity_probe_fn=activity_probe_fn, on_heartbeat=on_heartbeat, on_proc_start=_on_start, on_pgid_change=_on_pgid, is_cancelled_fn=_is_c)
    runner = ProcessGroupRunner(grace_period_sec=3.0)
    if sandbox_policy is not None and sandbox_profile_dir is not None and is_seatbelt_available():
        wrapped, ppath = wrap_command_with_seatbelt(("/bin/sh", "-c", cmd), policy=sandbox_policy, profile_dir=sandbox_profile_dir)
        try:
            return runner.run(wrapped, **kw)  # type: ignore[arg-type]
        finally:
            try:
                if ppath.is_file():
                    ppath.unlink()
            except OSError:
                _LOGGER.debug("Could not unlink SBPL profile %s", ppath)
    return runner.run_shell(cmd, **kw)


def _is_bounty_paused(ledger: BountyLedger, repo_hash: str, bounty_id: str, active_run: Optional[_ActiveBountyRun]) -> bool:
    if active_run is not None and active_run.stop_mode in ("pause", "circuit_breaker"):
        return True
    row = ledger.get_bounty(repo_hash, bounty_id)
    return row is not None and str(row.get("status") or "") == "PAUSED"


def _is_bounty_cancelled(ledger: BountyLedger, repo_hash: str, bounty_id: str, active_run: Optional[_ActiveBountyRun]) -> bool:
    if active_run is not None and active_run.cancel_event.is_set():
        return True
    row = ledger.get_bounty(repo_hash, bounty_id)
    return row is not None and str(row.get("status") or "") in ("PURGED", "PAUSED")


def _paused_result(ledger: BountyLedger, repo_hash: str, bounty_id: str, *, trip: Optional[CircuitBreakerTrip] = None) -> Dict[str, Any]:
    row = ledger.get_bounty(repo_hash, bounty_id)
    return {
        "ok": False, "paused": True, "bounty": ledger.to_public_card(row) if row else None,
        "metrics": ledger.compute_metrics(repo_hash),
        "error": "circuit_breaker_tripped" if trip else "bounty_paused",
        "reason": trip.title if trip else "Bounty paused with checkpoint preserved.",
        **({"circuitBreaker": trip.to_dict()} if trip else {}),
    }


def _purged_result(ledger: BountyLedger, repo_hash: str, bounty_id: str) -> Dict[str, Any]:
    row = ledger.get_bounty(repo_hash, bounty_id)
    if row is not None and str(row.get("status") or "") == "PAUSED":
        return _paused_result(ledger, repo_hash, bounty_id)
    return {"ok": False, "bounty": ledger.to_public_card(row) if row else None, "metrics": ledger.compute_metrics(repo_hash), "error": "bounty_purged", "reason": "Bounty was purged while running."}


def _clip_tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else "... (truncated)\n" + text[-limit:]


def _extract_stack_trace(stderr: str, stdout: str) -> str:
    lines = f"{stderr}\n{stdout}".splitlines()
    for i, ln in enumerate(lines):
        if any(k in ln for k in ("Traceback (most recent call last):", "Error:", "AssertionError")):
            return "\n".join(lines[i : i + 40]).strip()
    return stderr.strip()[:2000]


def _read_existing_gate_report(report_file: pathlib.Path) -> Optional[Dict[str, Any]]:
    if not report_file.is_file():
        return None
    try:
        raw = json.loads(report_file.read_text(encoding="utf-8", errors="replace"))
        return raw if isinstance(raw, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _summarize_failure_reason(stage: str, exit_code: int, stderr: str, stdout: str) -> str:
    for block in (stderr, stdout):
        for ln in reversed(block.splitlines()):
            if (cl := ln.strip()):
                return f"{stage} failed (exit {exit_code}): {cl}"[:300]
    return f"{stage} failed with exit code {exit_code}"


def _build_diagnostics_text(*, bounty_id: str, strike: int, max_strikes: int, stage: str, exit_code: int, reason: str, gate_cmd: str, gate_stdout: str, gate_stderr: str, runner_exit_code: int, runner_stderr: str) -> str:
    parts = [f"bounty_id: {bounty_id}", f"attempt: {min(strike + 1, max(1, max_strikes))}/{max_strikes}", f"stage: {stage}", f"exit_code: {exit_code}", f"command: {gate_cmd}", f"reason: {reason}"]
    if gate_stderr.strip():
        parts.append("\n--- gate stderr ---\n" + _clip_tail(gate_stderr.strip(), 3000))
    if gate_stdout.strip():
        parts.append("\n--- gate stdout ---\n" + _clip_tail(gate_stdout.strip(), 3000))
    if runner_exit_code != 0 and runner_stderr.strip():
        parts.append(f"\n--- runner stderr (exit {runner_exit_code}) ---\n" + _clip_tail(runner_stderr.strip(), 1500))
    return _clip_tail("\n".join(parts).strip(), _MAX_DIAGNOSTICS_CHARS) + "\n"


def _classify_runner_failure(runner_res: CommandResult, *, eff_runner_cmd: str, eff_idle_timeout: float, eff_max_timeout: float) -> Tuple[str, int, str, bool, str, str]:
    if not eff_runner_cmd:
        return "runner_config", 127, "AGENT_LENS_RUNNER_CMD is not configured.", False, "", "runner_config"
    if runner_res.timed_out:
        kind, ec = runner_res.timeout_kind or "ceiling", runner_res.exit_code or -15
        if kind == "idle":
            return "runner_idle_timeout", ec, f"Runner idle timeout after {eff_idle_timeout:.0f}s with no output, file, or transcript activity", False, "idle", "runner_idle_timeout"
        return "runner_timeout", ec, f"Runner timed out after hitting {eff_max_timeout:.0f}s hard ceiling", False, "ceiling", "runner_timeout"
    if runner_res.exit_code in (126, 127) or (runner_res.exit_code == 2 and "[bounty_runner]" in (runner_res.stderr or "")):
        return "runner_config", runner_res.exit_code, _summarize_failure_reason("runner_config", runner_res.exit_code, runner_res.stderr, runner_res.stdout), False, "", "runner_config"
    if runner_res.exit_code < 0:
        return "runner_aborted", runner_res.exit_code, f"Runner terminated by signal {-runner_res.exit_code}", False, "", "runner_aborted"
    reason = _summarize_failure_reason("runner", runner_res.exit_code, runner_res.stderr, runner_res.stdout)
    if any(pat in f"{runner_res.stderr}\n{runner_res.stdout}".lower() for pat in _FATAL_AUTH_QUOTA_PATTERNS):
        return "runner_failed", runner_res.exit_code, reason, False, "", "runner_auth_or_quota"
    return "runner_failed", runner_res.exit_code, reason, True, "", ""


def _detect_failed_merge_stage(stage: str, reason: str, diagnostics: str, gate_out: str) -> Optional[str]:
    if stage in {s for s, _ in _MERGE_GATE_STAGES}:
        return stage
    blob = f"{reason}\n{diagnostics}\n{gate_out}".lower()
    for sid, _ in _MERGE_GATE_STAGES:
        if sid in blob:
            return sid
    for sid, kws in (("anti_tamper", ("anti-tamper", "anti_tamper")), ("repo_hygiene", ("hygiene",)), ("ast_grep", ("ast-grep", "ast_grep")), ("typecheck", ("tsc", "typecheck")), ("vite_build", ("vite", "npm run build")), ("unit_tests", ("unittest", "ran ", "traceback", "assertionerror")), ("ui_smoke", ("ui_smoke", "playwright"))):
        if any(k in blob for k in kws):
            return sid
    return None


def _build_gate_stages(last_report: Optional[Dict[str, Any]], *, status: str = "", summary_line: str = "", gate_stdout: str = "", gate_stderr: str = "") -> List[Dict[str, Any]]:
    st_item = lambda sid, lbl, st, ec=None, dur=None, det="": {"id": sid, "label": lbl, "status": st, "exitCode": ec, "durationMs": dur, "detail": det}
    if last_report is None:
        return [st_item("runner", "Agent Runner", "running", det=summary_line or "Executing in isolated worktree")] if status in ("PENDING", "RUNNING") else []
    stage, passed, ec, dur = str(last_report.get("stage") or "").strip() or "merge_gate", bool(last_report.get("passed")), int(last_report.get("exitCode") or 0), int(last_report.get("durationMs") or 0)
    reason, cmd, diag = str(last_report.get("reason") or "").strip(), str(last_report.get("command") or "").strip(), str(last_report.get("diagnostics") or "").strip()
    if stage == "running":
        return [st_item("runner", "Agent Runner", "running", dur=dur or None, det=reason or "Runner in progress")]
    if stage in ("runner_failed", "runner_timeout", "runner_idle_timeout", "runner_config", "runner_aborted", "runner_error"):
        return [st_item("runner", "Agent Runner", "failed", ec, dur or None, reason or f"Runner failed ({stage})"), st_item("merge_gate", "Zero-Trust Gate", "skipped", det="Skipped because runner did not exit cleanly")]
    if stage in ("worktree_boundary_violation", "empty_diff"):
        lbl, fb_r, run_d = ("Worktree Boundary Check", "Main repository modified while isolated worktree stayed clean", "Desktop turn completed") if stage == "worktree_boundary_violation" else ("Non-Empty Diff Check", "Deliver run produced no committed changes", "Runner completed")
        return [st_item("runner", "Agent Runner", "passed", 0, det=run_d), st_item(stage, lbl, "failed", ec or 1, dur or None, reason or fb_r)]
    if stage in ("spike_smoke", "oracle"):
        return [st_item(stage, "Explore Spike Smoke" if stage == "spike_smoke" else "Custom Oracle", "passed" if passed else "failed", ec, dur, reason or ("Passed" if passed else f"Exited with code {ec}"))]
    if not ("merge_gate" in cmd or stage in {s for s, _ in _MERGE_GATE_STAGES} or stage in ("merge_gate", "merge_rebase_gate", "gate_timeout")):
        return [st_item(stage, stage.replace("_", " ").title(), "passed" if passed else "failed", ec, dur, reason or ("Passed" if passed else f"Exited with code {ec}"))]
    if passed:
        return [st_item(sid, lbl, "passed", 0, dur if i == len(_MERGE_GATE_STAGES) - 1 else None, reason if i == len(_MERGE_GATE_STAGES) - 1 else "Passed") for i, (sid, lbl) in enumerate(_MERGE_GATE_STAGES)]
    failed_id = _detect_failed_merge_stage(stage, reason, diag, f"{gate_stdout}\n{gate_stderr}")
    if failed_id is None:
        return [st_item("anti_tamper", "Anti-Tamper", "passed", 0, det="Protected paths unchanged"), st_item(stage, "Gate Timeout" if stage == "gate_timeout" else "Merge Gate", "failed", ec, dur, reason or f"Exited with code {ec}")]
    out, seen_f = [], False
    for sid, lbl in _MERGE_GATE_STAGES:
        if not seen_f and sid == failed_id:
            seen_f = True
            out.append(st_item(sid, lbl, "failed", ec, dur, reason or f"{lbl} failed (exit {ec})"))
        elif not seen_f:
            out.append(st_item(sid, lbl, "passed", 0, det="Passed"))
        else:
            out.append(st_item(sid, lbl, "skipped", det="Skipped (fail-closed)"))
    return out


def _dedupe_consecutive_steps(steps: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out, last_k = [], None
    for st in steps:
        if isinstance(st, dict) and (k := (str(st.get("actor") or "").strip(), str(st.get("summary") or "").strip())) != last_k:
            out.append(st)
            last_k = k
    return out


def _read_live_transcript_steps(worktree_path: pathlib.Path, *, session_id: Optional[str] = None, gemini_dir: Optional[pathlib.Path] = None, max_steps: int = 12) -> List[Dict[str, Any]]:
    steps = []
    for tp in (_discover_antigravity_session_info(worktree_path, session_id=session_id, gemini_dir=gemini_dir).get("transcript_paths") or [])[:4]:
        try:
            text, _ = read_log_file_tail(tp, max_bytes=64_000)
        except OSError:
            continue
        for ln in [x.strip() for x in text.splitlines() if x.strip()][-max_steps:]:
            if not ln.startswith("{"):
                continue
            try:
                obj = json.loads(ln)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            ts = str(t) if (t := obj.get("timestamp") or obj.get("created_at")) else None
            if isinstance(tcs := obj.get("tool_calls"), list) and (names := [str(tc.get("name") or "") for tc in tcs if isinstance(tc, dict) and tc.get("name")]):
                steps.append({"timestamp": ts, "actor": "@coordinator", "kind": "tool", "summary": f"Tools: {', '.join(names[:4])}", "detail": f"{len(names)} tool call(s) executed"})
            elif str(obj.get("type") or "").upper() == "PLANNER_RESPONSE" and (c := str(obj.get("content") or obj.get("response") or "").strip()):
                if (fl := next((x.strip() for x in c.splitlines() if x.strip()), "")):
                    steps.append({"timestamp": ts, "actor": "@coordinator", "kind": "milestone", "summary": fl[:140], "detail": c[:400]})
    return _dedupe_consecutive_steps(steps)[-max_steps:]


def _is_gate_summary_text(text: str) -> bool:
    return str(text or "").strip().lower().startswith(_GATE_SUMMARY_PREFIXES)


def _resolve_attempt_duration_ms(runner_duration_ms: Any, started_at: Optional[str], completed_at: Optional[str], verdict_reason: str, is_timed_out: bool) -> int:
    if isinstance(runner_duration_ms, (int, float)) and not isinstance(runner_duration_ms, bool) and int(runner_duration_ms) > 0:
        return int(runner_duration_ms)
    ts, te = parse_iso_ts(started_at), parse_iso_ts(completed_at)
    if ts is not None and te is not None and te > ts and (comp := int(round((te - ts) * 1000.0))) > 0:
        return comp
    if is_timed_out and verdict_reason and (m := _TIMEOUT_AFTER_SEC_RE.search(str(verdict_reason))):
        try:
            return int(round(float(m.group(1)) * 1000.0)) if float(m.group(1)) > 0 else 0
        except ValueError:
            return 0
    return 0


def _sanitize_transcript_entry_steps(raw_steps: Sequence[Dict[str, Any]], *, kind: str, is_timed_out: bool, timeout_kind: Optional[str], gate_stage: str, verdict_reason: str, resolved_duration_ms: int) -> List[Dict[str, Any]]:
    cleaned, vnorm = [], str(verdict_reason or "").strip()
    is_rto = is_timed_out and gate_stage in ("runner_timeout", "runner_idle_timeout")
    to_lbl, seen_to = (timeout_kind or ("idle" if gate_stage == "runner_idle_timeout" else "ceiling")), False
    for st in raw_steps:
        if not isinstance(st, dict):
            continue
        step = dict(st)
        sk, ss, sd = str(step.get("kind") or ""), str(step.get("summary") or "").strip(), str(step.get("detail") or "").strip()
        if sk == "prompt" and (kind != "strike" or not ss or _is_gate_summary_text(ss)):
            continue
        if sk == "timeout":
            if is_rto and seen_to:
                continue
            seen_to = True
            if "duration unknown" in ss.lower() and resolved_duration_ms > 0:
                step["summary"] = f"Runner {to_lbl} timeout ({_format_elapsed_compact(resolved_duration_ms / 1000.0)})"
            if is_rto or (vnorm and sd == vnorm):
                step["detail"] = ""
        if sk == "gate":
            if is_rto:
                continue
            if vnorm and sd == vnorm:
                step["detail"] = ""
        cleaned.append(step)
    return _dedupe_consecutive_steps(cleaned)


def _build_strike_transcript_entry(
    *, attempt_id: str, strike: int, max_strikes: int, kind: str, status: str, retryable: bool,
    timeout_kind: Optional[str], resume_strategy: str, prompt_summary: str, runner_exit_code: Optional[int],
    runner_duration_ms: int, gate_stage: str, gate_passed: bool, gate_exit_code: Optional[int],
    gate_duration_ms: int, verdict_reason: str, started_at: str, completed_at: Optional[str],
    runner_stdout: str = "", runner_stderr: str = "", extra_steps: Sequence[Dict[str, Any]] = (),
    timed_out: Optional[bool] = None, verify_index: Optional[int] = None, rebase_index: Optional[int] = None,
) -> Dict[str, Any]:
    is_to = bool(timed_out) if timed_out is not None else (bool(timeout_kind) or status == "timed_out" or gate_stage in ("runner_timeout", "runner_idle_timeout", "gate_timeout"))
    eff_dur = _resolve_attempt_duration_ms(runner_duration_ms, started_at, completed_at, verdict_reason, is_to) if kind == "strike" else max(0, int(runner_duration_ms))
    eff_exit = None if is_to else runner_exit_code
    clean_p = str(prompt_summary or "").strip()
    steps: List[Dict[str, Any]] = []
    if kind == "strike" and clean_p and not _is_gate_summary_text(clean_p):
        steps.append({"timestamp": started_at, "actor": "runner", "kind": "prompt", "summary": clean_p[:180], "detail": f"Strategy: {resume_strategy}"})
    steps.extend(extra_steps)
    is_rto = is_to and gate_stage in ("runner_timeout", "runner_idle_timeout")
    if kind == "strike":
        if is_to:
            tl = timeout_kind or ("idle" if gate_stage == "runner_idle_timeout" else "ceiling")
            steps.append({"timestamp": completed_at, "actor": "runner", "kind": "timeout", "summary": f"Runner {tl} timeout ({_format_elapsed_compact(eff_dur / 1000.0)})" if eff_dur > 0 else "Timed out (duration unknown)", "detail": ""})
        elif eff_exit is not None:
            prev = next((ln.strip() for ln in reversed(runner_stdout.splitlines()) if ln.strip()), "") or next((ln.strip() for ln in reversed(runner_stderr.splitlines()) if ln.strip()), "") or f"Runner exited with code {eff_exit}"
            steps.append({"timestamp": completed_at, "actor": "runner", "kind": "output", "summary": f"Runner exit {eff_exit} ({_format_elapsed_compact(eff_dur / 1000.0)})", "detail": prev[:400]})
    if completed_at is not None and not is_rto:
        steps.append({"timestamp": completed_at, "actor": "gate", "kind": "gate", "summary": f"{gate_stage}: {'passed' if gate_passed else 'failed'} (exit {gate_exit_code})", "detail": ""})
    return {
        "attemptId": attempt_id, "strike": int(strike), "maxStrikes": int(max_strikes), "kind": kind,
        "verifyIndex": int(verify_index) if verify_index is not None else None,
        "rebaseIndex": int(rebase_index) if rebase_index is not None else None,
        "status": status, "retryable": bool(retryable), "timedOut": is_to, "timeoutKind": timeout_kind or None,
        "resumeStrategy": resume_strategy, "promptSummary": clean_p[:240] if (kind == "strike" and not _is_gate_summary_text(clean_p)) else "",
        "runnerExitCode": eff_exit, "runnerDurationMs": eff_dur, "gateStage": gate_stage, "gatePassed": bool(gate_passed),
        "gateExitCode": gate_exit_code, "gateDurationMs": max(0, int(gate_duration_ms)), "verdictReason": verdict_reason[:400],
        "startedAt": started_at, "completedAt": completed_at,
        "steps": _sanitize_transcript_entry_steps(steps, kind=kind, is_timed_out=is_to, timeout_kind=timeout_kind, gate_stage=gate_stage, verdict_reason=verdict_reason, resolved_duration_ms=eff_dur),
    }


def _resolve_verify_cmd_for_row(resolved_repo: pathlib.Path, row: Dict[str, Any]) -> str:
    if (bf := str(row.get("bounty_file") or "").strip()) and (bfp := pathlib.Path(bf)).is_file():
        try:
            if (oc := parse_bounty_file(bfp).oracle_cmd):
                return oc
        except BountyError:
            pass_noop = bf
    try:
        m = load_manifest(resolved_repo)
        return m.spike_smoke_cmd if str(row.get("mode") or "") == "explore" else m.merge_gate_cmd
    except BountyError:
        return "./.harness/merge_gate.sh"


def _normalize_concrete_backend(raw: Any) -> str:
    return val if (val := str(raw or "headless_cli").strip()) in CONCRETE_EXECUTION_BACKENDS else "headless_cli"


def _build_gate_fix_prompt(*, worktree_path: pathlib.Path, stage: str, exit_code: Any, reason: str, diagnostics: str, verify_cmd: str, boundary_files: Sequence[str] = ()) -> str:
    wt, cs, code_s = str(worktree_path), str(stage or "gate").strip() or "gate", str(exit_code) if exit_code is not None else "1"
    cr = str(reason or "Gate check failed").replace("\n", " ").strip()[:240]
    if cs == "worktree_boundary_violation":
        fh = f" ({', '.join(boundary_files[:4])})" if boundary_files else ""
        return f"Outer gate failed on `worktree_boundary_violation` (exit {code_s}) in `{wt}`:\nReason: Edits landed in the main checkout{fh} while the isolated worktree stayed clean.\n\nMove/re-apply those edits strictly inside `{wt}` (leave protected paths untouched), run `{verify_cmd}` in `{wt}` until it exits 0, then stop so I can run Verify Gate."
    if cs == "empty_diff":
        return f"Outer gate failed on `empty_diff` (exit {code_s}) in `{wt}`:\nReason: {cr} (if Antigravity paused for non-workspace write approval, approve access to `{wt}`).\n\nApply the required changes strictly inside `{wt}` (do not touch protected paths or the main checkout), run `{verify_cmd}` in `{wt}` until it exits 0, then stop so I can run Verify Gate."
    dlines = [ln.rstrip() for ln in str(diagnostics or "").splitlines() if ln.strip()][-20:] or [cr]
    dblk = "\n".join(dlines)[-520:].lstrip()
    return f"Outer gate failed on `{cs}` (exit {code_s}) in `{wt}`:\nReason: {cr}\n\nDiagnostics:\n```\n{dblk}\n```\n\nFix this root cause strictly inside `{wt}` (do not touch protected paths or the main checkout), run `{verify_cmd}` in `{wt}` until it exits 0, then stop so I can run Verify Gate."


def _build_handoff_strings(*, bounty_id: str, mode: str, wt_path: pathlib.Path, session_id: Optional[str], stage: str, reason: str, verify_cmd: str) -> Tuple[str, str]:
    qwt = shlex.quote(str(wt_path))
    cli = f"cd {qwt} && agy --resume {shlex.quote(session_id)}" if session_id else f"cd {qwt} && agy --continue"
    sr = (reason or "see diagnostics in .gate_artifacts/HANDOFF.md").replace("\n", " ").strip()[:220]
    return cli, f"Read .gate_artifacts/HANDOFF.md in this worktree to resume bounty {bounty_id} ({mode}). Keep all Hard Invariants and read-only protected paths intact, inspect existing worktree changes, fix the {stage or 'gate'} failure ({sr}), and run {verify_cmd} until it exits 0."


def _write_worktree_handoff(*, resolved_repo: pathlib.Path, worktree_path: pathlib.Path, row: Dict[str, Any], effective_protected: Sequence[str] = (), last_report: Optional[Dict[str, Any]] = None, diagnostics_text: str = "", gemini_dir: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    bid, title, mode, status = str(row.get("id") or ""), str(row.get("title") or row.get("id") or ""), str(row.get("mode") or "deliver"), str(row.get("status") or "GATE_BLOCKED")
    eff_be, strikes, max_s = _normalize_concrete_backend(row.get("execution_backend")), int(row.get("strikes") or 0), int(row.get("max_strikes") or 2)
    branch, base_c, obj = str(row.get("branch_name") or ""), str(row.get("base_commit") or ""), str(row.get("objective") or "").strip()
    invs = []
    if row.get("hard_invariants_json"):
        try:
            invs = [str(x) for x in json.loads(row["hard_invariants_json"]) if str(x).strip()]
        except (json.JSONDecodeError, ValueError, TypeError):
            invs = []
    rep = last_report
    if rep is None and row.get("last_gate_report_json"):
        try:
            rep = json.loads(row["last_gate_report_json"]) if isinstance(json.loads(row["last_gate_report_json"]), dict) else None
        except (json.JSONDecodeError, ValueError):
            rep = None
    stage, ec, reason = str((rep or {}).get("stage") or row.get("stop_reason") or "gate"), (rep or {}).get("exitCode"), str((rep or {}).get("reason") or row.get("summary_line") or "Gate blocked").strip()
    diag = diagnostics_text.strip() or str((rep or {}).get("diagnostics") or "").strip()
    if not diag and (df := worktree_path / ".gate_artifacts" / "gate_diagnostics.txt").is_file():
        try:
            diag = df.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            diag = ""
    diag_tail = "\n".join(diag.splitlines()[-60:]) if diag else "(no diagnostics captured)"
    vcmd = _resolve_verify_cmd_for_row(resolved_repo, row)
    rec_sid = str(row.get("session_id") or "").strip() or None
    sid = rec_sid if (eff_be == "desktop_native" and rec_sid) else (_discover_antigravity_session_id(worktree_path, gemini_dir=gemini_dir) or rec_sid)
    cli_raw, hp = _build_handoff_strings(bounty_id=bid, mode=mode, wt_path=worktree_path, session_id=sid, stage=stage, reason=reason, verify_cmd=vcmd)
    cli_cmd = None if eff_be == "desktop_native" else cli_raw
    dt_title = f"[{bid}] {title}"[:100] if eff_be == "desktop_native" else None
    dt_url = f"conversation://{sid}" if (eff_be == "desktop_native" and sid) else None
    gfp = _build_gate_fix_prompt(worktree_path=worktree_path, stage=stage, exit_code=ec, reason=reason, diagnostics=diag_tail, verify_cmd=vcmd)

    st_lines, ch_files, dstat = [], [], ""
    if worktree_path.is_dir():
        if (sp := _run_git(worktree_path, ["status", "--short"])).returncode == 0:
            for ln in sp.stdout.splitlines():
                rel = ln[3:].strip().replace("\\", "/") if len(ln) > 3 else ""
                if rel and not rel.startswith(".gate_artifacts") and rel not in (".agents/hooks.json", "web/node_modules"):
                    st_lines.append(ln)
                    ch_files.append(rel)
        if base_c and (dsp := _run_git(worktree_path, ["diff", "--stat", base_c])).returncode == 0:
            dstat = dsp.stdout.strip()
        ch_files.extend(u for u in list_untracked_worktree_files(worktree_path) if u not in ch_files)

    now_iso = utc_now_iso()
    prot_list = list(effective_protected or _resolve_effective_protected_paths(resolved_repo, str(row.get("bounty_file") or "").strip()))
    md = [
        f"# Bounty Takeover Handoff: `{bid}`", "", "## 1. Execution Metadata",
        f"- **Bounty ID**: `{bid}`", f"- **Mode**: `{mode}`", f"- **Execution Backend**: `{eff_be}`", f"- **Status**: `{status}`",
        f"- **Strikes**: `{strikes}/{max_s}`", f"- **Branch**: `{branch or '(unknown)'}`", f"- **Base Commit**: `{base_c or '(unknown)'}`", f"- **Updated At**: `{now_iso}`",
        *([f"- **{'Desktop Conversation ID' if eff_be == 'desktop_native' else 'CLI Session ID'}**: `{sid}`"] if sid else []),
        *([f"- **Desktop Conversation**: `{dt_url}`"] if dt_url else []),
        "", "## 2. Objective", obj or "(no objective recorded)", "", "## 3. Hard Invariants & Protected Paths (Read-Only)",
        *([f"- {i}" for i in invs] or ["- Keep all existing tests and contracts passing."]), "", "**Protected paths (do NOT modify):**",
        *([f"- `{p}`" for p in prot_list] or ["- (none configured)"]), "", "## 4. Worktree State", "```text", "\n".join(st_lines) if st_lines else "(clean tracked tree)", "```",
        *(["", "```text", dstat, "```"] if dstat else []),
        "", "## 5. Latest Failure Diagnostics", f"- **Failed Stage**: `{stage}`", f"- **Exit Code**: `{ec if ec is not None else 'n/a'}`", f"- **Reason**: {reason}", "", "```text", diag_tail, "```",
        "", "## 6. Verification & Recovery Steps", "1. Inspect the worktree changes and fix the failure without modifying any read-only protected paths.",
        "2. Run the exact verification command until it exits `0`:", "```bash", vcmd, "```",
        f"3. Click **Verify Gate** in Backread Tasks (or run `./scripts/backread verify --id {bid}`) to promote this worktree to `READY_TO_MERGE`.", "",
        "### Reply in Existing Antigravity Desktop Conversation (Preserves KV Cache)" if eff_be == "desktop_native" else "### Continue Headless CLI Session in Terminal",
        "```text", (gfp if eff_be == "desktop_native" else cli_cmd) or "", "```", "",
    ]
    hpath = worktree_path / ".gate_artifacts" / "HANDOFF.md"
    wrote = False
    if worktree_path.is_dir():
        try:
            _safe_write_worktree_artifact(worktree_path, "HANDOFF.md", "\n".join(md))
            wrote = hpath.is_file() and not hpath.is_symlink()
        except (OSError, BountyError):
            wrote = False
    return {"available": wrote, "executionBackend": eff_be, "handoffPath": str(hpath) if wrote else None, "handoffUpdatedAt": now_iso if wrote else None, "sessionId": sid, "cliResumeCommand": cli_cmd, "handoffPrompt": hp, "gateFixPrompt": gfp, "desktopConversationTitle": dt_title, "desktopConversationUrl": dt_url, "verifyCommand": vcmd, "changedFiles": ch_files}


def _build_handoff_info(*, resolved_repo: pathlib.Path, row: Dict[str, Any], last_report: Optional[Dict[str, Any]], diff_summary: Dict[str, Any], gemini_dir: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    bid, title, status = str(row.get("id") or ""), str(row.get("title") or row.get("id") or ""), str(row.get("status") or "")
    eff_be, vcmd = _normalize_concrete_backend(row.get("execution_backend")), _resolve_verify_cmd_for_row(resolved_repo, row)
    wt_p = pathlib.Path(s) if (s := str(row.get("worktree_path") or "").strip()) else None
    ch_files = [str(f["path"]) for f in (diff_summary.get("files") or []) if f.get("path")]
    rec_sid = str(row.get("session_id") or "").strip() or None
    dt_title = f"[{bid}] {title}"[:100] if eff_be == "desktop_native" else None
    if not (wt_p is not None and wt_p.is_dir() and status not in ("MERGED", "PURGED", "REVERTED")):
        return {"available": False, "executionBackend": eff_be, "handoffPath": None, "handoffUpdatedAt": None, "sessionId": rec_sid, "cliResumeCommand": None, "handoffPrompt": None, "gateFixPrompt": None, "desktopConversationTitle": dt_title, "desktopConversationUrl": f"conversation://{rec_sid}" if (eff_be == "desktop_native" and rec_sid) else None, "verifyCommand": vcmd, "changedFiles": ch_files}

    hf = wt_p / ".gate_artifacts" / "HANDOFF.md"
    h_upd = None
    if hf.is_file():
        try:
            h_upd = datetime.fromtimestamp(hf.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        except OSError:
            h_upd = None
    sid = rec_sid or _discover_antigravity_session_id(wt_p, gemini_dir=gemini_dir)
    stage, ec, reason, diag = str((last_report or {}).get("stage") or row.get("stop_reason") or "gate"), (last_report or {}).get("exitCode"), str((last_report or {}).get("reason") or row.get("summary_line") or ""), str((last_report or {}).get("diagnostics") or "")
    if not diag and (df := wt_p / ".gate_artifacts" / "gate_diagnostics.txt").is_file():
        try:
            diag = df.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            diag = ""
    cli_raw, hp = _build_handoff_strings(bounty_id=bid, mode=str(row.get("mode") or "deliver"), wt_path=wt_p, session_id=sid, stage=stage, reason=reason, verify_cmd=vcmd)
    has_fail = status == "GATE_BLOCKED" or (isinstance(last_report, dict) and not last_report.get("passed"))
    gfp = _build_gate_fix_prompt(worktree_path=wt_p, stage=stage, exit_code=ec, reason=reason, diagnostics=diag, verify_cmd=vcmd) if (has_fail or (eff_be == "desktop_native" and status == "RUNNING")) else None
    return {"available": True, "executionBackend": eff_be, "handoffPath": str(hf) if hf.is_file() else None, "handoffUpdatedAt": h_upd, "sessionId": sid, "cliResumeCommand": None if eff_be == "desktop_native" else cli_raw, "handoffPrompt": hp, "gateFixPrompt": gfp, "desktopConversationTitle": dt_title, "desktopConversationUrl": f"conversation://{sid}" if (eff_be == "desktop_native" and sid) else None, "verifyCommand": vcmd, "changedFiles": ch_files}


def _format_repo_entries(repos: Sequence[pathlib.Path]) -> List[Dict[str, str]]:
    out, seen = [], set()
    is_mac = os.name == "posix" and os.uname().sysname.lower() == "darwin"
    for rp in repos:
        k = str(rp).casefold() if is_mac else str(rp)
        if k not in seen:
            seen.add(k)
            out.append({"repoPath": str(rp), "repoName": rp.name or "local-repo"})
    return out


def _reconcile_repo_if_active(ledger: BountyLedger, home_dir: pathlib.Path, resolved_repo: pathlib.Path, repo_hash: str) -> None:
    if not ledger.has_active_bounties(repo_hash):
        return
    with repo_transition_lock(home_dir, repo_hash):
        for stale in ledger.reconcile_stale_running(repo_hash, active_ids=_active_ids_for_repo(repo_hash), is_pid_alive_fn=pid_is_alive):
            if (wt_s := str(stale.get("worktree_path") or "").strip()) and (wt_p := pathlib.Path(wt_s)).exists():
                unlock_worktree_all(wt_p)
                _write_worktree_handoff(resolved_repo=resolved_repo, worktree_path=wt_p, row=ledger.get_bounty(repo_hash, str(stale["id"])) or stale)


def list_bounties_payload(repo_root: pathlib.Path, *, agent_lens_home: Optional[pathlib.Path] = None, allowed_repos: Optional[Sequence[pathlib.Path]] = None) -> Dict[str, Any]:
    resolved_repo = cached_resolve_repo_root(repo_root)
    repo_hash, home_dir = compute_repo_hash(resolved_repo), resolve_agent_lens_home(agent_lens_home)
    ledger = BountyLedger(home_dir)
    ck, db_ver = (os.path.realpath(str(ledger.db_path)), repo_hash), ledger.db_version_token()
    repo_entries = _format_repo_entries([resolved_repo, *allowed_repos] if allowed_repos else [resolved_repo])
    with _PERF_CACHE_LOCK:
        if (ce := _BOUNTIES_LIST_CACHE.get(ck)) is not None and ce[0] == db_ver:
            cp = copy.deepcopy(ce[1])
            cp["repos"] = repo_entries
            return cp
    _reconcile_repo_if_active(ledger, home_dir, resolved_repo, repo_hash)
    rows = ledger.list_bounties(repo_hash)
    payload = {"ok": True, "repoPath": str(resolved_repo), "scope": "repo", "repos": repo_entries, "mockState": None, "metrics": ledger.compute_metrics(repo_hash, rows=rows), "bounties": [ledger.to_public_card(r) for r in rows]}
    if not any(str(r.get("status") or "") in ("PENDING", "RUNNING") for r in rows):
        with _PERF_CACHE_LOCK:
            if len(_BOUNTIES_LIST_CACHE) >= _MAX_PERF_CACHE_ENTRIES:
                _BOUNTIES_LIST_CACHE.clear()
            _BOUNTIES_LIST_CACHE[ck] = (ledger.db_version_token(), copy.deepcopy(payload))
    return payload


def list_multi_repo_bounties_payload(repos: Sequence[pathlib.Path], *, default_repo: Optional[pathlib.Path] = None, agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    home_dir = resolve_agent_lens_home(agent_lens_home)
    ledger = BountyLedger(home_dir)
    resolved_repos, repo_hashes, seen = [], [], set()
    for raw_r in repos:
        try:
            rr = cached_resolve_repo_root(raw_r)
        except BountyError:
            continue
        if (rh := compute_repo_hash(rr)) not in seen:
            seen.add(rh)
            resolved_repos.append(rr)
            repo_hashes.append(rh)
    for rr, rh in zip(resolved_repos, repo_hashes):
        _reconcile_repo_if_active(ledger, home_dir, rr, rh)
    rows = ledger.list_bounties_multi(repo_hashes)
    eff_default = ""
    if default_repo is not None:
        try:
            eff_default = str(cached_resolve_repo_root(default_repo))
        except BountyError:
            eff_default = str(default_repo)
    elif resolved_repos:
        eff_default = str(resolved_repos[0])
    return {"ok": True, "repoPath": eff_default, "scope": "all", "repos": _format_repo_entries(resolved_repos), "mockState": None, "metrics": ledger.compute_metrics("", rows=rows), "bounties": [ledger.to_public_card(r) for r in rows]}

def _validate_timeout_opt(val: Optional[int], name: str) -> Optional[int]:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val < 1 or val > MAX_ALLOWED_TIMEOUT_SEC:
        raise BountyParseError(f"{name} must be an integer between 1 and {MAX_ALLOWED_TIMEOUT_SEC}.")
    return val


def _assert_desktop_available(backend: str) -> None:
    if backend == "desktop_native":
        ok, detail, _ = is_desktop_native_available()
        if not ok:
            raise BountyError("desktop_native_unavailable", f"Desktop Native execution is unavailable: {detail}", status_code=503)


def _fenced_or_stopped_result(ledger: BountyLedger, repo_hash: str, bounty_id: str, active_run: Optional[_ActiveBountyRun]) -> Dict[str, Any]:
    row = ledger.get_bounty(repo_hash, bounty_id)
    st = str(row.get("status") or "") if row else ""
    if st == "PAUSED":
        return _paused_result(ledger, repo_hash, bounty_id, trip=active_run.tripped_verdict if active_run else None)
    if st == "PURGED":
        return _purged_result(ledger, repo_hash, bounty_id)
    return {"ok": False, "bounty": ledger.to_public_card(row) if row else None, "metrics": ledger.compute_metrics(repo_hash), "error": "lease_fenced", "reason": f"Worker lease for bounty '{bounty_id}' was fenced by a newer epoch."}


def _spawn_bounty_worker(
    *, ledger: BountyLedger, repo_root: pathlib.Path, repo_hash: str, home_dir: pathlib.Path,
    bounty_id: str, active_run: _ActiveBountyRun, thread_name: str, extra_paths: Sequence[str],
    run_fn: Callable[[], Dict[str, Any]],
) -> None:
    def _bg() -> None:
        try:
            run_fn()
        except Exception as exc:
            if _is_bounty_cancelled(ledger, repo_hash, bounty_id, active_run):
                return
            err_ts = utc_now_iso()
            safe = sanitize_summary_line(f"Runner error: {exc}", max_len=160, extra_paths=extra_paths) or "Runner execution error"
            with repo_transition_lock(home_dir, repo_hash):
                ledger.update_bounty_if_status(
                    repo_hash, bounty_id, expected_statuses=("PENDING", "RUNNING"),
                    status="GATE_BLOCKED", owner_pid=None, active_pgid=None, phase="",
                    stop_reason="runner_error", summary_line=safe, ready_at=err_ts, updated_at=err_ts,
                )
        finally:
            _finish_active_run(repo_hash, bounty_id, active_run)

    threading.Thread(target=_bg, name=thread_name, daemon=True).start()


def _ensure_safe_steering_dir(home_dir: pathlib.Path, repo_hash: str) -> pathlib.Path:
    if home_dir.is_symlink():
        raise BountyError("unsafe_steering_dir", "AGENT_LENS_HOME must not be a symlink.", status_code=400)
    steering_root = home_dir / "steering"
    if steering_root.is_symlink():
        raise BountyError("unsafe_steering_dir", "Steering directory must not be a symlink.", status_code=400)
    steering_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if steering_root.is_symlink():
        raise BountyError("unsafe_steering_dir", "Steering directory must not be a symlink.", status_code=400)
    repo_dir = steering_root / repo_hash
    if repo_dir.is_symlink():
        raise BountyError("unsafe_steering_dir", "Steering repo directory must not be a symlink.", status_code=400)
    repo_dir.mkdir(mode=0o700, exist_ok=True)
    if repo_dir.is_symlink():
        raise BountyError("unsafe_steering_dir", "Steering repo directory must not be a symlink.", status_code=400)
    return repo_dir


def _write_trusted_steering_file(
    home_dir: pathlib.Path,
    repo_hash: str,
    bounty_id: str,
    strike: int,
    text: str,
) -> pathlib.Path:
    """Create a read-only engine-owned steering file outside the runner-writable worktree."""
    repo_dir = _ensure_safe_steering_dir(home_dir, repo_hash)
    target = repo_dir / f"{bounty_id}.s{int(strike)}.{secrets.token_hex(8)}.md"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(target), flags, 0o400)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    return target


_GIT_SHA_40_RE = re.compile(r"^[0-9a-f]{40}$")
_STRICT_PREEXEC_ERR_RE = re.compile(
    r"(?im)(?:^\s*usage:\s+\S|"
    r"^\s*(?:cat|head|tail|env|sh|bash|zsh|exec|[^:\s]+/[^:\s]+):\s*[^\n]*:\s*"
    r"(?:operation not permitted|permission denied|no such file or directory|cannot open|argument list too long|exec format error)|"
    r"^\s*(?:error:\s*|(?:codex|claude|gemini|opencode|pi|bounty_runner|sh|bash|zsh):\s*(?:error:\s*)?)"
    r"(?:unrecognized (?:option|flag|arguments?)|unknown (?:option|flag|arguments?)|"
    r"invalid (?:option|flag|arguments?)|unexpected (?:option|flag|arguments?)|"
    r"missing (?:required )?(?:arguments?|options?|value)|"
    r"(?:option|flag)\s+['\"]?-[^\s'\"]+['\"]?\s+requires?\s+(?:an?\s+)?(?:argument|value)|"
    r"the following required arguments? were not provided)(?::|\b)|"
    r"^\s*(?:unrecognized (?:option|flag|arguments?)|unknown (?:option|flag|arguments?)|"
    r"invalid (?:option|flag|arguments?)|unexpected (?:option|flag|arguments?)|"
    r"missing (?:required )?(?:arguments?|options?|value))(?::|\s+['\"]?-)|"
    r"^\s*(?:(?:option|flag)\s+['\"]?-[^\s'\"]+['\"]?\s+requires?\s+(?:an?\s+)?(?:argument|value)|"
    r"the following required arguments? were not provided)(?::|\s|$)|"
    r"(?:^|\b)(?:cannot execute(?:\s+binary)?(?::|\b)|argument list too long|"
    r"exec:\s*[^\n:]+:\s*(?:not found|cannot execute|permission denied|operation not permitted|argument list too long)|"
    r"unsupported agent_lens_cli|no headless coding cli\b[^\n]*\bfound|"
    r"bounty_(?:steering_)?file is missing[^\n]*unreadable)|"
    r"\[bounty_runner\]\s*(?:error:\s*)?(?:bounty_(?:steering_)?file\b|unsupported\s+agent_lens_cli\b|no\s+headless\s+coding\s+cli\b|exec:))"
)
_CLI_USAGE_OR_LAUNCH_ERR_RE = re.compile(
    r"(?im)(?:^\s*usage:\s+\S|"
    r"^\s*(?:cat|head|tail|env|sh|bash|zsh|exec|[^:\s]+/[^:\s]+):\s*[^\n]*:\s*"
    r"(?:operation not permitted|permission denied|no such file or directory|cannot open|argument list too long|exec format error)|"
    r"(?:^|\b)(?:unrecognized (?:option|arguments?)|unknown (?:option|flag)|invalid option|"
    r"missing (?:required )?(?:argument|option)|command not found|not recognized as|"
    r"permission denied|operation not permitted|no such file or directory|"
    r"cannot execute(?:\s+binary)?(?::|\b)|argument list too long|"
    r"exec:\s*[^\n:]+:\s*(?:not found|cannot execute|permission denied|operation not permitted|argument list too long)|"
    r"unsupported agent_lens_cli|no headless coding cli\b[^\n]*\bfound|"
    r"bounty_(?:steering_)?file is missing[^\n]*unreadable)|"
    r"\[bounty_runner\]\s*(?:error:\s*)?(?:bounty_(?:steering_)?file\b|unsupported\s+agent_lens_cli\b|no\s+headless\s+coding\s+cli\b|exec:))"
)


def _ensure_safe_scratch_dir(home_dir: pathlib.Path, repo_hash: str, leaf_name: str) -> pathlib.Path:
    """Create and validate `<home_dir>/tmp/run-scratch/<repo_hash>/<leaf>` without traversing any symlink."""
    base_real = home_dir.resolve()
    cur = base_real
    uid = os.getuid() if hasattr(os, "getuid") else None
    for part in ("tmp", "run-scratch", repo_hash, leaf_name):
        if not part or part in (".", "..") or "/" in part or "\\" in part or "\x00" in part:
            raise BountyError("sandbox_symlink_escape", f"Invalid scratch path component: {part!r}", status_code=400)
        cur = cur / part
        try:
            st = os.lstat(str(cur))
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise BountyError("sandbox_symlink_escape", f"Refusing symlinked or non-directory scratch path: {cur}", status_code=400)
            if uid is not None and st.st_uid != uid:
                raise BountyError("sandbox_symlink_escape", f"Refusing foreign-owned scratch path: {cur}", status_code=400)
        except FileNotFoundError:
            cur.mkdir(mode=0o700)
            st2 = os.lstat(str(cur))
            if stat.S_ISLNK(st2.st_mode) or not stat.S_ISDIR(st2.st_mode):
                raise BountyError("sandbox_symlink_escape", f"Refusing symlinked scratch path after create: {cur}", status_code=400)
    resolved = cur.resolve()
    tmp_root = (base_real / "tmp").resolve()
    try:
        resolved.relative_to(tmp_root)
    except ValueError as exc:
        raise BountyError("sandbox_symlink_escape", f"Scratch dir escaped {tmp_root}: {resolved}", status_code=400) from exc
    return resolved


def _read_verified_handoff_ack(ack_path: Optional[pathlib.Path], expected_token: str) -> bool:
    """Safely verify and clean up engine-owned handoff launch ack without following symlinks or blocking on FIFOs."""
    if ack_path is None or not expected_token:
        return False
    verified = False
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(str(ack_path), flags)
        try:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size <= 256:
                raw = os.read(fd, 256).decode("utf-8", errors="replace").strip()
                verified = raw == expected_token
        finally:
            os.close(fd)
    except OSError:
        verified = False
    try:
        if not ack_path.is_symlink():
            ack_path.unlink(missing_ok=True)
    except OSError as exc:
        _LOGGER.debug("Failed to unlink handoff ack %s: %s", ack_path, exc)
    return verified


def _ensure_safe_worktree_artifacts_dir(worktree_path: pathlib.Path, *, create_logs: bool = False) -> pathlib.Path:
    return ensure_safe_worktree_artifacts_dir(worktree_path, create_logs=create_logs)


def _safe_write_worktree_artifact(worktree_path: pathlib.Path, filename: str, text: str) -> pathlib.Path:
    return safe_write_worktree_artifact(worktree_path, filename, text)


def _try_safe_write_worktree_artifact(worktree_path: pathlib.Path, filename: str, text: str, *, skip: bool = False) -> None:
    """Write a worktree artifact safely; if symlink escape was already detected, never touch the compromised tree."""
    if skip:
        return
    try:
        _safe_write_worktree_artifact(worktree_path, filename, text)
    except (BountyError, OSError) as exc:
        _LOGGER.debug("Refused unsafe artifact write for .gate_artifacts/%s: %s", filename, exc)


def run_bounty_file(
    repo_root: pathlib.Path, bounty_file: pathlib.Path, *,
    agent_lens_home: Optional[pathlib.Path] = None, runner_cmd: Optional[str] = None,
    proc_runner: Optional[ProcessGroupRunner] = None, runner_timeout_sec: Optional[float] = None,
    idle_timeout_sec: Optional[float] = None, max_timeout_sec: Optional[float] = None,
    gate_timeout_sec: Optional[float] = None, execution_backend: Optional[str] = None,
    isolation_mode: Optional[str] = None, sandbox_runner_profile: str = "strict",
    desktop_poll_interval_sec: float = 1.0, desktop_startup_grace_sec: Optional[float] = None,
    desktop_settle_delay_sec: float = 0.3, gemini_dir: Optional[pathlib.Path] = None,
    _pre_registered: bool = False, _active_run: Optional[_ActiveBountyRun] = None,
    _resume_worktree: Optional[Mapping[str, str]] = None, _start_strike: int = 0,
    _resume_max_strikes: Optional[int] = None, _resume_context: Optional[str] = None,
    _human_steering_context: Optional[str] = None,
    _spec_override: Optional[BountySpec] = None, _risk_ack: Optional[Dict[str, Any]] = None,
    _consume_checkpoint_id: Optional[int] = None, _consume_steering_note: str = "",
    _close_attention_on_launch: bool = False, _close_attention_ids: Optional[Sequence[str]] = None,
    _close_attention_status: str = "retried", _close_attention_disposition: str = "resume",
) -> Dict[str, Any]:
    resolved_repo = resolve_repo_root(repo_root)
    repo_hash, home_dir = compute_repo_hash(resolved_repo), resolve_agent_lens_home(agent_lens_home)
    ledger = BountyLedger(home_dir)
    spec = _spec_override if _spec_override is not None else parse_bounty_file(bounty_file)
    if _resume_max_strikes is not None and _resume_max_strikes != spec.max_strikes:
        spec = dataclasses.replace(spec, max_strikes=int(_resume_max_strikes))
    resolved_bounty_file = str(pathlib.Path(bounty_file).expanduser().resolve())
    manifest = load_manifest(resolved_repo)

    eff_iso = str(isolation_mode or spec.isolation_mode or "best_effort").strip()
    if eff_iso not in VALID_ISOLATION_MODES:
        eff_iso = "best_effort"
    if os.environ.get("AGENT_LENS_OS_SANDBOX", "").strip().lower() == "off" and isolation_mode is None:
        eff_iso = "off"

    resolved_backend = resolve_execution_backend(execution_backend if execution_backend is not None else spec.execution_backend, runner_cmd_arg=runner_cmd, proc_runner_arg=proc_runner, agent_lens_home=home_dir)
    if eff_iso == "os_enforced" and resolved_backend == "desktop_native":
        raise BountyError("os_sandbox_requires_headless_cli", "OS-enforced sandbox isolation requires the headless_cli backend (Desktop Native runs in an external IDE daemon).", status_code=409)
    _assert_desktop_available(resolved_backend)

    effective_protected = merge_protected_paths(manifest.protected_paths, spec.protected_paths)
    gate_stage_name, gate_cmd = ("oracle", spec.oracle_cmd) if spec.oracle_cmd else (("spike_smoke", manifest.spike_smoke_cmd) if spec.mode == "explore" else ("merge_gate", manifest.merge_gate_cmd))
    eff_runner_cmd = runner_cmd.strip() if isinstance(runner_cmd, str) and runner_cmd.strip() else os.environ.get("AGENT_LENS_RUNNER_CMD", "").strip()

    def _pick_t(explicit: Optional[float], spec_v: Optional[int], env_k: str, default: float) -> float:
        if explicit is not None:
            return float(explicit)
        if spec_v is not None:
            return float(spec_v)
        return float(v) if (v := os.environ.get(env_k, "").strip()) else float(default)

    eff_idle = _pick_t(idle_timeout_sec, spec.idle_timeout_sec, "AGENT_LENS_RUNNER_IDLE_TIMEOUT", DEFAULT_IDLE_TIMEOUT_SEC)
    eff_max = _pick_t(max_timeout_sec, spec.max_timeout_sec, "AGENT_LENS_RUNNER_MAX_TIMEOUT", DEFAULT_MAX_TIMEOUT_SEC)
    if runner_timeout_sec is not None or os.environ.get("AGENT_LENS_RUNNER_TIMEOUT", "").strip():
        cap = float(runner_timeout_sec) if runner_timeout_sec is not None else float(os.environ["AGENT_LENS_RUNNER_TIMEOUT"].strip())
        eff_max, eff_idle = cap, min(eff_idle, cap)
    eff_idle, eff_max = max(0.05, min(eff_idle, eff_max)), max(0.05, eff_max)
    eff_gate_timeout = float(gate_timeout_sec) if gate_timeout_sec is not None else float(os.environ.get("AGENT_LENS_GATE_TIMEOUT", str(DEFAULT_GATE_TIMEOUT_SEC)))
    run_started_iso, idle_t_int, max_t_int = utc_now_iso(), max(1, int(round(eff_idle))), max(1, int(round(eff_max)))

    if not _pre_registered:
        with repo_transition_lock(home_dir, repo_hash):
            ledger.reconcile_stale_running(repo_hash, active_ids=_active_ids_for_repo(repo_hash), is_pid_alive_fn=pid_is_alive)
            if (ex := ledger.find_bounty_case_insensitive(repo_hash, spec.id)) is not None:
                raise BountyConflictError(spec.id, str(ex["status"]), existing_id=str(ex["id"]))
            if (m := ledger.compute_metrics(repo_hash))["entryLocked"]:
                raise RevertRateLockedError(float(m["revertRate"]))
            ledger.create_bounty(
                repo_hash=repo_hash, repo_path=str(resolved_repo), bounty_id=spec.id, bounty_file=resolved_bounty_file,
                title=spec.title, mode=spec.mode, status="RUNNING", max_strikes=spec.max_strikes, objective=spec.objective,
                hard_invariants=spec.hard_invariants, strikes=0, summary_line=f"Running attempt 1/{spec.max_strikes}",
                owner_pid=os.getpid(), idle_timeout_sec=idle_t_int, max_timeout_sec=max_t_int, phase="worktree_prep",
                run_started_at=run_started_iso, heartbeat_at=run_started_iso, heartbeat_source="spawn", execution_backend=resolved_backend,
                matter_code=spec.matter_code,
            )
            active_run = _active_run if _active_run is not None else _register_active_run(repo_hash, spec.id)
    else:
        active_run = _active_run if _active_run is not None else _register_active_run(repo_hash, spec.id)

    wt_info: Optional[WorktreeInfo] = None
    lease_handle: Optional[LeaseHandle] = None
    try:
        lease_handle = claim_lease(ledger, repo_hash, spec.id, allowed_statuses=("PENDING", "RUNNING", "GATE_BLOCKED", "READY_TO_MERGE", "AWAITING_TRIAGE"), target_status="RUNNING", phase="worktree_prep", is_pid_alive_fn=pid_is_alive)
        active_run.lease_handle = lease_handle
    except (LeaseContentionError, InvalidStateError):
        _finish_active_run(repo_hash, spec.id, active_run)
        raise

    def _fenced(**fields: Any) -> Dict[str, Any]:
        assert lease_handle is not None
        return fenced_update_bounty(ledger, repo_hash, spec.id, lease_token=lease_handle.lease_token, lease_epoch=lease_handle.lease_epoch, **fields)

    def _renew(phase: Optional[str] = None) -> None:
        if lease_handle is not None and not lease_handle.closed:
            renew_lease(ledger, lease_handle, phase=phase)

    def _on_pgid_change(pgid: Optional[int]) -> None:
        try:
            _fenced(active_pgid=pgid)
        except LeaseFencedError:
            active_run.cancel_event.set()

    def _run_step(cmd: str, cwd: pathlib.Path, env: Mapping[str, str], timeout_sec: float, **kw: Any) -> CommandResult:
        if proc_runner is not None:
            return proc_runner.run_shell(cmd, cwd=cwd, env=env, timeout_sec=timeout_sec)
        sp = kw.pop("sandbox_policy", None)
        return _run_cancellable_shell(
            cmd, cwd=cwd, env=env, timeout_sec=timeout_sec, active_run=active_run, on_pgid_change=_on_pgid_change,
            is_cancelled_fn=lambda: _is_bounty_cancelled(ledger, repo_hash, spec.id, active_run),
            sandbox_policy=sp, sandbox_profile_dir=(home_dir / "tmp" / "sbpl") if sp is not None else None, **kw,
        )

    def _safe_paths() -> Tuple[str, ...]:
        return (str(home_dir), str(resolved_repo), *([str(wt_info.worktree_path)] if wt_info else []))

    def _check_abort() -> Optional[Dict[str, Any]]:
        if _is_bounty_paused(ledger, repo_hash, spec.id, active_run):
            return _paused_result(ledger, repo_hash, spec.id, trip=active_run.tripped_verdict)
        if _is_bounty_cancelled(ledger, repo_hash, spec.id, active_run):
            return _purged_result(ledger, repo_hash, spec.id)
        return None

    start_strike = current_strike = max(0, int(_start_strike))
    trusted_steering_file: Optional[pathlib.Path] = None
    handoff_committed = False

    def _commit_resume_handoff() -> None:
        nonlocal handoff_committed
        if handoff_committed:
            return
        handoff_committed = True
        if _consume_checkpoint_id is not None:
            mark_checkpoint_resumed(
                ledger,
                repo_hash,
                spec.id,
                checkpoint_id=int(_consume_checkpoint_id),
                steering_note=_consume_steering_note,
            )
        if _close_attention_on_launch:
            close_attention_items_for_bounty(
                ledger,
                repo_hash,
                spec.id,
                status=_close_attention_status,
                disposition=_close_attention_disposition,
                attention_ids=_close_attention_ids,
            )

    try:
        if (ab := _check_abort()) is not None:
            return ab
        with repo_transition_lock(home_dir, repo_hash):
            if (ab := _check_abort()) is not None:
                return ab
            _renew("worktree_prep")
            wt_info = (
                attach_existing_worktree(repo_root=resolved_repo, worktree_path=pathlib.Path(str(_resume_worktree["worktree_path"])), branch_name=str(_resume_worktree.get("branch_name") or ""), base_commit=str(_resume_worktree.get("base_commit") or ""), mode=spec.mode, protected_paths=effective_protected)
                if _resume_worktree is not None else
                prepare_worktree(repo_root=resolved_repo, agent_lens_home=home_dir, repo_hash=repo_hash, bounty_id=spec.id, mode=spec.mode, protected_paths=effective_protected)
            )
            if _is_bounty_paused(ledger, repo_hash, spec.id, active_run):
                return _paused_result(ledger, repo_hash, spec.id, trip=active_run.tripped_verdict)
            if _is_bounty_cancelled(ledger, repo_hash, spec.id, active_run):
                if _resume_worktree is None and (rc := ledger.get_bounty(repo_hash, spec.id)) and str(rc.get("status") or "") == "PURGED":
                    purge_worktree(repo_root=resolved_repo, worktree_path=wt_info.worktree_path, branch_name=wt_info.branch_name, protected_paths=effective_protected)
                return _purged_result(ledger, repo_hash, spec.id)
            verb = "Resuming" if _resume_worktree is not None else "Running"
            _fenced(
                bounty_file=resolved_bounty_file, branch_name=wt_info.branch_name, worktree_path=str(wt_info.worktree_path),
                base_commit=wt_info.base_commit, status="RUNNING", strikes=start_strike, max_strikes=spec.max_strikes,
                owner_pid=os.getpid(), phase="runner", run_started_at=run_started_iso, heartbeat_at=utc_now_iso(),
                heartbeat_source="spawn", idle_timeout_sec=idle_t_int, max_timeout_sec=max_t_int, stop_reason="",
                stdout_bytes=0, stderr_bytes=0, execution_backend=resolved_backend,
                summary_line=f"{verb} attempt {min(start_strike + 1, max(1, spec.max_strikes))}/{spec.max_strikes}",
                **({"head_commit": wt_info.base_commit} if _resume_worktree is None else {}),
            )

        artifacts_dir = _ensure_safe_worktree_artifacts_dir(wt_info.worktree_path, create_logs=True)
        logs_dir = artifacts_dir / "logs"
        diagnostics_file, report_file = artifacts_dir / "gate_diagnostics.txt", artifacts_dir / "last_gate_report.json"
        trusted_text = str(_human_steering_context or "").strip()
        if trusted_text:
            trusted_steering_file = _write_trusted_steering_file(home_dir, repo_hash, spec.id, start_strike, trusted_text + "\n")
        if _resume_context and str(_resume_context).strip():
            _safe_write_worktree_artifact(wt_info.worktree_path, "gate_diagnostics.txt", str(_resume_context).strip() + "\n")

        stored_ack: Dict[str, Any] = {}
        try:
            if isinstance(pa := json.loads(str((ledger.get_bounty(repo_hash, spec.id) or {}).get("risk_ack_json") or "{}")), dict):
                if pa.get("persist") is True:
                    stored_ack = pa
        except (ValueError, TypeError):
            stored_ack = {}
        ephemeral_ack = dict(_risk_ack) if isinstance(_risk_ack, dict) else {}

        def _build_cb_monitor(for_strike: int) -> CircuitBreakerMonitor:
            rules = set(stored_ack.get("rules") or ())
            paths = set(stored_ack.get("paths") or ())
            signatures = set(stored_ack.get("signatures") or ())
            deleted_files = set(stored_ack.get("deletedFiles") or ())
            if ephemeral_ack and (for_strike == start_strike or ephemeral_ack.get("persist") is True):
                rules.update(ephemeral_ack.get("rules") or ())
                paths.update(ephemeral_ack.get("paths") or ())
                signatures.update(ephemeral_ack.get("signatures") or ())
                deleted_files.update(ephemeral_ack.get("deletedFiles") or ())
            return CircuitBreakerMonitor(
                worktree_path=wt_info.worktree_path, objective=spec.objective, hard_invariants=spec.hard_invariants,
                protected_paths=effective_protected, allowed_sensitive_paths=spec.allowed_sensitive_paths,
                risk_ack={
                    "rules": sorted(rules),
                    "paths": sorted(paths),
                    "signatures": sorted(signatures),
                    "deletedFiles": sorted(deleted_files),
                },
            )

        prev_strike_sigs: List[Dict[str, Any]] = []

        def _trip_cb(trip: CircuitBreakerTrip, s_idx: int, out_t: str, err_t: str) -> Dict[str, Any]:
            ts = utc_now_iso()
            with repo_transition_lock(home_dir, repo_hash):
                cur_sid = str((ledger.get_bounty(repo_hash, spec.id) or {}).get("session_id") or "")
                capture_worktree_checkpoint(
                    ledger, repo_hash, spec.id, strike=s_idx, phase="tripped",
                    session_id=cur_sid, base_commit=wt_info.base_commit,
                    worktree_path=wt_info.worktree_path, runner_stdout_tail=out_t,
                    runner_stderr_tail=err_t, reason=f"{trip.rule_id}: {trip.detail}",
                )
                create_attention_item(
                    ledger, repo_hash, spec.id, category=trip.category, severity=trip.severity,
                    rule_id=trip.rule_id, title=trip.title, detail=trip.detail, evidence=trip.evidence,
                )
                _fenced(
                    status="PAUSED", owner_pid=None, active_pgid=None, active_lease_token="",
                    lease_expires_mono=None, phase="tripped", stop_reason="circuit_breaker",
                    summary_line=sanitize_summary_line(trip.title, max_len=120, extra_paths=_safe_paths()),
                    ready_at=ts, updated_at=ts,
                )
            return _paused_result(ledger, repo_hash, spec.id, trip=trip)

        strike, force_no_resume = start_strike, False
        while strike < spec.max_strikes:
            current_strike = strike
            cb_monitor = _build_cb_monitor(strike)
            if (ab := _check_abort()) is not None:
                return ab
            strike_started_iso = utc_now_iso()
            resume_strategy = "desktop_native" if resolved_backend == "desktop_native" else ("fresh_reset" if (strike >= 2 or (strike == 1 and force_no_resume)) else ("continue_session" if strike == 1 else "fresh"))
            with repo_transition_lock(home_dir, repo_hash):
                if (ab := _check_abort()) is not None:
                    return ab
                _fenced(status="RUNNING", strikes=strike, phase="runner", heartbeat_at=strike_started_iso, heartbeat_source="spawn", stdout_bytes=0, stderr_bytes=0, summary_line=f"Running attempt {strike + 1}/{spec.max_strikes}")

            r_out_log, r_err_log = logs_dir / f"strike-{strike}.runner.stdout.log", logs_dir / f"strike-{strike}.runner.stderr.log"
            g_out_log, g_err_log = logs_dir / f"strike-{strike}.gate.stdout.log", logs_dir / f"strike-{strike}.gate.stderr.log"
            use_steering = strike == start_strike and trusted_steering_file is not None
            clean_env = dict(_clean_git_env())
            clean_env.pop("BOUNTY_STEERING_FILE", None)
            clean_env.pop("AGENT_LENS_NO_RESUME", None)
            clean_env.pop("BOUNTY_HANDOFF_ACK_FILE", None)
            clean_env.pop("BOUNTY_HANDOFF_ACK_TOKEN", None)
            base_env = {
                **clean_env, "BOUNTY_FILE": resolved_bounty_file, "BOUNTY_ID": spec.id, "BOUNTY_MODE": spec.mode,
                "BOUNTY_EXECUTION_POLICY": str(getattr(spec, "execution_policy", DEFAULT_EXECUTION_POLICY) or DEFAULT_EXECUTION_POLICY),
                "BOUNTY_STRIKE": str(strike), "GATE_DIAGNOSTICS_FILE": str(diagnostics_file), "GATE_REPORT_FILE": str(report_file),
                "GATE_BASE_REF": resolve_gate_base_ref(wt_info.worktree_path, wt_info.base_commit),
                "GATE_PROTECTED_PATHS": json.dumps(list(effective_protected)), "AGENT_LENS_NONINTERACTIVE": "1",
                "AGENT_LENS_REPO": str(resolved_repo), "AGENT_LENS_HOME": str(home_dir), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
                **({"BOUNTY_STEERING_FILE": str(trusted_steering_file)} if use_steering else {}),
                **({"AGENT_LENS_NO_RESUME": "1"} if force_no_resume else {}),
            }
            force_no_resume = False

            saw_non_io_activity = False

            def _make_hb(pkey: str, plbl: str, cs: int) -> Callable[[Dict[str, Any]], None]:
                def _on_hb(hb: Dict[str, Any]) -> None:
                    nonlocal saw_non_io_activity
                    hb_src = str(hb.get("source") or "")
                    if pkey == "runner" and hb_src not in ("", "spawn", "stdout", "stderr"):
                        saw_non_io_activity = True
                    if lease_handle is None or lease_handle.closed:
                        return
                    try:
                        renew_lease(ledger, lease_handle, phase=pkey, heartbeat_source=hb_src, stdout_bytes=int(hb.get("stdout_bytes") or 0), stderr_bytes=int(hb.get("stderr_bytes") or 0))
                        _fenced(summary_line=sanitize_summary_line(f"Attempt {cs + 1}/{spec.max_strikes} · {plbl} ({_format_elapsed_compact(float(hb.get('elapsed_sec') or 0.0))})", max_len=120, extra_paths=_safe_paths()))
                    except LeaseFencedError:
                        active_run.cancel_event.set()
                return _on_hb

            runner_started_mono = time.monotonic()
            pre_attempt_tree_sha = capture_worktree_tree_sha(wt_info.worktree_path)[0] if strike == start_strike else ""
            desktop_conv_id, desktop_stop_reason, desktop_turn_started, boundary_files, os_sb_unavail = None, "", False, [], False
            handoff_ack_file: Optional[pathlib.Path] = None
            handoff_ack_token = ""

            if resolved_backend == "desktop_native":
                before_dirty = _snapshot_git_porcelain(resolved_repo)
                dclient = ConversationServiceClient.from_env()
                if dclient is None:
                    runner_res, desktop_stop_reason = CommandResult(("desktop_native", ""), str(wt_info.worktree_path), 1, "", "Antigravity Desktop ConversationService environment is unavailable.", False, False, 0), "desktop_launch_failed"
                else:
                    aprobe = _MultiSignalActivityProbe(wt_info.worktree_path, gemini_dir=gemini_dir)
                    def _on_dsess(cid: str, _ct: str) -> None:
                        try:
                            _fenced(session_id=cid)
                        except LeaseFencedError:
                            active_run.cancel_event.set()
                    tres = run_desktop_native_turn(
                        client=dclient, spec=spec, worktree_path=wt_info.worktree_path, repo_root=resolved_repo,
                        effective_protected=effective_protected, verify_cmd=gate_cmd, stdout_path=r_out_log, stderr_path=r_err_log,
                        idle_timeout_sec=eff_idle, max_timeout_sec=eff_max, cancel_event=active_run.cancel_event,
                        is_cancelled_fn=lambda: _is_bounty_cancelled(ledger, repo_hash, spec.id, active_run),
                        on_session_created=_on_dsess, on_heartbeat=_make_hb("runner", "Desktop turn active", strike),
                        worktree_fs_probe_fn=aprobe._snapshot_worktree_fs, gemini_dir=gemini_dir,
                        poll_interval_sec=desktop_poll_interval_sec, startup_grace_sec=desktop_startup_grace_sec,
                        settle_delay_sec=desktop_settle_delay_sec, resume_context=_resume_context if strike == start_strike else None,
                    )
                    runner_res, desktop_conv_id, desktop_stop_reason, desktop_turn_started = tres.command_result, tres.conversation_id, tres.stop_reason, bool(getattr(tres, "turn_started", False))
                    if runner_res.exit_code == 0 and not runner_res.timed_out:
                        new_dirty = sorted(_snapshot_git_porcelain(resolved_repo) - before_dirty)
                        if new_dirty and not _worktree_has_any_changes(wt_info.worktree_path, wt_info.base_commit):
                            boundary_files = new_dirty
            elif eff_iso == "os_enforced" and (not is_seatbelt_available() or not can_apply_seatbelt() or proc_runner is not None):
                os_sb_unavail = True
                runner_res = CommandResult(("/usr/bin/sandbox-exec",), str(wt_info.worktree_path), 1, "", "OS-enforced sandbox isolation is unavailable on this host or bypassed by custom proc_runner.", False, False, 0)
            elif eff_runner_cmd:
                aprobe = _MultiSignalActivityProbe(wt_info.worktree_path, gemini_dir=gemini_dir)
                rscratch = _ensure_safe_scratch_dir(home_dir, repo_hash, f"{spec.id}-s{strike}")
                renv = {**base_env, "GATE_REPORT_FILE": str(rscratch / "runner_gate_report.json")}
                if strike == start_strike:
                    handoff_ack_token = secrets.token_hex(16)
                    handoff_ack_file = rscratch / f"handoff-ack-{handoff_ack_token[:12]}.tok"
                    try:
                        if not handoff_ack_file.is_symlink():
                            handoff_ack_file.unlink(missing_ok=True)
                    except OSError as exc:
                        _LOGGER.debug("Failed to clear prior handoff ack %s: %s", handoff_ack_file, exc)
                    renv["BOUNTY_HANDOFF_ACK_FILE"] = str(handoff_ack_file)
                    renv["BOUNTY_HANDOFF_ACK_TOKEN"] = handoff_ack_token
                use_seatbelt = (eff_iso == "os_enforced" or (eff_iso == "best_effort" and can_apply_seatbelt())) and proc_runner is None and is_seatbelt_available()
                spol = SandboxPolicy(wt_info.worktree_path, resolved_repo, home_dir, effective_protected, rscratch, runner_profile="coding_cli" if (sandbox_runner_profile == "coding_cli" or _is_default_bounty_runner_cmd(eff_runner_cmd)) else "strict") if use_seatbelt else None
                def _cb_probe(pgid: int, el: float) -> Optional[str]:
                    sig = aprobe(pgid, el)
                    if (trip := cb_monitor.check_live(stdout_tail=read_log_file_tail(r_out_log, max_bytes=16_000)[0], stderr_tail=read_log_file_tail(r_err_log, max_bytes=16_000)[0])) is not None:
                        active_run.tripped_verdict, active_run.stop_mode = trip, "circuit_breaker"
                        active_run.cancel_event.set()
                    return sig
                runner_res = _run_step(eff_runner_cmd, wt_info.worktree_path, renv, eff_max, stdout_path=r_out_log, stderr_path=r_err_log, idle_timeout_sec=eff_idle, max_timeout_sec=eff_max, activity_probe_fn=_cb_probe, on_heartbeat=_make_hb("runner", "Runner active", strike), sandbox_policy=spol)
            else:
                runner_res = CommandResult(("/bin/sh", "-c", ""), str(wt_info.worktree_path), 127, "", "AGENT_LENS_RUNNER_CMD is not configured.", False, False, 0)

            if strike == start_strike:
                # Commit checkpoint consumption & attention closure ONLY on positive startup/handoff evidence (R11)
                if resolved_backend == "desktop_native":
                    startup_succeeded = bool(
                        desktop_conv_id
                        and desktop_turn_started
                        and desktop_stop_reason
                        not in ("desktop_launch_failed", "desktop_turn_never_started", "runner_aborted", "desktop_connection_lost")
                    )
                else:
                    explicit_handoff_acked = _read_verified_handoff_ack(handoff_ack_file, handoff_ack_token)
                    is_builtin_runner = (
                        proc_runner is None
                        and bool(eff_runner_cmd)
                        and _is_default_bounty_runner_cmd(eff_runner_cmd, agent_lens_home=home_dir)
                    )
                    post_attempt_tree_sha = capture_worktree_tree_sha(wt_info.worktree_path)[0]
                    pre_sha_norm = str(pre_attempt_tree_sha or "").strip().lower()
                    post_sha_norm = str(post_attempt_tree_sha or "").strip().lower()
                    attempt_changed_worktree = bool(
                        _GIT_SHA_40_RE.fullmatch(pre_sha_norm)
                        and _GIT_SHA_40_RE.fullmatch(post_sha_norm)
                        and post_sha_norm != pre_sha_norm
                    )
                    out_s = (runner_res.stdout or "").strip()
                    err_s = (runner_res.stderr or "").strip()
                    combined_io = f"{out_s}\n{err_s}"
                    clean_zero_exit = (runner_res.exit_code == 0 and not runner_res.timed_out)
                    classified_stage = (
                        _classify_runner_failure(
                            runner_res,
                            eff_runner_cmd=eff_runner_cmd,
                            eff_idle_timeout=eff_idle,
                            eff_max_timeout=eff_max,
                        )[0]
                        if not clean_zero_exit
                        else ""
                    )
                    has_rejected_launch_err = bool(
                        classified_stage in ("runner_config", "runner_aborted")
                        or (not runner_res.timed_out and runner_res.exit_code in (2, 126, 127))
                        or (
                            _STRICT_PREEXEC_ERR_RE.search(combined_io)
                            if clean_zero_exit
                            else _CLI_USAGE_OR_LAUNCH_ERR_RE.search(combined_io)
                        )
                    )
                    has_meaningful_cli_output = bool(out_s) and not has_rejected_launch_err
                    if is_builtin_runner:
                        # Production scripts/bounty_runner.sh emits zero bytes to stdout and never exits 0 on pre-exec failure.
                        # Require BOTH verified receipt AND direct CLI execution proof (clean exit 0 or meaningful CLI stdout) —
                        # never commit on silent timeouts, filesystem-only circuit-breaker trips, ambient heartbeats, or SHA drift.
                        startup_succeeded = bool(
                            not os_sb_unavail
                            and eff_runner_cmd
                            and explicit_handoff_acked
                            and not has_rejected_launch_err
                            and (
                                clean_zero_exit
                                or has_meaningful_cli_output
                            )
                        )
                    else:
                        startup_succeeded = bool(
                            not os_sb_unavail
                            and eff_runner_cmd
                            and not has_rejected_launch_err
                            and (
                                clean_zero_exit
                                or has_meaningful_cli_output
                                or (not runner_res.timed_out and attempt_changed_worktree)
                            )
                        )
                if startup_succeeded:
                    _commit_resume_handoff()

            if active_run.stop_mode == "circuit_breaker" and active_run.tripped_verdict is not None:
                return _trip_cb(active_run.tripped_verdict, strike, runner_res.stdout, runner_res.stderr)
            if (ab := _check_abort()) is not None:
                return ab
            if (pre_trip := cb_monitor.check_pre_gate(stdout_tail=runner_res.stdout[-16_000:], stderr_tail=runner_res.stderr[-16_000:])) is not None:
                return _trip_cb(pre_trip, strike, runner_res.stdout, runner_res.stderr)
            if (disc_sid := desktop_conv_id or _discover_antigravity_session_id(wt_info.worktree_path, gemini_dir=gemini_dir)):
                _fenced(session_id=disc_sid)

            gate_passed, actual_stage, gate_ec, gate_reason, gate_out, gate_err, gate_dur, exec_gcmd, retryable, to_kind, stop_r = False, gate_stage_name, 1, "", "", "", 0, gate_cmd, (resolved_backend != "desktop_native"), "", ""
            _renew("anti_tamper")
            t_ok, offending = verify_no_protected_tamper(wt_info.worktree_path, wt_info.base_commit, effective_protected) if spec.mode == "deliver" else (True, [])
            sym_esc = verify_no_escaping_symlinks(wt_info.worktree_path, protected_paths=effective_protected, repo_root=resolved_repo)

            if os_sb_unavail:
                actual_stage, gate_ec, exec_gcmd, gate_reason, retryable, stop_r = "os_sandbox_unavailable", 1, "os-sandbox-check", "OS_SANDBOX_UNAVAILABLE: isolation_mode='os_enforced' requires macOS Seatbelt without custom proc_runner override.", False, "os_sandbox_unavailable"
                gate_err = gate_reason
            elif not t_ok:
                actual_stage, gate_ec, exec_gcmd, gate_reason = "anti_tamper", 10, "anti-tamper-check", f"ANTI_TAMPER: protected paths modified: {', '.join(offending)}"
                gate_err = gate_reason
            elif sym_esc:
                actual_stage, gate_ec, exec_gcmd, gate_reason, retryable, stop_r = "sandbox_symlink_escape", 10, "symlink-escape-check", f"SANDBOX_ESCAPE: escaping symlinks detected: {', '.join(sym_esc[:4])}", False, "sandbox_symlink_escape"
                gate_err = gate_reason
            elif boundary_files:
                actual_stage, gate_ec, exec_gcmd, gate_reason, retryable, stop_r = "worktree_boundary_violation", 1, "worktree-boundary-check", f"Worktree boundary violation: edits landed in main checkout ({', '.join(boundary_files[:4])}) while worktree stayed clean.", False, "worktree_boundary_violation"
                gate_err = gate_reason
            elif (resolved_backend != "desktop_native" and not eff_runner_cmd) or runner_res.timed_out or runner_res.exit_code != 0:
                exec_gcmd = "desktop_native" if resolved_backend == "desktop_native" else eff_runner_cmd
                actual_stage, gate_ec, gate_reason, retryable, to_kind, stop_r = _classify_runner_failure(runner_res, eff_runner_cmd=exec_gcmd, eff_idle_timeout=eff_idle, eff_max_timeout=eff_max)
                if resolved_backend == "desktop_native":
                    retryable, stop_r = False, (desktop_stop_reason or stop_r)
                gate_err = runner_res.stderr or gate_reason
                if retryable and actual_stage == "runner_failed":
                    force_no_resume = True
            else:
                _renew("gate")
                _fenced(phase="gate", heartbeat_at=utc_now_iso(), heartbeat_source="gate", summary_line=f"Attempt {strike + 1}/{spec.max_strikes} · Running gate")
                clean_ignored_worktree_artifacts(wt_info.worktree_path, protected_paths=effective_protected)
                if report_file.is_file() and not report_file.is_symlink():
                    report_file.unlink()
                gres = _run_step(gate_cmd, wt_info.worktree_path, {**base_env, "GATE_BASE_REF": resolve_gate_base_ref(wt_info.worktree_path, wt_info.base_commit)}, eff_gate_timeout, stdout_path=g_out_log, stderr_path=g_err_log, idle_timeout_sec=eff_gate_timeout, max_timeout_sec=eff_gate_timeout, on_heartbeat=_make_hb("gate", "Gate running", strike))
                if _is_bounty_cancelled(ledger, repo_hash, spec.id, active_run):
                    return _purged_result(ledger, repo_hash, spec.id)
                gate_out, gate_err, gate_dur, gate_ec, gate_passed = gres.stdout, gres.stderr, gres.duration_ms, gres.exit_code, (gres.exit_code == 0 and not gres.timed_out)
                ex_rep = _read_existing_gate_report(report_file)
                if gate_passed:
                    gate_reason = str(ex_rep["reason"]) if ex_rep and ex_rep.get("reason") else f"Gate passed on attempt {strike + 1}"
                elif gres.timed_out:
                    actual_stage, retryable, to_kind, stop_r, gate_reason = "gate_timeout", False, (gres.timeout_kind or "ceiling"), "gate_timeout", f"{gate_stage_name} timed out after {eff_gate_timeout:.0f}s"
                else:
                    gate_reason = str(ex_rep["reason"])[:300] if ex_rep and ex_rep.get("reason") else _summarize_failure_reason(actual_stage, gate_ec, gate_err, gate_out)

            if _is_bounty_cancelled(ledger, repo_hash, spec.id, active_run):
                return _purged_result(ledger, repo_hash, spec.id)

            diag_txt = _build_diagnostics_text(bounty_id=spec.id, strike=strike, max_strikes=spec.max_strikes, stage=actual_stage, exit_code=gate_ec, reason=gate_reason, gate_cmd=exec_gcmd, gate_stdout=gate_out, gate_stderr=gate_err, runner_exit_code=runner_res.exit_code, runner_stderr=runner_res.stderr)
            skip_wt_art = bool(sym_esc or actual_stage == "sandbox_symlink_escape")
            _try_safe_write_worktree_artifact(wt_info.worktree_path, "gate_diagnostics.txt", diag_txt, skip=skip_wt_art)
            now_iso = utc_now_iso()
            report_dict = GateReport(spec.id, strike, actual_stage, gate_passed, gate_ec, gate_reason, exec_gcmd, gate_dur, diag_txt, now_iso).to_dict()
            report_json = json.dumps(report_dict, ensure_ascii=False, indent=2)
            _try_safe_write_worktree_artifact(wt_info.worktree_path, "last_gate_report.json", report_json + "\n", skip=skip_wt_art)

            comb_out = _clip_tail(f"=== runner (exit {runner_res.exit_code}) ===\n{runner_res.stdout}\n=== gate ({actual_stage}, exit {gate_ec}) ===\n{gate_out}", _MAX_LOG_CHARS)
            comb_err = _clip_tail(f"{runner_res.stderr}\n{gate_err}".strip(), _MAX_LOG_CHARS)
            r_dur = max(0, int(runner_res.duration_ms)) or (max(1, int(round((time.monotonic() - runner_started_mono) * 1000.0))) if runner_res.timed_out else 0)
            r_to = bool(runner_res.timed_out or to_kind in ("idle", "ceiling"))
            p_rexit = None if r_to else int(runner_res.exit_code)
            p_sum = f"Attempt {strike + 1}: {spec.title}" if strike == 0 else f"Attempt {strike + 1} retry ({resume_strategy}): fix {actual_stage}"
            t_entry = _build_strike_transcript_entry(
                attempt_id=f"strike-{strike}", strike=strike, max_strikes=spec.max_strikes, kind="strike",
                status="passed" if gate_passed else ("timed_out" if to_kind else ("aborted" if actual_stage == "runner_aborted" else "failed")),
                retryable=retryable, timeout_kind=to_kind or None, resume_strategy=resume_strategy, prompt_summary=p_sum,
                runner_exit_code=p_rexit, runner_duration_ms=r_dur, gate_stage=actual_stage, gate_passed=gate_passed,
                gate_exit_code=gate_ec, gate_duration_ms=gate_dur, verdict_reason=gate_reason, started_at=strike_started_iso,
                completed_at=now_iso, runner_stdout=runner_res.stdout, runner_stderr=runner_res.stderr,
                extra_steps=_read_live_transcript_steps(wt_info.worktree_path, session_id=disc_sid, gemini_dir=gemini_dir, max_steps=6), timed_out=r_to,
            )
            log_paths_json = json.dumps({"runnerStdout": str(r_out_log), "runnerStderr": str(r_err_log), "gateStdout": str(g_out_log), "gateStderr": str(g_err_log)}, ensure_ascii=False)
            rec_run_id = ledger.record_gate_run(
                repo_hash=repo_hash, bounty_id=spec.id, strike=strike, stage=actual_stage, command=exec_gcmd, exit_code=gate_ec,
                passed=gate_passed, reason=gate_reason, duration_ms=gate_dur, diagnostics=diag_txt, raw_stdout=comb_out,
                raw_stderr=comb_err, stack_trace=_extract_stack_trace(comb_err, comb_out),
                transcript=f"[attempt {strike + 1}/{spec.max_strikes}] runner_exit={runner_res.exit_code} gate_stage={actual_stage} gate_exit={gate_ec} passed={gate_passed} reason={gate_reason}",
                report_json=report_json, created_at=now_iso, started_at=strike_started_iso, runner_exit_code=p_rexit,
                runner_duration_ms=r_dur, timeout_kind=to_kind, retryable=retryable,
                runner_stdout=_clip_tail(runner_res.stdout, _MAX_LOG_CHARS), runner_stderr=_clip_tail(runner_res.stderr, _MAX_LOG_CHARS),
                gate_stdout=_clip_tail(gate_out, _MAX_LOG_CHARS), gate_stderr=_clip_tail(gate_err, _MAX_LOG_CHARS),
                log_paths_json=log_paths_json, transcript_entry_json=json.dumps(t_entry, ensure_ascii=False), session_id=str(disc_sid or ""),
            )
            cur_tree, cur_ch, _ = capture_worktree_tree_sha(wt_info.worktree_path)
            record_evidence_links(ledger, repo_hash, spec.id, run_id=rec_run_id, strike=strike, attempt_id=f"strike-{strike}", session_id=str(disc_sid or ""), gate_stage=actual_stage, diagnostics=diag_txt, gate_stdout=gate_out, gate_stderr=gate_err, changed_files=cur_ch, worktree_path=wt_info.worktree_path, brain_root=(gemini_dir / "antigravity" / "brain") if gemini_dir else None)

            head_commit = wt_info.base_commit
            if gate_passed:
                if (ab := _check_abort()) is not None:
                    return ab
                _renew("committing")
                head_commit = commit_worktree_changes(worktree_path=wt_info.worktree_path, base_commit=wt_info.base_commit, bounty_id=spec.id, mode=spec.mode, title=spec.title)
                if spec.mode == "deliver" and head_commit == wt_info.base_commit:
                    gate_passed, actual_stage, gate_ec, gate_reason, retryable = False, "empty_diff", 1, "Deliver run produced no committed changes (empty diff).", (resolved_backend != "desktop_native")
                    if resolved_backend == "desktop_native":
                        stop_r = "empty_diff"
                    ets = utc_now_iso()
                    report_dict = GateReport(spec.id, strike, actual_stage, False, 1, gate_reason, exec_gcmd, gate_dur, gate_reason, ets).to_dict()
                    report_json = json.dumps(report_dict, ensure_ascii=False, indent=2)
                    _try_safe_write_worktree_artifact(wt_info.worktree_path, "last_gate_report.json", report_json + "\n")
                    ee = _build_strike_transcript_entry(attempt_id=f"strike-{strike}-empty", strike=strike, max_strikes=spec.max_strikes, kind="strike", status="failed", retryable=retryable, timeout_kind=None, resume_strategy=resume_strategy, prompt_summary=p_sum, runner_exit_code=runner_res.exit_code, runner_duration_ms=runner_res.duration_ms, gate_stage=actual_stage, gate_passed=False, gate_exit_code=1, gate_duration_ms=gate_dur, verdict_reason=gate_reason, started_at=strike_started_iso, completed_at=ets, runner_stdout=runner_res.stdout, runner_stderr=gate_reason)
                    ledger.record_gate_run(repo_hash=repo_hash, bounty_id=spec.id, strike=strike, stage=actual_stage, command=exec_gcmd, exit_code=1, passed=False, reason=gate_reason, duration_ms=gate_dur, diagnostics=gate_reason, raw_stdout=comb_out, raw_stderr=gate_reason, stack_trace="", transcript=f"[attempt {strike + 1}/{spec.max_strikes}] empty_diff -> fail", report_json=report_json, created_at=ets, started_at=strike_started_iso, runner_exit_code=runner_res.exit_code, runner_duration_ms=runner_res.duration_ms, timeout_kind="", retryable=retryable, runner_stdout=_clip_tail(runner_res.stdout, _MAX_LOG_CHARS), runner_stderr=_clip_tail(runner_res.stderr, _MAX_LOG_CHARS), gate_stdout=_clip_tail(gate_out, _MAX_LOG_CHARS), gate_stderr=gate_reason, log_paths_json=log_paths_json, transcript_entry_json=json.dumps(ee, ensure_ascii=False))

            if gate_passed:
                rts = utc_now_iso()
                with repo_transition_lock(home_dir, repo_hash):
                    if (ab := _check_abort()) is not None:
                        return ab
                    updated = _fenced(status="READY_TO_MERGE" if spec.mode == "deliver" else "AWAITING_TRIAGE", strikes=strike, head_commit=head_commit, last_gate_report_json=report_json, summary_line=sanitize_summary_line(f"Gate passed on attempt {strike + 1}", max_len=80, extra_paths=_safe_paths()), owner_pid=None, active_pgid=None, phase="", stop_reason="", ready_at=rts, updated_at=rts)
                resolve_injected_annotations(ledger, repo_hash, spec.id, strike=strike, run_id=rec_run_id, attempt_id=f"strike-{strike}")
                close_attention_items_for_bounty(ledger, repo_hash, spec.id, status="approved", disposition="gate_passed")
                if spec.auto_merge and spec.mode == "deliver":
                    try:
                        return merge_bounty(resolved_repo, spec.id, agent_lens_home=home_dir, runner_cmd=runner_cmd, proc_runner=proc_runner)
                    except BountyError as exc:
                        _LOGGER.debug("Auto-merge skipped for %s: %s", spec.id, exc.message)
                _schedule_ready_downstream(resolved_repo, repo_hash, home_dir, spec.id, runner_cmd=runner_cmd, proc_runner=proc_runner, run_sync=False)
                return {"ok": True, "bounty": ledger.to_public_card(updated), "metrics": ledger.compute_metrics(repo_hash)}

            if retryable and (strike + 1) < spec.max_strikes and (spin := cb_monitor.check_pre_gate(previous_strikes=prev_strike_sigs, current_stage=actual_stage, current_reason=gate_reason, current_diagnostics=diag_txt)) is not None:
                return _trip_cb(spin, strike, runner_res.stdout, runner_res.stderr)
            prev_strike_sigs.append({"tree_sha": cur_tree, "error_sig": _normalize_error_signature(actual_stage, gate_reason, diag_txt)})

            next_strike = strike + 1
            safe_reason = sanitize_summary_line(gate_reason, max_len=160, extra_paths=_safe_paths())
            if (not retryable) or next_strike >= spec.max_strikes:
                bts = utc_now_iso()
                with repo_transition_lock(home_dir, repo_hash):
                    if (ab := _check_abort()) is not None:
                        return ab
                    updated = _fenced(status="GATE_BLOCKED", strikes=next_strike, last_gate_report_json=report_json, summary_line=safe_reason, owner_pid=None, active_pgid=None, phase="", stop_reason=stop_r or (actual_stage if not retryable else "max_strikes_exhausted"), ready_at=bts, updated_at=bts)
                propagate_upstream_failure(ledger, repo_hash, spec.id, failed_status="GATE_BLOCKED", stage=actual_stage, reason=safe_reason)
                hres = (
                    {}
                    if skip_wt_art
                    else _write_worktree_handoff(resolved_repo=resolved_repo, worktree_path=wt_info.worktree_path, row=updated, effective_protected=effective_protected, last_report=report_dict, diagnostics_text=diag_txt, gemini_dir=gemini_dir)
                )
                if hres.get("sessionId") and not updated.get("session_id"):
                    try:
                        _fenced(session_id=str(hres["sessionId"]))
                    except LeaseFencedError:
                        _LOGGER.debug("Skipping handoff session_id update for fenced bounty %s", spec.id)
                return {"ok": False, "bounty": ledger.to_public_card(updated), "metrics": ledger.compute_metrics(repo_hash), "error": "gate_blocked", "reason": safe_reason}

            if actual_stage == "anti_tamper" and spec.mode == "deliver" and effective_protected:
                restore_protected_paths_to_base(wt_info.worktree_path, wt_info.base_commit, effective_protected)
            with repo_transition_lock(home_dir, repo_hash):
                if (ab := _check_abort()) is not None:
                    return ab
                _fenced(strikes=next_strike, last_gate_report_json=report_json, summary_line=sanitize_summary_line(f"Retry {next_strike + 1}/{spec.max_strikes}: {safe_reason}", max_len=120, extra_paths=_safe_paths()))
            strike = next_strike

        raise BountyError("unexpected_loop_exit", "Outer gate loop exited without terminal state.", status_code=500)
    except LeaseFencedError:
        return _fenced_or_stopped_result(ledger, repo_hash, spec.id, active_run)
    except Exception as exc:
        row_now = ledger.get_bounty(repo_hash, spec.id)
        cur_st = str(row_now.get("status") or "") if row_now else ""
        if cur_st == "PAUSED" or (active_run and active_run.stop_mode in ("pause", "circuit_breaker")):
            return _paused_result(ledger, repo_hash, spec.id, trip=active_run.tripped_verdict)
        if cur_st == "PURGED":
            if wt_info is not None:
                unlock_protected_paths(wt_info.worktree_path, effective_protected)
                unlock_worktree_all(wt_info.worktree_path)
                if wt_info.worktree_path.exists():
                    with repo_transition_lock(home_dir, repo_hash):
                        purge_worktree(repo_root=resolved_repo, worktree_path=wt_info.worktree_path, branch_name=wt_info.branch_name, protected_paths=effective_protected)
            return _purged_result(ledger, repo_hash, spec.id)
        try:
            _fenced()
        except LeaseFencedError:
            return _fenced_or_stopped_result(ledger, repo_hash, spec.id, active_run)
        if wt_info is not None:
            unlock_protected_paths(wt_info.worktree_path, effective_protected)
            unlock_worktree_all(wt_info.worktree_path)
        err_ts, raw_err, tb_text = utc_now_iso(), f"{exc.__class__.__name__}: {exc}", traceback.format_exc()
        safe_s = sanitize_summary_line(f"Runner error: {exc}", max_len=160, extra_paths=_safe_paths()) or "Runner execution error"
        rp = GateReport(spec.id, current_strike, "runner_error", False, 1, safe_s, eff_runner_cmd, 0, _clip_tail(f"{raw_err}\n\n{tb_text}", _MAX_DIAGNOSTICS_CHARS), err_ts).to_dict()
        rjson = json.dumps(rp, ensure_ascii=False, indent=2)
        try:
            with repo_transition_lock(home_dir, repo_hash):
                updated = _fenced(status="GATE_BLOCKED", owner_pid=None, active_pgid=None, phase="", stop_reason="runner_error", last_gate_report_json=rjson, summary_line=safe_s, ready_at=err_ts, updated_at=err_ts)
        except LeaseFencedError:
            return _fenced_or_stopped_result(ledger, repo_hash, spec.id, active_run)
        ledger.record_gate_run(repo_hash=repo_hash, bounty_id=spec.id, strike=current_strike, stage="runner_error", command=eff_runner_cmd, exit_code=1, passed=False, reason=safe_s, duration_ms=0, diagnostics=rp["diagnostics"], raw_stdout="", raw_stderr=_clip_tail(raw_err, _MAX_LOG_CHARS), stack_trace=_clip_tail(tb_text, 4000), transcript=f"[runner_error] {raw_err}", report_json=rjson, created_at=err_ts, retryable=False, runner_stderr=_clip_tail(raw_err, _MAX_LOG_CHARS))
        if wt_info is not None and wt_info.worktree_path.is_dir():
            _write_worktree_handoff(resolved_repo=resolved_repo, worktree_path=wt_info.worktree_path, row=updated, effective_protected=effective_protected, last_report=rp, diagnostics_text=rp["diagnostics"])
        return {"ok": False, "bounty": ledger.to_public_card(updated), "metrics": ledger.compute_metrics(repo_hash), "error": "runner_error", "reason": safe_s}
    except BaseException:
        intr_ts = utc_now_iso()
        try:
            with repo_transition_lock(home_dir, repo_hash):
                _fenced(status="GATE_BLOCKED", owner_pid=None, active_pgid=None, phase="", stop_reason="interrupted", summary_line="Run interrupted before completion", ready_at=intr_ts, updated_at=intr_ts)
            if wt_info is not None:
                unlock_protected_paths(wt_info.worktree_path, effective_protected)
                unlock_worktree_all(wt_info.worktree_path)
        except LeaseFencedError:
            _LOGGER.debug("Skipping interrupted state write for fenced bounty %s", spec.id)
        raise
    finally:
        if trusted_steering_file is not None:
            try:
                if trusted_steering_file.is_file() and not trusted_steering_file.is_symlink():
                    trusted_steering_file.unlink()
            except OSError as exc:
                _LOGGER.debug("Could not unlink trusted steering file %s: %s", trusted_steering_file, exc)
        if lease_handle is not None:
            release_lease(ledger, lease_handle, clear_active_fields=True)
        _finish_active_run(repo_hash, spec.id, active_run)


def create_and_run_bounty(
    repo_root: pathlib.Path, *, mode: str, objective: str, hard_invariants: Optional[Sequence[str]] = None,
    bounty_id: Optional[str] = None, max_strikes: int = 2, oracle_cmd: Optional[str] = None,
    protected_paths: Optional[Sequence[str]] = None, idle_timeout_sec: Optional[int] = None,
    max_timeout_sec: Optional[int] = None, execution_backend: str = "auto",
    execution_policy: str = DEFAULT_EXECUTION_POLICY, launch_mode: str = "background",
    parent_id: str = "", dag_id: str = "", depends_on: Optional[Sequence[str]] = None,
    dependency_policy: str = "merged", auto_merge: bool = False,
    allowed_sensitive_paths: Optional[Sequence[str]] = None, isolation_mode: str = "best_effort",
    matter_code: Any = "",
    run_sync: bool = False, agent_lens_home: Optional[pathlib.Path] = None,
    runner_cmd: Optional[str] = None, proc_runner: Optional[ProcessGroupRunner] = None,
    desktop_poll_interval_sec: float = 1.0, desktop_startup_grace_sec: Optional[float] = None,
    desktop_settle_delay_sec: float = 0.3, gemini_dir: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    resolved_repo = resolve_repo_root(repo_root)
    repo_hash, home_dir = compute_repo_hash(resolved_repo), resolve_agent_lens_home(agent_lens_home)
    ledger = BountyLedger(home_dir)

    clean_mode, clean_obj = str(mode or "").strip(), str(objective or "").strip()
    if clean_mode not in VALID_MODES:
        raise BountyParseError(f"mode must be one of {VALID_MODES}, got {mode!r}.")
    if not clean_obj:
        raise BountyParseError("objective must be a non-empty string.")
    if isinstance(max_strikes, bool) or not isinstance(max_strikes, int) or max_strikes < 1 or max_strikes > MAX_BOUNTY_STRIKES:
        raise BountyParseError(f"maxStrikes must be an integer between 1 and {MAX_BOUNTY_STRIKES}.")
    if not isinstance(auto_merge, bool):
        raise BountyError("invalid_boolean_field", "Field 'autoMerge' must be a JSON boolean (true or false).", status_code=400)
    clean_launch = str(launch_mode or "background").strip() or "background"
    if clean_launch not in ("background", "open_app"):
        raise BountyParseError(f"launchMode must be 'background' or 'open_app', got {launch_mode!r}.")
    resolved_backend = "headless_cli" if clean_launch == "open_app" else resolve_execution_backend(execution_backend, runner_cmd_arg=runner_cmd, proc_runner_arg=proc_runner, agent_lens_home=home_dir)
    _assert_desktop_available(resolved_backend)

    eff_idle = _validate_timeout_opt(idle_timeout_sec, "idleTimeoutSec")
    eff_max = _validate_timeout_opt(max_timeout_sec, "maxTimeoutSec")
    clean_inv = tuple(str(x).strip() for x in (hard_invariants or []) if isinstance(x, str) and x.strip())
    eff_oracle = str(oracle_cmd).strip() if isinstance(oracle_cmd, str) and oracle_cmd.strip() else None
    eff_prot = tuple(str(p).strip() for p in protected_paths if isinstance(p, str) and p.strip()) if protected_paths is not None else None
    manifest = load_manifest(resolved_repo)

    with repo_transition_lock(home_dir, repo_hash):
        ledger.reconcile_stale_running(repo_hash, active_ids=_active_ids_for_repo(repo_hash), is_pid_alive_fn=pid_is_alive)
        explicit_id = sanitize_bounty_id(bounty_id) if (bounty_id and str(bounty_id).strip()) else None
        if explicit_id and (ex := ledger.find_bounty_case_insensitive(repo_hash, explicit_id)) is not None:
            raise BountyConflictError(explicit_id, str(ex["status"]), existing_id=str(ex["id"]))
        if (m := ledger.compute_metrics(repo_hash))["entryLocked"]:
            raise RevertRateLockedError(float(m["revertRate"]))

        eff_id = explicit_id or generate_bounty_id(clean_mode, clean_obj)
        clean_deps = tuple(dict.fromkeys(sanitize_bounty_id(d) for d in (depends_on or ()) if str(d).strip()))
        clean_dp = str(dependency_policy or "merged").strip()
        clean_dp = clean_dp if clean_dp in VALID_DEPENDENCY_POLICIES else "merged"
        clean_iso = str(isolation_mode or "best_effort").strip()
        clean_iso = clean_iso if clean_iso in VALID_ISOLATION_MODES else "best_effort"
        clean_pol = str(execution_policy or DEFAULT_EXECUTION_POLICY).strip()
        if clean_pol not in VALID_EXECUTION_POLICIES:
            raise BountyParseError(f"executionPolicy must be one of {VALID_EXECUTION_POLICIES}, got {execution_policy!r}.")
        if clean_iso == "os_enforced" and resolved_backend == "desktop_native":
            raise BountyError("os_sandbox_requires_headless_cli", "OS-enforced sandbox isolation requires headless_cli execution backend.", status_code=409)
        clean_asp = tuple(str(p).strip() for p in (allowed_sensitive_paths or ()) if isinstance(p, str) and p.strip())
        clean_matter_code = sanitize_matter_code(matter_code)
        spec = BountySpec(
            id=eff_id, mode=clean_mode, max_strikes=max_strikes, objective=clean_obj, hard_invariants=clean_inv,
            oracle_cmd=eff_oracle, protected_paths=eff_prot, idle_timeout_sec=eff_idle, max_timeout_sec=eff_max,
            execution_backend=resolved_backend, execution_policy=clean_pol,
            parent_id=sanitize_bounty_id(parent_id) if str(parent_id or "").strip() else "",
            dag_id=sanitize_bounty_id(dag_id) if str(dag_id or "").strip() else "",
            depends_on=clean_deps, dependency_policy=clean_dp, auto_merge=bool(auto_merge),
            allowed_sensitive_paths=clean_asp, isolation_mode=clean_iso,
            matter_code=clean_matter_code,
        )
        now_c = utc_now_iso()
        initial_row = ledger.create_bounty(
            repo_hash=repo_hash, repo_path=str(resolved_repo), bounty_id=spec.id,
            bounty_file=str((resolved_repo / ".bounties" / f"{spec.id}.bounty.md").resolve()),
            title=spec.title, mode=spec.mode, status="PENDING" if clean_deps else "RUNNING",
            max_strikes=spec.max_strikes, objective=spec.objective, hard_invariants=spec.hard_invariants, strikes=0,
            summary_line="Waiting on dependencies" if clean_deps else "Queued for execution",
            owner_pid=None if clean_deps else os.getpid(),
            idle_timeout_sec=eff_idle if eff_idle is not None else DEFAULT_IDLE_TIMEOUT_SEC,
            max_timeout_sec=eff_max if eff_max is not None else DEFAULT_MAX_TIMEOUT_SEC,
            phase="awaiting_dependencies" if clean_deps else "queued",
            run_started_at=None if clean_deps else now_c, heartbeat_at=None if clean_deps else now_c,
            heartbeat_source="" if clean_deps else "spawn", execution_backend=resolved_backend,
            execution_policy=clean_pol, parent_id=spec.parent_id, dag_id=spec.dag_id,
            depends_on=clean_deps, auto_merge=bool(auto_merge), allowed_sensitive_paths=clean_asp, isolation_mode=clean_iso,
            matter_code=clean_matter_code,
        )
        if clean_deps:
            try:
                with ledger._tx_immediate() as conn:
                    validate_and_insert_dependencies(conn, repo_hash, spec.id, clean_deps, dependency_policy=clean_dp)
                    deps_sat, unsat = are_all_dependencies_satisfied(conn, repo_hash, spec.id)
            except BaseException:
                with ledger._tx_immediate() as conn:
                    conn.execute("DELETE FROM bounties WHERE repo_hash = ? AND id = ?", (repo_hash, spec.id))
                raise
            if not deps_sat:
                ledger.update_bounty(repo_hash, spec.id, summary_line=f"Waiting on {', '.join(unsat[:3])}")
                bounty_path = write_bounty_file(resolved_repo, spec)
                for dep_id in unsat:
                    if (dr := ledger.get_bounty(repo_hash, dep_id)) and str(dr.get("status") or "") == "GATE_BLOCKED":
                        propagate_upstream_failure(ledger, repo_hash, dep_id, failed_status="GATE_BLOCKED", stage=str(dr.get("stop_reason") or "gate_blocked"), reason=str(dr.get("summary_line") or f"Upstream {dep_id} blocked"))
                        break
                return {"ok": True, "waitingDependencies": True, "unsatisfiedDependencies": unsat, "bounty": ledger.to_public_card(ledger.get_bounty(repo_hash, spec.id) or initial_row), "bountyFile": str(bounty_path), "metrics": ledger.compute_metrics(repo_hash)}
            initial_row = ledger.update_bounty(repo_hash, spec.id, status="RUNNING", owner_pid=os.getpid(), phase="queued", run_started_at=now_c, heartbeat_at=now_c, heartbeat_source="spawn", summary_line="Queued for execution") or initial_row

        bounty_path = write_bounty_file(resolved_repo, spec)
        if clean_launch == "open_app":
            wt = prepare_worktree(repo_root=resolved_repo, agent_lens_home=home_dir, repo_hash=repo_hash, bounty_id=spec.id, mode=spec.mode, protected_paths=list(spec.protected_paths) if spec.protected_paths is not None else list(manifest.protected_paths))
            ledger.update_bounty(repo_hash, spec.id, status="PAUSED", owner_pid=None, phase="interactive_app", summary_line="Opened in Antigravity App", worktree_path=str(wt.worktree_path), branch_name=wt.branch_name, base_commit=wt.base_commit, heartbeat_at=now_c, heartbeat_source="open_app")
            active_run = None
        else:
            active_run = _register_active_run(repo_hash, spec.id)

    if clean_launch == "open_app":
        return {**open_bounty_in_antigravity(resolved_repo, spec.id, agent_lens_home=home_dir), "launchMode": "open_app", "bountyFile": str(bounty_path), "metrics": ledger.compute_metrics(repo_hash)}

    assert active_run is not None
    run_call = lambda: run_bounty_file(
        resolved_repo, bounty_path, agent_lens_home=home_dir, runner_cmd=runner_cmd, proc_runner=proc_runner,
        idle_timeout_sec=eff_idle, max_timeout_sec=eff_max, execution_backend=resolved_backend,
        desktop_poll_interval_sec=desktop_poll_interval_sec, desktop_startup_grace_sec=desktop_startup_grace_sec,
        desktop_settle_delay_sec=desktop_settle_delay_sec, gemini_dir=gemini_dir, _pre_registered=True, _active_run=active_run,
    )
    if run_sync:
        return {**run_call(), "bountyFile": str(bounty_path)}
    _spawn_bounty_worker(ledger=ledger, repo_root=resolved_repo, repo_hash=repo_hash, home_dir=home_dir, bounty_id=spec.id, active_run=active_run, thread_name=f"bounty-{spec.id}", extra_paths=(str(home_dir), str(resolved_repo)), run_fn=run_call)
    return {"ok": True, "bounty": ledger.to_public_card(initial_row), "bountyFile": str(bounty_path), "metrics": ledger.compute_metrics(repo_hash)}


def _build_resume_diagnostics_context(worktree_path: pathlib.Path, row: Mapping[str, Any]) -> str:
    parts: List[str] = []
    df = worktree_path / ".gate_artifacts" / "gate_diagnostics.txt"
    try:
        wt_real = os.path.realpath(str(worktree_path)).rstrip(os.sep)
        if (
            not (worktree_path / ".gate_artifacts").is_symlink()
            and not df.is_symlink()
            and df.is_file()
            and os.path.realpath(str(df)).startswith(wt_real + os.sep)
        ):
            if (rd := df.read_text(encoding="utf-8", errors="replace").strip()):
                parts.append(_clip_tail(rd, 2500))
    except OSError as exc:
        _LOGGER.debug("Skipping unreadable diagnostics %s: %s", df, exc)
    if not parts and isinstance(rr := row.get("last_gate_report_json"), str) and rr.strip():
        try:
            if isinstance(p := json.loads(rr), dict):
                hb = [b for b in (f"stage={p.get('stage')}" if p.get("stage") else "", f"reason={p.get('reason')}" if p.get("reason") else "") if b]
                if hb:
                    parts.append(" | ".join(hb))
                if (d := str(p.get("diagnostics") or "").strip()):
                    parts.append(_clip_tail(d, 2200))
        except (json.JSONDecodeError, ValueError) as exc:
            _LOGGER.debug("Skipping malformed report JSON: %s", exc)
    if not parts and (s := str(row.get("summary_line") or "").strip()):
        parts.append(f"Previous blocked reason: {s}")
    return "\n\n".join(parts).strip()


def _assert_expected_bounty_revision(
    ledger: Any,
    repo_hash: str,
    row: Mapping[str, Any],
    expected_revision: Optional[str],
    *,
    expected_attention_id: Optional[str] = None,
) -> None:
    clean_aid = str(expected_attention_id or "").strip()
    if not expected_revision and not clean_aid:
        return
    bid = str(row.get("id") or "")
    row_rev = compute_bounty_row_revision(repo_hash, row)
    with ledger._connect() as conn:
        open_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT attention_id, rule_id, evidence_json FROM attention_items WHERE repo_hash = ? AND bounty_id = ? AND status = 'open'",
                (repo_hash, bid),
            ).fetchall()
        ]
    if clean_aid:
        if not str(expected_revision or "").strip():
            raise InvalidStateError(
                "reviewed_state_required",
                f"Action targeting attention item '{clean_aid}' for bounty '{bid}' requires expectedRevision.",
                extra={"id": bid, "attentionId": clean_aid, "currentRevision": row_rev},
            )
        if clean_aid.startswith("live-"):
            if clean_aid != f"live-{bid}":
                raise InvalidStateError(
                    "attention_item_not_found",
                    f"Synthetic attention item '{clean_aid}' does not match bounty '{bid}'.",
                    extra={"id": bid, "attentionId": clean_aid, "currentRevision": row_rev},
                )
            if open_rows:
                raise InvalidStateError(
                    "attention_item_superseded",
                    f"Bounty '{bid}' has active open incident(s); refresh and act on the active attention item.",
                    extra={"id": bid, "attentionId": clean_aid, "currentRevision": row_rev},
                )
            expected_exact_rev = compute_attention_revision(
                repo_hash,
                row,
                attention_id=clean_aid,
                rule_id=str(row.get("stop_reason") or ""),
            )
            valid_revs = {expected_exact_rev}
        else:
            matched = next((r for r in open_rows if str(r["attention_id"]) == clean_aid), None)
            if matched is None:
                raise InvalidStateError(
                    "attention_item_not_found",
                    f"Attention item '{clean_aid}' is no longer open for bounty '{bid}'.",
                    extra={"id": bid, "attentionId": clean_aid, "currentRevision": row_rev},
                )
            expected_exact_rev = compute_attention_revision(
                repo_hash,
                row,
                attention_id=clean_aid,
                rule_id=str(matched.get("rule_id") or ""),
                evidence_json=str(matched.get("evidence_json") or ""),
            )
            valid_revs = {expected_exact_rev}
    else:
        valid_revs = {
            row_rev,
            compute_attention_revision(repo_hash, row, attention_id=f"live-{bid}", rule_id=str(row.get("stop_reason") or "")),
        }
        for ar in open_rows:
            valid_revs.add(
                compute_attention_revision(
                    repo_hash,
                    row,
                    attention_id=str(ar["attention_id"]),
                    rule_id=str(ar.get("rule_id") or ""),
                    evidence_json=str(ar.get("evidence_json") or ""),
                )
            )
    if expected_revision and str(expected_revision).strip() not in valid_revs:
        raise InvalidStateError(
            "revision_conflict",
            f"Bounty '{bid}' changed since review; refresh and try again.",
            extra={"id": bid, "currentRevision": row_rev},
        )


def resume_bounty(
    repo_root: pathlib.Path, bounty_id: str, *, execution_backend: str = "auto",
    additional_strikes: Optional[int] = None, idle_timeout_sec: Optional[int] = None,
    max_timeout_sec: Optional[int] = None, steering_note: str = "", include_open_annotations: bool = True,
    annotation_ids: Optional[Sequence[str]] = None, allow_reopen: bool = False,
    risk_ack: Optional[Dict[str, Any]] = None, isolation_mode: Optional[str] = None,
    run_sync: bool = False, agent_lens_home: Optional[pathlib.Path] = None,
    runner_cmd: Optional[str] = None, proc_runner: Optional[ProcessGroupRunner] = None,
    desktop_poll_interval_sec: float = 1.0, desktop_startup_grace_sec: Optional[float] = None,
    desktop_settle_delay_sec: float = 0.3, gemini_dir: Optional[pathlib.Path] = None,
    expected_status: Optional[str] = None, expected_revision: Optional[str] = None,
    expected_checkpoint_id: Optional[int] = None, expected_attention_id: Optional[str] = None,
    _close_attention_ids: Optional[Sequence[str]] = None,
    _close_attention_status: str = "retried",
    _close_attention_disposition: str = "resume",
) -> Dict[str, Any]:
    clean_id, resolved_repo = sanitize_bounty_id(bounty_id), resolve_repo_root(repo_root)
    repo_hash, home_dir = compute_repo_hash(resolved_repo), resolve_agent_lens_home(agent_lens_home)
    ledger = BountyLedger(home_dir)
    validated_note = validate_steering_note(steering_note, allow_empty=True)

    if additional_strikes is not None and (isinstance(additional_strikes, bool) or not isinstance(additional_strikes, int) or additional_strikes < 1 or additional_strikes > MAX_BOUNTY_STRIKES):
        raise BountyParseError(f"additionalStrikes must be an integer between 1 and {MAX_BOUNTY_STRIKES}.")
    eff_idle_ov, eff_max_ov = _validate_timeout_opt(idle_timeout_sec, "idleTimeoutSec"), _validate_timeout_opt(max_timeout_sec, "maxTimeoutSec")
    resolved_backend = resolve_execution_backend(execution_backend, runner_cmd_arg=runner_cmd, proc_runner_arg=proc_runner, agent_lens_home=home_dir)
    _assert_desktop_available(resolved_backend)
    load_manifest(resolved_repo)

    with repo_transition_lock(home_dir, repo_hash):
        ledger.reconcile_stale_running(repo_hash, active_ids=_active_ids_for_repo(repo_hash), is_pid_alive_fn=pid_is_alive)
        if (row := ledger.get_bounty(repo_hash, clean_id)) is None:
            raise BountyNotFoundError(clean_id)
        cur_st = str(row.get("status") or "")
        if expected_status and cur_st != expected_status:
            raise InvalidStateError(
                "bounty_state_changed",
                f"Bounty '{clean_id}' is now '{cur_st}', expected '{expected_status}'.",
                extra={"id": clean_id, "status": cur_st, "expectedStatus": expected_status},
            )
        _assert_expected_bounty_revision(ledger, repo_hash, row, expected_revision, expected_attention_id=expected_attention_id)
        resumable = (
            (expected_status,)
            if expected_status
            else (("GATE_BLOCKED", "PAUSED", "READY_TO_MERGE", "AWAITING_TRIAGE") if (allow_reopen or validated_note or annotation_ids) else ("GATE_BLOCKED", "PAUSED"))
        )
        if cur_st not in resumable:
            raise InvalidStateError("bounty_not_blocked", f"Bounty '{clean_id}' cannot be resumed from status '{cur_st}'.", extra={"id": clean_id, "status": cur_st})

        wt_raw = str(row.get("worktree_path") or "").strip()
        is_deferred = cur_st == "PAUSED" and not wt_raw and str(row.get("phase") or "") == "awaiting_manual_approval"
        wt_path: Optional[pathlib.Path] = None
        if not is_deferred:
            if not wt_raw or not (wt_path := pathlib.Path(wt_raw)).is_dir():
                raise BountyError("worktree_missing", f"Worktree for '{clean_id}' is missing; purge and create a new bounty instead.", status_code=409, extra={"id": clean_id})
            if (chk := _run_git(wt_path, ["rev-parse", "--is-inside-work-tree"])).returncode != 0 or chk.stdout.strip().lower() != "true":
                raise BountyError("worktree_invalid", f"Worktree directory for '{clean_id}' is not a valid git worktree.", status_code=409, extra={"id": clean_id})

        max_rec = max([int(r["strike"]) for r in ledger.get_gate_runs(repo_hash, clean_id) if isinstance(r.get("strike"), int) and int(r["strike"]) >= 0], default=-1)
        start_strike = 0 if is_deferred else max(int(row.get("strikes") or 0), max_rec + 1)
        extra_s = additional_strikes if additional_strikes is not None else (1 if resolved_backend == "desktop_native" else 2)
        new_max_s = max(int(row.get("max_strikes") or 2), extra_s) if is_deferred else (start_strike + extra_s)

        bf_raw = str(row.get("bounty_file") or "").strip()
        bounty_path = pathlib.Path(bf_raw).expanduser() if bf_raw else (resolved_repo / ".bounties" / f"{clean_id}.bounty.md")
        if bounty_path.is_file():
            parsed_spec = parse_bounty_file(bounty_path)
        else:
            inv_t: Tuple[str, ...] = ()
            if isinstance(ri := row.get("hard_invariants_json"), str) and ri.strip():
                try:
                    inv_t = tuple(str(x).strip() for x in json.loads(ri) if isinstance(x, str) and x.strip())
                except (json.JSONDecodeError, ValueError, TypeError):
                    inv_t = ()
            parsed_spec = BountySpec(id=clean_id, mode=str(row.get("mode") or "deliver"), max_strikes=max(1, min(MAX_BOUNTY_STRIKES, int(row.get("max_strikes") or 2))), objective=str(row.get("objective") or row.get("title") or clean_id), hard_invariants=inv_t, execution_backend=resolved_backend, matter_code=str(row.get("matter_code") or ""))
            bounty_path = write_bounty_file(resolved_repo, parsed_spec)

        eff_idle = eff_idle_ov if eff_idle_ov is not None else parsed_spec.idle_timeout_sec
        eff_max = eff_max_ov if eff_max_ov is not None else parsed_spec.max_timeout_sec
        resume_spec = dataclasses.replace(parsed_spec, max_strikes=new_max_s, idle_timeout_sec=eff_idle, max_timeout_sec=eff_max, execution_backend=resolved_backend, isolation_mode=isolation_mode or parsed_spec.isolation_mode)

        lcp = get_latest_checkpoint(ledger, repo_hash, clean_id)
        if expected_checkpoint_id is not None:
            if lcp is None or int(lcp["checkpointId"]) != int(expected_checkpoint_id) or lcp.get("resumedAt"):
                raise InvalidStateError(
                    "checkpoint_already_resumed",
                    f"Checkpoint {expected_checkpoint_id} is no longer unresumed; refresh before resuming.",
                    extra={"id": clean_id, "checkpointId": int(expected_checkpoint_id)},
                )
        eff_steering = validated_note
        if not eff_steering and lcp is not None and not lcp.get("resumedAt") and str(lcp.get("steeringNote") or "").strip():
            eff_steering = str(lcp["steeringNote"]).strip()

        resume_ctx = ""
        human_steering_ctx = ""
        ann_fb = ""
        if wt_path is not None:
            ann_fb = collect_and_inject_annotations(ledger, repo_hash, clean_id, next_strike=start_strike, annotation_ids=annotation_ids, worktree_path=wt_path)[1] if (include_open_annotations or annotation_ids) else ""
            resume_ctx, _ = build_seamless_resume_context(wt_path, lcp, steering_note=eff_steering, gate_diagnostics=_build_resume_diagnostics_context(wt_path, row), annotation_feedback=ann_fb)
        elif eff_steering or lcp is not None:
            resume_ctx, _ = build_seamless_resume_context(None, lcp, steering_note=eff_steering)
        # Engine-owned trusted steering channel contains ONLY human instructions & DB annotations (zero worktree diagnostics!)
        trusted_parts: List[str] = []
        if eff_steering:
            trusted_parts.append("## Human Steering Instructions\n" + eff_steering)
        if ann_fb:
            trusted_parts.append(ann_fb)
        human_steering_ctx = "\n\n".join(trusted_parts).strip()

        persisted_ack: Dict[str, Any] = {}
        try:
            if isinstance(oa := json.loads(str(row.get("risk_ack_json") or "{}")), dict) and oa.get("persist") is True:
                persisted_ack = {
                    "rules": list(oa.get("rules") or ()),
                    "paths": list(oa.get("paths") or ()),
                    "signatures": list(oa.get("signatures") or ()),
                    "deletedFiles": list(oa.get("deletedFiles") or ()),
                    "persist": True,
                }
        except (ValueError, TypeError):
            persisted_ack = {}
        ephemeral_ack: Dict[str, Any] = {}
        if isinstance(risk_ack, dict):
            if risk_ack.get("persist") is True:
                persisted_ack = {
                    "rules": sorted(set(persisted_ack.get("rules") or ()) | set(risk_ack.get("rules") or ())),
                    "paths": sorted(set(persisted_ack.get("paths") or ()) | set(risk_ack.get("paths") or ())),
                    "signatures": sorted(set(persisted_ack.get("signatures") or ()) | set(risk_ack.get("signatures") or ())),
                    "deletedFiles": sorted(set(persisted_ack.get("deletedFiles") or ()) | set(risk_ack.get("deletedFiles") or ())),
                    "persist": True,
                }
            else:
                ephemeral_ack = {
                    "rules": sorted(set(risk_ack.get("rules") or ())),
                    "paths": sorted(set(risk_ack.get("paths") or ())),
                    "signatures": sorted(set(risk_ack.get("signatures") or ())),
                    "deletedFiles": sorted(set(risk_ack.get("deletedFiles") or ())),
                    "oneShot": True,
                    "persist": False,
                }

        now_r = utc_now_iso()
        updated_row = ledger.update_bounty_if_status(
            repo_hash, clean_id, expected_statuses=resumable, status="RUNNING", strikes=start_strike, max_strikes=new_max_s,
            owner_pid=os.getpid(), active_pgid=None, phase="queued", run_started_at=now_r, heartbeat_at=now_r, heartbeat_source="spawn",
            stop_reason="", stdout_bytes=0, stderr_bytes=0,
            idle_timeout_sec=eff_idle if eff_idle is not None else DEFAULT_IDLE_TIMEOUT_SEC,
            max_timeout_sec=eff_max if eff_max is not None else DEFAULT_MAX_TIMEOUT_SEC,
            execution_backend=resolved_backend, risk_ack_json=json.dumps(persisted_ack, ensure_ascii=False),
            summary_line=f"Resuming attempt {min(start_strike + 1, max(1, new_max_s))}/{new_max_s}", updated_at=now_r,
        )
        if updated_row is None:
            raise InvalidStateError("bounty_state_changed", f"Bounty '{clean_id}' changed state before resume could start.", extra={"id": clean_id})

        pending_cp_id = int(lcp["checkpointId"]) if (lcp is not None and not lcp.get("resumedAt")) else None
        active_run = _register_active_run(repo_hash, clean_id)
        resume_wt = {"worktree_path": str(wt_path), "branch_name": str(row.get("branch_name") or ""), "base_commit": str(row.get("base_commit") or "")} if wt_path else None

    effective_run_ack = ephemeral_ack or (persisted_ack if persisted_ack else None)
    run_call = lambda: run_bounty_file(
        resolved_repo, bounty_path, agent_lens_home=home_dir, runner_cmd=runner_cmd, proc_runner=proc_runner,
        idle_timeout_sec=eff_idle, max_timeout_sec=eff_max, execution_backend=resolved_backend,
        desktop_poll_interval_sec=desktop_poll_interval_sec, desktop_startup_grace_sec=desktop_startup_grace_sec,
        desktop_settle_delay_sec=desktop_settle_delay_sec, gemini_dir=gemini_dir, _pre_registered=True,
        _active_run=active_run, _resume_worktree=resume_wt, _start_strike=start_strike, _resume_max_strikes=new_max_s,
        _resume_context=resume_ctx or None, _human_steering_context=human_steering_ctx or None, _spec_override=resume_spec, _risk_ack=effective_run_ack, isolation_mode=isolation_mode,
        _consume_checkpoint_id=pending_cp_id, _consume_steering_note=eff_steering,
        _close_attention_on_launch=True, _close_attention_ids=_close_attention_ids,
        _close_attention_status=_close_attention_status, _close_attention_disposition=_close_attention_disposition,
    )
    if run_sync:
        return run_call()
    _spawn_bounty_worker(ledger=ledger, repo_root=resolved_repo, repo_hash=repo_hash, home_dir=home_dir, bounty_id=clean_id, active_run=active_run, thread_name=f"bounty-resume-{clean_id}", extra_paths=(str(home_dir), str(resolved_repo), str(wt_path)), run_fn=run_call)
    return {"ok": True, "deferredAttentionClose": True, "bounty": ledger.to_public_card(updated_row), "metrics": ledger.compute_metrics(repo_hash)}

def _resolve_effective_protected_paths(resolved_repo: pathlib.Path, bounty_file_str: str = "") -> Tuple[str, ...]:
    try:
        mpaths = load_manifest(resolved_repo).protected_paths
    except BountyError:
        mpaths = ()
    spaths: Optional[Tuple[str, ...]] = None
    if bounty_file_str and (bfp := pathlib.Path(bounty_file_str)).is_file():
        try:
            spaths = parse_bounty_file(bfp).protected_paths
        except BountyError:
            spaths = None
    return merge_protected_paths(mpaths, spaths) if mpaths else (spaths or ())


def _safe_kill_child_pgid(pgid: Any, *, owner_pid: Optional[int] = None, owner_pgrp: Optional[int] = None, grace_sec: float = 1.5) -> bool:
    if isinstance(pgid, bool) or not isinstance(pgid, int) or pgid <= 1:
        return False
    try:
        caller_pgrp = os.getpgrp()
    except OSError:
        caller_pgrp = -1
    if pgid in (os.getpid(), caller_pgrp) or (owner_pid and not isinstance(owner_pid, bool) and pgid == owner_pid) or (owner_pgrp and not isinstance(owner_pgrp, bool) and pgid == owner_pgrp):
        return False
    if _pgid_is_alive(pgid):
        _terminate_process_group(pgid, None, grace_sec=grace_sec)
        return True
    return False


def _load_row_spec(bounty_file_str: str) -> Optional[BountySpec]:
    if bounty_file_str and (bfp := pathlib.Path(bounty_file_str)).is_file():
        try:
            return parse_bounty_file(bfp)
        except BountyError:
            return None
    return None


def _owner_pgrp(pid_raw: Any) -> Tuple[Optional[int], Optional[int]]:
    if isinstance(pid_raw, bool) or not isinstance(pid_raw, int) or pid_raw <= 1:
        return None, None
    try:
        return pid_raw, os.getpgid(pid_raw)
    except OSError:
        return pid_raw, None


def merge_bounty(
    repo_root: pathlib.Path, bounty_id: str, *, agent_lens_home: Optional[pathlib.Path] = None,
    gate_timeout_sec: Optional[float] = None, runner_cmd: Optional[str] = None,
    proc_runner: Optional[ProcessGroupRunner] = None, schedule_downstream_sync: bool = False,
    expected_revision: Optional[str] = None, expected_attention_id: Optional[str] = None,
) -> Dict[str, Any]:
    resolved_repo, home_dir, clean_id = resolve_repo_root(repo_root), resolve_agent_lens_home(agent_lens_home), sanitize_bounty_id(bounty_id)
    repo_hash, ledger = compute_repo_hash(resolved_repo), BountyLedger(home_dir)
    eff_gate_timeout = float(gate_timeout_sec) if gate_timeout_sec is not None else float(os.environ.get("AGENT_LENS_GATE_TIMEOUT", str(DEFAULT_GATE_TIMEOUT_SEC)))

    tmp_wt: Optional[pathlib.Path] = None
    tmp_branch = repo_head = rebased_commit = deliver_gate_cmd = bounty_file_str = ""
    orig_head_c = orig_wt_str = orig_branch_name = orig_updated_at = effective_expected_rev = ""
    orig_open_attn_sig: Tuple[Tuple[str, str, str], ...] = ()
    effective_protected: Tuple[str, ...] = ()
    recorded_strikes, recorded_max_strikes = 0, 2
    fast_res: Optional[Dict[str, Any]] = None

    def _open_attn_snapshot() -> Tuple[Tuple[str, str, str], ...]:
        with ledger._connect() as conn:
            return tuple(
                (str(r["attention_id"]), str(r["rule_id"] or ""), str(r["evidence_json"] or ""))
                for r in conn.execute(
                    "SELECT attention_id, rule_id, evidence_json FROM attention_items "
                    "WHERE repo_hash = ? AND bounty_id = ? AND status = 'open' ORDER BY attention_id ASC",
                    (repo_hash, clean_id),
                ).fetchall()
            )

    with repo_transition_lock(home_dir, repo_hash):
        if (row := ledger.get_bounty(repo_hash, clean_id)) is None:
            raise BountyNotFoundError(clean_id)
        _assert_expected_bounty_revision(ledger, repo_hash, row, expected_revision, expected_attention_id=expected_attention_id)
        orig_open_attn_sig = _open_attn_snapshot()
        if row["mode"] == "explore":
            raise ExploreMergeForbiddenError(clean_id)
        if row["status"] != "READY_TO_MERGE":
            raise InvalidStateError("bounty_not_ready_to_merge", f"Bounty '{clean_id}' is in status {row['status']}; only READY_TO_MERGE can be merged.", extra={"status": row["status"]})
        manifest = load_manifest(resolved_repo)
        bounty_file_str = str(row.get("bounty_file") or "").strip()
        spec = _load_row_spec(bounty_file_str)
        effective_protected = merge_protected_paths(manifest.protected_paths, spec.protected_paths if spec else None)
        deliver_gate_cmd = spec.oracle_cmd if (spec and spec.oracle_cmd) else manifest.merge_gate_cmd
        recorded_strikes, recorded_max_strikes = int(row.get("strikes") or 0), int(row.get("max_strikes") or 2)
        wt_path, branch_name, head_c, base_c = pathlib.Path(row["worktree_path"]), str(row["branch_name"]), str(row["head_commit"]), str(row["base_commit"])
        orig_head_c, orig_wt_str, orig_branch_name = head_c, str(row["worktree_path"]), branch_name
        orig_updated_at = str(row.get("updated_at") or "")
        effective_expected_rev = str(expected_revision or "").strip() or compute_bounty_row_revision(repo_hash, row)
        repo_head = _run_git(resolved_repo, ["rev-parse", "HEAD"], check=True).stdout.strip()
        if not head_c or head_c == base_c:
            raise BountyError("nothing_to_merge", "Bounty worktree has no commit changes to merge.", status_code=409)
        if wt_path.is_dir() and (sym := verify_no_escaping_symlinks(wt_path, protected_paths=effective_protected, repo_root=resolved_repo)):
            raise BountyError("sandbox_symlink_escape", f"Cannot merge bounty with escaping symlinks: {', '.join(sym[:4])}", status_code=409, extra={"violations": sym[:10]})

        if repo_head == base_c:
            merge_sha = merge_worktree_to_repo(repo_root=resolved_repo, worktree_path=wt_path, branch_name=branch_name, head_commit=head_c, base_commit=base_c, protected_paths=effective_protected, agent_lens_home=home_dir, repo_hash=repo_hash, bounty_id=clean_id)
            now_iso = utc_now_iso()
            updated = ledger.update_bounty_if_status(repo_hash, clean_id, expected_statuses=("READY_TO_MERGE",), status="MERGED", owner_pid=None, active_pgid=None, merge_commit_sha=merge_sha, decided_at=now_iso, summary_line=f"Merged {merge_sha[:8]}", updated_at=now_iso)
            if updated is None:
                cs = str((ledger.get_bounty(repo_hash, clean_id) or {}).get("status") or "UNKNOWN")
                raise InvalidStateError("bounty_not_ready_to_merge", f"Bounty '{clean_id}' transitioned to {cs} before merge commit finalized.", extra={"status": cs})
            close_attention_items_for_bounty(ledger, repo_hash, clean_id, status="approved", disposition="merge")
            fast_res = {"ok": True, "bounty": ledger.to_public_card(updated), "mergeCommitSha": merge_sha, "metrics": ledger.compute_metrics(repo_hash)}
        else:
            sfx, sid = secrets.token_hex(4), (clean_id or wt_path.name or "bounty").replace("/", "-")
            tmp_branch, tmp_wt = f"bounty/merge-verify/{sid}-{sfx}", home_dir / "worktrees" / repo_hash / f".merge-verify-{sid}-{sfx}"
            tmp_wt.parent.mkdir(parents=True, exist_ok=True)
            try:
                _run_git(resolved_repo, ["worktree", "add", "-b", tmp_branch, str(tmp_wt), repo_head], check=True)
                _ensure_worktree_git_excludes(tmp_wt)
                cp = _run_git(tmp_wt, [*_git_identity_flags(resolved_repo), "cherry-pick", head_c])
                if cp.returncode != 0:
                    _run_git(tmp_wt, ["cherry-pick", "--abort"])
                    raise BountyError("merge_conflict", f"Linear cherry-pick conflict: {(cp.stderr or cp.stdout).strip()[:400]}", status_code=409)
                rebased_commit = _run_git(tmp_wt, ["rev-parse", "HEAD"], check=True).stdout.strip()
                rp = _run_git(tmp_wt, ["rev-list", "--parents", "-n", "1", rebased_commit], check=True).stdout.strip().split()
                if len(rp) != 2 or rp[1] != repo_head:
                    raise BountyError("non_linear_merge", f"Expected 1-parent rebased commit on {repo_head[:8]}, got: {' '.join(rp)}", status_code=500)
                ok_t, off = verify_no_protected_tamper(tmp_wt, repo_head, effective_protected)
                if not ok_t:
                    raise BountyError("merge_anti_tamper", f"Rebased commit modifies protected paths: {', '.join(off)}", status_code=409)
                if (rsym := verify_no_escaping_symlinks(tmp_wt, protected_paths=effective_protected, repo_root=resolved_repo)):
                    raise BountyError("sandbox_symlink_escape", f"Rebased commit contains escaping symlinks: {', '.join(rsym[:4])}", status_code=409, extra={"violations": rsym[:10]})
                _link_repo_node_modules(resolved_repo, tmp_wt)
                _ensure_safe_worktree_artifacts_dir(tmp_wt, create_logs=False)
                clean_ignored_worktree_artifacts(tmp_wt, protected_paths=effective_protected)
                if effective_protected:
                    lock_protected_paths(tmp_wt, effective_protected)
            except BaseException:
                purge_worktree(repo_root=resolved_repo, worktree_path=tmp_wt, branch_name=tmp_branch, protected_paths=effective_protected)
                raise

    if fast_res is not None:
        if (sched := _schedule_ready_downstream(resolved_repo, repo_hash, home_dir, clean_id, runner_cmd=runner_cmd, proc_runner=proc_runner, run_sync=schedule_downstream_sync)):
            fast_res["scheduledDownstream"] = sched
        return fast_res

    assert tmp_wt is not None
    try:
        art = _ensure_safe_worktree_artifacts_dir(tmp_wt, create_logs=False)
        genv = {
            **_clean_git_env(), "BOUNTY_FILE": bounty_file_str, "BOUNTY_ID": clean_id, "BOUNTY_MODE": "deliver",
            "BOUNTY_STRIKE": str(recorded_strikes), "GATE_DIAGNOSTICS_FILE": str(art / "gate_diagnostics.txt"),
            "GATE_REPORT_FILE": str(art / "last_gate_report.json"), "GATE_BASE_REF": resolve_gate_base_ref(tmp_wt, repo_head),
            "GATE_PROTECTED_PATHS": json.dumps(list(effective_protected)), "AGENT_LENS_NONINTERACTIVE": "1",
            "AGENT_LENS_REPO": str(resolved_repo), "AGENT_LENS_HOME": str(home_dir), "PYTHONDONTWRITEBYTECODE": "1",
        }
        gres = ProcessGroupRunner().run_shell(deliver_gate_cmd, cwd=tmp_wt, env=genv, timeout_sec=eff_gate_timeout)
        passed = gres.exit_code == 0 and not gres.timed_out
        reason = f"Rebased merge gate passed on {rebased_commit[:8]}" if passed else (f"merge_rebase_gate timed out after {eff_gate_timeout:.0f}s" if gres.timed_out else _summarize_failure_reason("merge_rebase_gate", gres.exit_code, gres.stderr, gres.stdout))
        now_iso, r_strike = utc_now_iso(), min(recorded_strikes, max(0, recorded_max_strikes - 1))
        diag = _build_diagnostics_text(bounty_id=clean_id, strike=r_strike, max_strikes=recorded_max_strikes, stage="merge_rebase_gate", exit_code=gres.exit_code, reason=reason, gate_cmd=deliver_gate_cmd, gate_stdout=gres.stdout, gate_stderr=gres.stderr, runner_exit_code=0, runner_stderr="")
        rep_json = json.dumps(GateReport(clean_id, r_strike, "merge_rebase_gate", passed, gres.exit_code, reason, deliver_gate_cmd, gres.duration_ms, diag, now_iso).to_dict(), ensure_ascii=False, indent=2)
        prior = ledger.get_latest_gate_run(repo_hash, clean_id)
        p_out = str(prior["raw_stdout"]) if (passed and prior and prior.get("raw_stdout")) else ""
        r_blk = f"=== merge_rebase_gate (exit {gres.exit_code}) ===\n{gres.stdout}"
        ledger.record_gate_run(
            repo_hash=repo_hash, bounty_id=clean_id, strike=r_strike, stage="merge_rebase_gate", command=deliver_gate_cmd,
            exit_code=gres.exit_code, passed=passed, reason=reason, duration_ms=gres.duration_ms, diagnostics=diag,
            raw_stdout=_clip_tail(f"{p_out}\n{r_blk}".strip() if p_out else r_blk, _MAX_LOG_CHARS),
            raw_stderr=_clip_tail(gres.stderr, _MAX_LOG_CHARS), stack_trace=_extract_stack_trace(gres.stderr, gres.stdout),
            transcript=f"[merge_rebase_gate] rebased={rebased_commit[:8]} exit={gres.exit_code} passed={passed}", report_json=rep_json, created_at=now_iso,
        )
        if not passed:
            raise BountyError("merge_rebase_gate_failed", f"Target HEAD moved and rebased commit failed deliver gate (exit {gres.exit_code}): {sanitize_summary_line(reason, max_len=200, extra_paths=(str(tmp_wt), str(home_dir), str(resolved_repo)))}", status_code=409, extra={"exitCode": gres.exit_code, "rebasedCommit": rebased_commit})

        with repo_transition_lock(home_dir, repo_hash):
            if (rnow := ledger.get_bounty(repo_hash, clean_id)) is None:
                raise BountyNotFoundError(clean_id)
            if rnow["status"] != "READY_TO_MERGE":
                raise InvalidStateError("bounty_not_ready_to_merge", f"Bounty '{clean_id}' transitioned to {rnow['status']} before merge commit finalized.", extra={"status": rnow["status"]})
            if (
                str(rnow.get("head_commit") or "") != orig_head_c
                or str(rnow.get("worktree_path") or "") != orig_wt_str
                or str(rnow.get("branch_name") or "") != orig_branch_name
                or int(rnow.get("strikes") or 0) != recorded_strikes
                or str(rnow.get("updated_at") or "") != orig_updated_at
                or _open_attn_snapshot() != orig_open_attn_sig
            ):
                raise InvalidStateError(
                    "revision_conflict",
                    f"Bounty '{clean_id}' changed while merge re-verification was running; refresh and retry Merge.",
                    extra={"id": clean_id, "headCommit": str(rnow.get("head_commit") or ""), "expectedHeadCommit": orig_head_c},
                )
            _assert_expected_bounty_revision(ledger, repo_hash, rnow, effective_expected_rev, expected_attention_id=expected_attention_id)
            if _run_git(resolved_repo, ["rev-parse", "HEAD"], check=True).stdout.strip() != repo_head:
                raise BountyError("merge_head_moved", "Target repository HEAD advanced during merge re-verification; please retry Merge.", status_code=409)
            merge_sha = merge_worktree_to_repo(repo_root=resolved_repo, worktree_path=pathlib.Path(rnow["worktree_path"]), branch_name=str(rnow["branch_name"]), head_commit=rebased_commit, base_commit=repo_head, protected_paths=effective_protected, agent_lens_home=home_dir, repo_hash=repo_hash, bounty_id=clean_id)
            f_iso = utc_now_iso()
            updated = ledger.update_bounty_if_status(repo_hash, clean_id, expected_statuses=("READY_TO_MERGE",), status="MERGED", owner_pid=None, active_pgid=None, merge_commit_sha=merge_sha, last_gate_report_json=rep_json, decided_at=f_iso, summary_line=f"Merged {merge_sha[:8]}", updated_at=f_iso)
            if updated is None:
                cs = str((ledger.get_bounty(repo_hash, clean_id) or {}).get("status") or "UNKNOWN")
                raise InvalidStateError("bounty_not_ready_to_merge", f"Bounty '{clean_id}' transitioned to {cs} before merge commit finalized.", extra={"status": cs})
            close_attention_items_for_bounty(ledger, repo_hash, clean_id, status="approved", disposition="merge")
            mres: Dict[str, Any] = {"ok": True, "bounty": ledger.to_public_card(updated), "mergeCommitSha": merge_sha, "metrics": ledger.compute_metrics(repo_hash)}
        if (sched := _schedule_ready_downstream(resolved_repo, repo_hash, home_dir, clean_id, runner_cmd=runner_cmd, proc_runner=proc_runner, run_sync=schedule_downstream_sync)):
            mres["scheduledDownstream"] = sched
        return mres
    finally:
        with repo_transition_lock(home_dir, repo_hash):
            purge_worktree(repo_root=resolved_repo, worktree_path=tmp_wt, branch_name=tmp_branch, protected_paths=effective_protected)


def purge_bounty(
    repo_root: pathlib.Path,
    bounty_id: str,
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
    expected_statuses: Optional[Sequence[str]] = None,
    expected_revision: Optional[str] = None,
    expected_attention_id: Optional[str] = None,
) -> Dict[str, Any]:
    resolved_repo, home_dir, clean_id = resolve_repo_root(repo_root), resolve_agent_lens_home(agent_lens_home), sanitize_bounty_id(bounty_id)
    repo_hash, ledger = compute_repo_hash(resolved_repo), BountyLedger(home_dir)

    with repo_transition_lock(home_dir, repo_hash):
        if (row := ledger.get_bounty(repo_hash, clean_id)) is None:
            raise BountyNotFoundError(clean_id)
        if expected_statuses is not None and str(row["status"]) not in set(expected_statuses):
            raise InvalidStateError(
                "bounty_state_changed",
                f"Bounty '{clean_id}' is now '{row['status']}', expected one of {list(expected_statuses)}.",
                extra={"id": clean_id, "status": row["status"]},
            )
        _assert_expected_bounty_revision(ledger, repo_hash, row, expected_revision, expected_attention_id=expected_attention_id)
        if row["status"] in ("MERGED", "REVERTED"):
            raise InvalidStateError("cannot_purge_merged_bounty", f"Bounty '{clean_id}' is already {row['status']}; use Revert instead.", extra={"status": row["status"]})
        rec_pgid, rec_owner = row.get("active_pgid"), row.get("owner_pid")
        if row["status"] == "PURGED":
            updated = row
        else:
            now_iso = utc_now_iso()
            allowed_for_purge = tuple(expected_statuses) if expected_statuses is not None else ("PENDING", "RUNNING", "PAUSED", "READY_TO_MERGE", "AWAITING_TRIAGE", "GATE_BLOCKED")
            updated = ledger.update_bounty_if_status(
                repo_hash, clean_id, expected_statuses=allowed_for_purge,
                status="PURGED", owner_pid=None, active_pgid=None, decided_at=row.get("decided_at") or now_iso,
                summary_line="Purged worktree", updated_at=now_iso, **({"ready_at": now_iso} if not row.get("ready_at") else {}),
            )
            if updated is None:
                ref = ledger.get_bounty(repo_hash, clean_id)
                if ref is not None and ref["status"] == "PURGED" and expected_statuses is None:
                    updated = ref
                else:
                    cs = str((ref or {}).get("status") or "UNKNOWN")
                    raise InvalidStateError("bounty_state_changed" if expected_statuses is not None else "cannot_purge_merged_bounty", f"Bounty '{clean_id}' is now {cs}.", extra={"status": cs})

    if (arun := _get_active_run(repo_hash, clean_id)) is not None:
        arun.cancel_event.set()
        with arun.lock:
            p_kill, g_kill = arun.active_proc, arun.active_pgid
        if p_kill is not None or g_kill is not None:
            _terminate_process_group(g_kill, p_kill, grace_sec=1.5)
        arun.done_event.wait(timeout=3.0)

    latest_arch = ledger.get_bounty(repo_hash, clean_id) or updated
    if _normalize_concrete_backend(latest_arch.get("execution_backend")) == "desktop_native" and (conv_id := str(latest_arch.get("session_id") or "").strip()):
        if (dc := ConversationServiceClient.from_env()) is not None:
            try:
                dc.update_conversation(conv_id, {"archived": True}, timeout_sec=3.0)
            except ConversationServiceError as exc:
                _LOGGER.debug("Best-effort archive failed for %s: %s", conv_id, exc.message)

    opid, opgrp = _owner_pgrp(rec_owner)
    _safe_kill_child_pgid(rec_pgid, owner_pid=opid, owner_pgrp=opgrp, grace_sec=1.5)
    if opid is not None and opid != os.getpid() and pid_is_alive(opid):
        deadline, last_pgid = time.monotonic() + 0.3, rec_pgid
        while pid_is_alive(opid) and time.monotonic() < deadline:
            if (mid := ledger.get_bounty(repo_hash, clean_id)) and (mpg := mid.get("active_pgid")) and mpg != last_pgid:
                _safe_kill_child_pgid(mpg, owner_pid=opid, owner_pgrp=opgrp, grace_sec=0.5)
                last_pgid = mpg
            time.sleep(0.05)

    with repo_transition_lock(home_dir, repo_hash):
        lrow = ledger.get_bounty(repo_hash, clean_id) or updated
        if lrow.get("active_pgid") is not None or lrow.get("owner_pid") is not None:
            lrow = ledger.update_bounty_if_status(repo_hash, clean_id, expected_statuses=("PURGED",), owner_pid=None, active_pgid=None) or lrow
        prot = _resolve_effective_protected_paths(resolved_repo, str(lrow.get("bounty_file") or "").strip())
        wt_s, br_s = str(lrow.get("worktree_path") or "").strip(), str(lrow.get("branch_name") or "").strip() or f"bounty/{lrow['mode']}/{clean_id}"
        fb_wt = home_dir / "worktrees" / repo_hash / clean_id
        if wt_s:
            purge_worktree(repo_root=resolved_repo, worktree_path=pathlib.Path(wt_s), branch_name=br_s, protected_paths=prot)
        if fb_wt.exists() or not wt_s:
            purge_worktree(repo_root=resolved_repo, worktree_path=fb_wt, branch_name=br_s, protected_paths=prot)

        ab, ra = home_dir / "artifacts", home_dir / "artifacts" / repo_hash
        raw_ad = ra / clean_id
        try:
            if not (ab.is_symlink() or ra.is_symlink()):
                if raw_ad.is_symlink():
                    raw_ad.unlink()
                elif raw_ad.is_dir():
                    exp_root = os.path.realpath(str(home_dir)).rstrip(os.sep) + os.sep + "artifacts"
                    res_t = os.path.realpath(str(raw_ad)).rstrip(os.sep)
                    if os.path.dirname(res_t) == exp_root + os.sep + repo_hash and res_t.startswith(exp_root + os.sep):
                        shutil.rmtree(res_t, ignore_errors=True)
        except OSError as exc:
            _LOGGER.debug("Artifact cleanup skipped for %s: %s", clean_id, exc)

        final_row = ledger.get_bounty(repo_hash, clean_id) or lrow
        with ledger._tx_immediate() as conn:
            conn.execute("DELETE FROM bounty_leases WHERE repo_hash = ? AND bounty_id = ?", (repo_hash, clean_id))
        close_attention_items_for_bounty(ledger, repo_hash, clean_id, status="terminated", disposition="purge")
        propagate_upstream_failure(ledger, repo_hash, clean_id, failed_status="PURGED", stage="purged", reason=f"Upstream {clean_id} was purged")
        return {"ok": True, "bounty": ledger.to_public_card(final_row), "metrics": ledger.compute_metrics(repo_hash)}


def revert_bounty(repo_root: pathlib.Path, bounty_id: str, *, agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    resolved_repo, home_dir, clean_id = resolve_repo_root(repo_root), resolve_agent_lens_home(agent_lens_home), sanitize_bounty_id(bounty_id)
    repo_hash, ledger = compute_repo_hash(resolved_repo), BountyLedger(home_dir)
    with repo_transition_lock(home_dir, repo_hash):
        if (row := ledger.get_bounty(repo_hash, clean_id)) is None:
            raise BountyNotFoundError(clean_id)
        merge_sha = str(row.get("merge_commit_sha") or "").strip()
        if row["status"] != "MERGED" or not merge_sha:
            raise InvalidStateError("bounty_not_merged", f"Bounty '{clean_id}' cannot be reverted from status {row['status']}.", extra={"status": row["status"]})
        revert_sha = revert_merge_commit(resolved_repo, merge_sha)
        now_iso = utc_now_iso()
        updated = ledger.update_bounty_if_status(repo_hash, clean_id, expected_statuses=("MERGED",), status="REVERTED", owner_pid=None, active_pgid=None, reverted_at=now_iso, summary_line=f"Reverted {merge_sha[:8]}", updated_at=now_iso)
        if updated is None:
            cs = str((ledger.get_bounty(repo_hash, clean_id) or {}).get("status") or "UNKNOWN")
            raise InvalidStateError("bounty_not_merged", f"Bounty '{clean_id}' cannot be reverted from status {cs}.", extra={"status": cs})
        propagate_upstream_failure(ledger, repo_hash, clean_id, failed_status="REVERTED", stage="reverted", reason=f"Upstream {clean_id} was reverted")
        return {"ok": True, "bounty": ledger.to_public_card(updated), "revertCommitSha": revert_sha, "metrics": ledger.compute_metrics(repo_hash)}


def archive_impossible_bounty(repo_root: pathlib.Path, bounty_id: str, *, cleanup_worktree: bool = True, agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    resolved_repo, home_dir, clean_id = resolve_repo_root(repo_root), resolve_agent_lens_home(agent_lens_home), sanitize_bounty_id(bounty_id)
    repo_hash, ledger = compute_repo_hash(resolved_repo), BountyLedger(home_dir)
    with repo_transition_lock(home_dir, repo_hash):
        if (row := ledger.get_bounty(repo_hash, clean_id)) is None:
            raise BountyNotFoundError(clean_id)
        if row["status"] != "GATE_BLOCKED":
            raise InvalidStateError("bounty_not_gate_blocked", f"Only GATE_BLOCKED bounties can be archived to IMPOSSIBLE.md (current: {row['status']}).", extra={"status": row["status"]})
        if bool(row.get("impossible_archived")):
            return {
                "ok": True,
                "bounty": ledger.to_public_card(row),
                "impossiblePath": str(resolved_repo / "IMPOSSIBLE.md"),
                "alreadyArchived": True,
                "metrics": ledger.compute_metrics(repo_hash),
            }
        last_rep, invs = {}, []
        try:
            if isinstance(p := json.loads(str(row.get("last_gate_report_json") or "{}")), dict):
                last_rep = p
        except (json.JSONDecodeError, ValueError):
            last_rep = {}
        try:
            if isinstance(pi := json.loads(str(row.get("hard_invariants_json") or "[]")), list):
                invs = [str(x) for x in pi]
        except (json.JSONDecodeError, ValueError):
            invs = []
        now_iso = utc_now_iso()
        entry = "\n".join([
            f"## {clean_id} ({row['mode']})", f"- Archived At: `{now_iso}`", f"- Strikes: `{row['strikes']}/{row['max_strikes']}`",
            f"- Gate Stage: `{last_rep.get('stage', 'unknown')}`", f"- Exit Code: `{last_rep.get('exitCode', 'unknown')}`",
            f"- Reason: {last_rep.get('reason') or row.get('summary_line') or 'Gate blocked'}", "",
            "### Objective", str(row.get("objective") or "").strip() or "(none)", "",
            "### Hard Invariants", *([f"- {i}" for i in invs] or ["- (none)"]), "",
        ])
        imp_path = resolved_repo / "IMPOSSIBLE.md"
        if not imp_path.exists():
            imp_path.write_text("# Impossible Bounties Archive\n\n" + entry, encoding="utf-8")
        else:
            ex = imp_path.read_text(encoding="utf-8", errors="replace")
            imp_path.write_text(ex + ("\n\n" if ex and not ex.endswith("\n\n") else "") + entry, encoding="utf-8")
        if cleanup_worktree and (wt_s := str(row.get("worktree_path") or "").strip()):
            purge_worktree(repo_root=resolved_repo, worktree_path=pathlib.Path(wt_s), branch_name=str(row.get("branch_name") or ""), protected_paths=_resolve_effective_protected_paths(resolved_repo, str(row.get("bounty_file") or "").strip()))
        updated = ledger.update_bounty_if_status(repo_hash, clean_id, expected_statuses=("GATE_BLOCKED",), impossible_archived=1, owner_pid=None, active_pgid=None, summary_line="Archived to IMPOSSIBLE.md", updated_at=now_iso)
        if updated is None:
            cs = str((ledger.get_bounty(repo_hash, clean_id) or {}).get("status") or "UNKNOWN")
            raise InvalidStateError("bounty_not_gate_blocked", f"Only GATE_BLOCKED bounties can be archived to IMPOSSIBLE.md (current: {cs}).", extra={"status": cs})
        return {"ok": True, "bounty": ledger.to_public_card(updated), "impossiblePath": str(imp_path), "metrics": ledger.compute_metrics(repo_hash)}


def open_bounty_in_antigravity(repo_root: pathlib.Path, bounty_id: str, *, app_name: str = "Antigravity", agent_lens_home: Optional[pathlib.Path] = None, opener_fn: Optional[Callable[[pathlib.Path, str], None]] = None) -> Dict[str, Any]:
    resolved_repo, home_dir, clean_id = resolve_repo_root(repo_root), resolve_agent_lens_home(agent_lens_home), sanitize_bounty_id(bounty_id)
    repo_hash, ledger = compute_repo_hash(resolved_repo), BountyLedger(home_dir)
    clean_app = str(app_name or "Antigravity").strip() or "Antigravity"
    if any(ch in clean_app for ch in ("\x00", "/", "\\")) or len(clean_app) > 64:
        raise BountyParseError(f"Invalid editor application name: {app_name!r}")

    with repo_transition_lock(home_dir, repo_hash):
        if (row := ledger.get_bounty(repo_hash, clean_id)) is None:
            raise BountyNotFoundError(clean_id)
        if row["status"] in ("MERGED", "PURGED", "REVERTED"):
            raise InvalidStateError("worktree_unavailable", f"Bounty '{clean_id}' is {row['status']}; its isolated worktree has already been closed.", extra={"status": row["status"]})
        wt_s = str(row.get("worktree_path") or "").strip()
        if not wt_s or not (wt_path := pathlib.Path(wt_s)).is_dir() or not _is_within_dir(wt_path, home_dir / "worktrees" / repo_hash):
            raise InvalidStateError("worktree_missing", f"Isolated worktree for bounty '{clean_id}' is no longer present on disk.", extra={"status": row["status"]})
        _ensure_worktree_git_excludes(wt_path)
        _link_repo_node_modules(resolved_repo, wt_path)
        _ensure_safe_worktree_artifacts_dir(wt_path, create_logs=False)
        bc = str(row.get("base_commit") or "").strip()
        if bc:
            restore_legacy_injected_hooks(wt_path, bc)
        if not (wt_path / ".agents" / "hooks.json").is_file():
            _run_git(wt_path, ["checkout", bc, "--", ".agents/hooks.json"]) if (bc and _path_exists_in_commit(wt_path, bc, ".agents/hooks.json")) else _write_worktree_hooks(wt_path)
        eff_prot = _resolve_effective_protected_paths(resolved_repo, str(row.get("bounty_file") or "").strip()) if row["mode"] == "deliver" else ()
        if eff_prot:
            lock_protected_paths(wt_path, eff_prot)
        hinfo = _write_worktree_handoff(resolved_repo=resolved_repo, worktree_path=wt_path, row=row, effective_protected=eff_prot)
        if hinfo.get("sessionId") and not row.get("session_id"):
            row = ledger.update_bounty(repo_hash, clean_id, session_id=str(hinfo["sessionId"])) or row

    custom_cmd = os.environ.get("AGENT_LENS_EDITOR_CMD", "").strip()
    if opener_fn is not None:
        opener_fn(wt_path, clean_app)
    elif custom_cmd:
        try:
            proc = subprocess.run(["/bin/sh", "-c", custom_cmd], cwd=str(wt_path), env={**_clean_git_env(), "BOUNTY_ID": clean_id, "BOUNTY_WORKTREE_PATH": str(wt_path), "BOUNTY_EDITOR_APP": clean_app}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15.0)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BountyError("editor_open_failed", f"Custom editor launcher failed: {exc}", status_code=500) from exc
        if proc.returncode != 0:
            raise BountyError("editor_open_failed", f"Custom editor launcher exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:300]}", status_code=500)
    else:
        launched, last_err = False, ""
        launch_cmds = [*([["open", "-a", clean_app, str(wt_path)]] if (sys.platform == "darwin" and shutil.which("open")) else []), *([[ab, str(wt_path)]] if (clean_app.lower() == "antigravity" and (ab := shutil.which("agy"))) else [])]
        for lcmd in launch_cmds:
            try:
                p = subprocess.run(lcmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15.0)
                if p.returncode == 0:
                    launched = True
                    break
                last_err = (p.stderr or p.stdout).strip()[:300]
            except (OSError, subprocess.TimeoutExpired) as exc:
                last_err = str(exc)[:300]
        if not launched:
            raise BountyError("editor_open_failed", f"Failed to open isolated worktree in {clean_app}{f': {last_err}' if last_err else ''}", status_code=500)

    return {
        "ok": True, "bounty": ledger.to_public_card(row), "worktreePath": str(wt_path), "appName": clean_app,
        "executionBackend": hinfo.get("executionBackend") or _normalize_concrete_backend(row.get("execution_backend")),
        "handoffPath": hinfo.get("handoffPath") or str(wt_path / ".gate_artifacts" / "HANDOFF.md"),
        "handoffPrompt": hinfo.get("handoffPrompt") or "", "gateFixPrompt": hinfo.get("gateFixPrompt") or "",
        "cliResumeCommand": hinfo.get("cliResumeCommand") or "", "sessionId": hinfo.get("sessionId"), "metrics": ledger.compute_metrics(repo_hash),
    }


def verify_bounty(repo_root: pathlib.Path, bounty_id: str, *, agent_lens_home: Optional[pathlib.Path] = None, proc_runner: Optional[ProcessGroupRunner] = None, gate_timeout_sec: Optional[float] = None) -> Dict[str, Any]:
    resolved_repo, home_dir, clean_id = resolve_repo_root(repo_root), resolve_agent_lens_home(agent_lens_home), sanitize_bounty_id(bounty_id)
    repo_hash, ledger, manifest = compute_repo_hash(resolved_repo), BountyLedger(home_dir), load_manifest(resolved_repo)
    eff_gt = float(gate_timeout_sec) if gate_timeout_sec is not None else float(os.environ.get("AGENT_LENS_GATE_TIMEOUT", str(DEFAULT_GATE_TIMEOUT_SEC)))

    with repo_transition_lock(home_dir, repo_hash):
        ledger.reconcile_stale_running(repo_hash, active_ids=_active_ids_for_repo(repo_hash), is_pid_alive_fn=pid_is_alive)
        if (row := ledger.get_bounty(repo_hash, clean_id)) is None:
            raise BountyNotFoundError(clean_id)
        verifiable = ("GATE_BLOCKED", "PAUSED", "READY_TO_MERGE", "AWAITING_TRIAGE")
        if row["status"] not in verifiable:
            raise InvalidStateError("bounty_not_verifiable", f"Bounty '{clean_id}' cannot be verified from status {row['status']}.", extra={"status": row["status"]})
        wt_s = str(row.get("worktree_path") or "").strip()
        if not wt_s or not (wt_path := pathlib.Path(wt_s)).is_dir() or not _is_within_dir(wt_path, home_dir / "worktrees" / repo_hash):
            raise InvalidStateError("worktree_missing", f"Worktree for bounty '{clean_id}' is not available.", extra={"status": row["status"]})
        bf_str = str(row.get("bounty_file") or "").strip()
        spec = _load_row_spec(bf_str)
        mode, title = str(row["mode"]), str(row.get("title") or (spec.title if spec else clean_id))
        max_s, cur_s = int(row.get("max_strikes") or (spec.max_strikes if spec else 2)), int(row.get("strikes") or 0)
        base_c = str(row.get("base_commit") or "").strip() or _run_git(resolved_repo, ["rev-parse", "HEAD"], check=True).stdout.strip()
        eff_prot = merge_protected_paths(manifest.protected_paths, spec.protected_paths if spec else None)
        gstage, gcmd = ("oracle", spec.oracle_cmd) if (spec and spec.oracle_cmd) else (("spike_smoke", manifest.spike_smoke_cmd) if mode == "explore" else ("merge_gate", manifest.merge_gate_cmd))
        _ensure_worktree_git_excludes(wt_path)
        _link_repo_node_modules(resolved_repo, wt_path)
        _ensure_safe_worktree_artifacts_dir(wt_path, create_logs=False)
        restore_legacy_injected_hooks(wt_path, base_c)
        if mode == "deliver" and eff_prot:
            lock_protected_paths(wt_path, eff_prot)
        active_run, verify_started_iso = _register_active_run(repo_hash, clean_id), utc_now_iso()
        lease_handle: Optional[LeaseHandle] = None
        try:
            lease_handle = claim_lease(ledger, repo_hash, clean_id, allowed_statuses=verifiable, target_status="RUNNING", phase="verifying", is_pid_alive_fn=pid_is_alive, extra_updates={"impossible_archived": 0, "active_pgid": None, "heartbeat_source": "gate", "stop_reason": "", "stdout_bytes": 0, "stderr_bytes": 0, "summary_line": "Verifying worktree against gate"})
            active_run.lease_handle = lease_handle
        except (LeaseContentionError, InvalidStateError):
            _finish_active_run(repo_hash, clean_id, active_run)
            raise

    def _vfenced(**fields: Any) -> Dict[str, Any]:
        assert lease_handle is not None
        return fenced_update_bounty(ledger, repo_hash, clean_id, lease_token=lease_handle.lease_token, lease_epoch=lease_handle.lease_epoch, **fields)

    def _on_pgid(pgid: Optional[int]) -> None:
        try:
            _vfenced(active_pgid=pgid)
        except LeaseFencedError:
            active_run.cancel_event.set()

    def _chk_abort() -> Optional[Dict[str, Any]]:
        if _is_bounty_paused(ledger, repo_hash, clean_id, active_run):
            return _paused_result(ledger, repo_hash, clean_id)
        if _is_bounty_cancelled(ledger, repo_hash, clean_id, active_run):
            return _purged_result(ledger, repo_hash, clean_id)
        return None

    safe_paths = (str(home_dir), str(resolved_repo), str(wt_path))
    try:
        if (ab := _chk_abort()) is not None:
            return ab
        art = _ensure_safe_worktree_artifacts_dir(wt_path, create_logs=True)
        logs_d = art / "logs"
        diag_f, rep_f = art / "gate_diagnostics.txt", art / "last_gate_report.json"
        prior_runs = ledger.get_gate_runs(repo_hash, clean_id)
        v_seq = len(prior_runs) + 1
        v_idx = sum(1 for r in prior_runs if "[manual_verify]" in str(r.get("transcript") or "")) + 1
        rep_strike = min(cur_s, max(0, max_s - 1))
        v_out_log, v_err_log = logs_d / f"verify-{v_seq}.gate.stdout.log", logs_d / f"verify-{v_seq}.gate.stderr.log"
        genv = {**_clean_git_env(), "BOUNTY_FILE": bf_str, "BOUNTY_ID": clean_id, "BOUNTY_MODE": mode, "BOUNTY_STRIKE": str(rep_strike), "GATE_DIAGNOSTICS_FILE": str(diag_f), "GATE_REPORT_FILE": str(rep_f), "GATE_BASE_REF": resolve_gate_base_ref(wt_path, base_c), "GATE_PROTECTED_PATHS": json.dumps(list(eff_prot)), "AGENT_LENS_NONINTERACTIVE": "1", "AGENT_LENS_REPO": str(resolved_repo), "AGENT_LENS_HOME": str(home_dir), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}

        def _on_vhb(hb: Dict[str, Any]) -> None:
            if lease_handle is None or lease_handle.closed:
                return
            try:
                renew_lease(ledger, lease_handle, phase="verifying", heartbeat_source=str(hb.get("source") or "gate"), stdout_bytes=int(hb.get("stdout_bytes") or 0), stderr_bytes=int(hb.get("stderr_bytes") or 0))
                _vfenced(summary_line=f"Verifying worktree ({_format_elapsed_compact(float(hb.get('elapsed_sec') or 0.0))})")
            except LeaseFencedError:
                active_run.cancel_event.set()

        if lease_handle is not None and not lease_handle.closed:
            renew_lease(ledger, lease_handle, phase="verifying")
        actual_stage, gate_ec, gate_passed, gate_reason, gate_out, gate_err, gate_dur, exec_gcmd, to_kind = gstage, 1, False, "", "", "", 0, gcmd, ""
        t_ok, off = verify_no_protected_tamper(wt_path, base_c, eff_prot) if mode == "deliver" else (True, [])
        sym_esc = verify_no_escaping_symlinks(wt_path, protected_paths=eff_prot, repo_root=resolved_repo)
        if not t_ok:
            actual_stage, gate_ec, exec_gcmd, gate_reason = "anti_tamper", 10, "anti-tamper-check", f"ANTI_TAMPER: protected paths modified: {', '.join(off)}"
            gate_err = gate_reason
        elif sym_esc:
            actual_stage, gate_ec, exec_gcmd, gate_reason = "sandbox_symlink_escape", 10, "symlink-escape-check", f"SANDBOX_ESCAPE: escaping symlinks detected: {', '.join(sym_esc[:4])}"
            gate_err = gate_reason
        else:
            clean_ignored_worktree_artifacts(wt_path, protected_paths=eff_prot)
            if rep_f.is_file() and not rep_f.is_symlink():
                rep_f.unlink()
            gres = proc_runner.run_shell(gcmd, cwd=wt_path, env=genv, timeout_sec=eff_gt) if proc_runner is not None else _run_cancellable_shell(gcmd, cwd=wt_path, env=genv, timeout_sec=eff_gt, active_run=active_run, on_pgid_change=_on_pgid, is_cancelled_fn=lambda: _is_bounty_cancelled(ledger, repo_hash, clean_id, active_run), stdout_path=v_out_log, stderr_path=v_err_log, idle_timeout_sec=eff_gt, max_timeout_sec=eff_gt, on_heartbeat=_on_vhb)
            if _is_bounty_cancelled(ledger, repo_hash, clean_id, active_run):
                return _purged_result(ledger, repo_hash, clean_id)
            gate_out, gate_err, gate_dur, gate_ec, gate_passed = gres.stdout, gres.stderr, gres.duration_ms, gres.exit_code, (gres.exit_code == 0 and not gres.timed_out)
            ex_rep = _read_existing_gate_report(rep_f)
            if gate_passed:
                gate_reason = str(ex_rep["reason"]) if ex_rep and ex_rep.get("reason") else "Gate passed on interactive verification"
            elif gres.timed_out:
                actual_stage, to_kind, gate_reason = "gate_timeout", (gres.timeout_kind or "ceiling"), f"{gstage} timed out after {eff_gt:.0f}s"
            else:
                gate_reason = str(ex_rep["reason"])[:300] if ex_rep and ex_rep.get("reason") else _summarize_failure_reason(actual_stage, gate_ec, gate_err, gate_out)

        if _is_bounty_cancelled(ledger, repo_hash, clean_id, active_run):
            return _purged_result(ledger, repo_hash, clean_id)

        diag_txt = _build_diagnostics_text(bounty_id=clean_id, strike=rep_strike, max_strikes=max_s, stage=actual_stage, exit_code=gate_ec, reason=gate_reason, gate_cmd=exec_gcmd, gate_stdout=gate_out, gate_stderr=gate_err, runner_exit_code=0, runner_stderr="")
        skip_v_art = bool(sym_esc or actual_stage == "sandbox_symlink_escape")
        _try_safe_write_worktree_artifact(wt_path, "gate_diagnostics.txt", diag_txt, skip=skip_v_art)
        now_iso = utc_now_iso()
        rep_dict = GateReport(clean_id, rep_strike, actual_stage, gate_passed, gate_ec, gate_reason, exec_gcmd, gate_dur, diag_txt, now_iso).to_dict()
        rep_json = json.dumps(rep_dict, ensure_ascii=False, indent=2)
        _try_safe_write_worktree_artifact(wt_path, "last_gate_report.json", rep_json + "\n", skip=skip_v_art)
        comb_out = _clip_tail(f"=== manual_verify ({actual_stage}, exit {gate_ec}) ===\n{gate_out}", _MAX_LOG_CHARS)
        v_entry = _build_strike_transcript_entry(attempt_id=f"verify-{v_seq}", strike=rep_strike, max_strikes=max_s, kind="manual_verify", status="passed" if gate_passed else ("timed_out" if to_kind else "failed"), retryable=False, timeout_kind=to_kind or None, resume_strategy="interactive_verify", prompt_summary="", runner_exit_code=None, runner_duration_ms=0, gate_stage=actual_stage, gate_passed=gate_passed, gate_exit_code=gate_ec, gate_duration_ms=gate_dur, verdict_reason=gate_reason, started_at=verify_started_iso, completed_at=now_iso, verify_index=v_idx)
        rec_rid = ledger.record_gate_run(
            repo_hash=repo_hash, bounty_id=clean_id, strike=rep_strike, stage=actual_stage, command=exec_gcmd, exit_code=gate_ec,
            passed=gate_passed, reason=gate_reason, duration_ms=gate_dur, diagnostics=diag_txt, raw_stdout=comb_out,
            raw_stderr=_clip_tail(gate_err.strip(), _MAX_LOG_CHARS), stack_trace=_extract_stack_trace(gate_err, comb_out),
            transcript=f"[manual_verify] gate_stage={actual_stage} gate_exit={gate_ec} passed={gate_passed} reason={gate_reason}",
            report_json=rep_json, created_at=now_iso, started_at=verify_started_iso, runner_exit_code=0, runner_duration_ms=0,
            timeout_kind=to_kind, retryable=False, gate_stdout=_clip_tail(gate_out, _MAX_LOG_CHARS), gate_stderr=_clip_tail(gate_err, _MAX_LOG_CHARS),
            log_paths_json=json.dumps({"gateStdout": str(v_out_log), "gateStderr": str(v_err_log)}, ensure_ascii=False),
            transcript_entry_json=json.dumps(v_entry, ensure_ascii=False), session_id=str(row.get("session_id") or ""),
        )
        record_evidence_links(ledger, repo_hash, clean_id, run_id=rec_rid, strike=rep_strike, attempt_id=f"verify-{v_seq}", session_id=str(row.get("session_id") or ""), gate_stage=actual_stage, diagnostics=diag_txt, gate_stdout=gate_out, gate_stderr=gate_err, changed_files=capture_worktree_tree_sha(wt_path)[1], worktree_path=wt_path)

        head_c = base_c
        if gate_passed:
            if (ab := _chk_abort()) is not None:
                return ab
            if lease_handle is not None and not lease_handle.closed:
                renew_lease(ledger, lease_handle, phase="committing")
            head_c = commit_worktree_changes(worktree_path=wt_path, base_commit=base_c, bounty_id=clean_id, mode=mode, title=title)
            _link_repo_node_modules(resolved_repo, wt_path)
            if not (wt_path / ".agents" / "hooks.json").is_file():
                _run_git(wt_path, ["checkout", base_c, "--", ".agents/hooks.json"]) if _path_exists_in_commit(wt_path, base_c, ".agents/hooks.json") else _write_worktree_hooks(wt_path)
            if mode == "deliver" and eff_prot:
                lock_protected_paths(wt_path, eff_prot)
            if mode == "deliver" and head_c == base_c:
                gate_passed, actual_stage, gate_ec, gate_reason = False, "empty_diff", 1, "Deliver run produced no committed changes (empty diff)."
                ets = utc_now_iso()
                rep_json = json.dumps(GateReport(clean_id, rep_strike, actual_stage, False, 1, gate_reason, exec_gcmd, gate_dur, gate_reason, ets).to_dict(), ensure_ascii=False, indent=2)
                _try_safe_write_worktree_artifact(wt_path, "last_gate_report.json", rep_json + "\n")
                ledger.record_gate_run(repo_hash=repo_hash, bounty_id=clean_id, strike=rep_strike, stage=actual_stage, command=exec_gcmd, exit_code=1, passed=False, reason=gate_reason, duration_ms=gate_dur, diagnostics=gate_reason, raw_stdout=comb_out, raw_stderr=gate_reason, stack_trace="", transcript="[manual_verify] empty_diff -> fail", report_json=rep_json, created_at=ets)

        if gate_passed:
            rts = utc_now_iso()
            with repo_transition_lock(home_dir, repo_hash):
                if (ab := _chk_abort()) is not None:
                    return ab
                updated = _vfenced(status="READY_TO_MERGE" if mode == "deliver" else "AWAITING_TRIAGE", head_commit=head_c, last_gate_report_json=rep_json, summary_line="Gate passed on interactive verification", owner_pid=None, active_pgid=None, phase="", stop_reason="", ready_at=rts, updated_at=rts)
            resolve_injected_annotations(ledger, repo_hash, clean_id, strike=rep_strike, run_id=rec_rid, attempt_id=f"verify-{v_seq}")
            close_attention_items_for_bounty(ledger, repo_hash, clean_id, status="approved", disposition="verify_passed")
            sched = _schedule_ready_downstream(resolved_repo, repo_hash, home_dir, clean_id, proc_runner=proc_runner, run_sync=False)
            return {"ok": True, "passed": True, "bounty": ledger.to_public_card(updated), "metrics": ledger.compute_metrics(repo_hash), **({"scheduledDownstream": sched} if sched else {})}

        safe_r, bts = sanitize_summary_line(gate_reason, max_len=160, extra_paths=safe_paths), utc_now_iso()
        with repo_transition_lock(home_dir, repo_hash):
            if (ab := _chk_abort()) is not None:
                return ab
            updated = _vfenced(status="GATE_BLOCKED", last_gate_report_json=rep_json, summary_line=safe_r, owner_pid=None, active_pgid=None, phase="", stop_reason=actual_stage, ready_at=bts, updated_at=bts)
        if not skip_v_art:
            _write_worktree_handoff(resolved_repo=resolved_repo, worktree_path=wt_path, row=updated, effective_protected=eff_prot, last_report=rep_dict, diagnostics_text=diag_txt)
        return {"ok": False, "passed": False, "bounty": ledger.to_public_card(updated), "metrics": ledger.compute_metrics(repo_hash), "error": "gate_blocked", "reason": safe_r}
    except LeaseFencedError:
        return {**_fenced_or_stopped_result(ledger, repo_hash, clean_id, active_run), "passed": False}
    except Exception as exc:
        if (ab := _chk_abort()) is not None:
            return ab
        ets, safe_s = utc_now_iso(), sanitize_summary_line(f"Verify error: {exc}", max_len=160, extra_paths=safe_paths) or "Gate verification error"
        try:
            with repo_transition_lock(home_dir, repo_hash):
                updated = _vfenced(status="GATE_BLOCKED", owner_pid=None, active_pgid=None, phase="", stop_reason="verify_error", summary_line=safe_s, ready_at=ets, updated_at=ets)
        except LeaseFencedError:
            return {**_fenced_or_stopped_result(ledger, repo_hash, clean_id, active_run), "passed": False}
        return {"ok": False, "passed": False, "bounty": ledger.to_public_card(updated), "metrics": ledger.compute_metrics(repo_hash), "error": "verify_error", "reason": safe_s}
    except BaseException:
        its = utc_now_iso()
        try:
            with repo_transition_lock(home_dir, repo_hash):
                _vfenced(status="GATE_BLOCKED", owner_pid=None, active_pgid=None, phase="", stop_reason="interrupted", summary_line="Verification interrupted before completion", ready_at=its, updated_at=its)
        except LeaseFencedError:
            _LOGGER.debug("Skipping interrupted verify state write for %s", clean_id)
        raise
    finally:
        if lease_handle is not None:
            release_lease(ledger, lease_handle, clear_active_fields=True)
        _finish_active_run(repo_hash, clean_id, active_run)


def inspect_bounty(repo_root: pathlib.Path, bounty_id: str, *, agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    resolved_repo, ledger, clean_id = cached_resolve_repo_root(repo_root), BountyLedger(agent_lens_home), sanitize_bounty_id(bounty_id)
    repo_hash, db_ver = compute_repo_hash(resolved_repo), ledger.db_version_token()
    ck = (os.path.realpath(str(ledger.db_path)), repo_hash, clean_id)
    if (row := ledger.get_bounty(repo_hash, clean_id)) is None:
        raise BountyNotFoundError(clean_id)

    status, base_c, head_c, merge_sha, updated_at = str(row.get("status") or ""), str(row.get("base_commit") or ""), str(row.get("head_commit") or ""), row.get("merge_commit_sha"), str(row.get("updated_at") or "")
    wt_s = str(row.get("worktree_path") or "").strip()
    wt_p, vis_sig = (pathlib.Path(wt_s) if wt_s else None), _visual_artifacts_dir_sig(ledger.home_dir, repo_hash, clean_id)

    if status != "RUNNING":
        with _PERF_CACHE_LOCK:
            ci = _INSPECT_CACHE.get(ck)
        if ci is not None and ((not ci[2]) or (time.monotonic() - ci[1]) < _INSPECT_WT_CACHE_TTL_SEC):
            if (db_ver, status, updated_at, base_c, head_c, merge_sha, _worktree_inspect_sig(wt_p, ci[3]) if ci[2] else None, vis_sig) == ci[0]:
                return copy.deepcopy(ci[4])

    all_runs = ledger.get_gate_runs(repo_hash, clean_id)
    latest_run = all_runs[-1] if all_runs else None
    invs = []
    try:
        if isinstance(pi := json.loads(str(row.get("hard_invariants_json") or "[]")), list):
            invs = [str(x) for x in pi]
    except (json.JSONDecodeError, ValueError):
        invs = []
    last_rep: Optional[Dict[str, Any]] = None
    try:
        if isinstance(pr := json.loads(str(row.get("last_gate_report_json") or "null")), dict):
            last_rep = pr
    except (json.JSONDecodeError, ValueError):
        last_rep = None
    if latest_run and latest_run.get("report_json") and status != "RUNNING":
        try:
            if isinstance(lr := json.loads(str(latest_run["report_json"])), dict):
                lc, lt = str((last_rep or {}).get("createdAt") or ""), str(lr.get("createdAt") or latest_run.get("created_at") or "")
                if last_rep is None or (lt and lt > lc) or (str(latest_run.get("stage") or "") == "merge_rebase_gate" and str(last_rep.get("stage") or "") != "merge_rebase_gate"):
                    last_rep = lr
        except (json.JSONDecodeError, ValueError) as exc:
            _LOGGER.debug("Ignored invalid report_json: %s", exc)

    mode, strikes, max_s, stop_r = str(row.get("mode") or "deliver"), int(row.get("strikes") or 0), int(row.get("max_strikes") or 2), str(row.get("stop_reason") or "")
    diff_txt = get_bounty_diff(repo_root=resolved_repo, worktree_path=wt_p, base_commit=base_c, head_commit=head_c, merge_commit_sha=merge_sha)
    diff_sum = build_diff_summary(diff_txt, base_commit=base_c, head_commit=head_c)

    log_attempts, te_list, seen_aids, v_cnt, rb_cnt = [], [], set(), 0, 0
    for run in all_runs:
        rs, rstage, rtr, rpass, rec, rcr = int(run.get("strike") or 0), str(run.get("stage") or ""), str(run.get("transcript") or ""), bool(run.get("passed")), int(run.get("exit_code") or 0), str(run.get("created_at") or "")
        rst, tk = str(run.get("started_at") or rcr), (str(run.get("timeout_kind") or "") or None)
        is_to = bool(tk) or rstage in ("runner_timeout", "runner_idle_timeout", "gate_timeout")
        rex = None if (is_to or run.get("runner_exit_code") is None) else int(run["runner_exit_code"])
        rdur, gdur = max(0, int(run.get("runner_duration_ms") or 0)), max(0, int(run.get("duration_ms") or 0))
        is_v, is_rb = "[manual_verify]" in rtr, rstage == "merge_rebase_gate"
        v_i = rb_i = None
        if is_v:
            v_cnt += 1
            v_i, base_aid, lbl, kind = v_cnt, f"verify-{v_cnt}", f"Verify #{v_cnt}", "manual_verify"
        elif is_rb:
            rb_cnt += 1
            rb_i, base_aid, lbl, kind = rb_cnt, f"rebase-{rb_cnt}", f"Merge Rebase Gate #{rb_cnt}", "merge_rebase_gate"
        else:
            base_aid, lbl, kind = f"strike-{rs}", f"Attempt {min(rs + 1, max(1, max_s))}/{max_s}", "strike"
        aid = f"{base_aid}-{run.get('run_id', len(log_attempts))}" if base_aid in seen_aids else base_aid
        seen_aids.add(aid)
        rreason = str(run.get("reason") or "")
        res_dur = _resolve_attempt_duration_ms(rdur, rst, rcr, rreason, is_to) if kind == "strike" else rdur
        ro, re_, go, ge_ = str(run.get("runner_stdout") or ""), str(run.get("runner_stderr") or ""), str(run.get("gate_stdout") or ""), str(run.get("gate_stderr") or "")
        if not (ro or go) and run.get("raw_stdout"):
            if is_v or is_rb:
                go = str(run["raw_stdout"])
            else:
                ro = str(run["raw_stdout"])
        if not (re_ or ge_) and run.get("raw_stderr"):
            if is_v or is_rb:
                ge_ = str(run["raw_stderr"])
            else:
                re_ = str(run["raw_stderr"])
        log_attempts.append({"attemptId": aid, "strike": rs, "kind": kind, "verifyIndex": v_i, "rebaseIndex": rb_i, "label": lbl, "stage": rstage, "passed": rpass, "isLive": False, "timedOut": is_to, "exitCode": rec, "runnerExitCode": None if (is_v or is_rb) else rex, "runnerDurationMs": res_dur, "gateDurationMs": gdur, "runnerStdout": ro, "runnerStderr": re_, "gateStdout": go, "gateStderr": ge_, "createdAt": rcr})

        pte: Optional[Dict[str, Any]] = None
        if (raw_te := run.get("transcript_entry_json")) and raw_te != "{}":
            try:
                if isinstance(c := json.loads(raw_te), dict) and c.get("attemptId"):
                    pte = c
            except (json.JSONDecodeError, ValueError):
                pte = None
        if pte is not None:
            pte.update({"kind": kind, "verifyIndex": v_i, "rebaseIndex": rb_i})
            pte.setdefault("timedOut", is_to)
            if is_to:
                pte["runnerExitCode"] = None
            tv, ts_ = str(pte.get("verdictReason") or rreason), str(pte.get("gateStage") or rstage)
            td = _resolve_attempt_duration_ms(pte.get("runnerDurationMs") or rdur, pte.get("startedAt") or rst, pte.get("completedAt") or rcr, tv, is_to) if kind == "strike" else max(0, int(pte.get("runnerDurationMs") or 0))
            pte["runnerDurationMs"] = td
            if kind == "strike" and td > 0:
                log_attempts[-1]["runnerDurationMs"] = td
            if kind != "strike" or _is_gate_summary_text(str(pte.get("promptSummary") or "")):
                pte["promptSummary"] = ""
            if isinstance(pte.get("steps"), list):
                pte["steps"] = _sanitize_transcript_entry_steps(pte["steps"], kind=kind, is_timed_out=is_to, timeout_kind=str(pte.get("timeoutKind") or tk or "") or None, gate_stage=ts_, verdict_reason=tv, resolved_duration_ms=td)
            te_list.append(pte)
        else:
            te_list.append(_build_strike_transcript_entry(attempt_id=aid, strike=rs, max_strikes=max_s, kind=kind, status="passed" if rpass else ("timed_out" if is_to else ("aborted" if rstage == "runner_aborted" else "failed")), retryable=bool(run.get("retryable", 1)), timeout_kind=tk, resume_strategy="interactive_verify" if is_v else ("continue_session" if rs == 1 else "fresh"), prompt_summary=str(row.get("objective") or row.get("title") or "")[:180] if kind == "strike" else "", runner_exit_code=None if (is_v or is_rb) else rex, runner_duration_ms=res_dur, gate_stage=rstage, gate_passed=rpass, gate_exit_code=rec, gate_duration_ms=gdur, verdict_reason=rreason, started_at=rst, completed_at=rcr, runner_stdout=ro, runner_stderr=re_, timed_out=is_to, verify_index=v_i, rebase_index=rb_i))

    raw_out = str(latest_run["raw_stdout"]) if latest_run else ""
    raw_err = str(latest_run["raw_stderr"]) if latest_run else ""
    hb = build_heartbeat_from_row(row)
    if status == "RUNNING" and wt_p is not None and wt_p.is_dir():
        ld, phase = wt_p / ".gate_artifacts" / "logs", str(row.get("phase") or "runner")
        lro, lrob = read_log_file_tail(ld / f"strike-{strikes}.runner.stdout.log")
        lre, lreb = read_log_file_tail(ld / f"strike-{strikes}.runner.stderr.log")
        lgo, lgob = read_log_file_tail(ld / f"strike-{strikes}.gate.stdout.log")
        lge, lgeb = read_log_file_tail(ld / f"strike-{strikes}.gate.stderr.log")
        if phase == "verifying" and ld.is_dir():
            if (vo := sorted(ld.glob("verify-*.gate.stdout.log"))):
                lgo, lgob = read_log_file_tail(vo[-1])
            if (ve := sorted(ld.glob("verify-*.gate.stderr.log"))):
                lge, lgeb = read_log_file_tail(ve[-1])
        if hb is not None:
            hb["stdoutBytes"] = max(int(hb["stdoutBytes"]), lgob if phase in ("gate", "verifying") else lrob)
            hb["stderrBytes"] = max(int(hb["stderrBytes"]), lgeb if phase in ("gate", "verifying") else lreb)
        laid, lkind, lvi, lan = f"live-strike-{strikes}", ("manual_verify" if phase == "verifying" else "strike"), (v_cnt + 1 if phase == "verifying" else None), min(strikes + 1, max(1, max_s))
        log_attempts.append({"attemptId": laid, "strike": strikes, "kind": lkind, "verifyIndex": lvi, "label": f"Live · Verify #{lvi}" if phase == "verifying" else f"Live · Attempt {lan}/{max_s}", "stage": phase, "passed": False, "isLive": True, "timedOut": False, "exitCode": None, "runnerExitCode": None, "runnerDurationMs": (hb["elapsedSeconds"] * 1000) if hb else 0, "gateDurationMs": 0, "runnerStdout": lro, "runnerStderr": lre, "gateStdout": lgo, "gateStderr": lge, "createdAt": str(row.get("updated_at") or utc_now_iso())})
        if lro or lgo:
            raw_out = _clip_tail(f"=== live runner (attempt {lan}/{max_s}) ===\n{lro}" + (f"\n=== live gate ===\n{lgo}" if lgo else ""), _MAX_LOG_CHARS)
        if lre or lge:
            raw_err = _clip_tail(f"{lre}\n{lge}".strip(), _MAX_LOG_CHARS)
        te_list.append(_build_strike_transcript_entry(attempt_id=laid, strike=strikes, max_strikes=max_s, kind=lkind, status="running", retryable=True, timeout_kind=None, resume_strategy="interactive_verify" if phase == "verifying" else ("continue_session" if strikes == 1 else "fresh"), prompt_summary="" if phase == "verifying" else str(row.get("objective") or row.get("title") or f"Attempt {lan} running")[:180], runner_exit_code=None, runner_duration_ms=(hb["elapsedSeconds"] * 1000) if hb else 0, gate_stage=phase, gate_passed=False, gate_exit_code=None, gate_duration_ms=0, verdict_reason=str(row.get("summary_line") or "Running..."), started_at=str(row.get("run_started_at") or row.get("created_at") or utc_now_iso()), completed_at=None, extra_steps=_read_live_transcript_steps(wt_p, session_id=str(row.get("session_id") or "").strip() or None, max_steps=10), verify_index=lvi))

    vis_arts: List[Dict[str, Any]] = []
    try:
        from . import visual as _vm
        if callable(lf := getattr(_vm, "list_visual_artifacts", None)) and isinstance(rva := lf(resolved_repo, clean_id, agent_lens_home=ledger.home_dir), list):
            vis_arts = rva
    except (ImportError, OSError, BountyError) as exc:
        _LOGGER.debug("Visual probe unavailable: %s", exc)
    vis_avail, vis_reason = _cached_visual_probe_availability(resolved_repo)
    eff_pol = str(row.get("execution_policy") or DEFAULT_EXECUTION_POLICY).strip()
    payload = {
        "ok": True, "id": clean_id, "status": status, "mode": mode, "matterCode": str(row.get("matter_code") or "") or None, "revision": compute_bounty_row_revision(repo_hash, row), "executionBackend": _normalize_concrete_backend(row.get("execution_backend")),
        "executionPolicy": eff_pol if eff_pol in VALID_EXECUTION_POLICIES else DEFAULT_EXECUTION_POLICY,
        "strikes": strikes, "maxStrikes": max_s, "stopReason": stop_r, "bountyFile": str(row.get("bounty_file") or ""),
        "objective": str(row.get("objective") or ""), "hardInvariants": invs, "full_worktree_path": wt_s,
        "raw_stdout": raw_out, "raw_stderr": raw_err, "stack_trace": str(latest_run["stack_trace"]) if latest_run else "",
        "transcript": str(latest_run["transcript"]) if latest_run else "", "diff": diff_txt, "lastGateReport": last_rep,
        "heartbeat": hb, "gateStages": _build_gate_stages(last_rep, status=status, summary_line=str(row.get("summary_line") or ""), gate_stdout=str(latest_run.get("gate_stdout") or "") if latest_run else "", gate_stderr=str(latest_run.get("gate_stderr") or "") if latest_run else ""),
        "diffSummary": diff_sum, "logAttempts": log_attempts, "transcriptEntries": te_list,
        "handoff": _build_handoff_info(resolved_repo=resolved_repo, row=row, last_report=last_rep, diff_summary=diff_sum),
        "latestCheckpoint": to_public_checkpoint_dto(get_latest_checkpoint(ledger, repo_hash, clean_id)),
        "visualArtifacts": vis_arts, "visualProbeAvailable": vis_avail, "visualProbeReason": vis_reason,
    }
    if status != "RUNNING":
        tracked = tuple(str(f["path"]) for f in (diff_sum.get("files") or []) if isinstance(f, dict) and f.get("path"))
        has_wt = bool(wt_p and wt_p.is_dir())
        with _PERF_CACHE_LOCK:
            if len(_INSPECT_CACHE) >= _MAX_PERF_CACHE_ENTRIES:
                _INSPECT_CACHE.clear()
            _INSPECT_CACHE[ck] = ((db_ver, status, updated_at, base_c, head_c, merge_sha, _worktree_inspect_sig(wt_p, tracked) if has_wt else None, vis_sig), time.monotonic(), has_wt, tracked, copy.deepcopy(payload))
    return payload


def doctor_preflight(repo_root: Optional[Union[str, pathlib.Path]] = None, *, agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    home_dir = resolve_agent_lens_home(agent_lens_home)
    display_repo = str(pathlib.Path(repo_root).expanduser()) if repo_root else str(pathlib.Path.cwd())
    env_sig = tuple(os.environ.get(k, "") for k in ("PATH", "AGENT_LENS_RUNNER_CMD", "AGENT_LENS_EXECUTION_BACKEND", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_PROJECT_ID", "AGENT_LENS_HOME"))
    fn_sig, r_sig, m_sig, d_sig = (id(shutil.which), id(is_desktop_native_available)), _fast_stat_pair(pathlib.Path(display_repo)), _fast_stat_pair(pathlib.Path(display_repo) / ".harness" / "manifest.json"), _fast_stat_pair(home_dir / "ledger.db")
    pk = (display_repo, str(home_dir), env_sig, fn_sig, r_sig, m_sig, d_sig)
    with _PERF_CACHE_LOCK:
        if (hit := _PREFLIGHT_CACHE.get(pk)) is not None and (time.monotonic() - hit[0]) < _PREFLIGHT_CACHE_TTL_SEC:
            return copy.deepcopy(hit[1])

    checks, resolved_repo = [], None
    chk = lambda cid, lbl, st, det, hint="": checks.append({"id": cid, "label": lbl, "status": st, "detail": det, "hint": hint})
    if not shutil.which("git"):
        chk("git_repo", "Git Repository", "error", "git binary not found in PATH.", "Install Git (xcode-select --install on macOS) and ensure git is on PATH.")
    else:
        try:
            resolved_repo = cached_resolve_repo_root(repo_root)
            display_repo = str(resolved_repo)
            chk("git_repo", "Git Repository", "ok", f"Git repository resolved at {resolved_repo.name}")
        except BountyError as exc:
            chk("git_repo", "Git Repository", "error", exc.message, "Pass --repo /path/to/git-repo or initialize Git in this directory.")
    if resolved_repo is None:
        chk("harness_manifest", "Harness Manifest", "error", "Cannot check .harness/manifest.json without a valid Git repository.", "Resolve Git repository first, then add .harness/manifest.json.")
    else:
        try:
            chk("harness_manifest", "Harness Manifest", "ok", f"Loaded .harness/manifest.json ({len(load_manifest(resolved_repo).protected_paths)} protected path(s))")
        except BountyError as exc:
            chk("harness_manifest", "Harness Manifest", "error", exc.message, "Create .harness/manifest.json with protected_paths, spike_smoke_cmd, fast_gate_cmd, and merge_gate_cmd.")

    desktop_avail, desktop_detail, desktop_proj = is_desktop_native_available()
    default_be = resolve_execution_backend("auto", desktop_available=desktop_avail, agent_lens_home=home_dir)
    chk("desktop_native", "Antigravity Desktop Native", "ok" if desktop_avail else "warn", f"{desktop_detail}{f' (project: {desktop_proj})' if desktop_avail and desktop_proj else ''}", "" if desktop_avail else "Run `./scripts/dev.sh` inside Antigravity's terminal to unlock live Desktop sidebar runs.")

    env_runner = os.environ.get("AGENT_LENS_RUNNER_CMD", "").strip()
    detected_clis = [c for c in ("agy", "claude", "codex", "gemini") if shutil.which(c)]
    def_sh = pathlib.Path(__file__).resolve().parent.parent.parent / "scripts" / "bounty_runner.sh"
    eff_rcmd = env_runner or (str(def_sh) if def_sh.is_file() else "")
    if env_runner and "bounty_runner.sh" not in env_runner:
        chk("coding_cli", "Headless Coding CLI", "ok", f"Custom runner configured via AGENT_LENS_RUNNER_CMD ({len(detected_clis)} CLI(s) in PATH).")
    elif detected_clis:
        chk("coding_cli", "Headless Coding CLI", "ok", f"Detected CLI(s): {', '.join(detected_clis)} (runner: {'AGENT_LENS_RUNNER_CMD' if env_runner else ('auto-default scripts/bounty_runner.sh' if def_sh.is_file() else 'unset')}).")
    else:
        chk("coding_cli", "Headless Coding CLI", "warn" if desktop_avail else "error", "No supported coding CLI (agy, claude, codex, gemini) found in PATH.", "Install agy / claude / codex / gemini (or set AGENT_LENS_RUNNER_CMD to a custom runner).")

    chk("node_tooling", "Node.js & npm", "ok" if (shutil.which("node") and shutil.which("npm")) else "warn", "node and npm available in PATH." if (shutil.which("node") and shutil.which("npm")) else "node or npm missing from PATH (required for web UI dev/build and TypeScript gates).", "" if (shutil.which("node") and shutil.which("npm")) else "Install Node.js 18+ or add Homebrew/nvm bin directory to PATH.")
    sg = shutil.which("ast-grep") or shutil.which("sg")
    chk("ast_grep", "ast-grep Policy Engine", "ok" if sg else "warn", f"Found {pathlib.Path(sg).name} in PATH." if sg else "ast-grep not found in PATH (required by .harness/merge_gate.sh policy rules).", "" if sg else "Install via `brew install ast-grep` or `npm install -g @ast-grep/cli`.")
    try:
        with BountyLedger(home_dir)._connect() as conn:
            jm = str((conn.execute("PRAGMA journal_mode;").fetchone() or [""])[0]).lower()
        chk("ledger_db", "Ledger SQLite WAL", "ok" if jm == "wal" else "warn", f"ledger.db healthy in WAL mode under {home_dir.name}." if jm == "wal" else f"ledger.db opened with journal_mode={jm!r} (expected 'wal').", "" if jm == "wal" else "Check filesystem permissions on AGENT_LENS_HOME.")
    except (OSError, sqlite3.Error, BountyError) as exc:
        chk("ledger_db", "Ledger SQLite WAL", "error", f"Failed to initialize ledger.db: {exc}", "Verify AGENT_LENS_HOME is writable and has free disk space.")

    result = {"ok": True, "ready": not any(c["status"] == "error" for c in checks), "repoPath": display_repo, "agentLensHome": str(home_dir), "runnerCmd": eff_rcmd, "detectedClis": detected_clis, "desktopNativeAvailable": desktop_avail, "desktopProjectId": desktop_proj, "defaultBackend": default_be, "checks": checks}
    with _PERF_CACHE_LOCK:
        if len(_PREFLIGHT_CACHE) >= _MAX_PERF_CACHE_ENTRIES:
            _PREFLIGHT_CACHE.clear()
        _PREFLIGHT_CACHE[(display_repo, str(home_dir), env_sig, fn_sig, r_sig, m_sig, _fast_stat_pair(home_dir / "ledger.db"))] = (time.monotonic(), copy.deepcopy(result))
    return result


def _schedule_ready_downstream(resolved_repo: pathlib.Path, repo_hash: str, home_dir: pathlib.Path, completed_bounty_id: str, *, runner_cmd: Optional[str] = None, proc_runner: Optional[ProcessGroupRunner] = None, run_sync: bool = False) -> List[str]:
    ledger, launched = BountyLedger(home_dir), []
    for cid in find_ready_downstream(ledger, repo_hash, completed_bounty_id, include_recovered_blocked=True):
        if (row := ledger.get_bounty(repo_hash, cid)) is None or not (bf := pathlib.Path(str(row.get("bounty_file") or (resolved_repo / ".bounties" / f"{cid}.bounty.md")))).is_file():
            continue
        if ledger.update_bounty_if_status(repo_hash, cid, expected_statuses=("PENDING", "GATE_BLOCKED"), status="RUNNING", owner_pid=os.getpid(), phase="queued", stop_reason="", blocker_json="{}", summary_line="Upstream satisfied · Queued for execution") is None:
            continue
        arun = _register_active_run(repo_hash, cid)
        launched.append(cid)
        if run_sync:
            run_bounty_file(resolved_repo, bf, agent_lens_home=home_dir, runner_cmd=runner_cmd, proc_runner=proc_runner, _pre_registered=True, _active_run=arun)
        else:
            def _bg(bp: pathlib.Path = bf, ar: _ActiveBountyRun = arun, ch_id: str = cid) -> None:
                try:
                    run_bounty_file(resolved_repo, bp, agent_lens_home=home_dir, runner_cmd=runner_cmd, proc_runner=proc_runner, _pre_registered=True, _active_run=ar)
                except Exception as exc:
                    _LOGGER.debug("Background DAG child %s failed: %s", ch_id, exc)
                finally:
                    _finish_active_run(repo_hash, ch_id, ar)
            threading.Thread(target=_bg, name=f"bounty-dag-{cid}", daemon=True).start()
    return launched


def pause_bounty(repo_root: pathlib.Path, bounty_id: str, *, reason: str = "Paused by user", agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    resolved_repo, home_dir, clean_id = resolve_repo_root(repo_root), resolve_agent_lens_home(agent_lens_home), sanitize_bounty_id(bounty_id)
    repo_hash, ledger = compute_repo_hash(resolved_repo), BountyLedger(home_dir)
    with repo_transition_lock(home_dir, repo_hash):
        if (row := ledger.get_bounty(repo_hash, clean_id)) is None:
            raise BountyNotFoundError(clean_id)
        if row["status"] == "PAUSED":
            return {"ok": True, "bounty": ledger.to_public_card(row), "checkpoint": to_public_checkpoint_dto(get_latest_checkpoint(ledger, repo_hash, clean_id)), "metrics": ledger.compute_metrics(repo_hash)}
        if row["status"] not in ("RUNNING", "PENDING"):
            raise InvalidStateError("bounty_not_pausable", f"Bounty '{clean_id}' cannot be paused from status '{row['status']}'.", extra={"id": clean_id, "status": row["status"]})
        rec_pgid, rec_owner = row.get("active_pgid"), row.get("owner_pid")
        # Fence worker lease without prematurely publishing PAUSED before checkpoint & attention exist
        ledger.update_bounty_if_status(repo_hash, clean_id, expected_statuses=("RUNNING", "PENDING"), active_lease_token="", lease_expires_mono=None, phase="pausing", updated_at=utc_now_iso())
        with ledger._tx_immediate() as conn:
            conn.execute("DELETE FROM bounty_leases WHERE repo_hash = ? AND bounty_id = ?", (repo_hash, clean_id))

    if (arun := _get_active_run(repo_hash, clean_id)) is not None:
        arun.stop_mode = "pause"
        arun.cancel_event.set()
        with arun.lock:
            pk, gk = arun.active_proc, arun.active_pgid
        if pk is not None or gk is not None:
            _terminate_process_group(gk, pk, grace_sec=1.5)
        arun.done_event.wait(timeout=3.0)
    else:
        opid, opgrp = _owner_pgrp(rec_owner)
        _safe_kill_child_pgid(rec_pgid, owner_pid=opid, owner_pgrp=opgrp, grace_sec=1.5)

    with repo_transition_lock(home_dir, repo_hash):
        cur_row = ledger.get_bounty(repo_hash, clean_id)
        if cur_row is None:
            raise BountyNotFoundError(clean_id)
        if cur_row["status"] == "PAUSED":
            return {"ok": True, "bounty": ledger.to_public_card(cur_row), "checkpoint": to_public_checkpoint_dto(get_latest_checkpoint(ledger, repo_hash, clean_id)), "metrics": ledger.compute_metrics(repo_hash)}
        if cur_row["status"] not in ("RUNNING", "PENDING"):
            raise InvalidStateError("bounty_state_changed", f"Bounty '{clean_id}' changed state to '{cur_row['status']}' before pause completed.")
        wt_p = pathlib.Path(s) if (s := str(cur_row.get("worktree_path") or "").strip()) else None
        cs = int(cur_row.get("strikes") or 0)
        out_t = read_log_file_tail(wt_p / ".gate_artifacts" / "logs" / f"strike-{cs}.runner.stdout.log", max_bytes=4000)[0] if (wt_p and wt_p.is_dir()) else ""
        err_t = read_log_file_tail(wt_p / ".gate_artifacts" / "logs" / f"strike-{cs}.runner.stderr.log", max_bytes=4000)[0] if (wt_p and wt_p.is_dir()) else ""
        cp = capture_worktree_checkpoint(ledger, repo_hash, clean_id, strike=cs, phase="paused", session_id=str(cur_row.get("session_id") or ""), base_commit=str(cur_row.get("base_commit") or ""), worktree_path=wt_p, runner_stdout_tail=out_t, runner_stderr_tail=err_t, reason=reason)
        create_attention_item(ledger, repo_hash, clean_id, category="paused", severity="high", rule_id="human_paused", title=f"Paused: {cur_row['title']}", detail=reason or "Paused mid-run; ready for human steering.", evidence={"checkpointId": cp["checkpointId"], "changedFiles": cp["changedFiles"][:10]})
        updated = ledger.update_bounty_if_status(repo_hash, clean_id, expected_statuses=("RUNNING", "PENDING"), status="PAUSED", owner_pid=None, active_pgid=None, active_lease_token="", lease_expires_mono=None, phase="paused", stop_reason="human_paused", summary_line=sanitize_summary_line(reason or "Paused by user", max_len=120), updated_at=utc_now_iso())
        if updated is None:
            raise InvalidStateError("bounty_state_changed", f"Bounty '{clean_id}' changed state before pause finalized.")
        return {"ok": True, "bounty": ledger.to_public_card(updated), "checkpoint": to_public_checkpoint_dto(cp), "metrics": ledger.compute_metrics(repo_hash)}


def steer_bounty(
    repo_root: pathlib.Path,
    bounty_id: str,
    *,
    steering_note: str,
    auto_resume: bool = True,
    interrupt_if_running: bool = False,
    execution_backend: str = "auto",
    annotation_ids: Optional[Sequence[str]] = None,
    risk_ack: Optional[Dict[str, Any]] = None,
    isolation_mode: Optional[str] = None,
    run_sync: bool = False,
    agent_lens_home: Optional[pathlib.Path] = None,
    runner_cmd: Optional[str] = None,
    proc_runner: Optional[ProcessGroupRunner] = None,
    expected_checkpoint_id: Optional[int] = None,
    expected_revision: Optional[str] = None,
) -> Dict[str, Any]:
    resolved_repo, home_dir, clean_id = resolve_repo_root(repo_root), resolve_agent_lens_home(agent_lens_home), sanitize_bounty_id(bounty_id)
    repo_hash, ledger = compute_repo_hash(resolved_repo), BountyLedger(home_dir)
    clean_note = validate_steering_note(steering_note, allow_empty=bool(auto_resume))
    eff_expected_rev = expected_revision
    eff_expected_cp = expected_checkpoint_id
    if (row := ledger.get_bounty(repo_hash, clean_id)) is None:
        raise BountyNotFoundError(clean_id)
    if str(row["status"]) == "RUNNING" and interrupt_if_running:
        with repo_transition_lock(home_dir, repo_hash):
            cur = ledger.get_bounty(repo_hash, clean_id)
            if cur is None:
                raise BountyNotFoundError(clean_id)
            _assert_expected_bounty_revision(ledger, repo_hash, cur, expected_revision)
        pause_bounty(resolved_repo, clean_id, reason="Paused for human steering", agent_lens_home=home_dir)
        eff_expected_rev = None
        eff_expected_cp = None
    if not auto_resume:
        with repo_transition_lock(home_dir, repo_hash):
            if (locked_row := ledger.get_bounty(repo_hash, clean_id)) is None:
                raise BountyNotFoundError(clean_id)
            cur_st = str(locked_row.get("status") or "")
            if cur_st not in ("PAUSED", "GATE_BLOCKED", "AWAITING_TRIAGE"):
                raise InvalidStateError(
                    "bounty_not_steerable",
                    f"Cannot save steering draft while bounty '{clean_id}' is in status '{cur_st}'.",
                    extra={"id": clean_id, "status": cur_st},
                )
            _assert_expected_bounty_revision(ledger, repo_hash, locked_row, eff_expected_rev)
            wt_raw = str(locked_row.get("worktree_path") or "").strip()
            wt_p = pathlib.Path(wt_raw) if (wt_raw and pathlib.Path(wt_raw).is_dir()) else None
            saved_cp = save_checkpoint_steering_draft(
                ledger,
                repo_hash,
                clean_id,
                steering_note=clean_note,
                strike=int(locked_row.get("strikes") or 0),
                session_id=str(locked_row.get("session_id") or ""),
                base_commit=str(locked_row.get("base_commit") or ""),
                worktree_path=wt_p,
                checkpoint_id=eff_expected_cp,
            )
            fresh_row = ledger.get_bounty(repo_hash, clean_id) or locked_row
            return {
                "ok": True,
                "draftSaved": True,
                "revision": compute_bounty_row_revision(repo_hash, fresh_row),
                "bounty": ledger.to_public_card(fresh_row),
                "checkpoint": to_public_checkpoint_dto(saved_cp),
                "metrics": ledger.compute_metrics(repo_hash),
            }
    return resume_bounty(
        resolved_repo, clean_id, execution_backend=execution_backend, steering_note=clean_note,
        include_open_annotations=True, annotation_ids=annotation_ids, risk_ack=risk_ack,
        isolation_mode=isolation_mode, run_sync=run_sync, agent_lens_home=home_dir,
        runner_cmd=runner_cmd, proc_runner=proc_runner,
        expected_revision=eff_expected_rev, expected_checkpoint_id=eff_expected_cp,
    )


def request_targeted_fix(repo_root: pathlib.Path, bounty_id: str, *, steering_note: str = "", annotation_ids: Optional[Sequence[str]] = None, execution_backend: str = "auto", isolation_mode: Optional[str] = None, run_sync: bool = False, agent_lens_home: Optional[pathlib.Path] = None, runner_cmd: Optional[str] = None, proc_runner: Optional[ProcessGroupRunner] = None) -> Dict[str, Any]:
    resolved_repo, home_dir, clean_id = resolve_repo_root(repo_root), resolve_agent_lens_home(agent_lens_home), sanitize_bounty_id(bounty_id)
    if not list_review_annotations(BountyLedger(home_dir), compute_repo_hash(resolved_repo), clean_id, statuses=("open", "injected")) and not annotation_ids and not str(steering_note or "").strip():
        raise BountyError("no_open_annotations", "Add at least one line-level review annotation or steering note before requesting a targeted fix.", status_code=400)
    return resume_bounty(resolved_repo, clean_id, execution_backend=execution_backend, steering_note=steering_note, include_open_annotations=True, annotation_ids=annotation_ids, allow_reopen=True, isolation_mode=isolation_mode, run_sync=run_sync, agent_lens_home=home_dir, runner_cmd=runner_cmd, proc_runner=proc_runner)


def create_dag_bounties(repo_root: pathlib.Path, *, dag_id: Optional[str] = None, nodes: Sequence[Dict[str, Any]], deferred_ids: Optional[Sequence[str]] = None, run_sync: bool = False, agent_lens_home: Optional[pathlib.Path] = None, runner_cmd: Optional[str] = None, proc_runner: Optional[ProcessGroupRunner] = None) -> Dict[str, Any]:
    resolved_repo, home_dir = resolve_repo_root(repo_root), resolve_agent_lens_home(agent_lens_home)
    repo_hash, ledger = compute_repo_hash(resolved_repo), BountyLedger(home_dir)
    deferred_set = {str(x).strip() for x in (deferred_ids or ()) if str(x).strip()}
    if not nodes:
        raise BountyParseError("DAG must contain at least one node.")
    eff_dag_id = sanitize_bounty_id(dag_id) if dag_id else sanitize_bounty_id(f"dag-{secrets.token_hex(4)}")

    node_ids, seen_low, deps_by_node, prepared, def_reasons, desktop_ok_chk = [], set(), {}, {}, {}, False
    pick = lambda n, c, s, d=None: n[c] if c in n else n.get(s, d)
    for idx, n in enumerate(nodes):
        if not isinstance(n, dict):
            raise BountyParseError(f"DAG node at index {idx} must be an object.")
        cm, co = str(n.get("mode") or "deliver").strip(), str(n.get("objective") or "").strip()
        if cm not in VALID_MODES:
            raise BountyParseError(f"mode must be one of {VALID_MODES}, got {cm!r}.")
        if not co:
            raise BountyParseError(f"objective must be non-empty for DAG node at index {idx}.")
        nid = sanitize_bounty_id(rn) if (rn := str(n.get("id") or "").strip()) else generate_bounty_id(cm, co)
        if nid.lower() in seen_low:
            raise BountyParseError(f"Duplicate node id in DAG: {nid}")
        seen_low.add(nid.lower())
        rt = n.get("title")
        if rt is not None and (not isinstance(rt, str) or not rt.strip()):
            raise BountyParseError(f"title must be a non-empty string for DAG node '{nid}'.")
        ct = rt.strip() if isinstance(rt, str) else ""
        rms = 2 if (v := pick(n, "maxStrikes", "max_strikes", 2)) is None else v
        if isinstance(rms, bool) or not isinstance(rms, int) or rms < 1 or rms > MAX_BOUNTY_STRIKES:
            raise BountyParseError(f"maxStrikes must be an integer between 1 and {MAX_BOUNTY_STRIKES} for DAG node '{nid}'.")
        iso = str(pick(n, "isolationMode", "isolation_mode", "best_effort") or "best_effort").strip() or "best_effort"
        pol = str(pick(n, "executionPolicy", "execution_policy", DEFAULT_EXECUTION_POLICY) or DEFAULT_EXECUTION_POLICY).strip() or DEFAULT_EXECUTION_POLICY
        dp = str(pick(n, "dependencyPolicy", "dependency_policy", "merged") or "merged").strip() or "merged"
        for val, valid, fld in ((iso, VALID_ISOLATION_MODES, "isolationMode"), (pol, VALID_EXECUTION_POLICIES, "executionPolicy"), (dp, VALID_DEPENDENCY_POLICIES, "dependencyPolicy")):
            if val not in valid:
                raise BountyParseError(f"{fld} must be one of {valid} for DAG node '{nid}', got {val!r}.")
        be = resolve_execution_backend(str(pick(n, "executionBackend", "execution_backend", "auto") or "auto"), runner_cmd_arg=runner_cmd, proc_runner_arg=proc_runner, agent_lens_home=home_dir)
        if iso == "os_enforced" and be == "desktop_native":
            raise BountyError("os_sandbox_requires_headless_cli", f"DAG node '{nid}' cannot combine isolationMode='os_enforced' with executionBackend='desktop_native'.", status_code=409, extra={"id": nid})
        if be == "desktop_native" and not desktop_ok_chk:
            _assert_desktop_available(be)
            desktop_ok_chk = True
        rdeps = pick(n, "dependsOn", "depends_on", []) or []
        if not isinstance(rdeps, (list, tuple)):
            raise BountyParseError(f"dependsOn must be a list for DAG node '{nid}'.")
        cdeps = list(dict.fromkeys(sanitize_bounty_id(str(d)) for d in rdeps if str(d).strip()))
        if nid in cdeps:
            raise DependencyCycleError(f"Bounty '{nid}' cannot depend on itself.", cycle=[nid, nid])
        slist = lambda c, s: tuple(str(x).strip() for x in (pick(n, c, s, []) or []) if str(x).strip())
        if (dr := str(pick(n, "deferredReason", "deferred_reason", "") or "").strip()):
            def_reasons[nid] = dr
        rpp, ro, rpar = pick(n, "protectedPaths", "protected_paths"), pick(n, "oracleCmd", "oracle_cmd"), str(pick(n, "parentId", "parent_id", "") or "").strip()
        raw_am = pick(n, "autoMerge", "auto_merge", False)
        if raw_am is None:
            raw_am = False
        if not isinstance(raw_am, bool):
            raise BountyError(
                "invalid_boolean_field",
                f"Field 'autoMerge' must be a JSON boolean (true or false) for DAG node '{nid}'.",
                status_code=400,
            )
        clean_mc = sanitize_matter_code(pick(n, "matterCode", "matter_code", ""))
        spec = BountySpec(
            id=nid, mode=cm, max_strikes=rms, objective=co, hard_invariants=slist("hardInvariants", "hard_invariants"),
            oracle_cmd=ro.strip() if isinstance(ro, str) and ro.strip() else None,
            protected_paths=tuple(str(p).strip() for p in rpp if str(p).strip()) if isinstance(rpp, (list, tuple)) and rpp else None,
            execution_backend=be, execution_policy=pol, title=ct, parent_id=sanitize_bounty_id(rpar) if rpar else (cdeps[0] if cdeps else ""),
            dag_id=eff_dag_id, depends_on=tuple(cdeps), dependency_policy=dp, auto_merge=raw_am,
            allowed_sensitive_paths=slist("allowedSensitivePaths", "allowed_sensitive_paths"), isolation_mode=iso,
            repo=str(n.get("repo") or "").strip(), touch_scope=slist("touchScope", "touch_scope"), sensitive_paths=slist("sensitivePaths", "sensitive_paths"),
            matter_code=clean_mc,
        )
        node_ids.append(nid)
        deps_by_node[nid] = cdeps
        prepared[nid] = (spec, ct or spec.title, be, iso, dp, spec.allowed_sensitive_paths)

    order = topological_order(node_ids, deps_by_node)
    load_manifest(resolved_repo)
    root_specs: List[Tuple[str, pathlib.Path, str, str]] = []
    batch_set = set(node_ids)
    with repo_transition_lock(home_dir, repo_hash):
        if (m := ledger.compute_metrics(repo_hash))["entryLocked"]:
            raise RevertRateLockedError(float(m["revertRate"]))
        with ledger._connect() as conn:
            ex_rows = {str(r["id"]): dict(r) for r in conn.execute("SELECT id, status, mode FROM bounties WHERE repo_hash = ?", (repo_hash,)).fetchall()}
            ex_low = {k.lower(): k for k in ex_rows}
            for nid in order:
                if nid.lower() in ex_low:
                    oid = ex_low[nid.lower()]
                    raise BountyConflictError(nid, str(ex_rows[oid]["status"]), existing_id=oid)
            adj: Dict[str, List[str]] = {}
            for er in conn.execute("SELECT bounty_id, depends_on_id FROM bounty_dependencies WHERE repo_hash = ?", (repo_hash,)).fetchall():
                adj.setdefault(str(er["bounty_id"]), []).append(str(er["depends_on_id"]))
            for nid in order:
                adj.setdefault(nid, [])
                for dep in deps_by_node[nid]:
                    if dep not in batch_set:
                        if dep not in ex_rows:
                            raise BountyError("unknown_dependency", f"Upstream dependency '{dep}' for DAG node '{nid}' does not exist.", status_code=400, extra={"dependency": dep, "nodeId": nid})
                        if (dst := str(ex_rows[dep]["status"])) in ("PURGED", "REVERTED"):
                            raise InvalidStateError("dependency_terminated", f"Cannot depend on terminated upstream bounty '{dep}' (status: {dst}).", extra={"dependency": dep, "status": dst, "nodeId": nid})
                    if dep not in adj[nid]:
                        adj[nid].append(dep)
            if (cyc := _detect_cycle(adj)) is not None:
                raise DependencyCycleError(f"Dependency cycle detected: {' -> '.join(cyc)}", cycle=cyc)

        written, now_dag = [], utc_now_iso()
        try:
            bp_by_id = {}
            for nid in order:
                bp = write_bounty_file(resolved_repo, prepared[nid][0])
                written.append(bp)
                bp_by_id[nid] = bp
            for nid in order:
                spec, etitle, be, iso, dp, asp = prepared[nid]
                is_def, is_root = spec.id in deferred_set, (not spec.depends_on and spec.id not in deferred_set)
                ist, iph, isum = (("PAUSED", "awaiting_manual_approval", def_reasons.get(spec.id) or "Deferred in preflight (awaiting manual trigger)") if is_def else (("RUNNING", "queued", "Queued for execution") if is_root else ("PENDING", "awaiting_dependencies", f"Waiting on {', '.join(spec.depends_on[:3])}")))
                ledger.create_bounty(repo_hash=repo_hash, repo_path=str(resolved_repo), bounty_id=spec.id, bounty_file=str(bp_by_id[nid]), title=etitle, mode=spec.mode, status=ist, max_strikes=spec.max_strikes, objective=spec.objective, hard_invariants=spec.hard_invariants, strikes=0, summary_line=isum, owner_pid=os.getpid() if is_root else None, phase=iph, run_started_at=now_dag if is_root else None, heartbeat_at=now_dag if is_root else None, heartbeat_source="spawn" if is_root else "", execution_backend=be, parent_id=spec.parent_id, dag_id=eff_dag_id, depends_on=spec.depends_on, auto_merge=spec.auto_merge, allowed_sensitive_paths=asp, isolation_mode=iso, execution_policy=spec.execution_policy, touch_scope=spec.touch_scope, sensitive_paths=spec.sensitive_paths, matter_code=spec.matter_code)
                if spec.depends_on:
                    with ledger._tx_immediate() as conn:
                        validate_and_insert_dependencies(conn, repo_hash, spec.id, spec.depends_on, dependency_policy=dp)
                elif is_root:
                    root_specs.append((spec.id, bp_by_id[nid], be, iso))
        except BaseException:
            for fp in written:
                try:
                    if fp.is_file():
                        fp.unlink()
                except OSError:
                    continue
            raise

    for rid, bp, be, iso in root_specs:
        ar = _register_active_run(repo_hash, rid)
        if run_sync:
            run_bounty_file(resolved_repo, bp, agent_lens_home=home_dir, runner_cmd=runner_cmd, proc_runner=proc_runner, execution_backend=be, isolation_mode=iso, _pre_registered=True, _active_run=ar)
        else:
            def _bg_r(bpath: pathlib.Path = bp, b_be: str = be, b_iso: str = iso, b_ar: _ActiveBountyRun = ar, b_rid: str = rid) -> None:
                try:
                    run_bounty_file(resolved_repo, bpath, agent_lens_home=home_dir, runner_cmd=runner_cmd, proc_runner=proc_runner, execution_backend=b_be, isolation_mode=b_iso, _pre_registered=True, _active_run=b_ar)
                finally:
                    _finish_active_run(repo_hash, b_rid, b_ar)
            threading.Thread(target=_bg_r, name=f"bounty-dag-root-{rid}", daemon=True).start()

    return {"ok": True, "dagId": eff_dag_id, "topologicalOrder": order, "bounties": [ledger.to_public_card(r) for nid in order if (r := ledger.get_bounty(repo_hash, nid)) is not None], "dag": get_dag_status(ledger, repo_hash, eff_dag_id), "metrics": ledger.compute_metrics(repo_hash)}


def get_dag_bounties_status(repo_root: pathlib.Path, dag_id: str, *, agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    return get_dag_status(BountyLedger(resolve_agent_lens_home(agent_lens_home)), compute_repo_hash(cached_resolve_repo_root(repo_root)), sanitize_bounty_id(dag_id))


def replay_bounty_or_dag(repo_root: pathlib.Path, *, idempotency_key: str, dag_id: Optional[str] = None, bounty_id: Optional[str] = None, force_reverify: bool = False, run_sync: bool = False, agent_lens_home: Optional[pathlib.Path] = None, runner_cmd: Optional[str] = None, proc_runner: Optional[ProcessGroupRunner] = None) -> Dict[str, Any]:
    resolved_repo, home_dir = resolve_repo_root(repo_root), resolve_agent_lens_home(agent_lens_home)
    repo_hash, ledger = compute_repo_hash(resolved_repo), BountyLedger(home_dir)

    def _launch(nid: str) -> Dict[str, Any]:
        if (row := ledger.get_bounty(repo_hash, nid)) is None:
            raise BountyNotFoundError(nid)
        if str(row["status"]) in ("GATE_BLOCKED", "PAUSED", "READY_TO_MERGE", "AWAITING_TRIAGE") and (ws := str(row.get("worktree_path") or "").strip()) and pathlib.Path(ws).is_dir():
            return resume_bounty(resolved_repo, nid, run_sync=run_sync, agent_lens_home=home_dir, runner_cmd=runner_cmd, proc_runner=proc_runner)
        bf = pathlib.Path(str(row.get("bounty_file") or (resolved_repo / ".bounties" / f"{nid}.bounty.md")))
        if ledger.update_bounty_if_status(repo_hash, nid, expected_statuses=("PENDING", "GATE_BLOCKED", "PAUSED"), status="RUNNING", owner_pid=os.getpid(), phase="queued", stop_reason="", blocker_json="{}", summary_line="Replaying execution") is None:
            return {"ok": False, "id": nid, "status": str((ledger.get_bounty(repo_hash, nid) or {}).get("status") or "UNKNOWN"), "skipped": True}
        ar = _register_active_run(repo_hash, nid)
        if run_sync:
            return run_bounty_file(resolved_repo, bf, agent_lens_home=home_dir, runner_cmd=runner_cmd, proc_runner=proc_runner, _pre_registered=True, _active_run=ar)
        def _bg() -> None:
            try:
                run_bounty_file(resolved_repo, bf, agent_lens_home=home_dir, runner_cmd=runner_cmd, proc_runner=proc_runner, _pre_registered=True, _active_run=ar)
            finally:
                _finish_active_run(repo_hash, nid, ar)
        threading.Thread(target=_bg, name=f"bounty-replay-{nid}", daemon=True).start()
        return {"ok": True, "id": nid, "status": "RUNNING"}

    return idempotent_replay(ledger, repo_hash, idempotency_key=idempotency_key, dag_id=sanitize_bounty_id(dag_id) if dag_id else None, bounty_id=sanitize_bounty_id(bounty_id) if bounty_id else None, force_reverify=force_reverify, launch_fn=_launch)


def get_bounty_linkage(repo_root: pathlib.Path, bounty_id: str, *, agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    return build_linkage_payload(BountyLedger(resolve_agent_lens_home(agent_lens_home)), compute_repo_hash(cached_resolve_repo_root(repo_root)), sanitize_bounty_id(bounty_id))


def add_bounty_annotation(repo_root: pathlib.Path, bounty_id: str, *, file_path: str, line_number: int, side: str = "new", comment: str, hunk_header: str = "", code_anchor: str = "", author: str = "human", agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    rh, cid = compute_repo_hash(cached_resolve_repo_root(repo_root)), sanitize_bounty_id(bounty_id)
    ann = add_review_annotation(BountyLedger(resolve_agent_lens_home(agent_lens_home)), rh, cid, file_path=file_path, line_number=line_number, side=side, comment=comment, hunk_header=hunk_header, code_anchor=code_anchor, author=author)
    invalidate_bounty_read_caches(repo_hash=rh, bounty_id=cid)
    return {"ok": True, "annotation": ann}


def list_bounty_annotations(repo_root: pathlib.Path, bounty_id: str, *, agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    rh, cid = compute_repo_hash(cached_resolve_repo_root(repo_root)), sanitize_bounty_id(bounty_id)
    return {"ok": True, "bountyId": cid, "annotations": list_review_annotations(BountyLedger(resolve_agent_lens_home(agent_lens_home)), rh, cid)}


def dismiss_bounty_annotation(repo_root: pathlib.Path, bounty_id: str, annotation_id: str, *, agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    rh, cid = compute_repo_hash(cached_resolve_repo_root(repo_root)), sanitize_bounty_id(bounty_id)
    ann = dismiss_review_annotation(BountyLedger(resolve_agent_lens_home(agent_lens_home)), rh, cid, annotation_id)
    invalidate_bounty_read_caches(repo_hash=rh, bounty_id=cid)
    return {"ok": True, "annotation": ann}


def get_attention_inbox(repo_root: pathlib.Path, *, agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    rh, ledger = compute_repo_hash(cached_resolve_repo_root(repo_root)), BountyLedger(resolve_agent_lens_home(agent_lens_home))
    ck, db_ver = (os.path.realpath(str(ledger.db_path)), rh), ledger.db_version_token()
    with _PERF_CACHE_LOCK:
        if (c := _INBOX_CACHE.get(ck)) is not None and c[0] == db_ver:
            return copy.deepcopy(c[1])
    if ledger.has_active_bounties(rh):
        ledger.reconcile_stale_running(rh, active_ids=_active_ids_for_repo(rh), is_pid_alive_fn=pid_is_alive)
    payload = list_attention_inbox(ledger, rh)
    if not ledger.has_active_bounties(rh):
        with _PERF_CACHE_LOCK:
            if len(_INBOX_CACHE) >= _MAX_PERF_CACHE_ENTRIES:
                _INBOX_CACHE.clear()
            _INBOX_CACHE[ck] = (ledger.db_version_token(), copy.deepcopy(payload))
    return payload


def get_multi_repo_attention_inbox(repos: Sequence[pathlib.Path], *, agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    items, seen = [], set()
    for raw_r in repos:
        try:
            rr = cached_resolve_repo_root(raw_r)
        except BountyError:
            continue
        if (rh := compute_repo_hash(rr)) in seen:
            continue
        seen.add(rh)
        for it in (get_attention_inbox(rr, agent_lens_home=agent_lens_home).get("items") or []):
            items.append({"repoPath": str(rr), "repoName": rr.name or "local-repo", **it})
    items.sort(key=lambda it: str(it.get("createdAt") or ""), reverse=True)
    items.sort(key=lambda it: {"critical": 0, "high": 1, "normal": 2}.get(str(it.get("severity") or "normal"), 2))
    return {"ok": True, "count": len(items), "criticalCount": sum(1 for i in items if i.get("severity") == "critical"), "highCount": sum(1 for i in items if i.get("severity") == "high"), "items": items}


def resolve_attention_inbox_batch(
    repo_root: pathlib.Path,
    *,
    bounty_ids: Sequence[str] = (),
    items: Optional[Sequence[Mapping[str, Any]]] = None,
    action: str,
    steering_note: str = "",
    risk_acknowledge: bool = False,
    persist_risk_ack: bool = False,
    require_reviewed_state: bool = True,
    run_sync: bool = False,
    agent_lens_home: Optional[pathlib.Path] = None,
    runner_cmd: Optional[str] = None,
    proc_runner: Optional[ProcessGroupRunner] = None,
) -> Dict[str, Any]:
    rr, hd = resolve_repo_root(repo_root), resolve_agent_lens_home(agent_lens_home)
    rh = compute_repo_hash(rr)
    return resolve_inbox_batch(
        BountyLedger(hd),
        rh,
        bounty_ids=bounty_ids,
        items=items,
        repo_path=str(rr),
        action=action,
        steering_note=steering_note,
        risk_acknowledge=risk_acknowledge,
        persist_risk_ack=persist_risk_ack,
        require_reviewed_state=require_reviewed_state,
        on_approve=lambda bid, ctx: resume_bounty(
            rr, bid,
            steering_note=str(ctx.get("steeringNote") or ""),
            risk_ack=ctx.get("riskAck") if isinstance(ctx.get("riskAck"), dict) else None,
            expected_status=str(ctx.get("expectedStatus") or "") or None,
            expected_revision=str(ctx.get("expectedRevision") or "") or None,
            expected_attention_id=str(ctx.get("attentionId") or "") or None,
            _close_attention_ids=ctx.get("closeAttentionIds"),
            _close_attention_status="approved",
            _close_attention_disposition=str(action or "approve").strip().lower(),
            run_sync=run_sync, agent_lens_home=hd, runner_cmd=runner_cmd, proc_runner=proc_runner,
        ),
        on_retry=lambda bid, ctx: resume_bounty(
            rr, bid,
            steering_note=steering_note,
            expected_status=str(ctx.get("expectedStatus") or "") or None,
            expected_revision=str(ctx.get("expectedRevision") or "") or None,
            expected_attention_id=str(ctx.get("attentionId") or "") or None,
            _close_attention_ids=ctx.get("closeAttentionIds"),
            _close_attention_status="retried",
            _close_attention_disposition="retry",
            run_sync=run_sync, agent_lens_home=hd, runner_cmd=runner_cmd, proc_runner=proc_runner,
        ),
        on_terminate=lambda bid, ctx: purge_bounty(
            rr, bid,
            agent_lens_home=hd,
            expected_statuses=(str(ctx["expectedStatus"]),) if ctx.get("expectedStatus") else None,
            expected_revision=str(ctx.get("expectedRevision") or "") or None,
            expected_attention_id=str(ctx.get("attentionId") or "") or None,
        ),
        on_merge=lambda bid, ctx: merge_bounty(
            rr, bid,
            agent_lens_home=hd, runner_cmd=runner_cmd, proc_runner=proc_runner,
            expected_revision=str(ctx.get("expectedRevision") or "") or None,
            expected_attention_id=str(ctx.get("attentionId") or "") or None,
        ),
    )


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="backread", description="Backread local workbench and tasks.", epilog="Also available: recent, usage, menubar, sync-sessions, matters, write-card, replay, release:host. Run a command with --help for details.")
    sub = parser.add_subparsers(dest="command")

    def _add(name: str, *, need_id: bool = False, with_json: bool = True) -> argparse.ArgumentParser:
        p = sub.add_parser(name)
        p.add_argument("--repo", default=None)
        if need_id:
            p.add_argument("--id", required=True)
        p.add_argument("--agent-lens-home", default=None)
        if with_json:
            p.add_argument("--json", dest="as_json", action="store_true", default=False)
        return p

    ps = _add("serve", with_json=False)
    for opt in ("--host", "--static-dir", "--home", "--code-root", "--agents-dir", "--store-dir", "--backup-root"):
        ps.add_argument(opt, default=None)
    ps.add_argument("--port", type=int, default=None)
    ps.add_argument("--mock-only", action="store_true", default=False)
    ps.add_argument("--gemini-dir", "--antigravity-dir", dest="gemini_dir", default=None)

    pp = _add("profile")
    pp.add_argument("--days", type=float, default=14.0)
    pp.add_argument("--limit", type=int, default=100)
    pp.add_argument("--min-sessions", type=int, default=5)
    pp.add_argument("--all-workspaces", action="store_true", default=False)
    pp.add_argument("--include-bounties", action="store_true", default=False)
    for opt in ("--home", "--code-root", "--agents-dir"):
        pp.add_argument(opt, default=None)
    pp.add_argument("--gemini-dir", "--antigravity-dir", dest="gemini_dir", default=None)

    pr = _add("run")
    pr.add_argument("--bounty", required=True)
    pr.add_argument("--backend", choices=VALID_EXECUTION_BACKENDS, default=None)
    _add("verify", need_id=True)
    _add("resume", need_id=True).add_argument("--backend", choices=VALID_EXECUTION_BACKENDS, default="auto")
    _add("open", need_id=True).add_argument("--app", default="Antigravity")
    for cmd in ("merge", "purge", "revert", "inspect"):
        _add(cmd, need_id=True)
    _add("impossible", need_id=True).add_argument("--keep-worktree", action="store_true", default=False)
    for cmd in ("metrics", "doctor"):
        _add(cmd)
    _add("preflight").add_argument("source")
    pi = _add("import")
    pi.add_argument("source")
    for flg in ("--defer-protected", "--auto-chain", "--paused-only", "--dry-run", "--sync"):
        pi.add_argument(flg, action="store_true", default=False)
    return parser


def cli_main(argv: Optional[Sequence[str]] = None) -> int:
    eff_argv = list(argv) if argv is not None else sys.argv[1:]
    if eff_argv and eff_argv[0] in (
        "init", "brief", "seed", "focus", "unfocus", "trace", "attach",
        "wait", "resolve", "fold", "matters", "import-legacy", "sync-cloud", "hook",
    ):
        from ..matter_ledger.cli import cli_main as ledger_cli_main
        return ledger_cli_main(eff_argv)

    parser = _build_cli_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    command = getattr(args, "command", None)
    if not command:
        parser.print_help(sys.stderr)
        return 2

    if command == "serve":
        from ..server import main as server_main
        srv_argv: List[str] = []
        for attr, flg in (("repo", "--repo"), ("host", "--host"), ("port", "--port"), ("static_dir", "--static-dir"), ("agent_lens_home", "--agent-lens-home"), ("home", "--home"), ("code_root", "--code-root"), ("gemini_dir", "--gemini-dir"), ("agents_dir", "--agents-dir"), ("store_dir", "--store-dir"), ("backup_root", "--backup-root")):
            if (val := getattr(args, attr, None)) is not None:
                srv_argv.extend([flg, str(val)])
        if args.mock_only:
            srv_argv.append("--mock-only")
        return server_main(srv_argv)

    if command == "profile":
        from ..profiler import format_profile_report, profile_sessions
        rep_p = profile_sessions(
            repo_path=pathlib.Path(args.repo).expanduser() if args.repo else None,
            all_workspaces=bool(args.all_workspaces),
            days=float(args.days),
            limit=int(args.limit),
            include_bounties=bool(args.include_bounties),
            min_sessions_for_zombie=int(args.min_sessions),
            home_dir=pathlib.Path(args.home).expanduser() if args.home else None,
            code_root=pathlib.Path(args.code_root).expanduser() if args.code_root else None,
            global_agents_dir=pathlib.Path(args.agents_dir).expanduser() if args.agents_dir else None,
            gemini_dir=pathlib.Path(args.gemini_dir).expanduser() if args.gemini_dir else None,
        )
        print(json.dumps(rep_p, ensure_ascii=False, indent=2) if bool(getattr(args, "as_json", False)) else format_profile_report(rep_p))
        return 0

    home_ov = pathlib.Path(args.agent_lens_home).expanduser() if args.agent_lens_home else None
    as_json = bool(getattr(args, "as_json", False))

    if command == "doctor":
        res = doctor_preflight(args.repo, agent_lens_home=home_ov)
        if as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"Backread Doctor ({res['repoPath']}): {'READY' if res['ready'] else 'ACTION REQUIRED'}")
            for c in res["checks"]:
                print(f"  [{c['status'].upper()}] {c['label']}: {c['detail']}")
                if c.get("hint"):
                    print(f"        Fix: {c['hint']}")
        return 0 if res.get("ready") else 1

    if command in ("preflight", "import"):
        from .bundle import format_preflight_text, import_bounty_bundle, load_bounty_bundle_from_path, parse_bounty_bundle, preflight_bounty_bundle
        try:
            raw_src = str(args.source or "").strip()
            if raw_src == "-":
                raw_c, src_dir = sys.stdin.read(), pathlib.Path.cwd()
                pb = parse_bounty_bundle(raw_c, source_dir=src_dir)
            else:
                sp = pathlib.Path(raw_src).expanduser().resolve()
                pb, raw_c, src_dir = load_bounty_bundle_from_path(sp), "", (sp if sp.is_dir() else sp.parent)
            try:
                def_repo = resolve_repo_root(args.repo)
            except BountyError:
                def_repo = None
                if args.repo:
                    raise
            if command == "preflight":
                rep = preflight_bounty_bundle(raw_c, default_repo=def_repo, agent_lens_home=home_ov, source_dir=src_dir, parsed_bundle=pb)
                print(json.dumps(rep, ensure_ascii=False, indent=2) if as_json else format_preflight_text(rep))
                return 0 if rep.get("ready") else (1 if not rep.get("ok") else 2)
            res = import_bounty_bundle(raw_c, default_repo=def_repo, agent_lens_home=home_ov, source_dir=src_dir, parsed_bundle=pb, defer_protected=bool(args.defer_protected), apply_suggested_chain=bool(args.auto_chain), paused_only=bool(args.paused_only), dry_run=bool(args.dry_run), run_sync=bool(args.sync))
            if as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"{'Dry-run preview' if res.get('dryRun') else 'Imported'}: {res['importedCount']} tasks (launched: {res['launchedCount']}, waiting: {res['waitingCount']}, deferred: {res['deferredCount']})")
                for rp, did in (res.get("dagIdsByRepo") or {}).items():
                    print(f"  - {pathlib.Path(rp).name}: DAG {did}")
            return 0
        except BountyError as exc:
            print(json.dumps({"ok": False, "error": exc.code, "message": exc.message, **exc.extra}, ensure_ascii=False, indent=2) if as_json else f"Error [{exc.code}]: {exc.message}", file=sys.stdout if as_json else sys.stderr)
            return 1

    try:
        rr = resolve_repo_root(args.repo)
        if command == "metrics":
            pl = list_bounties_payload(rr, agent_lens_home=home_ov)
            out = {"ok": True, "repoPath": pl["repoPath"], "metrics": pl["metrics"]}
            m = out["metrics"]
            print(json.dumps(out, ensure_ascii=False, indent=2) if as_json else f"Revert Rate: {m['revertRatePct']}% | Decision Latency: {m['decisionLatencySec']}s | Purge Ratio: {m['purgeRatioPct']}% | Entry Locked: {m['entryLocked']}")
            return 0
        dispatch = {
            "run": lambda: run_bounty_file(rr, pathlib.Path(args.bounty).expanduser(), agent_lens_home=home_ov, execution_backend=getattr(args, "backend", None)),
            "verify": lambda: verify_bounty(rr, args.id, agent_lens_home=home_ov),
            "resume": lambda: resume_bounty(rr, args.id, execution_backend=str(getattr(args, "backend", "auto") or "auto"), run_sync=True, agent_lens_home=home_ov),
            "open": lambda: open_bounty_in_antigravity(rr, args.id, app_name=str(getattr(args, "app", "Antigravity") or "Antigravity"), agent_lens_home=home_ov),
            "merge": lambda: merge_bounty(rr, args.id, agent_lens_home=home_ov),
            "purge": lambda: purge_bounty(rr, args.id, agent_lens_home=home_ov),
            "revert": lambda: revert_bounty(rr, args.id, agent_lens_home=home_ov),
            "impossible": lambda: archive_impossible_bounty(rr, args.id, cleanup_worktree=not bool(args.keep_worktree), agent_lens_home=home_ov),
            "inspect": lambda: inspect_bounty(rr, args.id, agent_lens_home=home_ov),
        }
        if command not in dispatch:
            parser.print_help(sys.stderr)
            return 2
        res = dispatch[command]()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if (command not in ("run", "verify", "resume") or res.get("ok")) else 1
    except BountyError as exc:
        err = {"ok": False, "error": exc.code, "message": exc.message, **exc.extra}
        print(json.dumps(err, ensure_ascii=False, indent=2) if as_json else f"Error [{exc.code}]: {exc.message}", file=sys.stdout if as_json else sys.stderr)
        return 1
