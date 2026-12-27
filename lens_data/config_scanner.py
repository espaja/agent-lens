"""Dynamic read-only scanner for Antigravity global baseline and live workspace mounts."""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import logging
import os
import pathlib
import re
import threading
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .origin import load_official_plugins_index, resolve_mcp_origin, resolve_plugin_origin, resolve_rule_origin, resolve_skill_origin
from .schema import (
    GlobalItem,
    MountItem,
    WorkspaceNode,
    display_path,
    expand_home_path,
    line_count,
    parse_skill_desc,
    read_excerpt,
    safe_load_json,
    scrub_sensitive_text,
    slugify_id,
    to_file_url,
    uri_to_path,
)
from .settings import SUBDIR_SKIP_NAMES as _SUBDIR_SKIP_NAMES, DEFAULT_SETTINGS, LensSettings, load_settings

_LOG = logging.getLogger(__name__)
_ORIG_LOAD_SETTINGS = load_settings
ARCHIVED_DIR_NAMES = frozenset(name.lower() for name in DEFAULT_SETTINGS["workspaces"]["archivedDirNames"])
_WORKSPACE_MARKERS = (".git", "AGENTS.md", "GEMINI.md", "CLAUDE.md", ".agents")
DEFAULT_RULES_TOKEN_BUDGET = 20000
DEFAULT_OTHER_TOKEN_BUDGET = 20000
_REGEX_META_RE = re.compile(r"[.*+?^$()\[\]{}|\\]")
_DESC_LINE_RE = re.compile(r"^description:\s*(.*)$")
_DEFAULT_SKILL_DESC = "On-demand workflow and script skill package"

_SCANNER_CACHE_LOCK = threading.Lock()
_GLOBAL_BASELINE_CACHE: Dict[Tuple[str, str, str, str], Tuple[Tuple[Tuple[str, int, int, int], ...], Dict[str, Any]]] = {}
_WORKSPACES_CACHE: Dict[Any, Tuple[Tuple[Tuple[str, int, int, int], ...], List[WorkspaceNode]]] = {}
_WORKSPACES_FAST_CACHE: Dict[Any, Tuple[Tuple[Tuple[str, int, int, int], ...], List[WorkspaceNode]]] = {}
_WS_SUBDIRS_CACHE: Dict[Any, Tuple[Tuple[Tuple[str, int, int, int], ...], List[Tuple[str, str]]]] = {}
_FILE_TEXT_CACHE: Dict[str, Tuple[int, int, int, str]] = {}
_STAT_PLAN_CACHE: Dict[int, Tuple[Any, int, Any]] = {}
_SCANNER_CACHE_GEN = 0
_MAX_SCANNER_CACHE_ENTRIES = 64
_MAX_WS_SUBDIRS_CACHE_ENTRIES = 256
_MAX_FILE_TEXT_CACHE = 256
_MAX_STAT_PLAN_CACHE = 64


def invalidate_config_scanner_cache() -> None:
    global _SCANNER_CACHE_GEN
    with _SCANNER_CACHE_LOCK:
        _GLOBAL_BASELINE_CACHE.clear()
        _WORKSPACES_CACHE.clear()
        _WORKSPACES_FAST_CACHE.clear()
        _WS_SUBDIRS_CACHE.clear()
        _FILE_TEXT_CACHE.clear()
        _STAT_PLAN_CACHE.clear()
        _SCANNER_CACHE_GEN += 1


def read_text_stat_cached(path: pathlib.Path) -> Optional[str]:
    """Read UTF-8 text from `path` with exact `(mtime_ns, size, mode)` validation (None on OSError/non-file)."""
    p_str = str(path)
    try:
        st = os.stat(p_str)
    except OSError:
        return None
    mt, sz, mode = int(st.st_mtime_ns), int(st.st_size), int(st.st_mode)
    with _SCANNER_CACHE_LOCK:
        hit = _FILE_TEXT_CACHE.get(p_str)
    if hit is not None and hit[0] == mt and hit[1] == sz and hit[2] == mode:
        return hit[3]
    try:
        if not os.path.isfile(p_str):
            return None
        with open(p_str, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
    except OSError:
        return None
    with _SCANNER_CACHE_LOCK:
        if len(_FILE_TEXT_CACHE) >= _MAX_FILE_TEXT_CACHE:
            _FILE_TEXT_CACHE.clear()
        _FILE_TEXT_CACHE[p_str] = (mt, sz, mode, txt)
    return txt


def _clone_global_baseline(res: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "permanentLines": res["permanentLines"],
        "items": [
            {
                **it,
                **({"subtitleMeta": dict(it["subtitleMeta"])} if isinstance(it.get("subtitleMeta"), dict) else {}),
            }
            for it in res["items"]
        ],
        "tokenBudget": dict(res["tokenBudget"]) if isinstance(res.get("tokenBudget"), dict) else res.get("tokenBudget"),
    }


def _clone_workspaces(ws_list: Sequence[WorkspaceNode]) -> List[WorkspaceNode]:
    return [
        {
            **ws,
            "mounts": [dict(m) for m in ws["mounts"]],
            **({"projectFolders": list(ws["projectFolders"])} if "projectFolders" in ws else {}),
            **({"tokenBudget": dict(ws["tokenBudget"])} if isinstance(ws.get("tokenBudget"), dict) else {}),
        }
        for ws in ws_list
    ]


def batch_stat_sigs(paths: Sequence[str], *, home_dir: Optional[pathlib.Path] = None) -> Tuple[Tuple[str, int, int, int], ...]:
    """Return `(path, mtime_ns, size, mode)` tuples (0, 0, 0 on OSError) using direct C `os.stat`."""
    _ = home_dir
    if not paths:
        return ()
    out: List[Tuple[str, int, int, int]] = []
    _stat = os.stat
    for p in paths:
        try:
            st = _stat(p)
            out.append((p, int(st.st_mtime_ns), int(st.st_size), int(st.st_mode)))
        except OSError:
            out.append((p, 0, 0, 0))
    return tuple(out)


def batch_stat_map(paths: Sequence[str], *, home_dir: Optional[pathlib.Path] = None) -> Dict[str, Tuple[int, int, int]]:
    """Return `{path: (mtime_ns, size, mode)}` using direct C `os.stat`."""
    _ = home_dir
    if not paths:
        return {}
    out: Dict[str, Tuple[int, int, int]] = {}
    _stat = os.stat
    for p in paths:
        if p in out:
            continue
        try:
            st = _stat(p)
            out[p] = (int(st.st_mtime_ns), int(st.st_size), int(st.st_mode))
        except OSError:
            out[p] = (0, 0, 0)
    return out


def batch_link_sig_map(
    paths: Sequence[str],
    *,
    home_dir: Optional[pathlib.Path] = None,
) -> Dict[str, Tuple[int, int, int, int, int]]:
    """Return `{path: (lstat_mode, lstat_mtime_ns, lstat_size, stat_mtime_ns, stat_size_mode)}`."""
    _ = home_dir
    if not paths:
        return {}
    out: Dict[str, Tuple[int, int, int, int, int]] = {}
    _lstat = os.lstat
    _stat = os.stat
    for p in paths:
        if p in out:
            continue
        try:
            lst = _lstat(p)
            l_mode, l_mt, l_sz = int(lst.st_mode), int(lst.st_mtime_ns), int(lst.st_size)
        except OSError:
            out[p] = (0, 0, 0, 0, 0)
            continue
        try:
            st = _stat(p)
            s_mt = int(st.st_mtime_ns)
            s_sz_mode = (int(st.st_size) << 16) | (int(st.st_mode) & 0xFFFF)
        except OSError:
            s_mt, s_sz_mode = 0, 0
        out[p] = (l_mode, l_mt, l_sz, s_mt, s_sz_mode)
    return out


def batch_stats_match(expected: Sequence[Tuple[str, int, int, int]], *, home_dir: Optional[pathlib.Path] = None) -> bool:
    """Verify every `(path, mtime_ns, size, mode)` still matches disk (fail-closed on any mismatch)."""
    if not expected:
        return True
    # Use Track A's zero-JSON 4-chunk GCD C verifier on repeated checks of large immutable sig tuples.
    if isinstance(expected, tuple) and len(expected) >= 128:
        eid = id(expected)
        with _SCANNER_CACHE_LOCK:
            p_ent = _STAT_PLAN_CACHE.get(eid)
        if p_ent is not None and p_ent[0] is expected:
            plan = p_ent[2]
            if plan is not None:
                from . import _native as _nat

                res = _nat.verify_stat_plan(plan, home_dir=home_dir)
                if res is not None:
                    return bool(res)
            elif p_ent[1] == 1:
                from . import _native as _nat

                comp = getattr(_nat, "compile_stat_verify_plan", None)
                if callable(comp):
                    plan = comp(
                        [row[0] for row in expected],
                        exp_mtime_ns=[row[1] for row in expected],
                        exp_size=[row[2] for row in expected],
                        exp_mode=[row[3] for row in expected],
                        allow_err_match=False,
                        home_dir=home_dir,
                    )
                    with _SCANNER_CACHE_LOCK:
                        if len(_STAT_PLAN_CACHE) >= _MAX_STAT_PLAN_CACHE:
                            _STAT_PLAN_CACHE.clear()
                        _STAT_PLAN_CACHE[eid] = (expected, 2, plan)
                    if plan is not None:
                        res = _nat.verify_stat_plan(plan, home_dir=home_dir)
                        if res is not None:
                            return bool(res)
        else:
            # First time seeing this tuple: verify in Python (0 ms compile cost on Cold/Restart),
            # then arm lazy compilation for subsequent warm hits.
            _stat = os.stat
            for p, mtime_ns, size, mode in expected:
                try:
                    st = _stat(p)
                    if st.st_mtime_ns != mtime_ns or st.st_size != size or st.st_mode != mode:
                        return False
                except OSError:
                    if mtime_ns or size or mode:
                        return False
            with _SCANNER_CACHE_LOCK:
                if len(_STAT_PLAN_CACHE) >= _MAX_STAT_PLAN_CACHE:
                    _STAT_PLAN_CACHE.clear()
                _STAT_PLAN_CACHE[eid] = (expected, 1, None)
            return True

    _stat = os.stat
    for p, mtime_ns, size, mode in expected:
        try:
            st = _stat(p)
            if st.st_mtime_ns != mtime_ns or st.st_size != size or st.st_mode != mode:
                return False
        except OSError:
            if mtime_ns or size or mode:
                return False
    return True


def prune_redundant_missing_watched(
    sigs: Sequence[Tuple[str, int, int, int]],
) -> Tuple[Tuple[str, int, int, int], ...]:
    """Drop redundant ENOENT child watches safely under POSIX/APFS directory mtime semantics.

    A missing path `p` is redundant iff:
    - Its immediate parent `dirname(p)` is watched (existing parent -> creating `p` updates its
      `st_mtime_ns`; missing parent -> creating `p` must first create the parent), OR
    - A higher ancestor is watched AND currently MISSING `(0, 0, 0)` (creating `p` must first
      create that missing ancestor).
    An existing distant ancestor NEVER makes `p` redundant because an unwatched existing
    intermediate directory (e.g. `<ws>/.codex`) may sit between them.
    """
    if not sigs:
        return ()
    by_path: Dict[str, Tuple[int, int, int]] = {}
    order: List[str] = []
    for p, mt, sz, md in sigs:
        if p not in by_path:
            order.append(p)
        by_path[p] = (mt, sz, md)

    kept: List[Tuple[str, int, int, int]] = []
    _dirname = os.path.dirname
    for p in order:
        mt, sz, md = by_path[p]
        if mt != 0 or sz != 0 or md != 0:
            kept.append((p, mt, sz, md))
            continue
        redundant = False
        parent = _dirname(p)
        if parent and parent != p:
            if parent in by_path:
                redundant = True
            else:
                cur = _dirname(parent)
                while cur and cur != parent:
                    anc = by_path.get(cur)
                    if anc is not None:
                        if anc == (0, 0, 0):
                            redundant = True
                        break
                    nxt = _dirname(cur)
                    if nxt == cur:
                        break
                    cur = nxt
        if not redundant:
            kept.append((p, mt, sz, md))
    return tuple(kept)


def _stat_sig_tuple(paths: Sequence[str]) -> Tuple[Tuple[str, int, int, int], ...]:
    return prune_redundant_missing_watched(batch_stat_sigs(paths))


def _stats_still_match(expected: Tuple[Tuple[str, int, int, int], ...]) -> bool:
    return batch_stats_match(expected)


def parse_cache_get_many_compat(
    home_dir: pathlib.Path,
    namespace: str,
    version: str,
    items: Sequence[Tuple[str, Any]],
) -> Dict[str, Any]:
    """Batch parse_cache getter using Track A `cache_get_many` if available, else single `cache_get`."""
    if not items:
        return {}
    from . import parse_cache as _pc

    get_many = getattr(_pc, "cache_get_many", None)
    if callable(get_many):
        try:
            res = get_many(namespace, items, home=home_dir, version=version)
            if isinstance(res, dict):
                return res
        except Exception as exc:
            _LOG.debug("parse_cache cache_get_many fallback: %s", exc)
    out: Dict[str, Any] = {}
    for ck, sig in items:
        val = _pc.cache_get(home_dir, namespace, version, ck, sig)
        if val is not None:
            out[ck] = val
    return out


def parse_cache_put_many_compat(
    home_dir: pathlib.Path,
    namespace: str,
    version: str,
    items: Sequence[Tuple[str, Any, Any]],
) -> None:
    """Batch parse_cache setter using Track A `cache_put_many` if available, else single `cache_put`."""
    if not items:
        return
    from . import parse_cache as _pc

    put_many = getattr(_pc, "cache_put_many", None)
    if callable(put_many):
        try:
            put_many(namespace, items, home=home_dir, version=version)
            return
        except Exception as exc:
            _LOG.debug("parse_cache cache_put_many fallback: %s", exc)
    for ck, sig, val in items:
        if val is not None:
            _pc.cache_put(home_dir, namespace, version, ck, sig, val)


def _deserialize_watched(raw: Any) -> Optional[Tuple[Tuple[str, int, int, int], ...]]:
    if not isinstance(raw, list):
        return None
    out: List[Tuple[str, int, int, int]] = []
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) != 4 or not isinstance(row[0], str):
            return None
        out.append((row[0], int(row[1]), int(row[2]), int(row[3])))
    return tuple(out)


def iter_workspace_skill_subdirs(
    ws_path: pathlib.Path,
    max_depth: int = 2,
    skip_names: Optional[Iterable[str]] = None,
    *,
    req_cache: Optional[Dict[Any, Any]] = None,
    watched_out: Optional[List[Tuple[str, int, int, int]]] = None,
) -> List[Tuple[pathlib.Path, str]]:
    """Single-pass `os.scandir` discovery of nested workspace skill subdirectories.

    Shared across `config_scanner`, `audit`, and `skill_manager` with both request-scoped
    and stat-validated module-level caching (validating every walked directory's mtime/size).
    """
    skip_set = frozenset(skip_names) if skip_names is not None else _SUBDIR_SKIP_NAMES
    ws_str = str(ws_path)
    ck = (ws_str, int(max_depth), skip_set)
    if req_cache is not None and ck in req_cache:
        cached_paths, cached_sig = req_cache[ck]
        if watched_out is not None and cached_sig:
            watched_out.extend(cached_sig)
        return list(cached_paths)

    with _SCANNER_CACHE_LOCK:
        hit = _WS_SUBDIRS_CACHE.get(ck)
    if hit is not None and batch_stats_match(hit[0]):
        res_paths = [(pathlib.Path(p), r) for p, r in hit[1]]
        if req_cache is not None:
            req_cache[ck] = (res_paths, hit[0])
        if watched_out is not None:
            watched_out.extend(hit[0])
        return list(res_paths)

    found_raw: List[Tuple[str, str]] = []
    watched_dirs: List[Tuple[str, int, int, int]] = []
    _stat = os.stat
    _isdir = os.path.isdir
    _isfile = os.path.isfile
    _join = os.path.join

    if max_depth <= 0:
        return []
    try:
        st_root = _stat(ws_str)
    except OSError:
        return []
    if not _isdir(ws_str):
        return []

    def _watch_path(p_str: str) -> None:
        try:
            st = _stat(p_str)
            watched_dirs.append((p_str, int(st.st_mtime_ns), int(st.st_size), int(st.st_mode)))
        except OSError:
            watched_dirs.append((p_str, 0, 0, 0))

    def _check_dot_dirs(dir_str: str, has_agents: bool, has_claude: bool) -> bool:
        matched = False
        if has_agents:
            ag_dir = _join(dir_str, ".agents")
            ag_sk = _join(ag_dir, "skills")
            ag_js = _join(ag_dir, "skills.json")
            _watch_path(ag_dir)
            _watch_path(ag_sk)
            _watch_path(ag_js)
            if _isdir(ag_sk) or _isfile(ag_js):
                matched = True
        if has_claude:
            cl_dir = _join(dir_str, ".claude")
            cl_sk = _join(cl_dir, "skills")
            _watch_path(cl_dir)
            _watch_path(cl_sk)
            if not matched and _isdir(cl_sk):
                matched = True
        return matched

    def _walk_dir(dir_str: str, dir_st: os.stat_result, rel_prefix: str, depth: int) -> None:
        watched_dirs.append((dir_str, int(dir_st.st_mtime_ns), int(dir_st.st_size), int(dir_st.st_mode)))
        try:
            with os.scandir(dir_str) as it:
                entries = list(it)
        except OSError:
            return
        has_ag = False
        has_cl = False
        child_dirs: List[os.DirEntry[str]] = []
        for entry in entries:
            name = entry.name
            if depth > 0 and name == ".agents":
                has_ag = True
            elif depth > 0 and name == ".claude":
                has_cl = True
            elif not name.startswith(".") and name not in skip_set and name.lower() not in skip_set:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        child_dirs.append(entry)
                except OSError:
                    continue
        if depth > 0 and _check_dot_dirs(dir_str, has_ag, has_cl):
            found_raw.append((dir_str, rel_prefix))
        if depth >= max_depth or not child_dirs:
            return
        child_dirs.sort(key=lambda e: e.name)
        for ch in child_dirs:
            ch_str = ch.path
            ch_rel = f"{rel_prefix}/{ch.name}" if rel_prefix else ch.name
            if depth + 1 < max_depth:
                try:
                    ch_st = ch.stat(follow_symlinks=False)
                except OSError:
                    continue
                _walk_dir(ch_str, ch_st, ch_rel, depth + 1)
            else:
                # Leaf depth: always watch leaf dir so creating .agents/.claude inside a
                # previously empty depth-2 directory invalidates immediately.
                try:
                    ch_st = ch.stat(follow_symlinks=False)
                    watched_dirs.append((ch_str, int(ch_st.st_mtime_ns), int(ch_st.st_size), int(ch_st.st_mode)))
                except OSError as exc:
                    _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
                has_a = os.path.exists(_join(ch_str, ".agents"))
                has_c = os.path.exists(_join(ch_str, ".claude"))
                if has_a or has_c:
                    if _check_dot_dirs(ch_str, has_a, has_c):
                        found_raw.append((ch_str, ch_rel))

    _walk_dir(ws_str, st_root, "", 0)

    sig_tuple = tuple(watched_dirs)
    with _SCANNER_CACHE_LOCK:
        if len(_WS_SUBDIRS_CACHE) >= _MAX_WS_SUBDIRS_CACHE_ENTRIES:
            _WS_SUBDIRS_CACHE.clear()
        _WS_SUBDIRS_CACHE[ck] = (sig_tuple, list(found_raw))
    res_paths = [(pathlib.Path(p), r) for p, r in found_raw]
    if req_cache is not None:
        req_cache[ck] = (res_paths, sig_tuple)
    if watched_out is not None:
        watched_out.extend(sig_tuple)
    return list(res_paths)


def _read_md_metrics(
    path: pathlib.Path,
    *,
    parse_desc: bool = False,
    max_lines: int = 16,
    max_chars: int = 2400,
) -> Tuple[int, int, str, str]:
    """Read a markdown file ONCE (stat-cached) to compute exact `(lines, tokens, excerpt, desc)`."""
    p_str = str(path)
    try:
        st = os.stat(p_str)
    except PermissionError:
        return 0, 0, "Directory read permission required", _DEFAULT_SKILL_DESC
    except OSError:
        return 0, 0, "Local file not found", _DEFAULT_SKILL_DESC
    mt, sz, mode = int(st.st_mtime_ns), int(st.st_size), int(st.st_mode)
    with _SCANNER_CACHE_LOCK:
        hit = _FILE_TEXT_CACHE.get(p_str)
    if hit is not None and hit[0] == mt and hit[1] == sz and hit[2] == mode:
        txt = hit[3]
    else:
        try:
            if not os.path.isfile(p_str):
                return 0, 0, "Local file not found", _DEFAULT_SKILL_DESC
            with open(p_str, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
        except PermissionError:
            return 0, 0, "Directory read permission required", _DEFAULT_SKILL_DESC
        except OSError:
            return 0, 0, "Unable to read file", _DEFAULT_SKILL_DESC
        with _SCANNER_CACHE_LOCK:
            if len(_FILE_TEXT_CACHE) >= _MAX_FILE_TEXT_CACHE:
                _FILE_TEXT_CACHE.clear()
            _FILE_TEXT_CACHE[p_str] = (mt, sz, mode, txt)

    lc = txt.count("\n") + (1 if txt and not txt.endswith("\n") else 0)
    toks = max(1, len(txt) // 4) if txt.strip() else 0

    ex_lines: List[str] = []
    for raw in txt.split("\n"):
        if (st := raw.rstrip()):
            ex_lines.append(st)
            if len(ex_lines) >= max_lines:
                break
    out_ex = "\n".join(ex_lines)
    excerpt = (out_ex[:max_chars].rstrip() + "...") if len(out_ex) > max_chars else out_ex

    desc = _DEFAULT_SKILL_DESC
    if parse_desc:
        sp_lines = txt.splitlines()
        search = sp_lines
        if sp_lines and sp_lines[0].strip() == "---":
            if (end := next((i for i in range(1, min(len(sp_lines), 80)) if sp_lines[i].strip() == "---"), None)) is not None:
                search = sp_lines[1:end]
        for idx, ln in enumerate(search):
            if not (m := _DESC_LINE_RE.match(ln)):
                continue
            val = m.group(1).strip()
            if val in (">-", ">", "|-", "|", ""):
                parts = []
                for sub in search[idx + 1 :]:
                    if sub and not sub[0].isspace():
                        break
                    if sub.strip():
                        parts.append(sub.strip())
                if (joined := " ".join(parts).strip()):
                    desc = joined[:120]
                    break
            elif (cleaned := val.strip("'\"")):
                desc = cleaned[:120]
                break
    return lc, toks, excerpt, desc


def direct_config_path(path: pathlib.Path, root: pathlib.Path) -> bool:
    """Allow aliases above the root (e.g. macOS /var), never links inside it."""
    try:
        return path.resolve() == root.resolve() / path.relative_to(root)
    except (ValueError, RuntimeError, OSError):
        return False


def hook_files(home: pathlib.Path, gemini: pathlib.Path, workspace: Optional[pathlib.Path] = None):
    if workspace is None:
        yield gemini / "config/config.json", "antigravity"
        yield gemini / "settings.json", "gemini"
    else:
        yield workspace / ".gemini/settings.json", "gemini"
    base = workspace or home
    yield base / ".claude/settings.json", "claude"
    yield base / ".claude/settings.local.json", "claude"
    yield base / ".codex/hooks.json", "codex"
    yield base / ".agents/hooks.json", "antigravity"


def hook_entries(data: Dict[str, Any], native: bool):
    """Yield each command's exact JSON path, including repeated matchers and nested lists."""
    def walk(entry, path, event, name, matcher):
        if isinstance(entry, list):
            for i, value in enumerate(entry):
                yield from walk(value, path + [i], event, name, matcher)
        elif isinstance(entry, dict):
            if entry.get("enabled") is False or entry.get("disabled") is True:
                return
            event = str(entry.get("event") or entry.get("eventName") or event)
            name = str(entry.get("name") or name or event)
            matcher = str(entry.get("matcher") or matcher)
            if "hooks" in entry:
                yield from walk(entry["hooks"], path + ["hooks"], event, name, matcher)
            else:
                for field in ("command", "cmd", "script"):
                    if isinstance(entry.get(field), str) and entry[field].strip():
                        yield path + [field], name, event, matcher, entry[field]
                        return
                if entry.get("type"):
                    yield path, name, event, matcher, ""
        elif isinstance(entry, str) and entry.strip():
            yield path, name, event, matcher, entry

    if not isinstance(data, dict):
        return
    if native:
        for group, events in data.items():
            if not isinstance(events, dict) or events.get("enabled") is False or events.get("disabled") is True:
                continue
            for event, entries in events.items():
                if isinstance(entries, (list, dict)):
                    yield from walk(entries, [group, event], event, f"{group}:{event}", "")
    else:
        hooks = data.get("hooks")
        if isinstance(hooks, dict):
            for event, entries in hooks.items():
                yield from walk(entries, ["hooks", event], event, event, "")
        elif isinstance(hooks, list):
            yield from walk(hooks, ["hooks"], "", "", "")


def scan_configured_hooks(
    home_dir: pathlib.Path,
    gemini_dir: pathlib.Path,
    ws_path: Optional[pathlib.Path] = None,
    *,
    include_global: bool = True,
) -> List[Dict[str, Any]]:
    out = []
    seen = set()
    roots = ([None, ws_path] if include_global else [ws_path]) if ws_path else ([None] if include_global else [])
    for root in roots:
        for path, agent in hook_files(home_dir, gemini_dir, root):
            if not path.is_file() or (real := os.path.realpath(path)) in seen:
                continue
            seen.add(real)
            data = safe_load_json(path)
            for location, name, event, matcher, command in hook_entries(data, path.parent.name == ".agents"):
                text = scrub_sensitive_text(command)
                editable = bool(command and text == command and os.access(path, os.W_OK) and direct_config_path(path, root or home_dir))
                out.append({
                    "name": name or event, "eventName": event, "scopeLabel": "Workspace" if root else "Global",
                    "agent": agent, "filePath": str(path), "commandSummary": " ".join(text.split())[:120],
                    "command": text, "location": location, "readOnly": not editable,
                    **({"matcher": matcher} if matcher else {}),
                })
    return out


def _is_archived_path(path: pathlib.Path, archived_dir_names: Optional[Iterable[str]] = None) -> bool:
    names = frozenset(str(n).strip().lower() for n in archived_dir_names if str(n).strip()) if archived_dir_names is not None else ARCHIVED_DIR_NAMES
    return any((low := p.lower()) in names or low.startswith("_archive") for p in path.parts)


def _has_workspace_marker(path: pathlib.Path) -> bool:
    base = str(path)
    _exists = os.path.exists
    _join = os.path.join
    for marker in _WORKSPACE_MARKERS:
        try:
            if _exists(_join(base, marker)):
                return True
        except OSError:
            continue
    return False


def _read_git_branch(repo: pathlib.Path) -> str:
    git_entry = repo / ".git"
    try:
        head_file: Optional[pathlib.Path] = None
        if git_entry.is_dir():
            head_file = git_entry / "HEAD"
        elif git_entry.is_file() and (txt := git_entry.read_text(encoding="utf-8", errors="replace").strip()).startswith("gitdir:"):
            gd = pathlib.Path(txt.split(":", 1)[1].strip())
            head_file = (gd if gd.is_absolute() else (repo / gd).resolve()) / "HEAD"
        if head_file and head_file.is_file() and (head := head_file.read_text(encoding="utf-8", errors="replace").strip()):
            if head.startswith("ref: refs/heads/"):
                return head[16:]
            return head.split("/")[-1] if head.startswith("ref: ") else head[:8]
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    return ""


def _infer_domain(wpath: pathlib.Path, code_root: pathlib.Path, domain_rules: Optional[Sequence[Tuple[str, str]]] = None, home_dir: Optional[pathlib.Path] = None) -> str:
    try:
        rel = wpath.resolve().relative_to(code_root.resolve())
        if not rel.parts:
            return "Multi-Repo Workspace Root"
        rel_low = rel.as_posix().lower()
    except (OSError, ValueError):
        rel_low = ""
    rules = domain_rules if domain_rules is not None else tuple((r["match"], r["label"]) for r in DEFAULT_SETTINGS["workspaces"]["domainRules"])
    name_low, full_low = wpath.name.lower(), str(wpath).lower()
    disp_low = display_path(wpath, home_dir).lower() if home_dir is not None else ""
    for pattern, label in rules:
        if not (pat := pattern.strip().lower()):
            continue
        if "/" in pat:
            target = disp_low if pat.startswith("~/") else (full_low if pat.startswith("/") else rel_low)
            if target and fnmatch.fnmatch(target, pat):
                return label
        elif fnmatch.fnmatch(name_low, pat) or (rel_low and fnmatch.fnmatch(rel_low, pat)):
            return label
    return "Local Workspace"


def _matches_manifest_pattern(name: str, pattern: str) -> bool:
    if not (pat := (pattern or "").strip()):
        return False
    if name == pat:
        return True
    if _REGEX_META_RE.search(pat):
        try:
            return re.fullmatch(pat, name) is not None
        except re.error:
            return False
    return False


def iter_skills_from_manifest(skills_json: pathlib.Path, base_dir: pathlib.Path, home_dir: pathlib.Path, skip_symlinks: bool = False) -> List[Tuple[str, pathlib.Path, pathlib.Path]]:
    raw_entries = (safe_load_json(skills_json) or {}).get("entries")
    if not isinstance(raw_entries, list):
        return []
    results, seen_real = [], set()
    for entry in raw_entries:
        if isinstance(entry, dict):
            raw_p, raw_inc, raw_exc = entry.get("path"), entry.get("include_only"), entry.get("exclude")
        elif isinstance(entry, str):
            raw_p, raw_inc, raw_exc = entry, None, None
        else:
            continue
        if not isinstance(raw_p, str) or not raw_p.strip():
            continue
        edir = expand_home_path(raw_p, home_dir)
        edir = edir if edir.is_absolute() else (base_dir / edir)
        inc = [str(x).strip() for x in raw_inc if isinstance(x, str) and x.strip()] if isinstance(raw_inc, list) else []
        exc = [str(x).strip() for x in raw_exc if isinstance(x, str) and x.strip()] if isinstance(raw_exc, list) else []
        try:
            children = sorted(edir.iterdir(), key=lambda x: x.name) if edir.is_dir() else []
        except OSError:
            continue
        for ch in children:
            if ch.name.startswith(".") or (skip_symlinks and ch.is_symlink()):
                continue
            if (inc and not any(_matches_manifest_pattern(ch.name, p) for p in inc)) or (exc and any(_matches_manifest_pattern(ch.name, p) for p in exc)):
                continue
            try:
                rdir = ch.resolve()
                if not (rdir / "SKILL.md").is_file() or (rkey := os.path.realpath(str(rdir))) in seen_real:
                    continue
            except OSError:
                continue
            seen_real.add(rkey)
            results.append((ch.name, ch, skills_json))
    return results


def estimate_tokens(path: pathlib.Path) -> int:
    try:
        if not path.is_file():
            return 0
        txt = path.read_text(encoding="utf-8", errors="replace")
        return max(1, len(txt) // 4) if txt.strip() else 0
    except OSError:
        return 0


def estimate_skill_preload_tokens(name: str, desc: str) -> int:
    return max(10, len(f"- **{name}**: {desc}") // 4 + 6)


def _plugin_candidate_dirs(gemini_dir: pathlib.Path, pname: str, meta: Dict[str, Any]) -> List[pathlib.Path]:
    inst = meta.get("installedFrom") if isinstance(meta.get("installedFrom"), dict) else {}
    cands = [pathlib.Path(rp).expanduser() for rp in (meta.get("path"), meta.get("installPath"), inst.get("path"), inst.get("installPath")) if isinstance(rp, str) and rp.strip()]
    for n in dict.fromkeys(x for x in (pname, str(inst.get("id") or pname).strip()) if x):
        for sub in ("config/plugins", "antigravity/plugins", "plugins", "extensions", "marketplace"):
            cands.append(gemini_dir / sub / n)
    return cands


def _compute_token_budget(rules_tokens: int, skills_tokens: int, mcp_tokens: int) -> Dict[str, Any]:
    other = skills_tokens + mcp_tokens
    total = rules_tokens + other
    tot_b = DEFAULT_RULES_TOKEN_BUDGET + DEFAULT_OTHER_TOKEN_BUDGET
    return {
        "rulesTokens": rules_tokens, "skillsTokens": skills_tokens, "mcpTokens": mcp_tokens,
        "otherTokens": other, "totalTokens": total, "rulesBudget": DEFAULT_RULES_TOKEN_BUDGET,
        "otherBudget": DEFAULT_OTHER_TOKEN_BUDGET, "totalBudget": tot_b,
        "rulesPct": round((rules_tokens / DEFAULT_RULES_TOKEN_BUDGET) * 100.0, 1),
        "otherPct": round((other / DEFAULT_OTHER_TOKEN_BUDGET) * 100.0, 1),
        "totalPct": round((total / tot_b) * 100.0, 1),
    }


def scan_global_baseline(home_dir: pathlib.Path, gemini_dir: pathlib.Path, global_agents_dir: pathlib.Path, code_root: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    cache_key = (str(home_dir), str(gemini_dir), str(global_agents_dir), str(code_root or ""))
    with _SCANNER_CACHE_LOCK:
        hit = _GLOBAL_BASELINE_CACHE.get(cache_key)
    if hit is not None and batch_stats_match(hit[0], home_dir=home_dir):
        return _clone_global_baseline(hit[1])

    from . import parse_cache as _pc

    pc_key = hashlib.sha256(json.dumps(cache_key, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]
    pc_hit = _pc.cache_get(home_dir, "cfg_global_v1", "3", pc_key, "v3")
    if isinstance(pc_hit, dict) and isinstance(pc_hit.get("result"), dict):
        w_sig = _deserialize_watched(pc_hit.get("watched"))
        if w_sig is not None and batch_stats_match(w_sig, home_dir=home_dir):
            res_pc = pc_hit["result"]
            with _SCANNER_CACHE_LOCK:
                if len(_GLOBAL_BASELINE_CACHE) >= _MAX_SCANNER_CACHE_ENTRIES:
                    _GLOBAL_BASELINE_CACHE.clear()
                _GLOBAL_BASELINE_CACHE[cache_key] = (w_sig, res_pc)
            return _clone_global_baseline(res_pc)

    watched = [str(gemini_dir / p) for p in ("GEMINI.md", "config/skills.json", "config/config.json", "config/mcp_config.json", "antigravity/mcp_config.json")] + [str(global_agents_dir / "skills")]
    items: List[GlobalItem] = []
    official_idx = load_official_plugins_index(gemini_dir)
    r_orig, r_lbl = resolve_rule_origin()

    gemini_md = gemini_dir / "GEMINI.md"
    try:
        has_gmd = gemini_md.is_file()
    except OSError:
        has_gmd = False
    if has_gmd:
        perm_lines, gmd_toks, gmd_excerpt, _ = _read_md_metrics(gemini_md, parse_desc=False, max_lines=16)
    else:
        perm_lines, gmd_toks, gmd_excerpt = 0, 0, "~/.gemini/GEMINI.md not found"
    items.append({
        "id": "global-gemini-rules", "kind": "rule", "title": "Global Rules (GEMINI.md)",
        "subtitle": f"Loaded every session · {perm_lines} lines" if has_gmd else "No global rules detected",
        "subtitleMeta": {"kind": "loaded_every_session" if has_gmd else "no_global_rules", "lines": perm_lines},
        "displayPath": display_path(gemini_md, home_dir), "fullPath": str(gemini_md),
        "scope": "Auto-loaded every session to enforce global engineering guardrails" if has_gmd else "Auto-loaded every session",
        "lines": perm_lines, "tokens": gmd_toks,
        "excerpt": gmd_excerpt,
        "fileUrl": to_file_url(gemini_md) if has_gmd else "", "origin": r_orig, "originLabel": r_lbl,
    })

    skills_json = gemini_dir / "config" / "skills.json"
    seen_sk_real, seen_sk_names = set(), set()

    def _add_skill(sk_name: str, sk_dir: pathlib.Path, plugin_name: str = "") -> None:
        try:
            sk_md = sk_dir.resolve() / "SKILL.md"
            if not sk_md.is_file():
                return
            rmd = os.path.realpath(str(sk_md))
        except OSError:
            return
        if rmd in seen_sk_real or sk_name in seen_sk_names:
            return
        seen_sk_real.add(rmd)
        seen_sk_names.add(sk_name)
        lc, sk_toks, sk_excerpt, sk_desc = _read_md_metrics(sk_md, parse_desc=True, max_lines=16)
        orig, olbl = resolve_skill_origin(sk_dir, gemini_dir, official_idx)
        if plugin_name and orig == "custom":
            orig, olbl = "official", "Official Plugin"
        rec: GlobalItem = {
            "id": f"global-skill-{slugify_id(sk_name)}", "kind": "skill", "title": f"Global Skill · {sk_name}",
            "subtitle": f"On-demand · {lc} lines", "subtitleMeta": {"kind": "on_demand", "lines": lc},
            "displayPath": display_path(sk_dir, home_dir), "fullPath": str(sk_md), "scope": sk_desc,
            "lines": lc, "tokens": sk_toks, "preloadTokens": estimate_skill_preload_tokens(sk_name, sk_desc),
            "excerpt": sk_excerpt,
            "fileUrl": to_file_url(sk_md), "origin": orig, "originLabel": olbl,
        }
        if plugin_name:
            rec["pluginName"] = plugin_name
        items.append(rec)

    for sk_slug, sk_dir, _ in iter_skills_from_manifest(skills_json, gemini_dir / "config", home_dir):
        _add_skill(sk_slug, sk_dir)
    try:
        if (fb_root := global_agents_dir / "skills").is_dir():
            for e in sorted(fb_root.iterdir(), key=lambda x: x.name):
                if not e.name.startswith("."):
                    _add_skill(e.name, e)
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

    config_json = gemini_dir / "config" / "config.json"
    plugins = (safe_load_json(config_json) or {}).get("plugins")
    mcp_sources: List[Tuple[pathlib.Path, str]] = [(gemini_dir / "config" / "mcp_config.json", ""), (gemini_dir / "antigravity" / "mcp_config.json", "")]
    if isinstance(plugins, dict):
        for pname in sorted(plugins):
            meta = plugins[pname]
            if not isinstance(meta, dict) or meta.get("enabled") is False:
                continue
            inst = meta.get("installedFrom") if isinstance(meta.get("installedFrom"), dict) else {}
            ver, mkt, cat_id = str(inst.get("version") or "").strip(), str(inst.get("marketplace") or "").strip(), str(inst.get("id") or pname).strip()
            p_orig, p_lbl = resolve_plugin_origin(pname, meta)
            items.append({
                "id": f"global-plugin-{slugify_id(pname)}", "kind": "plugin", "name": pname, "title": f"Plugin · {pname}",
                "subtitle": f"Enabled plugin · v{ver}" if ver else "Enabled plugin",
                "subtitleMeta": {"kind": "enabled_plugin", "version": ver},
                "displayPath": display_path(config_json, home_dir), "fullPath": str(config_json),
                "scope": f"Source: {mkt} ({cat_id})" if mkt else f"Built-in/Local plugin ({cat_id})",
                "lines": 0, "excerpt": json.dumps({pname: meta}, ensure_ascii=False, indent=2),
                "fileUrl": to_file_url(config_json), "origin": p_orig, "originLabel": p_lbl,
            })
            for pjson_p in (gemini_dir / "config" / "plugins" / pname / "plugin.json", gemini_dir / "antigravity" / "plugins" / pname / "plugin.json"):
                watched.append(str(pjson_p))
            for pdir in _plugin_candidate_dirs(gemini_dir, pname, meta):
                try:
                    if not pdir.is_dir():
                        continue
                except OSError:
                    continue
                watched.append(str(pdir))
                try:
                    if (ps := pdir / "skills").is_dir():
                        watched.append(str(ps))
                        for e in sorted(ps.iterdir(), key=lambda x: x.name):
                            if not e.name.startswith("."):
                                _add_skill(e.name, e, plugin_name=pname)
                except OSError as exc:
                    _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
                for mf in ("mcp_config.json", ".mcp.json", "plugin.json"):
                    mp = pdir / mf
                    watched.append(str(mp))
                    if mp.is_file():
                        mcp_sources.append((mp, pname))
                break

    seen_mcp: Set[str] = set()
    for mcp_path, p_owner in mcp_sources:
        servers = (safe_load_json(mcp_path) or {}).get("mcpServers")
        if not isinstance(servers, dict):
            continue
        for srv_name in sorted(servers):
            if srv_name in seen_mcp or not isinstance(srv_cfg := servers[srv_name], dict):
                continue
            seen_mcp.add(srv_name)
            cmd = str(srv_cfg.get("command") or srv_cfg.get("url") or "MCP Server")
            cmd_short = pathlib.Path(cmd).name if cmd.startswith("/") else cmd
            m_orig, m_lbl = resolve_mcp_origin(srv_name, srv_cfg, official_idx)
            mrec: GlobalItem = {
                "id": f"global-mcp-{slugify_id(srv_name)}", "kind": "mcp", "name": srv_name, "title": f"MCP · {srv_name}",
                "subtitle": f"Local tool server · {cmd_short}", "subtitleMeta": {"kind": "local_tool_server", "command": cmd_short},
                "displayPath": display_path(mcp_path, home_dir), "fullPath": str(mcp_path), "scope": f"Command: {cmd}",
                "lines": 0, "tokens": 176, "excerpt": json.dumps({srv_name: srv_cfg}, ensure_ascii=False, indent=2),
                "fileUrl": to_file_url(mcp_path), "origin": m_orig, "originLabel": m_lbl,
            }
            if p_owner:
                mrec["pluginName"] = p_owner
            items.append(mrec)

    tok_sum = lambda k: sum(int(it.get("tokens") or 0) for it in items if it.get("kind") == k)
    sk_pre_sum = sum(int(it.get("preloadTokens") or it.get("tokens") or 0) for it in items if it.get("kind") == "skill")
    result = {"permanentLines": perm_lines, "items": items, "tokenBudget": _compute_token_budget(tok_sum("rule"), sk_pre_sum, tok_sum("mcp"))}
    for it in items:
        if (fp := str(it.get("fullPath") or "")):
            watched.extend([fp, str(pathlib.Path(fp).parent)])
    if (sjd := safe_load_json(skills_json)) and isinstance(sjd.get("entries"), list):
        for entry in sjd["entries"]:
            raw_p = entry.get("path") if isinstance(entry, dict) else (entry if isinstance(entry, str) else None)
            if isinstance(raw_p, str) and raw_p.strip():
                ep = expand_home_path(raw_p, home_dir)
                watched.append(str(ep if ep.is_absolute() else (gemini_dir / "config" / ep)))
    sig = prune_redundant_missing_watched(batch_stat_sigs(list(dict.fromkeys(watched)), home_dir=home_dir))
    with _SCANNER_CACHE_LOCK:
        if len(_GLOBAL_BASELINE_CACHE) >= _MAX_SCANNER_CACHE_ENTRIES:
            _GLOBAL_BASELINE_CACHE.clear()
        _GLOBAL_BASELINE_CACHE[cache_key] = (sig, _clone_global_baseline(result))
    _pc.cache_put(home_dir, "cfg_global_v1", "3", pc_key, "v3", {"watched": [list(t) for t in sig], "result": result})
    return result


def _scan_workspace_mounts(wpath: pathlib.Path, rel_path: str, home_dir: pathlib.Path, gemini_dir: pathlib.Path, official_idx: Optional[Dict[str, Set[str]]] = None) -> List[MountItem]:
    mounts: List[MountItem] = []
    seen_rules, seen_sk_real, seen_sk_names = set(), set(), set()
    r_orig, r_lbl = resolve_rule_origin()

    def _add_rule(fp: pathlib.Path, short: str, disp: str, desc: str) -> None:
        try:
            if not fp.is_file() or (real := os.path.realpath(str(fp))) in seen_rules:
                return
            seen_rules.add(real)
        except OSError:
            return
        lc, toks, excerpt, _ = _read_md_metrics(fp, parse_desc=False, max_lines=16)
        mounts.append({
            "id": f"mount-rule-{slugify_id(rel_path + '-' + short)}", "shortName": short, "kind": "rule", "kindLabel": "Workspace Rule",
            "lines": lc, "tokens": toks, "displayPath": disp, "fullPath": str(fp),
            "description": desc, "excerpt": excerpt, "fileUrl": to_file_url(fp), "origin": r_orig, "originLabel": r_lbl,
        })

    for fn, desc in (("CLAUDE.md", "Workspace Claude instructions"), ("AGENTS.md", "Workspace engineering and collaboration rules auto-loaded on entry"), ("GEMINI.md", "Workspace Gemini instructions auto-loaded on entry")):
        _add_rule(wpath / fn, fn, f"{rel_path}/{fn}" if rel_path else fn, desc)
    try:
        rdir = wpath / ".agents" / "rules"
        if rdir.is_dir():
            with os.scandir(str(rdir)) as it:
                r_entries = sorted(it, key=lambda e: e.name)
            for re_ent in r_entries:
                if not re_ent.name.startswith(".") and re_ent.name.lower().endswith(".md"):
                    _add_rule(pathlib.Path(re_ent.path), re_ent.name, f"{rel_path}/.agents/rules/{re_ent.name}", "Scoped workspace rule under .agents/rules/")
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

    def _add_ws_skill(name: str, sk_dir: pathlib.Path, disp: str) -> None:
        try:
            sk_md = sk_dir.resolve() / "SKILL.md"
            if not sk_md.is_file() or (rmd := os.path.realpath(str(sk_md))) in seen_sk_real or name in seen_sk_names:
                return
            seen_sk_real.add(rmd)
            seen_sk_names.add(name)
        except OSError:
            return
        orig, olbl = resolve_skill_origin(sk_dir, gemini_dir, official_idx)
        lc, toks, excerpt, sk_desc = _read_md_metrics(sk_md, parse_desc=True, max_lines=16)
        mounts.append({
            "id": f"mount-skill-{slugify_id(rel_path + '-' + name)}", "shortName": name, "kind": "skill", "kindLabel": "Workspace Skill",
            "lines": lc, "tokens": toks, "preloadTokens": estimate_skill_preload_tokens(name, sk_desc),
            "displayPath": disp, "fullPath": str(sk_md),
            "description": sk_desc, "excerpt": excerpt, "fileUrl": to_file_url(sk_md), "origin": orig, "originLabel": olbl,
        })

    for slug, sdir, _ in iter_skills_from_manifest(wpath / ".agents" / "skills.json", wpath / ".agents", home_dir):
        _add_ws_skill(slug, sdir, f"{rel_path}/.agents/skills.json ({slug})")
    try:
        sdir = wpath / ".agents" / "skills"
        if sdir.is_dir():
            with os.scandir(str(sdir)) as it:
                s_entries = sorted(it, key=lambda e: e.name)
            for se in s_entries:
                if not se.name.startswith("."):
                    _add_ws_skill(se.name, pathlib.Path(se.path), f"{rel_path}/.agents/skills/{se.name}")
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    return mounts


def discover_projects(gemini_dir: pathlib.Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    pdir = gemini_dir / "config" / "projects"
    try:
        pfiles = sorted(pdir.glob("*.json"), key=lambda x: x.name) if pdir.is_dir() else []
    except OSError:
        return out
    for pf in pfiles:
        data = safe_load_json(pf)
        resources = (data.get("projectResources") or {}).get("resources") if isinstance(data, dict) and isinstance(data.get("projectResources"), dict) else None
        if not isinstance(resources, list):
            continue
        pname = str(data.get("name") or pf.stem).strip()  # type: ignore[union-attr]
        folders, labels = [], []
        for res in resources:
            if not isinstance(res, dict):
                continue
            uri = res.get("folderUri") or (res["gitFolder"].get("folderUri") if isinstance(res.get("gitFolder"), dict) else None)
            if isinstance(uri, str) and (p := uri_to_path(uri)) is not None and str(p) not in folders:
                folders.append(str(p))
                labels.append(p.name or str(p))
        if folders:
            out.append({"id": slugify_id(pname, fallback="project"), "name": pname, "folders": folders, "folderLabels": labels})
    return out


def _expand_scan_pattern(
    pattern: str,
    archived_dir_names: Iterable[str],
    *,
    visited_dirs: Optional[List[str]] = None,
) -> List[pathlib.Path]:
    parts = pathlib.Path(pattern).parts
    if not parts:
        return []
    current = [pathlib.Path(parts[0])]
    for seg in parts[1:]:
        nxt: List[pathlib.Path] = []
        is_glob = any(ch in seg for ch in ("*", "?", "["))
        for base in current:
            if is_glob:
                base_str = str(base)
                if visited_dirs is not None:
                    visited_dirs.append(base_str)
                try:
                    with os.scandir(base_str) as it:
                        entries = sorted(it, key=lambda e: e.name)
                except OSError:
                    continue
                for ch_ent in entries:
                    name = ch_ent.name
                    if name.startswith(".") or not fnmatch.fnmatch(name, seg):
                        continue
                    try:
                        if not ch_ent.is_dir(follow_symlinks=True):
                            continue
                    except OSError:
                        continue
                    ch_p = pathlib.Path(ch_ent.path)
                    if not _is_archived_path(ch_p, archived_dir_names):
                        nxt.append(ch_p)
            else:
                cand = base / seg
                if not _is_archived_path(cand, archived_dir_names):
                    try:
                        if cand.is_dir():
                            nxt.append(cand)
                    except OSError:
                        continue
        current = nxt
        if not current:
            break
    return current


def _discover_code_root_dirs(
    code_root: pathlib.Path,
    settings: Optional[LensSettings] = None,
    *,
    visited_dirs: Optional[List[str]] = None,
) -> List[pathlib.Path]:
    cfg = settings or load_settings(home_dir=code_root.parent, cli_overrides={"code_root": code_root})
    pats = list(dict.fromkeys((p.rstrip("/") if p != "/" else "/") for p in cfg.resolved_scan_dirs(code_root=code_root) if p))
    ordered = sorted(enumerate(pats), key=lambda it: (len(pathlib.Path(it[1]).parts), it[0]))
    cands, accepted = [], set()
    for _, pat in ordered:
        has_deeper = any(o != pat and o.startswith(pat + "/") for o in pats)
        for d in _expand_scan_pattern(pat, cfg.archived_dir_names, visited_dirs=visited_dirs):
            try:
                rd = os.path.realpath(str(d))
            except OSError:
                continue
            if rd in accepted or any(rd.startswith(a.rstrip(os.sep) + os.sep) for a in accepted) or (has_deeper and not _has_workspace_marker(d)):
                continue
            accepted.add(rd)
            cands.append(d)
    return cands


def scan_workspaces(home_dir: pathlib.Path, code_root: pathlib.Path, gemini_dir: pathlib.Path, settings: Optional[LensSettings] = None, extra_paths: Optional[Sequence[pathlib.Path]] = None) -> List[WorkspaceNode]:
    extra_key = tuple(str(pathlib.Path(ep).expanduser()) for ep in (extra_paths or ()) if ep is not None)
    fast_key = None
    if settings is None and load_settings is _ORIG_LOAD_SETTINGS:
        fast_key = (str(home_dir), str(code_root), str(gemini_dir), extra_key, os.environ.get("AGENT_LENS_CODE_ROOT", ""))
        with _SCANNER_CACHE_LOCK:
            fast_hit = _WORKSPACES_FAST_CACHE.get(fast_key)
        if fast_hit is not None and batch_stats_match(fast_hit[0], home_dir=home_dir):
            return _clone_workspaces(fast_hit[1])

    cfg = settings or load_settings(home_dir=home_dir, cli_overrides={"code_root": code_root})
    scan_dirs_key = tuple(cfg.resolved_scan_dirs(code_root=code_root))
    cache_key = (str(home_dir), str(code_root), str(gemini_dir), extra_key, scan_dirs_key, tuple(sorted(cfg.archived_dir_names)), tuple(cfg.domain_rules))
    with _SCANNER_CACHE_LOCK:
        ws_hit = _WORKSPACES_CACHE.get(cache_key)
    if ws_hit is not None and batch_stats_match(ws_hit[0], home_dir=home_dir):
        return _clone_workspaces(ws_hit[1])

    from . import parse_cache as _pc

    pc_key = hashlib.sha256(json.dumps(cache_key, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]
    pc_hit = _pc.cache_get(home_dir, "cfg_ws_v1", "3", pc_key, "v3")
    if isinstance(pc_hit, dict) and isinstance(pc_hit.get("workspaces"), list):
        w_sig = _deserialize_watched(pc_hit.get("watched"))
        if w_sig is not None and batch_stats_match(w_sig, home_dir=home_dir):
            ws_pc = pc_hit["workspaces"]
            with _SCANNER_CACHE_LOCK:
                if len(_WORKSPACES_CACHE) >= _MAX_SCANNER_CACHE_ENTRIES:
                    _WORKSPACES_CACHE.clear()
                _WORKSPACES_CACHE[cache_key] = (w_sig, ws_pc)
                if fast_key is not None:
                    settings_paths = (
                        str(home_dir / ".config"),
                        str(home_dir / ".config" / "agent-lens"),
                        str(home_dir / ".config" / "agent-lens" / "settings.json"),
                    )
                    fast_sig = prune_redundant_missing_watched(list(w_sig) + list(batch_stat_sigs(settings_paths, home_dir=home_dir)))
                    if len(_WORKSPACES_FAST_CACHE) >= _MAX_SCANNER_CACHE_ENTRIES:
                        _WORKSPACES_FAST_CACHE.clear()
                    _WORKSPACES_FAST_CACHE[fast_key] = (fast_sig, ws_pc)
            return _clone_workspaces(ws_pc)

    projects = discover_projects(gemini_dir)
    proj_by_real: Dict[str, Dict[str, Any]] = {}
    for proj in projects:
        for f_str in proj.get("folders") or []:
            try:
                proj_by_real[os.path.realpath(f_str)] = proj
            except OSError:
                proj_by_real[f_str] = proj

    visited_scan_dirs: List[str] = []
    candidates: List[Tuple[pathlib.Path, bool]] = [
        *((p, False) for p in _discover_code_root_dirs(code_root, settings=cfg, visited_dirs=visited_scan_dirs)),
        *((pathlib.Path(f), False) for proj in projects for f in (proj.get("folders") or [])),
        *((pathlib.Path(ep).expanduser(), True) for ep in (extra_paths or ()) if ep is not None),
    ]
    official_idx = load_official_plugins_index(gemini_dir)
    code_root_res = code_root.resolve()
    dedup_items: List[Tuple[pathlib.Path, str, str, str]] = []
    seen_real, used_ids = set(), set()
    for wpath, is_explicit in candidates:
        try:
            if not wpath.is_dir() or ((not is_explicit) and _is_archived_path(wpath, cfg.archived_dir_names)):
                continue
            real = os.path.realpath(str(wpath))
        except OSError:
            continue
        if real in seen_real:
            continue
        seen_real.add(real)
        try:
            rel_obj = pathlib.Path(real).relative_to(code_root_res)
            rel_path = rel_obj.as_posix() if rel_obj.parts else wpath.name
        except (OSError, ValueError):
            rel_path = display_path(wpath, home_dir)
        base_id = slugify_id(wpath.name, fallback="workspace")
        wid, sfx = base_id, 2
        while wid in used_ids:
            wid, sfx = f"{base_id}-{sfx}", sfx + 1
        used_ids.add(wid)
        dedup_items.append((wpath, real, rel_path, wid))

    def _build_ws_node(item: Tuple[pathlib.Path, str, str, str]) -> WorkspaceNode:
        wpath, real, rel_path, wid = item
        mounts = _scan_workspace_mounts(wpath, rel_path, home_dir, gemini_dir, official_idx)
        ws_node: WorkspaceNode = {
            "id": wid, "label": wpath.name, "relPath": rel_path, "fullPath": str(wpath),
            "domain": _infer_domain(wpath, code_root, domain_rules=cfg.domain_rules, home_dir=home_dir),
            "branch": _read_git_branch(wpath), "mountedCount": len(mounts), "sessionCount": 0, "runningSessionCount": 0,
            "summary": f"{len(mounts)} mounted" if mounts else "No dedicated rules or skills", "mounts": mounts,
            "tokenBudget": _compute_token_budget(sum(int(m.get("tokens") or 0) for m in mounts if m.get("kind") == "rule"), sum(int(m.get("preloadTokens") or m.get("tokens") or 0) for m in mounts if m.get("kind") == "skill"), 0),
        }
        if (pm := proj_by_real.get(real)) is not None:
            ws_node["projectName"], ws_node["projectFolders"] = str(pm.get("name") or ""), list(pm.get("folderLabels") or [])
        return ws_node

    workspaces = [_build_ws_node(it) for it in dedup_items]

    workspaces.sort(key=lambda ws: (1 if pathlib.Path(ws["fullPath"]).resolve() == code_root_res else 0, 0 if ws["mountedCount"] > 0 else 1, ws["label"].lower()))

    watched = [str(code_root), str(gemini_dir / "config" / "config.json"), str(gemini_dir / "config" / "projects"), *extra_key, *visited_scan_dirs]
    try:
        if (pdir := gemini_dir / "config" / "projects").is_dir():
            watched.extend(str(pf) for pf in sorted(pdir.glob("*.json"), key=lambda x: x.name))
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    for pat in scan_dirs_key:
        pre = []
        for part in pathlib.Path(pat).parts:
            if any(ch in part for ch in ("*", "?", "[")):
                break
            pre.append(part)
        if pre:
            watched.append(str(pathlib.Path(*pre)))
    for ws in workspaces:
        wp = pathlib.Path(ws["fullPath"])
        watched.extend([str(wp.parent), str(wp), *(str(wp / s) for s in ("AGENTS.md", "GEMINI.md", "CLAUDE.md", ".agents", ".agents/rules", ".agents/skills", ".agents/skills.json", ".git", ".git/HEAD"))])
        # If .git is a gitdir pointer (worktree), watch its resolved HEAD too
        git_e = wp / ".git"
        try:
            if git_e.is_file() and (gtxt := git_e.read_text(encoding="utf-8", errors="replace").strip()).startswith("gitdir:"):
                gd = pathlib.Path(gtxt.split(":", 1)[1].strip())
                watched.append(str((gd if gd.is_absolute() else (wp / gd).resolve()) / "HEAD"))
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
        for m in ws.get("mounts", []):
            if m.get("fullPath"):
                watched.append(str(m["fullPath"]))
                watched.append(str(pathlib.Path(str(m["fullPath"])).parent))

    watched.extend([
        str(home_dir / ".config"),
        str(home_dir / ".config" / "agent-lens"),
        str(home_dir / ".config" / "agent-lens" / "settings.json"),
    ])
    ws_sig = prune_redundant_missing_watched(batch_stat_sigs(list(dict.fromkeys(watched)), home_dir=home_dir))
    ws_cloned = _clone_workspaces(workspaces)
    with _SCANNER_CACHE_LOCK:
        if len(_WORKSPACES_CACHE) >= _MAX_SCANNER_CACHE_ENTRIES:
            _WORKSPACES_CACHE.clear()
        _WORKSPACES_CACHE[cache_key] = (ws_sig, ws_cloned)
        if fast_key is not None:
            if len(_WORKSPACES_FAST_CACHE) >= _MAX_SCANNER_CACHE_ENTRIES:
                _WORKSPACES_FAST_CACHE.clear()
            _WORKSPACES_FAST_CACHE[fast_key] = (ws_sig, ws_cloned)
    _pc.cache_put(home_dir, "cfg_ws_v1", "3", pc_key, "v3", {"watched": [list(t) for t in ws_sig], "workspaces": workspaces})
    return workspaces


def build_skill_lookup(global_items: Iterable[GlobalItem], workspaces: Iterable[WorkspaceNode]) -> Dict[str, Dict[str, Any]]:
    lookup: Dict[str, Dict[str, Any]] = {}
    def _reg(fp: str, entry: Dict[str, Any]) -> None:
        if fp:
            lookup[fp] = entry
            try:
                lookup[os.path.realpath(fp)] = entry
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    for gi in global_items:
        if gi.get("kind") != "skill":
            continue
        fp = gi.get("fullPath") or ""
        is_pl = bool(gi.get("pluginName")) or ("/plugins/" in fp.lower())
        name = gi["title"].replace("Global Skill · ", "").replace("Plugin Skill · ", "").replace("全局技能 · ", "").strip()
        _reg(fp, {"id": gi["id"], "name": name, "scope": "plugin" if is_pl else "global", "scopeLabel": "Plugin Skill" if is_pl else "Global Skill", "origin": gi.get("origin") or "custom", "originLabel": gi.get("originLabel") or "Custom", "path": fp, "excerpt": gi["excerpt"], "fileUrl": gi["fileUrl"]})
    for ws in workspaces:
        for m in ws.get("mounts", []):
            if m.get("kind") == "skill":
                _reg(m.get("fullPath") or "", {"id": m["id"], "name": m["shortName"], "scope": "workspace", "scopeLabel": "Workspace Skill", "origin": m.get("origin") or "custom", "originLabel": m.get("originLabel") or "Custom", "workspaceId": ws["id"], "path": m.get("fullPath") or "", "excerpt": m["excerpt"], "fileUrl": m["fileUrl"]})
    return lookup


def scan_local_config(home_dir: Optional[pathlib.Path] = None, code_root: Optional[pathlib.Path] = None, global_agents_dir: Optional[pathlib.Path] = None, gemini_dir: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    home = (home_dir or pathlib.Path.home()).expanduser()
    cfg = load_settings(home_dir=home, cli_overrides={"code_root": code_root} if code_root is not None else None)
    gagents, gdir = (global_agents_dir or (home / ".agents")).expanduser(), (gemini_dir or (home / ".gemini")).expanduser()
    return {
        "globalBaseline": scan_global_baseline(home_dir=home, gemini_dir=gdir, global_agents_dir=gagents, code_root=cfg.code_root),
        "workspaces": scan_workspaces(home_dir=home, code_root=cfg.code_root, gemini_dir=gdir, settings=cfg),
    }
