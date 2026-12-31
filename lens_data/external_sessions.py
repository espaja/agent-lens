"""Read-only multi-agent session discovery & detail adapter for Codex (~/.codex), Claude Code (~/.claude), and Pi (~/.pi)."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .activity import Trace, recent_trace, signals
from .codex_run import CodexRun
from .compactions import Compactions
from .run_timing import MessageTiming
from .run_usage import RunUsage
from .parse_cache import cache_get, cache_put, file_stat_sig, is_path_under_home
from .schema import (
    SCHEMA_VERSION,
    GlobalItem,
    SessionSummary,
    WorkspaceNode,
    display_path,
    fmt_time_ago,
    line_count,
    parse_iso_timestamp,
    read_excerpt,
    scrub_sensitive_text,
    slugify_id,
    to_file_url,
    ts_to_iso,
    ts_to_local_hhmm,
)

_LOG = logging.getLogger(__name__)
_WatchSource = Callable[[pathlib.Path], None]
_EXT_LOCK = threading.Lock()
_CLAUDE_FILE_CACHE: Dict[str, Tuple[int, int, Optional[Dict[str, Any]], bool]] = {}
_PI_FILE_CACHE: Dict[str, Tuple[int, int, Optional[Dict[str, Any]], bool]] = {}
_CODEX_SUMMARY_MAP_CACHE: Tuple[str, int, Dict[str, pathlib.Path]] = ("", 0, {})
_CODEX_ROLLOUT_TS_PREFIX_RE = re.compile(r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)$")
_MAX_CLAUDE_CACHE = 512
_MAX_PI_CACHE = 512

_SKIP_USER_PREFIXES = (
    "<environment_context",
    "<permissions",
    "<INSTRUCTIONS",
    "# AGENTS.md",
    "<skill>",
    "<local-command",
    "<command-name>",
    "<system-reminder>",
)


def _clean_one_line(raw: Any, max_chars: int = 110) -> str:
    txt = " ".join(str(raw or "").split()).strip()
    if not txt:
        return ""
    if len(txt) > 1024 and not txt.startswith(("{", "[")):
        cut = max(max_chars + 512, 1024)
        sp = txt.find(" ", cut)
        if sp >= 0 and sp <= cut + 256:
            txt = txt[:sp]
        else:
            txt = txt[: cut + 256]
    return scrub_sensitive_text(txt)[:max_chars]


def _is_noise_user_text(txt: str) -> bool:
    s = txt.strip()
    if not s:
        return True
    if any(s.startswith(p) for p in _SKIP_USER_PREFIXES):
        return True
    if s in ("[Request interrupted by user]", "[Request interrupted by user for tool use]"):
        return True
    return False


def _match_cwd_to_workspace(
    raw_cwd: str,
    workspaces: Sequence[WorkspaceNode],
    home_dir: pathlib.Path,
) -> Tuple[Optional[WorkspaceNode], str, str]:
    cleaned = (raw_cwd or "").strip()
    if not cleaned:
        return None, "unassigned", "Unbound workspace"
    norm_cwd = cleaned.rstrip("/")
    best: Optional[WorkspaceNode] = None
    best_len = -1
    for ws in workspaces:
        fp = str(ws.get("fullPath") or "").rstrip("/")
        if not fp:
            continue
        if (norm_cwd == fp or norm_cwd.startswith(fp + "/")) and len(fp) > best_len:
            best = ws
            best_len = len(fp)
    if best is not None:
        return best, str(best["id"]), str(best.get("label") or best["id"])

    # Fallback: match remote/migrated repo path by trailing folder name when unique
    tail_name = pathlib.PurePosixPath(norm_cwd.replace("\\", "/")).name.lower()
    if len(tail_name) >= 3:
        by_name = [
            ws
            for ws in workspaces
            if pathlib.PurePosixPath(str(ws.get("fullPath") or "").replace("\\", "/")).name.lower() == tail_name
        ]
        if len(by_name) == 1:
            hit = by_name[0]
            return hit, str(hit["id"]), str(hit.get("label") or hit["id"])

    if norm_cwd.startswith("/"):
        rel = display_path(pathlib.Path(norm_cwd), home_dir)
        return None, "unassigned", rel
    return None, "unassigned", "Unbound workspace"


_SAFE_EXT_ID_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,180}$")


def _is_safe_ext_id(raw: str) -> bool:
    s = (raw or "").strip()
    return bool(s and _SAFE_EXT_ID_RE.fullmatch(s) and ".." not in s and not s.startswith("."))


def _is_contained_path(candidate: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        r_real = os.path.realpath(str(root)).rstrip(os.sep)
        c_real = os.path.realpath(str(candidate)).rstrip(os.sep)
        return c_real.startswith(r_real + os.sep)
    except OSError:
        return False


def _normalize_external_query_id(raw_id: str) -> Tuple[str, str]:
    s = (raw_id or "").strip()
    if not _is_safe_ext_id(s):
        return "", ""
    low = s.lower()
    if low.startswith("codex:"):
        rest = s[6:].strip()
        return ("codex", rest) if _is_safe_ext_id(rest) else ("", "")
    if low.startswith("claude:"):
        rest = s[7:].strip()
        return ("claude", rest) if _is_safe_ext_id(rest) else ("", "")
    if low.startswith("pi:"):
        rest = s[3:].strip()
        return ("pi", rest) if _is_safe_ext_id(rest) else ("", "")
    return "", s


def _scandir_matching_files(root: pathlib.Path, suffixes: Tuple[str, ...]) -> List[pathlib.Path]:
    """Fast recursive os.scandir() walker replacing Path.rglob()."""
    root_str = str(root)
    if not os.path.isdir(root_str):
        return []
    out: List[pathlib.Path] = []
    stack = [root_str]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.name.endswith(suffixes) and (
                            entry.is_file(follow_symlinks=False)
                            or (entry.is_symlink() and entry.is_file(follow_symlinks=True))
                        ):
                            out.append(pathlib.Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def _build_codex_rollout_summary_index(codex_dir: pathlib.Path) -> Dict[str, pathlib.Path]:
    global _CODEX_SUMMARY_MAP_CACHE
    sum_dir = codex_dir / "memories" / "rollout_summaries"
    try:
        if not sum_dir.is_dir():
            return {}
        dir_mtime = int(sum_dir.stat().st_mtime_ns)
    except OSError:
        return {}

    codex_key = os.path.realpath(str(codex_dir))
    with _EXT_LOCK:
        if _CODEX_SUMMARY_MAP_CACHE[0] == codex_key and _CODEX_SUMMARY_MAP_CACHE[1] == dir_mtime and _CODEX_SUMMARY_MAP_CACHE[2]:
            return dict(_CODEX_SUMMARY_MAP_CACHE[2])

    mapping: Dict[str, pathlib.Path] = {}
    entries: List[pathlib.Path] = []
    try:
        with os.scandir(str(sum_dir)) as it:
            for entry in it:
                if entry.name.endswith(".md"):
                    entries.append(pathlib.Path(entry.path))
    except OSError:
        entries = []
    for md_p in entries:
        if not _is_contained_path(md_p, sum_dir):
            continue
        try:
            with md_p.open("r", encoding="utf-8", errors="ignore") as fh:
                for _ in range(8):
                    ln = fh.readline()
                    if not ln:
                        break
                    if ln.startswith("thread_id:"):
                        tid = ln.split(":", 1)[1].strip()
                        if tid:
                            mapping[tid] = md_p
                        break
        except OSError as exc:
            _LOG.debug("Ignored rollout summary read error: %s", exc)

    with _EXT_LOCK:
        _CODEX_SUMMARY_MAP_CACHE = (codex_key, dir_mtime, dict(mapping))
    return mapping


def _record_ext_diag_error(diagnostics: Optional[Dict[str, Any]], code: str) -> None:
    if diagnostics is None:
        return
    errs = diagnostics.setdefault("errors", [])
    if code not in errs:
        errs.append(code)


def _ext_readable_stat_sig(path: pathlib.Path) -> Optional[Tuple[str, int, int, int, int, int]]:
    """Return `(real, dev, ino, mtime_ns, size, st_mode)` iff path is a readable file, else None."""
    try:
        real = os.path.realpath(str(path))
        st = os.stat(real)
        if not os.access(real, os.R_OK):
            return None
        return (real, int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size), int(st.st_mode))
    except OSError:
        return None


def _ext_optional_stat_sig(path: pathlib.Path) -> Optional[Tuple[str, int, int, int, int, int]]:
    """Stat signature for optional WAL sidecar: None if absent (ENOENT), sentinel if unreadable, 6-tuple if readable."""
    try:
        real = os.path.realpath(str(path))
        st = os.stat(real)
        if not os.access(real, os.R_OK):
            return ("__unreadable__", -1, -1, -1, -1, int(st.st_mode))
        return (real, int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size), int(st.st_mode))
    except FileNotFoundError:
        return None
    except OSError:
        return ("__error__", -1, -1, -1, -1, -1)


def _find_codex_state_db(
    codex_dir: pathlib.Path,
    *,
    diagnostics: Optional[Dict[str, Any]] = None,
) -> Optional[pathlib.Path]:
    cand5 = codex_dir / "state_5.sqlite"
    try:
        if cand5.is_file():
            return cand5
        if cand5.is_symlink():
            _record_ext_diag_error(diagnostics, "codex_state_db_unreadable")
        candidates = sorted(codex_dir.glob("state_*.sqlite"), reverse=True)
        for cand in candidates:
            if cand.is_file():
                return cand
            _record_ext_diag_error(diagnostics, "codex_state_db_unreadable")
        return None
    except OSError:
        _record_ext_diag_error(diagnostics, "codex_state_db_unreadable")
        return None


def _scan_codex_summaries(
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    *,
    limit: int = 80,
    target_thread_id: str = "",
    keyword_filter: str = "",
    source_paths: Optional[Dict[str, pathlib.Path]] = None,
    diagnostics: Optional[Dict[str, Any]] = None,
) -> List[Tuple[float, SessionSummary]]:
    codex_dir = home_dir / ".codex"
    try:
        if not codex_dir.exists() and not codex_dir.is_symlink():
            return []
        if not codex_dir.is_dir():
            _record_ext_diag_error(diagnostics, "codex_dir_unreadable")
            return []
    except OSError:
        _record_ext_diag_error(diagnostics, "codex_dir_unreadable")
        return []

    db_path = _find_codex_state_db(codex_dir, diagnostics=diagnostics)
    rows: List[Tuple[str, float, str, str, str, str]] = []
    indexed_rollout_realpaths: Set[str] = set()
    indexed_rollout_names: Set[str] = set()
    indexed_thread_ids: Set[str] = set()
    if db_path is not None:
        codex_str_pref = str(codex_dir).rstrip(os.sep) + os.sep
        try:
            codex_real_pref = os.path.realpath(str(codex_dir)).rstrip(os.sep) + os.sep
        except OSError:
            codex_real_pref = codex_str_pref

        def _fast_contained_codex(rp_str: str) -> bool:
            if rp_str.startswith(codex_str_pref) and "/.." not in rp_str and not os.path.islink(rp_str):
                return True
            try:
                return os.path.realpath(rp_str).rstrip(os.sep).startswith(codex_real_pref)
            except OSError:
                return False

        eff_lim = max(10, limit)
        db_cache_hit = False
        db_cache_key = ""
        db_cache_sig: Any = None
        if diagnostics is None:
            db_sig = _ext_readable_stat_sig(db_path)
            if db_sig is not None and is_path_under_home(db_path):
                wal_sig = _ext_optional_stat_sig(pathlib.Path(str(db_path) + "-wal"))
                if wal_sig is None or wal_sig[0] not in ("__unreadable__", "__error__"):
                    db_cache_sig = (db_sig, wal_sig)
                    db_cache_key = f"{db_sig[0]}|{eff_lim}|{target_thread_id}|{keyword_filter}"
                    cached_rows = cache_get(pathlib.Path.home(), "ext_codex_rows", "v2", db_cache_key, db_cache_sig)
                    if isinstance(cached_rows, list):
                        try:
                            for item in cached_rows:
                                tid_c = str(item[0])
                                rp_c = str(item[6])
                                if source_paths is not None and rp_c and _fast_contained_codex(rp_c):
                                    source_paths[f"codex:{tid_c}"] = pathlib.Path(rp_c)
                                rows.append((tid_c, float(item[1]), str(item[2]), str(item[3]), str(item[4]), str(item[5])))
                            db_cache_hit = True
                        except (IndexError, TypeError, ValueError):
                            rows.clear()
                            db_cache_hit = False

        if not db_cache_hit and not os.access(str(db_path), os.R_OK):
            _record_ext_diag_error(diagnostics, "codex_state_db_unreadable")
            db_cache_hit = True

        if not db_cache_hit:
            con: Optional[sqlite3.Connection] = None
            raw_cache_rows: List[List[Any]] = []
            sql_ok = False
            try:
                has_wal = os.path.exists(str(db_path) + "-wal")
                uri_params = "mode=ro" if has_wal else "mode=ro&immutable=1"
                try:
                    con = sqlite3.connect(f"file:{db_path}?{uri_params}", uri=True, timeout=3.0)
                except sqlite3.Error:
                    alt_params = "mode=ro&immutable=1" if has_wal else "mode=ro"
                    con = sqlite3.connect(f"file:{db_path}?{alt_params}", uri=True, timeout=3.0)
                cols = {str(r[1]) for r in con.execute("PRAGMA table_info(threads)").fetchall()}
                if "id" not in cols or "updated_at" not in cols or "cwd" not in cols:
                    _record_ext_diag_error(diagnostics, "codex_state_schema_incomplete")
                if "id" in cols and "updated_at" in cols:
                    if diagnostics is not None and not diagnostics.get("_errors_only"):
                        rp_col = "COALESCE(rollout_path, '')" if "rollout_path" in cols else "''"
                        all_cwd_col = "COALESCE(cwd, '')" if "cwd" in cols else "''"
                        act_paths = diagnostics.setdefault("activityPaths", [])
                        for tr_id, tr_rp, tr_cwd, tr_ut in con.execute(
                            f"SELECT id, {rp_col}, {all_cwd_col}, COALESCE(updated_at, 0) FROM threads"
                        ).fetchall():
                            tid_s = str(tr_id or "").strip()
                            if tid_s:
                                indexed_thread_ids.add(tid_s)
                            rp_s = str(tr_rp or "").strip()
                            if rp_s:
                                indexed_rollout_names.add(os.path.basename(rp_s))
                                try:
                                    indexed_rollout_realpaths.add(os.path.realpath(rp_s))
                                except OSError:
                                    indexed_rollout_realpaths.add(rp_s)
                            cwd_raw = str(tr_cwd or "").strip()
                            ut_val = float(tr_ut or 0.0)
                            if ut_val > 10_000_000_000:
                                ut_val = ut_val / 1000.0
                            if cwd_raw and ut_val > 0.0:
                                act_paths.append((cwd_raw, ut_val))
                    name_expr = (
                        "COALESCE(NULLIF(name,''), NULLIF(title,''), substr(COALESCE(first_user_message,''), 1, 120))"
                        if "name" in cols
                        else "COALESCE(NULLIF(title,''), '')"
                    )
                    cwd_expr = "COALESCE(cwd, '')" if "cwd" in cols else "''"
                    mdl_expr = "COALESCE(model, 'Codex')" if "model" in cols else "'Codex'"
                    br_expr = "COALESCE(git_branch, '')" if "git_branch" in cols else "''"
                    parent_clause = "attached_thread_parent_id IS NULL" if "attached_thread_parent_id" in cols else "1=1"
                    base_where = (
                        f"{parent_clause} AND COALESCE(title, '') != 'Guardian review' "
                        "AND COALESCE(title, '') != 'Reply with exact string OK'"
                    )

                    params: List[Any] = []
                    extra_where = ""
                    if keyword_filter:
                        kw_like = f"%{keyword_filter.lower()}%"
                        extra_where = f" AND (lower({name_expr}) LIKE ? OR lower({cwd_expr}) LIKE ? OR lower({br_expr}) LIKE ?)"
                        params.extend([kw_like, kw_like, kw_like])

                    path_expr = "rollout_path" if "rollout_path" in cols else "''"
                    sql = (
                        f"SELECT id, updated_at, {cwd_expr}, {name_expr}, {mdl_expr}, {br_expr}, {path_expr} "
                        f"FROM threads WHERE {base_where}{extra_where} "
                        f"ORDER BY updated_at DESC LIMIT ?"
                    )
                    fetched = con.execute(sql, (*params, eff_lim)).fetchall()
                    if diagnostics is not None and len(fetched) >= eff_lim:
                        diagnostics["truncated"] = True
                    for r in fetched:
                        rp_str = str(r[6] or "")
                        if source_paths is not None and rp_str and _fast_contained_codex(rp_str):
                            source_paths[f"codex:{r[0]}"] = pathlib.Path(rp_str)
                        row_t = (str(r[0]), float(r[1] or 0), str(r[2] or ""), str(r[3] or ""), str(r[4] or "Codex"), str(r[5] or ""))
                        rows.append(row_t)
                        if db_cache_key:
                            raw_cache_rows.append([row_t[0], row_t[1], row_t[2], row_t[3], row_t[4], row_t[5], rp_str])

                    if target_thread_id and _is_safe_ext_id(target_thread_id) and not any(r[0] == target_thread_id for r in rows):
                        t_sql = (
                            f"SELECT id, updated_at, {cwd_expr}, {name_expr}, {mdl_expr}, {br_expr}, {path_expr} "
                            f"FROM threads WHERE id = ? LIMIT 1"
                        )
                        for r in con.execute(t_sql, (target_thread_id,)).fetchall():
                            rp_str = str(r[6] or "")
                            if source_paths is not None and rp_str and _fast_contained_codex(rp_str):
                                source_paths[f"codex:{r[0]}"] = pathlib.Path(rp_str)
                            row_t = (str(r[0]), float(r[1] or 0), str(r[2] or ""), str(r[3] or ""), str(r[4] or "Codex"), str(r[5] or ""))
                            rows.append(row_t)
                            if db_cache_key:
                                raw_cache_rows.append([row_t[0], row_t[1], row_t[2], row_t[3], row_t[4], row_t[5], rp_str])
                    sql_ok = True
            except (sqlite3.Error, OSError) as exc:
                _LOG.debug("Codex state sqlite scan fallback: %s", exc)
                _record_ext_diag_error(diagnostics, "codex_state_db_unreadable")
            finally:
                if con is not None:
                    try:
                        con.close()
                    except sqlite3.Error as exc:
                        _LOG.debug("Ignored close error: %s", exc)
            if sql_ok and db_cache_key and db_cache_sig is not None and rows:
                cache_put(pathlib.Path.home(), "ext_codex_rows", "v2", db_cache_key, db_cache_sig, raw_cache_rows)

    if not rows:
        idx_file = codex_dir / "session_index.jsonl"
        try:
            if idx_file.is_file():
                lines = idx_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                fallback_rows = 0
                non_empty_lines = 0
                malformed_lines = 0
                for ln in reversed(lines[-max(200, limit * 3) :]):
                    if not ln.strip():
                        continue
                    non_empty_lines += 1
                    try:
                        obj = json.loads(ln)
                    except (json.JSONDecodeError, ValueError):
                        malformed_lines += 1
                        continue
                    if not isinstance(obj, dict):
                        malformed_lines += 1
                        continue
                    tid = str(obj.get("id") or "").strip()
                    tname = str(obj.get("thread_name") or obj.get("title") or "").strip()
                    if not tid or tname == "Guardian review":
                        continue
                    if keyword_filter and keyword_filter.lower() not in f"{tid} {tname}".lower():
                        if not (target_thread_id and tid == target_thread_id):
                            continue
                    ut = parse_iso_timestamp(str(obj.get("updated_at") or "")) or 0.0
                    rows.append((tid, ut, "", tname, "Codex", ""))
                    fallback_rows += 1
                    if len(rows) >= limit and (not target_thread_id or any(x[0] == target_thread_id for x in rows)):
                        break
                if fallback_rows > 0:
                    # session_index.jsonl omits cwd, so workspace association cannot be verified
                    _record_ext_diag_error(diagnostics, "codex_workspace_unverified")
                if malformed_lines > 0 or (non_empty_lines > 0 and fallback_rows == 0 and not keyword_filter and not target_thread_id):
                    _record_ext_diag_error(diagnostics, "codex_session_index_unreadable")
            elif idx_file.is_symlink():
                _record_ext_diag_error(diagnostics, "codex_session_index_unreadable")
        except OSError as exc:
            _LOG.debug("Codex session_index fallback error: %s", exc)
            _record_ext_diag_error(diagnostics, "codex_session_index_unreadable")

    # Reconcile native rollout files under ~/.codex/sessions against indexed state DB rows (even when DB is non-empty)
    if diagnostics is not None and not diagnostics.get("_errors_only"):
        sessions_dir = codex_dir / "sessions"
        try:
            if sessions_dir.exists() or sessions_dir.is_symlink():
                if not sessions_dir.is_dir():
                    _record_ext_diag_error(diagnostics, "codex_sessions_unreadable")
                else:
                    found_unindexed = False
                    stack = [str(sessions_dir)]
                    while stack and not found_unindexed:
                        cur_dir = stack.pop()
                        try:
                            with os.scandir(cur_dir) as it:
                                for entry in it:
                                    if entry.is_dir(follow_symlinks=False):
                                        stack.append(entry.path)
                                    elif entry.name.endswith((".jsonl", ".jsonl.zst")):
                                        if not indexed_thread_ids and not indexed_rollout_realpaths:
                                            found_unindexed = True
                                            break
                                        e_name = entry.name
                                        e_base = e_name[:-4] if e_name.endswith(".zst") else e_name
                                        e_real = os.path.realpath(entry.path)
                                        if (
                                            e_real in indexed_rollout_realpaths
                                            or e_name in indexed_rollout_names
                                            or e_base in indexed_rollout_names
                                        ):
                                            continue
                                        # Fallback: match thread UUID/ID embedded at end of Codex rollout filename
                                        stem_no_ext = e_base[:-6] if e_base.endswith(".jsonl") else e_base
                                        if any(stem_no_ext.endswith(tid) for tid in indexed_thread_ids):
                                            continue
                                        found_unindexed = True
                                        break
                        except OSError:
                            _record_ext_diag_error(diagnostics, "codex_sessions_unreadable")
                            break
                    if found_unindexed:
                        _record_ext_diag_error(diagnostics, "codex_unindexed_rollouts")
        except OSError:
            _record_ext_diag_error(diagnostics, "codex_sessions_unreadable")

    out: List[Tuple[float, SessionSummary]] = []
    seen: set[str] = set()
    cwd_memo: Dict[str, Tuple[Optional[WorkspaceNode], str, str]] = {}
    for tid, ut_raw, cwd_s, raw_title, mdl_s, _br_s in rows:
        if not tid or tid in seen:
            continue
        seen.add(tid)
        ut = ut_raw / 1000.0 if ut_raw > 10_000_000_000 else ut_raw
        ws_hit = cwd_memo.get(cwd_s)
        if ws_hit is None:
            ws_hit = _match_cwd_to_workspace(cwd_s, workspaces, home_dir)
            cwd_memo[cwd_s] = ws_hit
        ws_obj, ws_id, ws_lbl = ws_hit
        clean_title = _clean_one_line(raw_title, 76) or f"Codex {tid[:8]}"
        full_id = f"codex:{tid}"
        summary: SessionSummary = {
            "id": full_id,
            "workspaceId": ws_id,
            "workspaceLabel": ws_lbl,
            "workspaceIds": [ws_id] if ws_obj is not None else [],
            "workspaceLabels": [ws_lbl] if ws_obj is not None else [],
            "projectName": str(ws_obj.get("projectName") or "") if ws_obj else "",
            "mountedFolders": [ws_lbl] if ws_lbl and ws_lbl != "Unbound workspace" else [],
            "title": f"[Codex] {clean_title}"[:80],
            "mode": "single",
            "modeLabel": mdl_s or "Codex",
            "status": "idle",
            "statusLabel": "Idle",
            "timeAgo": fmt_time_ago(ut),
            "lastModifiedIso": ts_to_iso(ut),
            "stepCount": 1,
            "childCount": 0,
            "sourceApp": "codex",
            "sessionKind": "human",
            "linkedCardId": "",
            "durationSec": 0.0,
            "modifiedFileCount": 0,
            "anomalyCount": 0,
            "anomalySeverity": "none",
            "issueCategory": "none",
            "issueCounts": {"error": 0, "timeout": 0, "permission": 0, "benign": 0},
            "outcome": {"kind": "idle", "label": "Idle"},
        }
        out.append((ut, summary))
    return out


def _extract_claude_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                t = str(part.get("text") or "").strip()
                if t and not _is_noise_user_text(t):
                    return t
    return ""


def _inspect_claude_jsonl_head(
    jf: pathlib.Path,
    *,
    diagnostics: Optional[Dict[str, Any]] = None,
    _batch_puts: Optional[List[Tuple[str, Any, Any]]] = None,
    _pre_stat_sig: Optional[Tuple[str, int, int, int, int, int]] = None,
    _home_real_pref: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    key = str(jf)
    stat_sig = _pre_stat_sig if _pre_stat_sig is not None else _ext_readable_stat_sig(jf)
    if stat_sig is None:
        _record_ext_diag_error(diagnostics, "claude_sessions_unreadable")
        return None
    mtime_ns, sz, st_mode = stat_sig[3], stat_sig[4], stat_sig[5]
    mtime_sec = mtime_ns / 1_000_000_000.0

    with _EXT_LOCK:
        hit = _CLAUDE_FILE_CACHE.get(key)
    if hit is not None and len(hit) == 5 and hit[0] == mtime_ns and hit[1] == sz and hit[2] == st_mode:
        if hit[4]:
            _record_ext_diag_error(diagnostics, "claude_sessions_unreadable")
        if hit[3] is not None and not str(hit[3].get("cwd") or "").strip():
            _record_ext_diag_error(diagnostics, "claude_workspace_unverified")
        return dict(hit[3]) if hit[3] is not None else None

    use_disk_cache = (
        stat_sig[0].startswith(_home_real_pref)
        if _home_real_pref is not None
        else is_path_under_home(jf)
    )
    if use_disk_cache and _batch_puts is None:
        disk_hit = cache_get(pathlib.Path.home(), "ext_claude", "v2", stat_sig[0], stat_sig)
        if isinstance(disk_hit, dict) and not disk_hit.get("malformedLines"):
            with _EXT_LOCK:
                if len(_CLAUDE_FILE_CACHE) >= _MAX_CLAUDE_CACHE:
                    _CLAUDE_FILE_CACHE.clear()
                _CLAUDE_FILE_CACHE[key] = (mtime_ns, sz, st_mode, disk_hit, False)
            if not str(disk_hit.get("cwd") or "").strip():
                _record_ext_diag_error(diagnostics, "claude_workspace_unverified")
            return dict(disk_hit)

    cwd = ""
    title = ""
    first_prompt = ""
    turn_cnt = 0
    malformed_lines = 0
    last_ts = mtime_sec
    user_samples: List[str] = []
    sample_chars = 0
    try:
        with jf.open("rb", buffering=256 * 1024) as fh:
            for raw_ln in fh:
                if not raw_ln or raw_ln[0] in (10, 13) or (raw_ln[0] in (32, 9) and not raw_ln.strip()):
                    continue
                if cwd != "" and len(raw_ln) >= 24 and raw_ln[0] == 123 and raw_ln[1] == 34:
                    tail_end = len(raw_ln)
                    while tail_end > 0 and raw_ln[tail_end - 1] in (10, 13, 32, 9):
                        tail_end -= 1
                    if tail_end > 2 and raw_ln[tail_end - 1] == 125:
                        head = raw_ln[:512]
                        if (
                            b'"user"' not in head
                            and b'"custom-title"' not in head
                            and b'"ai-title"' not in head
                            and b'"summary"' not in head
                            and (len(raw_ln) <= 512 or b'"type":"' in head or b'"type": "' in head)
                            and b'":' in head
                        ):
                            continue
                        if (
                            b'"custom-title"' not in head
                            and b'"ai-title"' not in head
                            and b'"summary"' not in head
                            and (
                                b':"tool_result"' in head
                                or b': "tool_result"' in head
                                or (
                                    b'"tool_result"' in raw_ln
                                    and b'\\"tool_result\\"' not in raw_ln
                                    and b'"text"' not in raw_ln
                                )
                            )
                        ):
                            continue
                try:
                    obj = json.loads(raw_ln)
                except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
                    malformed_lines += 1
                    continue
                if not isinstance(obj, dict):
                    malformed_lines += 1
                    continue
                if not cwd and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                    cwd = obj["cwd"].strip()
                if obj.get("timestamp"):
                    pts = parse_iso_timestamp(str(obj["timestamp"]))
                    if pts:
                        last_ts = max(last_ts, pts)
                ev_t = str(obj.get("type") or "")
                if ev_t in ("custom-title", "ai-title"):
                    cand_t = str(obj.get("customTitle") or obj.get("aiTitle") or "").strip()
                    if cand_t:
                        title = cand_t
                elif ev_t == "summary" and not title:
                    cand_s = str(obj.get("summary") or "").strip()
                    if cand_s:
                        title = cand_s
                elif ev_t == "user":
                    msg = obj.get("message")
                    content = msg.get("content") if isinstance(msg, dict) else msg
                    if isinstance(content, list) and any(
                        isinstance(x, dict) and x.get("type") == "tool_result" for x in content
                    ):
                        continue
                    txt = _extract_claude_text(content)
                    if txt and not _is_noise_user_text(txt):
                        turn_cnt += 1
                        if not first_prompt:
                            first_prompt = txt
                        if sample_chars < 4096:
                            snippet = txt[:240].lower()
                            user_samples.append(snippet)
                            sample_chars += len(snippet)
    except OSError:
        _record_ext_diag_error(diagnostics, "claude_sessions_unreadable")
        return None

    eff_title = _clean_one_line(title or first_prompt, 76)
    meta: Optional[Dict[str, Any]]
    if not eff_title and turn_cnt == 0:
        meta = None
    else:
        meta = {
            "sid": jf.stem,
            "path": str(jf),
            "cwd": cwd,
            "title": eff_title or f"Claude {jf.stem[:8]}",
            "mtime": last_ts,
            "turnCount": max(1, turn_cnt),
            "userCorpus": " ".join(user_samples),
        }

    had_malformed = malformed_lines > 0
    if had_malformed:
        _record_ext_diag_error(diagnostics, "claude_sessions_unreadable")
    if meta is not None and not str(meta.get("cwd") or "").strip():
        _record_ext_diag_error(diagnostics, "claude_workspace_unverified")

    if meta is not None and not had_malformed:
        with _EXT_LOCK:
            if len(_CLAUDE_FILE_CACHE) >= _MAX_CLAUDE_CACHE:
                _CLAUDE_FILE_CACHE.clear()
            _CLAUDE_FILE_CACHE[key] = (mtime_ns, sz, st_mode, meta, False)
        if use_disk_cache:
            if _batch_puts is not None:
                _batch_puts.append((stat_sig[0], stat_sig, meta))
            else:
                cache_put(pathlib.Path.home(), "ext_claude", "v2", stat_sig[0], stat_sig, meta)
    return dict(meta) if meta is not None else None


def _ext_cache_put_many(namespace: str, entries: Sequence[Tuple[str, Any, Any]], *, version: str = "v2") -> None:
    if not entries:
        return
    home = pathlib.Path.home()
    try:
        from . import parse_cache as _pc
        fn = getattr(_pc, "cache_put_many", None)
        if callable(fn):
            fn(namespace, entries, home=home, version=version)
            return
    except Exception as exc:
        _LOG.debug("external_sessions cache_put_many fallback: %s", exc)
    for ck, sig, val in entries:
        cache_put(home, namespace, version, ck, sig, val)


def _ext_cache_get_many(namespace: str, items: Sequence[Tuple[str, Any]], *, version: str = "v2") -> Dict[str, Any]:
    if not items:
        return {}
    home = pathlib.Path.home()
    try:
        from . import parse_cache as _pc
        fn = getattr(_pc, "cache_get_many", None)
        if callable(fn):
            return fn(namespace, items, home=home, version=version)
    except Exception as exc:
        _LOG.debug("external_sessions cache_get_many fallback: %s", exc)
    out: Dict[str, Any] = {}
    for ck, sig in items:
        val = cache_get(home, namespace, version, ck, sig)
        if val is not None:
            out[ck] = val
    return out


def _scan_claude_summaries(
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    *,
    limit: int = 60,
    target_session_id: str = "",
    keyword_filter: str = "",
    source_paths: Optional[Dict[str, pathlib.Path]] = None,
    diagnostics: Optional[Dict[str, Any]] = None,
    min_mtime_cutoff: float = 0.0,
) -> List[Tuple[float, SessionSummary]]:
    proj_root = home_dir / ".claude" / "projects"
    proj_root_str = str(proj_root)
    if not os.path.lexists(proj_root_str):
        return []
    if not os.path.isdir(proj_root_str):
        _record_ext_diag_error(diagnostics, "claude_sessions_unreadable")
        return []

    candidates: List[Tuple[float, pathlib.Path]] = []
    try:
        with os.scandir(proj_root_str) as proj_it:
            for proj_entry in proj_it:
                try:
                    if not proj_entry.is_dir(follow_symlinks=True):
                        continue
                    with os.scandir(proj_entry.path) as f_it:
                        for f_entry in f_it:
                            if not f_entry.name.endswith(".jsonl"):
                                continue
                            try:
                                st = f_entry.stat()
                                candidates.append((float(st.st_mtime), pathlib.Path(f_entry.path)))
                            except OSError:
                                _record_ext_diag_error(diagnostics, "claude_sessions_unreadable")
                                continue
                except OSError:
                    _record_ext_diag_error(diagnostics, "claude_sessions_unreadable")
                    continue
    except OSError:
        _record_ext_diag_error(diagnostics, "claude_sessions_unreadable")
        return []

    candidates.sort(key=lambda x: x[0], reverse=True)
    if min_mtime_cutoff > 0.0 and not target_session_id and not keyword_filter and diagnostics is None:
        candidates = [c for c in candidates if c[0] >= min_mtime_cutoff]
    if not candidates:
        return []

    home_real_pref = os.path.realpath(str(pathlib.Path.home())).rstrip(os.sep) + os.sep
    pre_reqs: List[Tuple[str, Tuple[str, int, int, int, int, int], str]] = []
    pre_sigs: Dict[str, Tuple[str, int, int, int, int, int]] = {}
    max_inspect = len(candidates) if (target_session_id or keyword_filter) else min(len(candidates), max(limit * 2, 80))
    for _mt, jf in candidates[:max_inspect]:
        key = str(jf)
        stat_sig = _ext_readable_stat_sig(jf)
        if stat_sig is None:
            continue
        pre_sigs[key] = stat_sig
        if not stat_sig[0].startswith(home_real_pref):
            continue
        with _EXT_LOCK:
            hit = _CLAUDE_FILE_CACHE.get(key)
        if hit is None or len(hit) != 5 or hit[0] != stat_sig[3] or hit[1] != stat_sig[4] or hit[2] != stat_sig[5]:
            pre_reqs.append((stat_sig[0], stat_sig, key))
    if pre_reqs:
        batch_hits = _ext_cache_get_many("ext_claude", [(dk, dsig) for dk, dsig, _ in pre_reqs], version="v2")
        if batch_hits:
            with _EXT_LOCK:
                for dk, dsig, key in pre_reqs:
                    dh = batch_hits.get(dk)
                    if isinstance(dh, dict) and not dh.get("malformedLines"):
                        if len(_CLAUDE_FILE_CACHE) >= _MAX_CLAUDE_CACHE:
                            _CLAUDE_FILE_CACHE.clear()
                        _CLAUDE_FILE_CACHE[key] = (dsig[3], dsig[4], dsig[5], dh, False)

    claude_batch_puts: List[Tuple[str, Any, Any]] = []
    raw_off_ext = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
    if not (raw_off_ext and raw_off_ext not in ("0", "false", "no")):
        to_native_c: List[Tuple[pathlib.Path, Tuple[str, int, int, int, int, int], str]] = []
        for _mt, jf in candidates[:max_inspect]:
            key = str(jf)
            ss_c = pre_sigs.get(key)
            if ss_c is None:
                continue
            with _EXT_LOCK:
                ch = _CLAUDE_FILE_CACHE.get(key)
            if ch is None or len(ch) != 5 or ch[0] != ss_c[3] or ch[1] != ss_c[4] or ch[2] != ss_c[5]:
                to_native_c.append((jf, ss_c, key))
        if len(to_native_c) >= 2:
            try:
                from . import _native as _nat
                fn_ext = getattr(_nat, "scan_external_heads_batch", None)
                if callable(fn_ext):
                    nat_entries = [{"id": key, "app": "claude", "path": str(jf)} for jf, _ss, key in to_native_c]
                    nat_rows = fn_ext(nat_entries, home_dir=home_dir)
                    if isinstance(nat_rows, list) and len(nat_rows) == len(to_native_c):
                        for (jf, ss_c, key), nr in zip(to_native_c, nat_rows):
                            if not isinstance(nr, dict) or nr.get("error") or nr.get("ioError") or nr.get("fallback"):
                                continue
                            mal_c = int(nr.get("malformedLines") or 0)
                            if mal_c > 0:
                                continue
                            nst = nr.get("stat")
                            if not isinstance(nst, (list, tuple)) or len(nst) < 5 or tuple(int(x) for x in nst[:5]) != ss_c[1:6]:
                                continue
                            cwd_c = str(nr.get("cwd") or "").strip()
                            title_c = str(nr.get("title") or "").strip()
                            last_ts_c = max(ss_c[3] / 1_000_000_000.0, float(nr.get("maxTs") or 0.0))
                            first_p = ""
                            turn_c = 0
                            u_samples: List[str] = []
                            s_chars = 0
                            for raw_ut in nr.get("userTexts") or ():
                                if isinstance(raw_ut, (list, tuple)):
                                    ut_s = next(
                                        (t for t in (str(x or "").strip() for x in raw_ut) if t and not _is_noise_user_text(t)),
                                        "",
                                    )
                                else:
                                    cand_u = str(raw_ut or "").strip()
                                    ut_s = cand_u if (cand_u and not _is_noise_user_text(cand_u)) else ""
                                if ut_s:
                                    turn_c += 1
                                    if not first_p:
                                        first_p = ut_s
                                    if s_chars < 4096:
                                        snip = ut_s[:240].lower()
                                        u_samples.append(snip)
                                        s_chars += len(snip)
                            eff_t = _clean_one_line(title_c or first_p, 76)
                            if not eff_t and turn_c == 0:
                                continue
                            meta_c = {
                                "sid": jf.stem,
                                "path": str(jf),
                                "cwd": cwd_c,
                                "title": eff_t or f"Claude {jf.stem[:8]}",
                                "mtime": last_ts_c,
                                "turnCount": max(1, turn_c),
                                "userCorpus": " ".join(u_samples),
                            }
                            with _EXT_LOCK:
                                if len(_CLAUDE_FILE_CACHE) >= _MAX_CLAUDE_CACHE:
                                    _CLAUDE_FILE_CACHE.clear()
                                _CLAUDE_FILE_CACHE[key] = (ss_c[3], ss_c[4], ss_c[5], meta_c, False)
                            if ss_c[0].startswith(home_real_pref):
                                claude_batch_puts.append((ss_c[0], ss_c, meta_c))
            except Exception as exc:
                _LOG.debug("scan_external_heads_batch (claude) fallback: %s", exc)

    out: List[Tuple[float, SessionSummary]] = []
    cwd_memo: Dict[str, Tuple[Optional[WorkspaceNode], str, str]] = {}
    inspected = 0
    for _mt, jf in candidates:
        is_target = bool(target_session_id and target_session_id.lower() in jf.stem.lower())
        if not is_target and not keyword_filter and inspected >= max(limit * 2, 80):
            if diagnostics is not None:
                diagnostics["truncated"] = True
            break
        inspected += 1
        meta = _inspect_claude_jsonl_head(
            jf,
            diagnostics=diagnostics,
            _batch_puts=claude_batch_puts,
            _pre_stat_sig=pre_sigs.get(str(jf)),
            _home_real_pref=home_real_pref,
        )
        if meta is None:
            continue
        if keyword_filter and not is_target:
            kw_low = keyword_filter.lower()
            hay = f"{meta['title']} {meta['cwd']} {jf.parent.name} {meta.get('userCorpus', '')}".lower()
            if kw_low not in hay:
                continue

        mcwd = meta["cwd"]
        ws_hit = cwd_memo.get(mcwd)
        if ws_hit is None:
            ws_hit = _match_cwd_to_workspace(mcwd, workspaces, home_dir)
            cwd_memo[mcwd] = ws_hit
        ws_obj, ws_id, ws_lbl = ws_hit
        full_id = f"claude:{meta['sid']}"
        if source_paths is not None:
            source_paths[full_id] = jf
        ut = float(meta["mtime"])
        summary: SessionSummary = {
            "id": full_id,
            "workspaceId": ws_id,
            "workspaceLabel": ws_lbl,
            "workspaceIds": [ws_id] if ws_obj is not None else [],
            "workspaceLabels": [ws_lbl] if ws_obj is not None else [],
            "projectName": str(ws_obj.get("projectName") or "") if ws_obj else "",
            "mountedFolders": [ws_lbl] if ws_lbl and ws_lbl != "Unbound workspace" else [],
            "title": f"[Claude] {meta['title']}"[:80],
            "mode": "single",
            "modeLabel": "Claude Code",
            "status": "idle",
            "statusLabel": "Idle",
            "timeAgo": fmt_time_ago(ut),
            "lastModifiedIso": ts_to_iso(ut),
            "stepCount": int(meta["turnCount"]),
            "childCount": 0,
            "sourceApp": "claude",
            "sessionKind": "human",
            "linkedCardId": "",
            "durationSec": 0.0,
            "modifiedFileCount": 0,
            "anomalyCount": 0,
            "anomalySeverity": "none",
            "issueCategory": "none",
            "issueCounts": {"error": 0, "timeout": 0, "permission": 0, "benign": 0},
            "outcome": {"kind": "idle", "label": "Idle"},
        }
        out.append((ut, summary))
        if len(out) >= limit and (not target_session_id or any(target_session_id.lower() in s[1]["id"].lower() for s in out)):
            if diagnostics is not None and inspected < len(candidates):
                diagnostics["truncated"] = True
            break
    if claude_batch_puts:
        _ext_cache_put_many("ext_claude", claude_batch_puts, version="v2")
    return out


def _extract_pi_sid_from_filename(jf: pathlib.Path) -> str:
    stem = jf.stem
    if "_" in stem:
        tail = stem.rsplit("_", 1)[1].strip()
        if tail:
            return tail
    return stem


def _inspect_pi_jsonl_head(
    jf: pathlib.Path,
    *,
    diagnostics: Optional[Dict[str, Any]] = None,
    _batch_puts: Optional[List[Tuple[str, Any, Any]]] = None,
    _pre_stat_sig: Optional[Tuple[str, int, int, int, int, int]] = None,
    _home_real_pref: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    key = str(jf)
    stat_sig = _pre_stat_sig if _pre_stat_sig is not None else _ext_readable_stat_sig(jf)
    if stat_sig is None:
        _record_ext_diag_error(diagnostics, "pi_sessions_unreadable")
        return None
    mtime_ns, sz, st_mode = stat_sig[3], stat_sig[4], stat_sig[5]
    mtime_sec = mtime_ns / 1_000_000_000.0

    with _EXT_LOCK:
        hit = _PI_FILE_CACHE.get(key)
    if hit is not None and len(hit) == 5 and hit[0] == mtime_ns and hit[1] == sz and hit[2] == st_mode:
        if hit[4]:
            _record_ext_diag_error(diagnostics, "pi_sessions_unreadable")
        if hit[3] is not None and not str(hit[3].get("cwd") or "").strip():
            _record_ext_diag_error(diagnostics, "pi_workspace_unverified")
        return dict(hit[3]) if hit[3] is not None else None

    use_disk_cache = (
        stat_sig[0].startswith(_home_real_pref)
        if _home_real_pref is not None
        else is_path_under_home(jf)
    )
    if use_disk_cache and _batch_puts is None:
        disk_hit = cache_get(pathlib.Path.home(), "ext_pi", "v2", stat_sig[0], stat_sig)
        if isinstance(disk_hit, dict) and not disk_hit.get("malformedLines"):
            with _EXT_LOCK:
                if len(_PI_FILE_CACHE) >= _MAX_PI_CACHE:
                    _PI_FILE_CACHE.clear()
                _PI_FILE_CACHE[key] = (mtime_ns, sz, st_mode, disk_hit, False)
            if not str(disk_hit.get("cwd") or "").strip():
                _record_ext_diag_error(diagnostics, "pi_workspace_unverified")
            return dict(disk_hit)

    sid = _extract_pi_sid_from_filename(jf)
    cwd = ""
    model = "Pi"
    first_prompt = ""
    turn_cnt = 0
    malformed_lines = 0
    last_ts = mtime_sec
    user_samples: List[str] = []
    sample_chars = 0

    try:
        with jf.open("rb", buffering=256 * 1024) as fh:
            for raw_ln in fh:
                if not raw_ln or raw_ln[0] in (10, 13) or (raw_ln[0] in (32, 9) and not raw_ln.strip()):
                    continue
                if len(raw_ln) >= 24 and raw_ln[0] == 123 and raw_ln[1] == 34:
                    tail_end = len(raw_ln)
                    while tail_end > 0 and raw_ln[tail_end - 1] in (10, 13, 32, 9):
                        tail_end -= 1
                    if tail_end > 2 and raw_ln[tail_end - 1] == 125:
                        head = raw_ln[:256]
                        if (
                            b'"type":"message"' in head
                            and b'"role":"user"' not in head
                            and (b'"role":"assistant"' in head or b'"role":"toolResult"' in head)
                        ):
                            continue
                try:
                    obj = json.loads(raw_ln)
                except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
                    malformed_lines += 1
                    continue
                if not isinstance(obj, dict):
                    malformed_lines += 1
                    continue
                ev_t = str(obj.get("type") or "")
                if obj.get("timestamp"):
                    pts = parse_iso_timestamp(str(obj["timestamp"]))
                    if pts:
                        last_ts = max(last_ts, pts)
                if ev_t == "session":
                    raw_id = str(obj.get("id") or "").strip()
                    if raw_id:
                        sid = raw_id
                    raw_cwd = str(obj.get("cwd") or "").strip()
                    if raw_cwd:
                        cwd = raw_cwd
                elif ev_t == "model_change":
                    mid = str(obj.get("modelId") or "").strip()
                    if mid:
                        model = mid
                elif ev_t == "message":
                    msg = obj.get("message")
                    if not isinstance(msg, dict) or str(msg.get("role") or "") != "user":
                        continue
                    txt = _extract_claude_text(msg.get("content"))
                    if txt and not _is_noise_user_text(txt):
                        turn_cnt += 1
                        if not first_prompt:
                            first_prompt = txt
                        if sample_chars < 4096:
                            snippet = txt[:240].lower()
                            user_samples.append(snippet)
                            sample_chars += len(snippet)
    except OSError:
        _record_ext_diag_error(diagnostics, "pi_sessions_unreadable")
        return None

    eff_title = _clean_one_line(first_prompt, 76)
    meta: Optional[Dict[str, Any]]
    if not eff_title and turn_cnt == 0:
        meta = None
    else:
        meta = {
            "sid": sid,
            "path": str(jf),
            "cwd": cwd,
            "model": model,
            "title": eff_title or f"Pi {sid[:8]}",
            "mtime": last_ts,
            "turnCount": max(1, turn_cnt),
            "userCorpus": " ".join(user_samples),
        }

    had_malformed = malformed_lines > 0
    if had_malformed:
        _record_ext_diag_error(diagnostics, "pi_sessions_unreadable")
    if meta is not None and not str(meta.get("cwd") or "").strip():
        _record_ext_diag_error(diagnostics, "pi_workspace_unverified")

    if meta is not None and not had_malformed:
        with _EXT_LOCK:
            if len(_PI_FILE_CACHE) >= _MAX_PI_CACHE:
                _PI_FILE_CACHE.clear()
            _PI_FILE_CACHE[key] = (mtime_ns, sz, st_mode, meta, False)
        if use_disk_cache:
            if _batch_puts is not None:
                _batch_puts.append((stat_sig[0], stat_sig, meta))
            else:
                cache_put(pathlib.Path.home(), "ext_pi", "v2", stat_sig[0], stat_sig, meta)
    return dict(meta) if meta is not None else None


def _scan_pi_summaries(
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    *,
    limit: int = 60,
    target_session_id: str = "",
    keyword_filter: str = "",
    source_paths: Optional[Dict[str, pathlib.Path]] = None,
    diagnostics: Optional[Dict[str, Any]] = None,
    min_mtime_cutoff: float = 0.0,
) -> List[Tuple[float, SessionSummary]]:
    pi_root = home_dir / ".pi" / "agent" / "sessions"
    pi_root_str = str(pi_root)
    if not os.path.lexists(pi_root_str):
        return []
    if not os.path.isdir(pi_root_str):
        _record_ext_diag_error(diagnostics, "pi_sessions_unreadable")
        return []

    candidates: List[Tuple[float, pathlib.Path]] = []
    try:
        with os.scandir(pi_root_str) as sess_it:
            for sd_entry in sess_it:
                try:
                    if not sd_entry.is_dir(follow_symlinks=True):
                        continue
                    with os.scandir(sd_entry.path) as f_it:
                        for f_entry in f_it:
                            if not f_entry.name.endswith(".jsonl"):
                                continue
                            try:
                                st = f_entry.stat()
                                candidates.append((float(st.st_mtime), pathlib.Path(f_entry.path)))
                            except OSError:
                                _record_ext_diag_error(diagnostics, "pi_sessions_unreadable")
                                continue
                except OSError:
                    _record_ext_diag_error(diagnostics, "pi_sessions_unreadable")
                    continue
    except OSError:
        _record_ext_diag_error(diagnostics, "pi_sessions_unreadable")
        return []

    candidates.sort(key=lambda x: x[0], reverse=True)
    if min_mtime_cutoff > 0.0 and not target_session_id and not keyword_filter and diagnostics is None:
        candidates = [c for c in candidates if c[0] >= min_mtime_cutoff]
    if not candidates:
        return []

    home_real_pref = os.path.realpath(str(pathlib.Path.home())).rstrip(os.sep) + os.sep
    pre_reqs: List[Tuple[str, Tuple[str, int, int, int, int, int], str]] = []
    pre_sigs: Dict[str, Tuple[str, int, int, int, int, int]] = {}
    max_inspect = len(candidates) if (target_session_id or keyword_filter) else min(len(candidates), max(limit * 2, 80))
    for _mt, jf in candidates[:max_inspect]:
        key = str(jf)
        stat_sig = _ext_readable_stat_sig(jf)
        if stat_sig is None:
            continue
        pre_sigs[key] = stat_sig
        if not stat_sig[0].startswith(home_real_pref):
            continue
        with _EXT_LOCK:
            hit = _PI_FILE_CACHE.get(key)
        if hit is None or len(hit) != 5 or hit[0] != stat_sig[3] or hit[1] != stat_sig[4] or hit[2] != stat_sig[5]:
            pre_reqs.append((stat_sig[0], stat_sig, key))
    if pre_reqs:
        batch_hits = _ext_cache_get_many("ext_pi", [(dk, dsig) for dk, dsig, _ in pre_reqs], version="v2")
        if batch_hits:
            with _EXT_LOCK:
                for dk, dsig, key in pre_reqs:
                    dh = batch_hits.get(dk)
                    if isinstance(dh, dict) and not dh.get("malformedLines"):
                        if len(_PI_FILE_CACHE) >= _MAX_PI_CACHE:
                            _PI_FILE_CACHE.clear()
                        _PI_FILE_CACHE[key] = (dsig[3], dsig[4], dsig[5], dh, False)

    pi_batch_puts: List[Tuple[str, Any, Any]] = []
    raw_off_pi = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
    if not (raw_off_pi and raw_off_pi not in ("0", "false", "no")):
        to_native_p: List[Tuple[pathlib.Path, Tuple[str, int, int, int, int, int], str]] = []
        for _mt, jf in candidates[:max_inspect]:
            key = str(jf)
            ss_p = pre_sigs.get(key)
            if ss_p is None:
                continue
            with _EXT_LOCK:
                ph = _PI_FILE_CACHE.get(key)
            if ph is None or len(ph) != 5 or ph[0] != ss_p[3] or ph[1] != ss_p[4] or ph[2] != ss_p[5]:
                to_native_p.append((jf, ss_p, key))
        if len(to_native_p) >= 2:
            try:
                from . import _native as _nat
                fn_ext = getattr(_nat, "scan_external_heads_batch", None)
                if callable(fn_ext):
                    nat_entries = [{"id": key, "app": "pi", "path": str(jf)} for jf, _ss, key in to_native_p]
                    nat_rows = fn_ext(nat_entries, home_dir=home_dir)
                    if isinstance(nat_rows, list) and len(nat_rows) == len(to_native_p):
                        for (jf, ss_p, key), nr in zip(to_native_p, nat_rows):
                            if not isinstance(nr, dict) or nr.get("error") or nr.get("ioError") or nr.get("fallback"):
                                continue
                            mal_p = int(nr.get("malformedLines") or 0)
                            if mal_p > 0:
                                continue
                            nst = nr.get("stat")
                            if not isinstance(nst, (list, tuple)) or len(nst) < 5 or tuple(int(x) for x in nst[:5]) != ss_p[1:6]:
                                continue
                            sid_p = str(nr.get("sid") or "").strip() or _extract_pi_sid_from_filename(jf)
                            cwd_p = str(nr.get("cwd") or "").strip()
                            mdl_p = str(nr.get("model") or "").strip() or "Pi"
                            last_ts_p = max(ss_p[3] / 1_000_000_000.0, float(nr.get("maxTs") or 0.0))
                            first_p = ""
                            turn_p = 0
                            u_samples: List[str] = []
                            s_chars = 0
                            for raw_ut in nr.get("userTexts") or ():
                                if isinstance(raw_ut, (list, tuple)):
                                    ut_s = next(
                                        (t for t in (str(x or "").strip() for x in raw_ut) if t and not _is_noise_user_text(t)),
                                        "",
                                    )
                                else:
                                    cand_u = str(raw_ut or "").strip()
                                    ut_s = cand_u if (cand_u and not _is_noise_user_text(cand_u)) else ""
                                if ut_s:
                                    turn_p += 1
                                    if not first_p:
                                        first_p = ut_s
                                    if s_chars < 4096:
                                        snip = ut_s[:240].lower()
                                        u_samples.append(snip)
                                        s_chars += len(snip)
                            eff_t = _clean_one_line(first_p, 76)
                            if not eff_t and turn_p == 0:
                                continue
                            meta_p = {
                                "sid": sid_p,
                                "path": str(jf),
                                "cwd": cwd_p,
                                "model": mdl_p,
                                "title": eff_t or f"Pi {sid_p[:8]}",
                                "mtime": last_ts_p,
                                "turnCount": max(1, turn_p),
                                "userCorpus": " ".join(u_samples),
                            }
                            with _EXT_LOCK:
                                if len(_PI_FILE_CACHE) >= _MAX_PI_CACHE:
                                    _PI_FILE_CACHE.clear()
                                _PI_FILE_CACHE[key] = (ss_p[3], ss_p[4], ss_p[5], meta_p, False)
                            if ss_p[0].startswith(home_real_pref):
                                pi_batch_puts.append((ss_p[0], ss_p, meta_p))
            except Exception as exc:
                _LOG.debug("scan_external_heads_batch (pi) fallback: %s", exc)

    out: List[Tuple[float, SessionSummary]] = []
    cwd_memo: Dict[str, Tuple[Optional[WorkspaceNode], str, str]] = {}
    inspected = 0
    for _mt, jf in candidates:
        file_sid = _extract_pi_sid_from_filename(jf)
        is_target = bool(
            target_session_id
            and (target_session_id.lower() in file_sid.lower() or target_session_id.lower() in jf.stem.lower())
        )
        if not is_target and not keyword_filter and inspected >= max(limit * 2, 80):
            if diagnostics is not None:
                diagnostics["truncated"] = True
            break
        inspected += 1
        meta = _inspect_pi_jsonl_head(
            jf,
            diagnostics=diagnostics,
            _batch_puts=pi_batch_puts,
            _pre_stat_sig=pre_sigs.get(str(jf)),
            _home_real_pref=home_real_pref,
        )
        if meta is None:
            continue
        if target_session_id and target_session_id.lower() in str(meta["sid"]).lower():
            is_target = True
        if keyword_filter and not is_target:
            kw_low = keyword_filter.lower()
            # Strictly match title, cwd, and user prompts — never raw toolResult `ls` dumps!
            hay = f"{meta['title']} {meta['cwd']} {meta.get('userCorpus', '')}".lower()
            if kw_low not in hay:
                continue

        mcwd = meta["cwd"]
        ws_hit = cwd_memo.get(mcwd)
        if ws_hit is None:
            ws_hit = _match_cwd_to_workspace(mcwd, workspaces, home_dir)
            cwd_memo[mcwd] = ws_hit
        ws_obj, ws_id, ws_lbl = ws_hit
        full_id = f"pi:{meta['sid']}"
        if source_paths is not None:
            source_paths[full_id] = jf
        ut = float(meta["mtime"])
        summary: SessionSummary = {
            "id": full_id,
            "workspaceId": ws_id,
            "workspaceLabel": ws_lbl,
            "workspaceIds": [ws_id] if ws_obj is not None else [],
            "workspaceLabels": [ws_lbl] if ws_obj is not None else [],
            "projectName": str(ws_obj.get("projectName") or "") if ws_obj else "",
            "mountedFolders": [ws_lbl] if ws_lbl and ws_lbl != "Unbound workspace" else [],
            "title": f"[Pi] {meta['title']}"[:80],
            "mode": "single",
            "modeLabel": str(meta.get("model") or "Pi"),
            "status": "idle",
            "statusLabel": "Idle",
            "timeAgo": fmt_time_ago(ut),
            "lastModifiedIso": ts_to_iso(ut),
            "stepCount": int(meta["turnCount"]),
            "childCount": 0,
            "sourceApp": "pi",
            "sessionKind": "human",
            "linkedCardId": "",
            "durationSec": 0.0,
            "modifiedFileCount": 0,
            "anomalyCount": 0,
            "anomalySeverity": "none",
            "issueCategory": "none",
            "issueCounts": {"error": 0, "timeout": 0, "permission": 0, "benign": 0},
            "outcome": {"kind": "idle", "label": "Idle"},
        }
        out.append((ut, summary))
        if len(out) >= limit and (
            not target_session_id or any(target_session_id.lower() in s[1]["id"].lower() for s in out)
        ):
            if diagnostics is not None and inspected < len(candidates):
                diagnostics["truncated"] = True
            break
    if pi_batch_puts:
        _ext_cache_put_many("ext_pi", pi_batch_puts, version="v2")
    return out


def scan_external_session_summaries(
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    *,
    limit: int = 80,
    session_filter: Optional[str] = None,
    keyword_filter: str = "",
    activity: bool = False,
    diagnostics: Optional[Dict[str, Any]] = None,
    _out_paths: Optional[Dict[str, pathlib.Path]] = None,
) -> List[SessionSummary]:
    paths: Optional[Dict[str, pathlib.Path]] = _out_paths if _out_paths is not None else ({} if activity else None)
    prov, clean_target = _normalize_external_query_id(session_filter or "")
    codex_items: List[Tuple[float, SessionSummary]] = []
    claude_items: List[Tuple[float, SessionSummary]] = []
    pi_items: List[Tuple[float, SessionSummary]] = []
    cap = max(limit, 20)

    if prov in ("", "codex"):
        codex_items = _scan_codex_summaries(
            home_dir,
            workspaces,
            limit=limit,
            target_thread_id=clean_target if prov in ("", "codex") else "",
            keyword_filter=keyword_filter,
            source_paths=paths,
            diagnostics=diagnostics,
        )

    # Never prune Claude/Pi by file mtime alone: a file touched earlier can contain
    # a newer internal JSON timestamp than recent Codex threads.
    min_mtime_cutoff = 0.0

    if prov in ("", "claude"):
        claude_items = _scan_claude_summaries(
            home_dir,
            workspaces,
            limit=limit,
            target_session_id=clean_target if prov in ("", "claude") else "",
            keyword_filter=keyword_filter,
            source_paths=paths,
            diagnostics=diagnostics,
            min_mtime_cutoff=min_mtime_cutoff,
        )
    if prov in ("", "pi"):
        pi_items = _scan_pi_summaries(
            home_dir,
            workspaces,
            limit=limit,
            target_session_id=clean_target if prov in ("", "pi") else "",
            keyword_filter=keyword_filter,
            source_paths=paths,
            diagnostics=diagnostics,
            min_mtime_cutoff=min_mtime_cutoff,
        )

    combined = [*codex_items, *claude_items, *pi_items]
    combined.sort(key=lambda x: x[0], reverse=True)
    if diagnostics is not None and len(combined) > cap:
        diagnostics["truncated"] = True
    top = [s for _, s in combined[:cap]]
    if clean_target:
        t_low = clean_target.lower()
        top_ids = {s["id"] for s in top}
        for _, s in combined[cap:]:
            if s["id"] not in top_ids and t_low in s["id"].lower():
                top.append(s)
                top_ids.add(s["id"])
    if activity and paths:
        from .activity import batch_recent_traces
        home_resolved = home_dir.resolve()
        valid_paths = []
        id_to_path: Dict[str, pathlib.Path] = {}
        for summary in top:
            path = paths.get(summary["id"])
            if path and path.resolve().is_relative_to(home_resolved):
                id_to_path[summary["id"]] = path
                valid_paths.append(path)
        traces = batch_recent_traces(valid_paths)
        for summary in top:
            p = id_to_path.get(summary["id"])
            if p is not None:
                summary.update(signals(traces.get(p)))
    return top


class _RolloutLimit(Exception):
    """The next record exceeds the diagnostic budget. Never parse a partial event."""


def _rollout_lines(path: pathlib.Path, root: pathlib.Path, max_bytes: int, *,
                   watch: Optional[_WatchSource] = None, cursor=None):
    """Stream native and compressed records under one decompressed byte budget."""
    def bounded(stream, offset=0):
        from .session_store import FULL_TRANSCRIPT_BYTE_BUDGET
        remaining = max_bytes - offset
        # A broader review window must not increase the maximum size of a
        # single allocation. Stop before an oversized record, never split it.
        while raw := stream.readline(min(remaining, FULL_TRANSCRIPT_BYTE_BUDGET) + 1):
            remaining -= len(raw)
            if remaining < 0:
                raise _RolloutLimit("window")
            if len(raw) > FULL_TRANSCRIPT_BYTE_BUDGET:
                raise _RolloutLimit("record")
            yield raw

    if path.suffix != ".zst" and path.is_file():
        if not _is_contained_path(path, root):
            raise OSError("Invalid rollout path")
        if watch:
            watch(path)
        with path.open("rb", buffering=1024 * 1024) as stream:
            offset = cursor.start(stream) if cursor else 0
            yield from bounded(stream, offset)
        return

    source = path if path.suffix == ".zst" else pathlib.Path(str(path) + ".zst")
    if not source.is_file() or not _is_contained_path(source, root):
        raise OSError("Rollout unavailable")
    if watch:
        watch(source)
        if source != path:
            # A newly restored plain log takes precedence over this archive.
            watch(source.parent)
    binary = shutil.which("zstd") or "/opt/homebrew/bin/zstd"
    with subprocess.Popen(
        [binary, "-dc", "--", str(source)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as proc:
        assert proc.stdout is not None
        timeout = threading.Timer(3.5, proc.kill)
        timeout.daemon = True
        timeout.start()
        try:
            yield from bounded(proc.stdout)
            if proc.wait():
                raise OSError("Incomplete compressed rollout")
        finally:
            timeout.cancel()
            if proc.poll() is None:
                proc.kill()


def _group_usage(rows):
    grouped = {}
    for row in rows:
        grouped.setdefault((row["kind"], row["name"]), []).append(f"{row['evidence']} × {row['count']}")
    return grouped


def _compose_external_detail_payload(
    *,
    full_id: str,
    source_app: str,
    mode_label: str,
    title: str,
    cwd: str,
    updated_ts: float,
    primary_model: str,
    turns: List[Dict[str, Any]],
    tool_counts: Counter[str],
    observed: List[Dict[str, Any]],
    files_read: List[Dict[str, Any]],
    files_modified: List[Dict[str, Any]],
    artifacts: List[Dict[str, Any]],
    input_tokens: int,
    output_tokens: int,
    workspaces: Sequence[WorkspaceNode],
    global_items: Sequence[GlobalItem],
    home_dir: pathlib.Path,
    timing: Optional[MessageTiming] = None,
) -> Dict[str, Any]:
    ws_obj, ws_id, ws_lbl = _match_cwd_to_workspace(cwd, workspaces, home_dir)
    if not turns:
        turns = [
            {
                "id": "turn-1",
                "turnIndex": 1,
                "timestamp": "—",
                "userPrompt": title,
                "fullPrompt": title,
                "slashCommand": "",
                "stepRange": "Step 1",
                "models": [primary_model],
                "triggeredSkills": [],
                "toolCallCount": sum(tool_counts.values()),
                "toolUsage": [{"name": k, "count": int(v)} for k, v in tool_counts.most_common(8)],
                "filesRead": [r["relPath"] for r in files_read[:6]],
                "artifactsTouched": [a["title"] for a in artifacts],
                "durationSec": 0.0,
                "filesModified": [m["relPath"] for m in files_modified[:6]],
                "errorCount": 0,
                "errorSummaries": [],
                "hasAnomaly": False,
                "severity": "none",
            }
        ]

    tot_dur = round(sum(float(t.get("durationSec") or 0.0) for t in turns), 1)
    deliverables = [
        {
            "basename": pathlib.PurePosixPath(str(m["relPath"])).name or str(m["relPath"]),
            "relPath": str(m["relPath"]),
            "fullPath": str(m["fullPath"]),
            "addLines": 0,
            "delLines": 0,
            "editCount": int(m.get("editCount") or 1),
            "isArtifact": False,
            "live": False,
        }
        for m in files_modified
    ]
    for art in artifacts:
        ap = pathlib.Path(str(art.get("path") or ""))
        deliverables.append(
            {
                "basename": ap.name or str(art.get("title") or "summary.md"),
                "relPath": display_path(ap, home_dir) if str(ap).startswith("/") else str(art.get("title") or ""),
                "fullPath": str(art.get("path") or ""),
                "addLines": 0,
                "delLines": 0,
                "editCount": 1,
                "isArtifact": True,
                "live": False,
            }
        )

    equipment = []
    for (kind, name), evidence in _group_usage(observed).items():
        equipment.append({
            "id": f"observed-{len(equipment)}", "name": name, "kind": kind.upper(),
            "state": "active", "badge": "RECORDED", "usedInRun": True, "meta": ", ".join(evidence),
        })
    errors = [
        {"id": f"call-{t['turnIndex']}-{idx}", "severity": "warn", "kind": "tool_failure",
         "title": message, "turnIndex": t["turnIndex"], "category": message.split(" · ")[-1].split()[0]}
        for t in turns for idx, message in enumerate(t.get("errorSummaries", []))
    ]
    counts = Counter(e["category"] for e in errors)
    offsets = []
    elapsed = 0.0
    for turn in turns:
        offsets.append(round(elapsed, 1))
        elapsed += float(turn.get("durationSec") or 0)
    handle = f"@{source_app}-main"
    roster = [
        {
            "id": f"roster-{slugify_id(full_id)}",
            "handle": handle,
            "role": "Main",
            "model": primary_model,
            "status": "Idle",
            "stepCount": len(turns),
            "sleeping": True,
            "isVerifier": False,
            "conversationId": full_id,
            "brief": title[:120],
            "detail": f"Session ID: {full_id}\nSource: {mode_label}\nWorkspace: {ws_lbl}",
        }
    ]
    osc_steps = [
        {
            "id": f"{handle}:{t['turnIndex']}",
            "pct": round(((idx) / max(1, len(turns) - 1)) * 100.0, 2) if len(turns) > 1 else 0.0,
            "offsetSec": offsets[idx],
            "handle": handle,
            "role": "Main",
            "model": primary_model,
            "turnIndex": int(t["turnIndex"]),
            "stepIndex": int(t["turnIndex"]),
            "stepKind": "user",
            "preview": str(t.get("userPrompt") or "")[:140],
            "outTok": 0,
            "lastTool": "",
            "category": "error" if t.get("hasAnomaly") else "none",
            "summary": str(t.get("userPrompt") or title)[:120],
            "activeSkills": [],
            "wokenSkills": [],
            "turnSkills": [sk["name"] for sk in t.get("triggeredSkills", [])],
            "permFlags": [],
            "toolNames": [u["name"] for u in (t.get("toolUsage") or [])],
            "cmd": "",
            "exitCode": None,
            "stderrExcerpt": "",
            "touchedFiles": list(t.get("filesModified") or []),
            "readFiles": list(t.get("filesRead") or []),
            "durationSec": float(t.get("durationSec") or 0.0),
        }
        for idx, t in enumerate(turns)
    ]

    return {
        "id": full_id,
        "workspaceId": ws_id,
        "workspaceLabel": ws_lbl,
        "workspaceIds": [ws_id] if ws_obj is not None else [],
        "workspaceLabels": [ws_lbl] if ws_obj is not None else [],
        "projectName": str(ws_obj.get("projectName") or "") if ws_obj else "",
        "mountedFolders": [ws_lbl] if ws_lbl and ws_lbl != "Unbound workspace" else [],
        "title": title[:80],
        "mode": "single",
        "modeLabel": mode_label,
        "status": "idle",
        "statusLabel": "Idle",
        "timeAgo": fmt_time_ago(updated_ts),
        "lastModifiedIso": ts_to_iso(updated_ts),
        "stepCount": len(turns),
        "childCount": 0,
        "sourceApp": source_app,
        "sessionKind": "human",
        "linkedCardId": "",
        "durationSec": tot_dur,
        "runWindow": timing.export() if timing else None,
        "modifiedFileCount": len(files_modified),
        "anomalyCount": len(errors),
        "anomalySeverity": "warn" if errors else "none",
        "issueCategory": errors[-1]["category"] if errors else "none",
        "issueCounts": {key: counts[key] for key in ("error", "timeout", "permission", "benign")},
        "outcome": {"kind": "idle", "label": "Idle"},
        "schemaVersion": SCHEMA_VERSION,
        "primaryModel": primary_model,
        "modelsUsed": [primary_model],
        "modelUsage": [{"model": primary_model, "steps": len(turns)}],
        "toolUsage": [{"name": k, "count": int(v)} for k, v in tool_counts.most_common()],
        "filesRead": files_read,
        "tokenStats": {
            "inputTokens": input_tokens,
            "cacheReadTokens": 0,
            "outputTokens": output_tokens,
            "cacheHitRate": 0.0,
        },
        "diagnosticVerdict": f"{len(errors)} recorded tool failures" if errors else "",
        "awakened": [],
        "runUsage": observed,
        "skillSequence": [],
        "workspaceAccess": {
            "selected": [
                {
                    "id": ws_id,
                    "label": ws_lbl,
                    "relPath": str(ws_obj.get("relPath") or "") if ws_obj else ws_lbl,
                    "fullPath": str(ws_obj.get("fullPath") or cwd) if ws_obj else cwd,
                    "role": "selected",
                    "readCount": len(files_read),
                    "writeCount": len(files_modified),
                    "cmdCount": int(
                        tool_counts.get("Bash")
                        or tool_counts.get("bash")
                        or tool_counts.get("shell")
                        or tool_counts.get("exec_command")
                        or 0
                    ),
                    "firstTurn": 1,
                }
            ]
            if (ws_obj or cwd)
            else [],
            "accessed": [],
        },
        "permissions": {
            "sandboxMode": "workspace",
            "connectedFolders": [],
            "guardHookCount": 0,
            "guardHooks": [],
            "crossWorkspaceReads": 0,
            "crossWorkspaceWrites": 0,
            "networkCount": 0,
            "networkSteps": [],
            "bypassCount": 0,
            "approvalCount": 0,
            "approvalSteps": [],
            "blockedCount": 0,
            "blockedSteps": [],
            "events": [],
        },
        "turns": turns,
        "roster": roster,
        "boardPosts": [],
        "artifacts": artifacts,
        "filesModified": files_modified,
        "anomalies": errors,
        "cardiogram": {
            "bars": [t["toolCallCount"] for t in turns],
            "orangeBins": [],
            "spikes": [],
            "slices": [],
            "swimlanes": [],
            "overflowTracks": 0,
            "liveTailStart": None,
            "sampleCount": len(turns),
        },
        "oscilloscope": {
            "durationSec": tot_dur,
            "isRunning": False,
            "sparkline": [t["toolCallCount"] for t in turns],
            "bootItems": [],
            "lanes": [
                {
                    "id": f"lane-{slugify_id(handle)}",
                    "handle": handle,
                    "role": "Main",
                    "status": "Idle",
                    "isRunning": False,
                    "stepCount": len(turns),
                    "intervals": [{"startPct": 0.0, "endPct": 100.0, "state": "active"}],
                    "events": [],
                }
            ],
            "steps": osc_steps,
        },
        "equipment": equipment,
        "equipmentCounts": {"active": len(equipment), "anomaly": 0, "idle": 0},
        "deliverables": deliverables,
        "tmpFiles": [],
    }


def _parse_codex_run(rollout_path_str, codex_dir, budget, global_items, model, updated_ts, cwd,
                     journal, review_bytes, watch, *, cursor=None):
    """Keep a complete read distinct from missing or unmatched tool receipts."""
    run = CodexRun(global_items, model, updated_ts, journal=journal)
    run.partial = not rollout_path_str
    complete = bool(rollout_path_str)
    limited = False
    try:
        records = _rollout_lines(
            pathlib.Path(rollout_path_str), codex_dir, budget, watch=watch, cursor=cursor,
        ) if rollout_path_str else ()
        for record_no, ln in enumerate(records):
            if cursor:
                if not record_no and cursor.resumed:
                    previous = cursor.resumed
                    run, model, cwd = previous.run, previous.model, previous.cwd
                    journal = run.journal
                cursor.observe(ln)
            count = cursor.lines if cursor else record_no + 1
            if review_bytes and (count > 350_000 or len(run.turns) >= 20_000 or len(run.calls) >= 75_000):
                complete = False
                run.partial = True
                break
            if not ln.strip():
                continue
            try:
                ev = json.loads(ln)
            except (ValueError, RecursionError):
                complete = False
                run.partial = True
                continue
            if not isinstance(ev, dict):
                complete = False
                run.partial = True
                continue
            if ev.get("type") == "session_meta" and isinstance(ev.get("payload"), dict):
                meta = ev["payload"]
                if not cwd and meta.get("cwd"):
                    cwd = str(meta["cwd"])
                if meta.get("model_provider") and model == "Codex":
                    run.model = model = f"Codex ({meta['model_provider']})"
            run.feed(ev)
    except _RolloutLimit as exc:
        limited = str(exc) == "window"
        complete = False
        run.partial = True
    except (OSError, subprocess.SubprocessError) as exc:
        _LOG.debug("Could not read all rollout records: %s", exc)
        complete = False
        run.partial = True
    if cursor and cursor.resumed and run is not cursor.resumed.run:
        # The first appended line can exceed the remaining byte budget before
        # the iterator yields anything. Keep the entire verified prefix.
        previous = cursor.resumed
        run, model, cwd = previous.run, previous.model, previous.cwd
        journal = run.journal
        run.partial = True
        complete = False
    if complete and cursor:
        run = cursor.stage(run, model, cwd)
        journal = run.journal
    stats = run.finish()
    if journal:
        stats.update(journal.data())
    if review_bytes and run.compactions and (complete or run.compactions.times):
        stats["compactions"] = run.compactions.report(partial=not complete)
    if limited:
        stats["evidenceLimitMiB"] = budget // (1024 * 1024)
    return {
        "turns": run.turns, "stats": stats, "model": model, "cwd": cwd,
        "tools": dict(run.tools), "observed": run.usage.items(),
    }, complete


def _load_codex_detail(
    tid: str,
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    global_items: Sequence[GlobalItem],
    *,
    journal=None,
    review_bytes: Optional[int] = None,
    watch: Optional[_WatchSource] = None,
) -> Optional[Dict[str, Any]]:
    if not _is_safe_ext_id(tid):
        return None
    codex_dir = home_dir / ".codex"
    try:
        if not codex_dir.is_dir():
            return None
    except OSError:
        return None

    rollout_path_str = ""
    cwd = ""
    title = ""
    first_user_msg = ""
    model = "Codex"
    tokens_used = 0
    updated_ts = time.time()
    resolved_tid = tid

    db_path = _find_codex_state_db(codex_dir)
    if db_path is not None and _is_contained_path(db_path, codex_dir):
        con: Optional[sqlite3.Connection] = None
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
            cols = [str(r[1]) for r in con.execute("PRAGMA table_info(threads)").fetchall()]
            row = con.execute("SELECT * FROM threads WHERE id = ? LIMIT 1", (tid,)).fetchone()
            if row is not None:
                rec = dict(zip(cols, row))
                resolved_tid = str(rec.get("id") or tid)
                cand_rollout = str(rec.get("rollout_path") or "").strip()
                if cand_rollout:
                    cand_p = pathlib.Path(cand_rollout)
                    if _is_contained_path(cand_p, codex_dir):
                        rollout_path_str = cand_rollout
                cwd = str(rec.get("cwd") or "")
                title = str(rec.get("name") or rec.get("title") or rec.get("first_user_message") or "").strip()
                first_user_msg = str(rec.get("first_user_message") or "").strip()
                model = str(rec.get("model") or "Codex").strip() or "Codex"
                tokens_used = int(rec.get("tokens_used") or 0)
                ut_raw = float(rec.get("updated_at") or 0.0)
                if ut_raw > 0:
                    updated_ts = ut_raw / 1000.0 if ut_raw > 10_000_000_000 else ut_raw
        except (sqlite3.Error, OSError) as exc:
            _LOG.debug("Codex detail db lookup fallback: %s", exc)
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error as exc:
                    _LOG.debug("Ignored close error: %s", exc)

    if not rollout_path_str:
        for base_sub in ("sessions", "archived_sessions"):
            sdir = codex_dir / base_sub
            try:
                if not sdir.is_dir():
                    continue
                for cand in _scandir_matching_files(sdir, (".jsonl", ".jsonl.zst")):
                    if not _is_contained_path(cand, sdir):
                        continue
                    cname = cand.name
                    base_stem = cname[:-10] if cname.endswith(".jsonl.zst") else (cname[:-6] if cname.endswith(".jsonl") else "")
                    if not base_stem:
                        continue
                    if base_stem == resolved_tid or (
                        (m_ts := _CODEX_ROLLOUT_TS_PREFIX_RE.match(base_stem)) is not None and m_ts.group(1) == resolved_tid
                    ):
                        resolved_hit = str(cand)
                        rollout_path_str = resolved_hit[:-4] if resolved_hit.endswith(".zst") else resolved_hit
                        break
                if rollout_path_str:
                    break
            except OSError:
                continue

    if rollout_path_str and not _is_contained_path(pathlib.Path(rollout_path_str), codex_dir):
        rollout_path_str = ""

    sum_map = _build_codex_rollout_summary_index(codex_dir)
    sum_md = sum_map.get(resolved_tid)
    if sum_md is not None and not _is_contained_path(sum_md, codex_dir):
        sum_md = None

    if not rollout_path_str and sum_md is None and not title:
        return None

    artifacts: List[Dict[str, Any]] = []
    summary_sections: List[Tuple[str, str]] = []
    if sum_md is not None and sum_md.is_file():
        lc = line_count(sum_md)
        artifacts.append(
            {
                "id": f"art-codex-{slugify_id(sum_md.stem)}",
                "title": sum_md.name,
                "subtitle": f"Codex Rollout Summary · {lc} lines",
                "path": str(sum_md),
                "preview": read_excerpt(sum_md, 20),
                "fileUrl": to_file_url(sum_md),
            }
        )
        try:
            md_txt = sum_md.read_text(encoding="utf-8", errors="ignore")
            cur_h = ""
            cur_b: List[str] = []
            for ln in md_txt.splitlines():
                if ln.startswith("cwd:") and not cwd:
                    cwd = ln.split(":", 1)[1].strip()
                elif ln.startswith("# ") and not title:
                    title = ln[2:].strip()
                elif ln.startswith("## "):
                    if cur_h:
                        summary_sections.append((cur_h, "\n".join(cur_b).strip()))
                    cur_h = ln[3:].strip()
                    cur_b = []
                elif cur_h:
                    cur_b.append(ln)
            if cur_h:
                summary_sections.append((cur_h, "\n".join(cur_b).strip()))
        except OSError as exc:
            _LOG.debug("Ignored summary parse error: %s", exc)

    from .session_store import FULL_TRANSCRIPT_BYTE_BUDGET
    budget = review_bytes or FULL_TRANSCRIPT_BYTE_BUDGET

    def parse(*, cursor=None):
        return _parse_codex_run(rollout_path_str, codex_dir, budget, global_items, model, updated_ts,
                                cwd, journal, review_bytes, watch, cursor=cursor)

    if (journal is not None and rollout_path_str and not global_items and watch is None
            and review_bytes and hasattr(journal, "review")):
        # Resolve metadata on every request. Only the receipt projection of an
        # unchanged foreground log can be reused, never diagnostic state.
        data = journal.review(pathlib.Path(rollout_path_str), codex_dir,
                              (model, cwd, budget, FULL_TRANSCRIPT_BYTE_BUDGET), parse)
    else:
        data, _ = parse()
    stats, turns = data["stats"], data["turns"]
    model, cwd = data["model"], data["cwd"]

    if not turns and summary_sections:
        for idx_s, (sec_h, sec_body) in enumerate(summary_sections, start=1):
            turns.append(
                {
                    "id": f"turn-{idx_s}",
                    "turnIndex": idx_s,
                    "timestamp": "—",
                    "userPrompt": _clean_one_line(sec_h, 120),
                    "fullPrompt": scrub_sensitive_text(f"{sec_h}\n\n{sec_body}"[:1200]),
                    "slashCommand": "",
                    "stepRange": f"Task {idx_s}",
                    "models": [model],
                    "triggeredSkills": [],
                    "toolCallCount": 0,
                    "toolUsage": [],
                    "filesRead": [],
                    "artifactsTouched": [a["title"] for a in artifacts],
                    "durationSec": 0.0,
                    "filesModified": [],
                    "errorCount": 0,
                    "errorSummaries": [],
                    "hasAnomaly": False,
                    "severity": "none",
                }
            )
    elif not turns and first_user_msg:
        turns.append(
            {
                "id": "turn-1",
                "turnIndex": 1,
                "timestamp": "—",
                "userPrompt": _clean_one_line(first_user_msg, 120),
                "fullPrompt": scrub_sensitive_text(first_user_msg[:1200]),
                "slashCommand": "",
                "stepRange": "Turn 1",
                "models": [model],
                "triggeredSkills": [],
                "toolCallCount": 0,
                "toolUsage": [],
                "filesRead": [],
                "artifactsTouched": [a["title"] for a in artifacts],
                "durationSec": 0.0,
                "filesModified": [],
                "errorCount": 0,
                "errorSummaries": [],
                "hasAnomaly": False,
                "severity": "none",
            }
        )

    clean_disp_title = f"[Codex] {_clean_one_line(title or first_user_msg, 74) or resolved_tid[:8]}"
    result = _compose_external_detail_payload(
        full_id=f"codex:{resolved_tid}",
        source_app="codex",
        mode_label=model,
        title=clean_disp_title,
        cwd=cwd,
        updated_ts=updated_ts,
        primary_model=model,
        turns=turns,
        tool_counts=Counter(data["tools"]),
        observed=data["observed"],
        files_read=[],
        files_modified=[],
        artifacts=artifacts,
        input_tokens=tokens_used,
        output_tokens=0,
        workspaces=workspaces,
        global_items=global_items,
        home_dir=home_dir,
    )
    result.update(stats)
    return result


def _record_tool_file_touch(
    *,
    tname: str,
    fp: str,
    cwd: str,
    home_dir: pathlib.Path,
    t_num: int,
    cur_turn: Optional[Dict[str, Any]],
    reads_by_path: Dict[str, Dict[str, Any]],
    writes_by_path: Dict[str, Dict[str, Any]],
) -> None:
    if not fp:
        return
    rel_p = (
        fp[len(cwd.rstrip("/")) + 1 :]
        if (cwd and fp.startswith(cwd.rstrip("/") + "/"))
        else display_path(pathlib.Path(fp), home_dir)
    )
    t_low = tname.lower()
    if t_low in ("read", "view", "read_file"):
        rec_r = reads_by_path.setdefault(
            rel_p,
            {"relPath": rel_p, "fullPath": fp, "readCount": 0, "turnIndices": [], "isArtifact": False},
        )
        rec_r["readCount"] = int(rec_r["readCount"]) + 1
        if t_num not in rec_r["turnIndices"]:
            rec_r["turnIndices"].append(t_num)
        if cur_turn is not None and rel_p not in cur_turn["filesRead"]:
            cur_turn["filesRead"].append(rel_p)
    elif t_low in ("edit", "write", "multiedit", "notebookedit", "write_file"):
        rec_w = writes_by_path.setdefault(
            rel_p,
            {"relPath": rel_p, "fullPath": fp, "editCount": 0, "turnIndices": []},
        )
        rec_w["editCount"] = int(rec_w["editCount"]) + 1
        if t_num not in rec_w["turnIndices"]:
            rec_w["turnIndices"].append(t_num)
        if cur_turn is not None and rel_p not in cur_turn["filesModified"]:
            cur_turn["filesModified"].append(rel_p)


def _load_claude_detail(
    sid: str,
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    global_items: Sequence[GlobalItem],
    *,
    watch: Optional[_WatchSource] = None,
) -> Optional[Dict[str, Any]]:
    if not _is_safe_ext_id(sid):
        return None
    proj_root = home_dir / ".claude" / "projects"
    try:
        if not proj_root.is_dir():
            return None
        all_files = [p for p in proj_root.glob("*/*.jsonl") if _is_contained_path(p, proj_root)]
        matches = [p for p in all_files if p.stem == sid]
        if not matches:
            matches = [p for p in all_files if p.stem.lower() == sid.lower()]
    except OSError:
        return None
    if not matches:
        return None

    jf = sorted(matches, key=lambda p: p.stat().st_mtime, reverse=True)[0]
    if watch:
        watch(jf)
    resolved_sid = jf.stem
    updated_ts = float(jf.stat().st_mtime)
    cwd = ""
    title = ""
    model = "Claude Code"
    in_tok = 0
    out_tok = 0
    tool_counts: Counter[str] = Counter()
    reads_by_path: Dict[str, Dict[str, Any]] = {}
    writes_by_path: Dict[str, Dict[str, Any]] = {}
    turns: List[Dict[str, Any]] = []
    cur_turn: Optional[Dict[str, Any]] = None
    timing = MessageTiming()

    try:
        raw_lines = jf.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None

    run_usage = RunUsage(global_items)
    trace = Trace()
    compactions = Compactions()
    for ln in raw_lines:
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except (json.JSONDecodeError, ValueError):
            compactions.partial = True
            continue
        if not isinstance(obj, dict):
            continue
        if not cwd and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
            cwd = obj["cwd"].strip()
        trace.feed(obj, cur_turn)
        ev_ts = parse_iso_timestamp(str(obj.get("timestamp") or ""))
        if ev_ts:
            updated_ts = max(updated_ts, ev_ts)
        ev_t = str(obj.get("type") or "")

        if ev_t == "system" and obj.get("subtype") == "compact_boundary":
            compactions.add("boundary", ev_ts, obj.get("uuid"))
        elif ev_t in ("custom-title", "ai-title"):
            ct = str(obj.get("customTitle") or obj.get("aiTitle") or "").strip()
            if ct:
                title = ct
        elif ev_t == "summary" and not title:
            st = str(obj.get("summary") or "").strip()
            if st:
                title = st
        elif ev_t == "user":
            msg = obj.get("message")
            content = msg.get("content") if isinstance(msg, dict) else msg
            if isinstance(content, list) and any(isinstance(x, dict) and x.get("type") == "tool_result" for x in content):
                timing.reply(cur_turn, ev_ts)
                continue
            txt = _extract_claude_text(content)
            if not txt or _is_noise_user_text(txt):
                continue
            t_idx = len(turns) + 1
            one_ln = _clean_one_line(txt, 120)
            if not title:
                title = one_ln
            cur_turn = {
                "id": f"turn-{t_idx}",
                "turnIndex": t_idx,
                "timestamp": ts_to_local_hhmm(ev_ts) or "—",
                "userPrompt": one_ln,
                "fullPrompt": scrub_sensitive_text(txt[:1200]),
                "slashCommand": "",
                "stepRange": f"Turn {t_idx}",
                "models": [],
                "triggeredSkills": [],
                "toolCallCount": 0,
                "toolUsage": [],
                "filesRead": [],
                "artifactsTouched": [],
                "durationSec": 0.0,
                "filesModified": [],
                "errorCount": 0,
                "errorSummaries": [],
                "hasAnomaly": False,
                "severity": "none",
                "_tc": Counter(),
            }
            turns.append(cur_turn)
            timing.begin(ev_ts)
            run_usage.turn = t_idx
        elif ev_t == "assistant":
            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            timing.reply(cur_turn, ev_ts)
            m_name = str(msg.get("model") or "").strip()
            if m_name and not m_name.startswith("<"):
                model = m_name
                if cur_turn is not None and m_name not in cur_turn["models"]:
                    cur_turn["models"].append(m_name)
            usage = msg.get("usage")
            if isinstance(usage, dict):
                in_tok += int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0)
                out_tok += int(usage.get("output_tokens") or 0)
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    tname = str(block.get("name") or "tool").strip()
                    tinput = block.get("input") if isinstance(block.get("input"), dict) else {}
                    run_usage.tool(tname, tinput)
                    tool_counts[tname] += 1
                    t_num = int(cur_turn["turnIndex"]) if cur_turn is not None else 1
                    if cur_turn is not None:
                        cur_turn["toolCallCount"] = int(cur_turn["toolCallCount"]) + 1
                        cur_turn["_tc"][tname] += 1
                    fp = str(tinput.get("file_path") or tinput.get("path") or "").strip()
                    _record_tool_file_touch(
                        tname=tname,
                        fp=fp,
                        cwd=cwd,
                        home_dir=home_dir,
                        t_num=t_num,
                        cur_turn=cur_turn,
                        reads_by_path=reads_by_path,
                        writes_by_path=writes_by_path,
                    )

    for t in turns:
        tc_c = t.pop("_tc", Counter())
        t["toolUsage"] = [{"name": k, "count": int(v)} for k, v in tc_c.most_common()]
        if not t["models"]:
            t["models"] = [model]

    clean_disp_title = f"[Claude] {_clean_one_line(title, 74) or resolved_sid[:8]}"
    result = _compose_external_detail_payload(
        full_id=f"claude:{resolved_sid}",
        source_app="claude",
        mode_label=model,
        title=clean_disp_title,
        cwd=cwd,
        updated_ts=updated_ts,
        primary_model=model,
        turns=turns,
        tool_counts=tool_counts,
        observed=run_usage.items(),
        timing=timing,
        files_read=list(reads_by_path.values()),
        files_modified=list(writes_by_path.values()),
        artifacts=[],
        input_tokens=in_tok,
        output_tokens=out_tok,
        workspaces=workspaces,
        global_items=global_items,
        home_dir=home_dir,
    )
    result["compactions"] = compactions.report()
    return result


def _load_pi_detail(
    sid: str,
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    global_items: Sequence[GlobalItem],
    *,
    watch: Optional[_WatchSource] = None,
) -> Optional[Dict[str, Any]]:
    if not _is_safe_ext_id(sid):
        return None
    pi_root = home_dir / ".pi" / "agent" / "sessions"
    try:
        if not pi_root.is_dir():
            return None
        all_files = [p for p in pi_root.glob("*/*.jsonl") if _is_contained_path(p, pi_root)]
        matches = [
            p
            for p in all_files
            if sid.lower() == _extract_pi_sid_from_filename(p).lower() or sid.lower() == p.stem.lower()
        ]
    except OSError:
        return None

    if not matches:
        # Fallback: scan line 0 session IDs when filename uses a different slug
        try:
            for cand_p in all_files:
                meta = _inspect_pi_jsonl_head(cand_p)
                if meta and sid.lower() == str(meta.get("sid") or "").lower():
                    matches.append(cand_p)
        except OSError:
            return None

    if not matches:
        return None

    jf = sorted(matches, key=lambda p: p.stat().st_mtime, reverse=True)[0]
    if watch:
        watch(jf)
    resolved_sid = _extract_pi_sid_from_filename(jf)
    updated_ts = float(jf.stat().st_mtime)
    cwd = ""
    title = ""
    model = "Pi"
    in_tok = 0
    out_tok = 0
    tool_counts: Counter[str] = Counter()
    reads_by_path: Dict[str, Dict[str, Any]] = {}
    writes_by_path: Dict[str, Dict[str, Any]] = {}
    turns: List[Dict[str, Any]] = []
    cur_turn: Optional[Dict[str, Any]] = None
    timing = MessageTiming()

    try:
        raw_lines = jf.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None

    run_usage = RunUsage(global_items)
    trace = Trace()
    compactions = Compactions()
    for ln in raw_lines:
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except (json.JSONDecodeError, ValueError):
            compactions.partial = True
            continue
        if not isinstance(obj, dict):
            continue
        trace.feed(obj, cur_turn)
        ev_ts = parse_iso_timestamp(str(obj.get("timestamp") or ""))
        if ev_ts:
            updated_ts = max(updated_ts, ev_ts)
        ev_t = str(obj.get("type") or "")

        if ev_t == "compaction":
            compactions.add("checkpoint", ev_ts, obj.get("id"))
        elif ev_t == "session":
            raw_id = str(obj.get("id") or "").strip()
            if raw_id:
                resolved_sid = raw_id
            raw_cwd = str(obj.get("cwd") or "").strip()
            if raw_cwd:
                cwd = raw_cwd
        elif ev_t == "model_change":
            mid = str(obj.get("modelId") or "").strip()
            if mid:
                model = mid
        elif ev_t == "message":
            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "")
            if role == "user":
                txt = _extract_claude_text(msg.get("content"))
                if not txt or _is_noise_user_text(txt):
                    continue
                t_idx = len(turns) + 1
                one_ln = _clean_one_line(txt, 120)
                if not title:
                    title = one_ln
                cur_turn = {
                    "id": f"turn-{t_idx}",
                    "turnIndex": t_idx,
                    "timestamp": ts_to_local_hhmm(ev_ts) or "—",
                    "userPrompt": one_ln,
                    "fullPrompt": scrub_sensitive_text(txt[:1200]),
                    "slashCommand": "",
                    "stepRange": f"Turn {t_idx}",
                    "models": [model],
                    "triggeredSkills": [],
                    "toolCallCount": 0,
                    "toolUsage": [],
                    "filesRead": [],
                    "artifactsTouched": [],
                    "durationSec": 0.0,
                    "filesModified": [],
                    "errorCount": 0,
                    "errorSummaries": [],
                    "hasAnomaly": False,
                    "severity": "none",
                    "_tc": Counter(),
                }
                turns.append(cur_turn)
                timing.begin(ev_ts)
                run_usage.turn = t_idx
            elif role in ("toolResult", "tool_result", "tool"):
                timing.reply(cur_turn, ev_ts)
            elif role == "assistant":
                timing.reply(cur_turn, ev_ts)
                m_name = str(msg.get("model") or msg.get("modelId") or "").strip()
                if m_name:
                    model = m_name
                    if cur_turn is not None and m_name not in cur_turn["models"]:
                        cur_turn["models"].append(m_name)
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    in_tok += int(usage.get("input") or usage.get("input_tokens") or 0) + int(
                        usage.get("cacheRead") or usage.get("cache_read_input_tokens") or 0
                    )
                    out_tok += int(usage.get("output") or usage.get("output_tokens") or 0)
                content = msg.get("content")
                if isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict) or block.get("type") not in ("toolCall", "tool_use"):
                            continue
                        tname = str(block.get("name") or "tool").strip()
                        targs = block.get("arguments")
                        if not isinstance(targs, dict):
                            targs = block.get("input") if isinstance(block.get("input"), dict) else {}
                        run_usage.tool(tname, targs)
                        tool_counts[tname] += 1
                        t_num = int(cur_turn["turnIndex"]) if cur_turn is not None else 1
                        if cur_turn is not None:
                            cur_turn["toolCallCount"] = int(cur_turn["toolCallCount"]) + 1
                            cur_turn["_tc"][tname] += 1
                        fp = str(targs.get("path") or targs.get("file_path") or "").strip()
                        _record_tool_file_touch(
                            tname=tname,
                            fp=fp,
                            cwd=cwd,
                            home_dir=home_dir,
                            t_num=t_num,
                            cur_turn=cur_turn,
                            reads_by_path=reads_by_path,
                            writes_by_path=writes_by_path,
                        )

    for t in turns:
        tc_c = t.pop("_tc", Counter())
        t["toolUsage"] = [{"name": k, "count": int(v)} for k, v in tc_c.most_common()]
        if not t["models"]:
            t["models"] = [model]

    clean_disp_title = f"[Pi] {_clean_one_line(title, 74) or resolved_sid[:8]}"
    result = _compose_external_detail_payload(
        full_id=f"pi:{resolved_sid}",
        source_app="pi",
        mode_label=model,
        title=clean_disp_title,
        cwd=cwd,
        updated_ts=updated_ts,
        primary_model=model,
        turns=turns,
        tool_counts=tool_counts,
        observed=run_usage.items(),
        timing=timing,
        files_read=list(reads_by_path.values()),
        files_modified=list(writes_by_path.values()),
        artifacts=[],
        input_tokens=in_tok,
        output_tokens=out_tok,
        workspaces=workspaces,
        global_items=global_items,
        home_dir=home_dir,
    )
    result["compactions"] = compactions.report()
    return result


def get_external_session_detail(
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    global_items: Sequence[GlobalItem],
    session_id: str,
    *,
    watch: Optional[_WatchSource] = None,
) -> Optional[Dict[str, Any]]:
    prov, clean_id = _normalize_external_query_id(session_id)
    if not clean_id:
        return None
    if prov == "codex":
        return _load_codex_detail(clean_id, home_dir, workspaces, global_items, watch=watch)
    if prov == "claude":
        return _load_claude_detail(clean_id, home_dir, workspaces, global_items, watch=watch)
    if prov == "pi":
        return _load_pi_detail(clean_id, home_dir, workspaces, global_items, watch=watch)

    # Bare session UUID fallback: try Codex, Claude Code, then Pi
    codex_hit = _load_codex_detail(clean_id, home_dir, workspaces, global_items, watch=watch)
    if codex_hit is not None:
        return codex_hit
    claude_hit = _load_claude_detail(clean_id, home_dir, workspaces, global_items, watch=watch)
    if claude_hit is not None:
        return claude_hit
    return _load_pi_detail(clean_id, home_dir, workspaces, global_items, watch=watch)
