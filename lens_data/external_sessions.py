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
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .activity import Trace, recent_trace, signals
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
_EXT_LOCK = threading.Lock()
_CLAUDE_FILE_CACHE: Dict[str, Tuple[int, int, Optional[Dict[str, Any]]]] = {}
_PI_FILE_CACHE: Dict[str, Tuple[int, int, Optional[Dict[str, Any]]]] = {}
_CODEX_SUMMARY_MAP_CACHE: Tuple[str, int, Dict[str, pathlib.Path]] = ("", 0, {})
_CODEX_ROLLOUT_TS_PREFIX_RE = re.compile(r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)$")
_MAX_CLAUDE_CACHE = 512
_MAX_PI_CACHE = 512

_SKIP_USER_PREFIXES = (
    "<environment_context",
    "<permissions",
    "<INSTRUCTIONS",
    "# AGENTS.md",
    "<local-command",
    "<command-name>",
    "<system-reminder>",
)


def _clean_one_line(raw: Any, max_chars: int = 110) -> str:
    txt = " ".join(str(raw or "").split()).strip()
    if not txt:
        return ""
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


def _find_codex_state_db(codex_dir: pathlib.Path) -> Optional[pathlib.Path]:
    cand5 = codex_dir / "state_5.sqlite"
    try:
        if cand5.is_file():
            return cand5
        candidates = sorted(codex_dir.glob("state_*.sqlite"), reverse=True)
        return candidates[0] if candidates else None
    except OSError:
        return None


def _scan_codex_summaries(
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    *,
    limit: int = 80,
    target_thread_id: str = "",
    keyword_filter: str = "",
    source_paths: Optional[Dict[str, pathlib.Path]] = None,
) -> List[Tuple[float, SessionSummary]]:
    codex_dir = home_dir / ".codex"
    try:
        if not codex_dir.is_dir():
            return []
    except OSError:
        return []

    db_path = _find_codex_state_db(codex_dir)
    rows: List[Tuple[str, float, str, str, str, str]] = []
    if db_path is not None:
        con: Optional[sqlite3.Connection] = None
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
            cols = {str(r[1]) for r in con.execute("PRAGMA table_info(threads)").fetchall()}
            if "id" in cols and "updated_at" in cols:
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
                for r in con.execute(sql, (*params, max(10, limit))).fetchall():
                    if source_paths is not None and r[6]:
                        rp_cand = pathlib.Path(r[6])
                        if _is_contained_path(rp_cand, codex_dir):
                            source_paths[f"codex:{r[0]}"] = rp_cand
                    rows.append((str(r[0]), float(r[1] or 0), str(r[2] or ""), str(r[3] or ""), str(r[4] or "Codex"), str(r[5] or "")))

                if target_thread_id and _is_safe_ext_id(target_thread_id) and not any(r[0] == target_thread_id for r in rows):
                    t_sql = (
                        f"SELECT id, updated_at, {cwd_expr}, {name_expr}, {mdl_expr}, {br_expr}, {path_expr} "
                        f"FROM threads WHERE id = ? LIMIT 1"
                    )
                    for r in con.execute(t_sql, (target_thread_id,)).fetchall():
                        if source_paths is not None and r[6]:
                            rp_cand = pathlib.Path(r[6])
                            if _is_contained_path(rp_cand, codex_dir):
                                source_paths[f"codex:{r[0]}"] = rp_cand
                        rows.append((str(r[0]), float(r[1] or 0), str(r[2] or ""), str(r[3] or ""), str(r[4] or "Codex"), str(r[5] or "")))
        except (sqlite3.Error, OSError) as exc:
            _LOG.debug("Codex state sqlite scan fallback: %s", exc)
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error as exc:
                    _LOG.debug("Ignored close error: %s", exc)

    if not rows:
        idx_file = codex_dir / "session_index.jsonl"
        try:
            if idx_file.is_file():
                lines = idx_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                for ln in reversed(lines[-max(200, limit * 3) :]):
                    if not ln.strip():
                        continue
                    try:
                        obj = json.loads(ln)
                    except (json.JSONDecodeError, ValueError):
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
                    if len(rows) >= limit and (not target_thread_id or any(x[0] == target_thread_id for x in rows)):
                        break
        except OSError as exc:
            _LOG.debug("Codex session_index fallback error: %s", exc)

    out: List[Tuple[float, SessionSummary]] = []
    seen: set[str] = set()
    for tid, ut_raw, cwd_s, raw_title, mdl_s, _br_s in rows:
        if not tid or tid in seen:
            continue
        seen.add(tid)
        ut = ut_raw / 1000.0 if ut_raw > 10_000_000_000 else ut_raw
        ws_obj, ws_id, ws_lbl = _match_cwd_to_workspace(cwd_s, workspaces, home_dir)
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


def _inspect_claude_jsonl_head(jf: pathlib.Path) -> Optional[Dict[str, Any]]:
    key = str(jf)
    stat_sig = file_stat_sig(jf)
    if stat_sig is None:
        return None
    mtime_ns, sz = stat_sig[3], stat_sig[4]
    mtime_sec = mtime_ns / 1_000_000_000.0

    with _EXT_LOCK:
        hit = _CLAUDE_FILE_CACHE.get(key)
    if hit is not None and hit[0] == mtime_ns and hit[1] == sz:
        return dict(hit[2]) if hit[2] is not None else None

    use_disk_cache = is_path_under_home(jf)
    if use_disk_cache:
        disk_hit = cache_get(pathlib.Path.home(), "ext_claude", "v1", stat_sig[0], stat_sig)
        if isinstance(disk_hit, dict):
            with _EXT_LOCK:
                if len(_CLAUDE_FILE_CACHE) >= _MAX_CLAUDE_CACHE:
                    _CLAUDE_FILE_CACHE.clear()
                _CLAUDE_FILE_CACHE[key] = (mtime_ns, sz, disk_hit)
            return dict(disk_hit)

    cwd = ""
    title = ""
    first_prompt = ""
    turn_cnt = 0
    last_ts = mtime_sec
    user_samples: List[str] = []
    sample_chars = 0
    try:
        with jf.open("rb", buffering=256 * 1024) as fh:
            for raw_ln in fh:
                if not raw_ln or raw_ln.isspace():
                    continue
                if cwd != "":
                    head = raw_ln[:512]
                    if (
                        b'"user"' not in head
                        and b'"custom-title"' not in head
                        and b'"ai-title"' not in head
                        and b'"summary"' not in head
                        and (len(raw_ln) <= 512 or b'"type":"' in head or b'"type": "' in head)
                    ):
                        continue
                    # Skip tool_result-only lines BEFORE json.loads().
                    # Unescaped :"tool_result" / : "tool_result" can only appear as JSON syntax
                    # (never inside escaped user text), and _inspect_claude_jsonl_head always skips
                    # user messages containing any tool_result block.
                    if (
                        b'"custom-title"' not in head
                        and b'"ai-title"' not in head
                        and b'"summary"' not in head
                    ):
                        if (
                            b':"tool_result"' in head
                            or b': "tool_result"' in head
                            or (
                                b'"tool_result"' in raw_ln
                                and b'\\"tool_result\\"' not in raw_ln
                                and b'"text"' not in raw_ln
                            )
                        ):
                            continue
                try:
                    obj = json.loads(raw_ln)
                except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(obj, dict):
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

    with _EXT_LOCK:
        if len(_CLAUDE_FILE_CACHE) >= _MAX_CLAUDE_CACHE:
            _CLAUDE_FILE_CACHE.clear()
        _CLAUDE_FILE_CACHE[key] = (mtime_ns, sz, meta)
    if meta is not None and use_disk_cache:
        cache_put(pathlib.Path.home(), "ext_claude", "v1", stat_sig[0], stat_sig, meta)
    return dict(meta) if meta is not None else None


def _scan_claude_summaries(
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    *,
    limit: int = 60,
    target_session_id: str = "",
    keyword_filter: str = "",
    source_paths: Optional[Dict[str, pathlib.Path]] = None,
) -> List[Tuple[float, SessionSummary]]:
    proj_root = home_dir / ".claude" / "projects"
    proj_root_str = str(proj_root)
    if not os.path.isdir(proj_root_str):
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
                                continue
                except OSError:
                    continue
    except OSError:
        return []

    candidates.sort(key=lambda x: x[0], reverse=True)
    out: List[Tuple[float, SessionSummary]] = []
    inspected = 0
    for _mt, jf in candidates:
        is_target = bool(target_session_id and target_session_id.lower() in jf.stem.lower())
        if not is_target and not keyword_filter and inspected >= max(limit * 2, 80):
            break
        inspected += 1
        meta = _inspect_claude_jsonl_head(jf)
        if meta is None:
            continue
        if keyword_filter and not is_target:
            kw_low = keyword_filter.lower()
            hay = f"{meta['title']} {meta['cwd']} {jf.parent.name} {meta.get('userCorpus', '')}".lower()
            if kw_low not in hay:
                continue

        ws_obj, ws_id, ws_lbl = _match_cwd_to_workspace(meta["cwd"], workspaces, home_dir)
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
            break
    return out


def _extract_pi_sid_from_filename(jf: pathlib.Path) -> str:
    stem = jf.stem
    if "_" in stem:
        tail = stem.rsplit("_", 1)[1].strip()
        if tail:
            return tail
    return stem


def _inspect_pi_jsonl_head(jf: pathlib.Path) -> Optional[Dict[str, Any]]:
    key = str(jf)
    stat_sig = file_stat_sig(jf)
    if stat_sig is None:
        return None
    mtime_ns, sz = stat_sig[3], stat_sig[4]
    mtime_sec = mtime_ns / 1_000_000_000.0

    with _EXT_LOCK:
        hit = _PI_FILE_CACHE.get(key)
    if hit is not None and hit[0] == mtime_ns and hit[1] == sz:
        return dict(hit[2]) if hit[2] is not None else None

    use_disk_cache = is_path_under_home(jf)
    if use_disk_cache:
        disk_hit = cache_get(pathlib.Path.home(), "ext_pi", "v1", stat_sig[0], stat_sig)
        if isinstance(disk_hit, dict):
            with _EXT_LOCK:
                if len(_PI_FILE_CACHE) >= _MAX_PI_CACHE:
                    _PI_FILE_CACHE.clear()
                _PI_FILE_CACHE[key] = (mtime_ns, sz, disk_hit)
            return dict(disk_hit)

    sid = _extract_pi_sid_from_filename(jf)
    cwd = ""
    model = "Pi"
    first_prompt = ""
    turn_cnt = 0
    last_ts = mtime_sec
    user_samples: List[str] = []
    sample_chars = 0

    try:
        with jf.open("rb", buffering=256 * 1024) as fh:
            for raw_ln in fh:
                if not raw_ln or raw_ln.isspace():
                    continue
                head = raw_ln[:320]
                if (
                    b'"session"' not in head
                    and b'"model_change"' not in head
                    and b'"user"' not in head
                    and (len(raw_ln) <= 320 or b'"type":"' in head or b'"type": "' in head)
                ):
                    continue
                try:
                    obj = json.loads(raw_ln)
                except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(obj, dict):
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

    with _EXT_LOCK:
        if len(_PI_FILE_CACHE) >= _MAX_PI_CACHE:
            _PI_FILE_CACHE.clear()
        _PI_FILE_CACHE[key] = (mtime_ns, sz, meta)
    if meta is not None and use_disk_cache:
        cache_put(pathlib.Path.home(), "ext_pi", "v1", stat_sig[0], stat_sig, meta)
    return dict(meta) if meta is not None else None


def _scan_pi_summaries(
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    *,
    limit: int = 60,
    target_session_id: str = "",
    keyword_filter: str = "",
    source_paths: Optional[Dict[str, pathlib.Path]] = None,
) -> List[Tuple[float, SessionSummary]]:
    pi_root = home_dir / ".pi" / "agent" / "sessions"
    pi_root_str = str(pi_root)
    if not os.path.isdir(pi_root_str):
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
                                continue
                except OSError:
                    continue
    except OSError:
        return []

    candidates.sort(key=lambda x: x[0], reverse=True)
    out: List[Tuple[float, SessionSummary]] = []
    inspected = 0
    for _mt, jf in candidates:
        file_sid = _extract_pi_sid_from_filename(jf)
        is_target = bool(
            target_session_id
            and (target_session_id.lower() in file_sid.lower() or target_session_id.lower() in jf.stem.lower())
        )
        if not is_target and not keyword_filter and inspected >= max(limit * 2, 80):
            break
        inspected += 1
        meta = _inspect_pi_jsonl_head(jf)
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

        ws_obj, ws_id, ws_lbl = _match_cwd_to_workspace(meta["cwd"], workspaces, home_dir)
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
            break
    return out


def scan_external_session_summaries(
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    *,
    limit: int = 80,
    session_filter: Optional[str] = None,
    keyword_filter: str = "",
    activity: bool = False,
) -> List[SessionSummary]:
    paths = {} if activity else None
    prov, clean_target = _normalize_external_query_id(session_filter or "")
    codex_items: List[Tuple[float, SessionSummary]] = []
    claude_items: List[Tuple[float, SessionSummary]] = []
    pi_items: List[Tuple[float, SessionSummary]] = []

    if prov in ("", "codex"):
        codex_items = _scan_codex_summaries(
            home_dir,
            workspaces,
            limit=limit,
            target_thread_id=clean_target if prov in ("", "codex") else "",
            keyword_filter=keyword_filter,
            source_paths=paths,
        )
    if prov in ("", "claude"):
        claude_items = _scan_claude_summaries(
            home_dir,
            workspaces,
            limit=limit,
            target_session_id=clean_target if prov in ("", "claude") else "",
            keyword_filter=keyword_filter,
            source_paths=paths,
        )
    if prov in ("", "pi"):
        pi_items = _scan_pi_summaries(
            home_dir,
            workspaces,
            limit=limit,
            target_session_id=clean_target if prov in ("", "pi") else "",
            keyword_filter=keyword_filter,
            source_paths=paths,
        )

    combined = [*codex_items, *claude_items, *pi_items]
    combined.sort(key=lambda x: x[0], reverse=True)
    cap = max(limit, 20)
    top = [s for _, s in combined[:cap]]
    if clean_target:
        t_low = clean_target.lower()
        top_ids = {s["id"] for s in top}
        for _, s in combined[cap:]:
            if s["id"] not in top_ids and t_low in s["id"].lower():
                top.append(s)
                top_ids.add(s["id"])
    if paths:
        for summary in top:
            path = paths.get(summary["id"])
            if path and path.resolve().is_relative_to(home_dir.resolve()):
                summary.update(signals(recent_trace(path)))
    return top


def _read_jsonl_or_zst_lines(path_obj: pathlib.Path, max_bytes: int = 24 * 1024 * 1024) -> List[str]:
    cand_plain = path_obj
    cand_zst = pathlib.Path(str(path_obj) + ".zst") if not str(path_obj).endswith(".zst") else path_obj
    try:
        if cand_plain.is_file() and not str(cand_plain).endswith(".zst"):
            with cand_plain.open("r", encoding="utf-8", errors="ignore") as fh:
                return fh.read(max_bytes).splitlines()
    except OSError as exc:
        _LOG.debug("Plain jsonl read failed: %s", exc)

    try:
        if cand_zst.is_file():
            zstd_bin = shutil.which("zstd") or ("/opt/homebrew/bin/zstd" if os.path.isfile("/opt/homebrew/bin/zstd") else "")
            if zstd_bin:
                proc = subprocess.run(
                    [zstd_bin, "-dc", str(cand_zst)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=3.5,
                    check=False,
                )
                if proc.stdout:
                    return proc.stdout[:max_bytes].decode("utf-8", errors="ignore").splitlines()
    except (OSError, subprocess.SubprocessError) as exc:
        _LOG.debug("zstd rollout decompression skipped: %s", exc)
    return []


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
    files_read: List[Dict[str, Any]],
    files_modified: List[Dict[str, Any]],
    artifacts: List[Dict[str, Any]],
    input_tokens: int,
    output_tokens: int,
    workspaces: Sequence[WorkspaceNode],
    global_items: Sequence[GlobalItem],
    home_dir: pathlib.Path,
) -> Dict[str, Any]:
    ws_obj, ws_id, ws_lbl = _match_cwd_to_workspace(cwd, workspaces, home_dir)
    if not turns:
        turns = [
            {
                "id": "turn-1",
                "turnIndex": 1,
                "timestamp": ts_to_local_hhmm(updated_ts),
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

    awakened = []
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
            "turnSkills": [],
            "permFlags": [],
            "toolNames": [u["name"] for u in (t.get("toolUsage") or [])[:4]],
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
        "awakened": awakened,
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
        "equipment": [],
        "equipmentCounts": {"active": 0, "anomaly": 0, "idle": 0},
        "deliverables": deliverables,
        "tmpFiles": [],
    }


def _load_codex_detail(
    tid: str,
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    global_items: Sequence[GlobalItem],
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

    lines = _read_jsonl_or_zst_lines(pathlib.Path(rollout_path_str)) if rollout_path_str else []
    turns: List[Dict[str, Any]] = []
    tool_counts: Counter[str] = Counter()
    cur_turn: Optional[Dict[str, Any]] = None
    last_turn_ts: Optional[float] = None

    trace = Trace()
    for ln in lines:
        if not ln.strip():
            continue
        try:
            ev = json.loads(ln)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(ev, dict):
            continue
        trace.feed(ev, cur_turn)
        ev_ts = parse_iso_timestamp(str(ev.get("timestamp") or ""))
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        ev_type = str(ev.get("type") or "")
        p_type = str(payload.get("type") or "")

        if ev_type == "session_meta":
            if not cwd and payload.get("cwd"):
                cwd = str(payload.get("cwd"))
            if payload.get("model_provider") and model == "Codex":
                model = f"Codex ({payload.get('model_provider')})"
        elif ev_type == "event_msg" and p_type == "user_message":
            msg_txt = str(payload.get("message") or "").strip()
            if msg_txt and not _is_noise_user_text(msg_txt):
                if cur_turn is not None and last_turn_ts is not None and ev_ts is not None:
                    cur_turn["durationSec"] = round(max(0.0, min(1800.0, ev_ts - last_turn_ts)), 1)
                t_idx = len(turns) + 1
                one_ln = _clean_one_line(msg_txt, 120)
                if not title:
                    title = one_ln
                cur_turn = {
                    "id": f"turn-{t_idx}",
                    "turnIndex": t_idx,
                    "timestamp": ts_to_local_hhmm(ev_ts or updated_ts),
                    "userPrompt": one_ln,
                    "fullPrompt": scrub_sensitive_text(msg_txt[:1200]),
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
                last_turn_ts = ev_ts
        elif ev_type == "response_item":
            if p_type == "message" and str(payload.get("role") or "") == "user":
                msg_txt = ""
                c_list = payload.get("content")
                if isinstance(c_list, list):
                    for part in c_list:
                        if isinstance(part, dict) and part.get("text"):
                            cand = str(part["text"]).strip()
                            if not _is_noise_user_text(cand):
                                msg_txt = cand
                                break
                elif isinstance(c_list, str) and not _is_noise_user_text(c_list):
                    msg_txt = c_list.strip()

                if msg_txt and (cur_turn is None or cur_turn["userPrompt"] != _clean_one_line(msg_txt, 120)):
                    if cur_turn is not None and last_turn_ts is not None and ev_ts is not None:
                        cur_turn["durationSec"] = round(max(0.0, min(1800.0, ev_ts - last_turn_ts)), 1)
                    t_idx = len(turns) + 1
                    one_ln = _clean_one_line(msg_txt, 120)
                    if not title:
                        title = one_ln
                    cur_turn = {
                        "id": f"turn-{t_idx}",
                        "turnIndex": t_idx,
                        "timestamp": ts_to_local_hhmm(ev_ts or updated_ts),
                        "userPrompt": one_ln,
                        "fullPrompt": scrub_sensitive_text(msg_txt[:1200]),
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
                    last_turn_ts = ev_ts
            elif p_type in ("function_call", "custom_tool_call", "local_shell_call"):
                tname = str(payload.get("name") or p_type).strip() or "shell"
                tool_counts[tname] += 1
                if cur_turn is not None:
                    cur_turn["toolCallCount"] = int(cur_turn["toolCallCount"]) + 1
                    cur_turn["_tc"][tname] += 1

    for t in turns:
        tc_c = t.pop("_tc", Counter())
        t["toolUsage"] = [{"name": k, "count": int(v)} for k, v in tc_c.most_common(6)]

    if not turns and summary_sections:
        for idx_s, (sec_h, sec_body) in enumerate(summary_sections, start=1):
            turns.append(
                {
                    "id": f"turn-{idx_s}",
                    "turnIndex": idx_s,
                    "timestamp": ts_to_local_hhmm(updated_ts),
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
                "timestamp": ts_to_local_hhmm(updated_ts),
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
    return _compose_external_detail_payload(
        full_id=f"codex:{resolved_tid}",
        source_app="codex",
        mode_label=model,
        title=clean_disp_title,
        cwd=cwd,
        updated_ts=updated_ts,
        primary_model=model,
        turns=turns,
        tool_counts=tool_counts,
        files_read=[],
        files_modified=[],
        artifacts=artifacts,
        input_tokens=tokens_used,
        output_tokens=0,
        workspaces=workspaces,
        global_items=global_items,
        home_dir=home_dir,
    )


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
    cur_start_ts: Optional[float] = None

    try:
        raw_lines = jf.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None

    trace = Trace()
    for ln in raw_lines:
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except (json.JSONDecodeError, ValueError):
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

        if ev_t in ("custom-title", "ai-title"):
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
                continue
            txt = _extract_claude_text(content)
            if not txt or _is_noise_user_text(txt):
                continue
            if cur_turn is not None and cur_start_ts is not None and ev_ts is not None:
                cur_turn["durationSec"] = round(max(0.0, min(1800.0, ev_ts - cur_start_ts)), 1)
            t_idx = len(turns) + 1
            one_ln = _clean_one_line(txt, 120)
            if not title:
                title = one_ln
            cur_turn = {
                "id": f"turn-{t_idx}",
                "turnIndex": t_idx,
                "timestamp": ts_to_local_hhmm(ev_ts or updated_ts),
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
            cur_start_ts = ev_ts
        elif ev_t == "assistant":
            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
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
        t["toolUsage"] = [{"name": k, "count": int(v)} for k, v in tc_c.most_common(6)]
        if not t["models"]:
            t["models"] = [model]

    clean_disp_title = f"[Claude] {_clean_one_line(title, 74) or resolved_sid[:8]}"
    return _compose_external_detail_payload(
        full_id=f"claude:{resolved_sid}",
        source_app="claude",
        mode_label=model,
        title=clean_disp_title,
        cwd=cwd,
        updated_ts=updated_ts,
        primary_model=model,
        turns=turns,
        tool_counts=tool_counts,
        files_read=list(reads_by_path.values()),
        files_modified=list(writes_by_path.values()),
        artifacts=[],
        input_tokens=in_tok,
        output_tokens=out_tok,
        workspaces=workspaces,
        global_items=global_items,
        home_dir=home_dir,
    )


def _load_pi_detail(
    sid: str,
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    global_items: Sequence[GlobalItem],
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
    cur_start_ts: Optional[float] = None

    try:
        raw_lines = jf.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None

    trace = Trace()
    for ln in raw_lines:
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        trace.feed(obj, cur_turn)
        ev_ts = parse_iso_timestamp(str(obj.get("timestamp") or ""))
        if ev_ts:
            updated_ts = max(updated_ts, ev_ts)
        ev_t = str(obj.get("type") or "")

        if ev_t == "session":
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
                if cur_turn is not None and cur_start_ts is not None and ev_ts is not None:
                    cur_turn["durationSec"] = round(max(0.0, min(1800.0, ev_ts - cur_start_ts)), 1)
                t_idx = len(turns) + 1
                one_ln = _clean_one_line(txt, 120)
                if not title:
                    title = one_ln
                cur_turn = {
                    "id": f"turn-{t_idx}",
                    "turnIndex": t_idx,
                    "timestamp": ts_to_local_hhmm(ev_ts or updated_ts),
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
                cur_start_ts = ev_ts
            elif role == "assistant":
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
        t["toolUsage"] = [{"name": k, "count": int(v)} for k, v in tc_c.most_common(6)]
        if not t["models"]:
            t["models"] = [model]

    clean_disp_title = f"[Pi] {_clean_one_line(title, 74) or resolved_sid[:8]}"
    return _compose_external_detail_payload(
        full_id=f"pi:{resolved_sid}",
        source_app="pi",
        mode_label=model,
        title=clean_disp_title,
        cwd=cwd,
        updated_ts=updated_ts,
        primary_model=model,
        turns=turns,
        tool_counts=tool_counts,
        files_read=list(reads_by_path.values()),
        files_modified=list(writes_by_path.values()),
        artifacts=[],
        input_tokens=in_tok,
        output_tokens=out_tok,
        workspaces=workspaces,
        global_items=global_items,
        home_dir=home_dir,
    )


def get_external_session_detail(
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    global_items: Sequence[GlobalItem],
    session_id: str,
) -> Optional[Dict[str, Any]]:
    prov, clean_id = _normalize_external_query_id(session_id)
    if not clean_id:
        return None
    if prov == "codex":
        return _load_codex_detail(clean_id, home_dir, workspaces, global_items)
    if prov == "claude":
        return _load_claude_detail(clean_id, home_dir, workspaces, global_items)
    if prov == "pi":
        return _load_pi_detail(clean_id, home_dir, workspaces, global_items)

    # Bare session UUID fallback: try Codex, Claude Code, then Pi
    codex_hit = _load_codex_detail(clean_id, home_dir, workspaces, global_items)
    if codex_hit is not None:
        return codex_hit
    claude_hit = _load_claude_detail(clean_id, home_dir, workspaces, global_items)
    if claude_hit is not None:
        return claude_hit
    return _load_pi_detail(clean_id, home_dir, workspaces, global_items)
