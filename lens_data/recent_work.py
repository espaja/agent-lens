"""Read-only projection of a local synthesis onto its native session turns.

The plan contains localized claims and pointers, never the underlying conversations.
New activity is not evidence for a claim until a new plan explicitly cites it.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta
from functools import lru_cache
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Optional

from .parse_cache import _cache_disabled as _pc_cache_disabled, cache_get, cache_put

APP_SUBDIRS = ("antigravity", "antigravity-cli", "antigravity-ide")
_LOG = logging.getLogger(__name__)
_ARCHIVE_HOOKS_LOADED = False
_DEFAULT_SOURCES: Any = None
_DEFAULT_READ_MESSAGES: Any = None
_CUR_EUID = os.geteuid() if hasattr(os, "geteuid") else -1
_LOAD_CACHE_LOCK = threading.Lock()
_LOAD_MEM_CACHE: dict[str, dict] = {}
_MAX_LOAD_MEM_CACHE = 8


def _archive_path_fast(home: Path) -> Path:
    raw_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    if not raw_data_home:
        raw_h = str(home).strip()
        home_str = os.path.expanduser(raw_h) if raw_h else os.path.expanduser("~")
        return Path(os.path.join(home_str, ".local", "share", "agent-lens")) / "conversations.db"
    _ensure_archive_hooks()
    return globals()["archive_path"](home)


_ARCHIVE_EXPORTS = (
    "_find_codex_state_db",
    "_subprocess_exc_types",
    "archive_path",
    "read_messages",
    "read_messages_batch",
    "read_native",
    "recent_sources",
    "sources",
)


def _ensure_archive_hooks() -> None:
    global _ARCHIVE_HOOKS_LOADED, _DEFAULT_SOURCES, _DEFAULT_READ_MESSAGES
    g = globals()
    if _ARCHIVE_HOOKS_LOADED and all(k in g for k in _ARCHIVE_EXPORTS):
        return
    from . import session_archive as _sa
    for name in _ARCHIVE_EXPORTS:
        if name not in g:
            g[name] = getattr(_sa, name)
    if _DEFAULT_SOURCES is None:
        _DEFAULT_SOURCES = _sa.sources
    if _DEFAULT_READ_MESSAGES is None:
        _DEFAULT_READ_MESSAGES = _sa.read_messages
    _ARCHIVE_HOOKS_LOADED = True


def _is_default_archive_hooks() -> bool:
    g = globals()
    if not _ARCHIVE_HOOKS_LOADED and "sources" not in g and "read_messages" not in g:
        return True
    _ensure_archive_hooks()
    return g.get("sources") is _DEFAULT_SOURCES and g.get("read_messages") is _DEFAULT_READ_MESSAGES


def _path_stat_tuple(path_str: str, *, is_dir: bool = False) -> tuple[int, int, int, int, int]:
    try:
        st = os.stat(path_str)
        if is_dir and _CUR_EUID > 0 and st.st_uid == _CUR_EUID:
            readable = 1 if (st.st_mode & 0o500) == 0o500 else 0
        else:
            readable = 1 if os.access(path_str, (os.R_OK | os.X_OK) if is_dir else os.R_OK) else 0
        return (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size), int(st.st_mode), readable)
    except FileNotFoundError:
        return (0, 0, 0, 0, 0)
    except OSError:
        return (-1, -1, -1, -1, 0)


def _pack_other_entries(other_entries: list[tuple[str, int, int, int]]) -> list[list]:
    """Group `(path, ino, mtime_ns, size)` by parent directory to cut watch-list JSON size in half."""
    groups: dict[str, list[list]] = {}
    _split = os.path.split
    for p, ino, mt, sz in other_entries:
        d, b = _split(p)
        grp = groups.get(d)
        if grp is None:
            grp = []
            groups[d] = grp
        grp.append([b, ino, mt, sz])
    return [[d, items] for d, items in groups.items()]


def _compile_watch_plans(
    dir_entries: list,
    file_entries: list,
    other_entries: list = (),
    other_groups: Optional[list] = None,
    *,
    home: Optional[Path] = None,
) -> Any:
    raw_off = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
    if raw_off and raw_off not in ("0", "false", "no"):
        return None
    try:
        from . import _native as _nat
        fn = getattr(_nat, "compile_stat_verify_plan", None)
        if not callable(fn):
            return None
        df_paths: list[str] = []
        df_ino: list[int] = []
        df_mt: list[int] = []
        df_sz: list[int] = []
        df_md: list[int] = []
        df_rd: list[int] = []
        for p_str, e_ino, e_mt, e_sz, e_md, e_rd in file_entries:
            df_paths.append(p_str)
            df_ino.append(e_ino)
            df_mt.append(e_mt)
            df_sz.append(e_sz)
            df_md.append(e_md)
            df_rd.append(e_rd)
        for p_str, e_ino, e_mt, e_sz, e_md, e_rd in dir_entries:
            df_paths.append(p_str)
            df_ino.append(e_ino)
            df_mt.append(e_mt)
            df_sz.append(e_sz)
            df_md.append(e_md)
            df_rd.append(e_rd)
        df_plan = (
            fn(
                df_paths,
                exp_ino=df_ino,
                exp_mtime_ns=df_mt,
                exp_size=df_sz,
                exp_mode=df_md,
                exp_rd=df_rd,
                allow_err_match=False,
                home_dir=home,
            )
            if df_paths
            else None
        )
        if df_paths and df_plan is None:
            return None
        o_paths: list[str] = []
        o_ino: list[int] = []
        o_mt: list[int] = []
        o_sz: list[int] = []
        if other_groups is not None:
            for d_str, items in other_groups:
                pref = d_str + "/" if d_str and not d_str.endswith("/") else d_str
                for name, e_ino, e_mt, e_sz in items:
                    o_paths.append(pref + name)
                    o_ino.append(e_ino)
                    o_mt.append(e_mt)
                    o_sz.append(e_sz)
        else:
            for p_str, e_ino, e_mt, e_sz in other_entries:
                o_paths.append(p_str)
                o_ino.append(e_ino)
                o_mt.append(e_mt)
                o_sz.append(e_sz)
        o_plan = (
            fn(
                o_paths,
                exp_ino=o_ino,
                exp_mtime_ns=o_mt,
                exp_size=o_sz,
                allow_err_match=False,
                home_dir=home,
            )
            if o_paths
            else None
        )
        if o_paths and o_plan is None:
            return None
        return (df_plan, o_plan)
    except Exception as exc:
        _LOG.debug("compile_stat_verify_plan in _verify_watch_paths fallback: %s", exc)
        return None


def _verify_watch_paths(
    dir_entries: list,
    file_entries: list,
    other_entries: list = (),
    *,
    home: Optional[Path] = None,
    other_groups: Optional[list] = None,
    _plan_cache: Optional[dict] = None,
) -> bool:
    """Verify every watched directory & file stat signature (including mode & readability on dirs/active files).

    Uses precompiled native multi-threaded `verify_stat_plan` when available, with direct
    zero-allocation `os.stat` + owner-mode bitmask fallback when native is disabled or unavailable.
    """
    raw_off = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
    if not (raw_off and raw_off not in ("0", "false", "no")):
        plans = _plan_cache.get("_stat_plans") if isinstance(_plan_cache, dict) else None
        if plans is None:
            total_hint = len(file_entries) + len(dir_entries) + len(other_entries) + (len(other_groups) * 4 if other_groups else 0)
            if total_hint >= 128 and (_plan_cache is not None or "lens_data._native" in sys.modules):
                plans = _compile_watch_plans(dir_entries, file_entries, other_entries, other_groups, home=home)
                if isinstance(_plan_cache, dict):
                    _plan_cache["_stat_plans"] = plans if plans is not None else False
        if isinstance(plans, tuple):
            try:
                from . import _native as _nat
                vfn = getattr(_nat, "verify_stat_plan", None)
                if callable(vfn):
                    df_plan, o_plan = plans
                    r0 = True if df_plan is None else vfn(df_plan, home_dir=home)
                    if r0 is False:
                        return False
                    if r0 is True:
                        r1 = True if o_plan is None else vfn(o_plan, home_dir=home)
                        if r1 is not None:
                            return bool(r1)
            except Exception as exc:
                _LOG.debug("verify_stat_plan in _verify_watch_paths fallback: %s", exc)

    _stat = os.stat
    _access = os.access
    _euid = _CUR_EUID
    for p_str, exp_ino, exp_mt, exp_sz, exp_md, exp_rd in file_entries:
        try:
            st = _stat(p_str)
        except FileNotFoundError:
            if exp_ino != 0 or exp_mt != 0 or exp_sz != 0 or exp_md != 0 or exp_rd != 0:
                return False
            continue
        except OSError:
            return False
        if st.st_ino != exp_ino or st.st_mtime_ns != exp_mt or st.st_size != exp_sz or st.st_mode != exp_md:
            return False
        rd = (1 if (st.st_mode & 0o400) == 0o400 else 0) if (_euid > 0 and st.st_uid == _euid) else (1 if _access(p_str, os.R_OK) else 0)
        if rd != exp_rd:
            return False
    for p_str, exp_ino, exp_mt, exp_sz, exp_md, exp_rd in dir_entries:
        try:
            st = _stat(p_str)
        except FileNotFoundError:
            if exp_ino != 0 or exp_mt != 0 or exp_sz != 0 or exp_md != 0 or exp_rd != 0:
                return False
            continue
        except OSError:
            return False
        if st.st_ino != exp_ino or st.st_mtime_ns != exp_mt or st.st_size != exp_sz or st.st_mode != exp_md:
            return False
        rd = (1 if (st.st_mode & 0o500) == 0o500 else 0) if (_euid > 0 and st.st_uid == _euid) else (1 if _access(p_str, os.R_OK | os.X_OK) else 0)
        if rd != exp_rd:
            return False
    if other_groups is not None:
        for d_str, items in other_groups:
            pref = d_str + "/" if d_str and not d_str.endswith("/") else d_str
            for name, exp_ino, exp_mt, exp_sz in items:
                try:
                    st = _stat(pref + name)
                except FileNotFoundError:
                    if exp_ino != 0 or exp_mt != 0 or exp_sz != 0:
                        return False
                    continue
                except OSError:
                    return False
                if st.st_ino != exp_ino or st.st_mtime_ns != exp_mt or st.st_size != exp_sz:
                    return False
    else:
        for p_str, exp_ino, exp_mt, exp_sz in other_entries:
            try:
                st = _stat(p_str)
            except FileNotFoundError:
                if exp_ino != 0 or exp_mt != 0 or exp_sz != 0:
                    return False
                continue
            except OSError:
                return False
            if st.st_ino != exp_ino or st.st_mtime_ns != exp_mt or st.st_size != exp_sz:
                return False
    return True


def _fixed_watch_paths(home: Path) -> tuple[list[str], list[str]]:
    _ensure_archive_hooks()
    file_paths: list[str] = []
    dir_paths: list[str] = []
    arch = _archive_path_fast(home)
    file_paths.append(str(arch))
    file_paths.append(str(arch) + "-wal")
    gemini_dir = home / ".gemini"
    for sub in APP_SUBDIRS:
        dbp = gemini_dir / sub / "conversation_summaries.db"
        file_paths.append(str(dbp))
        file_paths.append(str(dbp) + "-wal")
        dir_paths.append(str(gemini_dir / sub / "brain"))
    codex_db = _find_codex_state_db(home / ".codex") or (home / ".codex/state_5.sqlite")
    file_paths.append(str(codex_db))
    file_paths.append(str(codex_db) + "-wal")
    t3_db = home / ".t3/userdata/statev2.sqlite"
    file_paths.append(str(t3_db))
    file_paths.append(str(t3_db) + "-wal")
    for rel_dir in (
        ".codex",
        ".codex/sessions",
        ".codex/archived_sessions",
        ".claude/projects",
        ".pi/agent/sessions",
        ".codem/sessions",
        ".trae-cn/memory/projects",
        ".t3/userdata",
        "Library/Application Support",
    ):
        dir_paths.append(str(home / rel_dir))
    return dir_paths, file_paths


def _collect_watch_entries(
    home: Path, watch_meta: dict
) -> tuple[
    list[tuple[str, int, int, int, int, int]],
    list[tuple[str, int, int, int, int, int]],
    list[tuple[str, int, int, int]],
    bool,
]:
    dir_paths, file_paths = _fixed_watch_paths(home)
    if watch_meta.get("codex_db"):
        file_paths.append(watch_meta["codex_db"])
        file_paths.append(watch_meta["codex_db"] + "-wal")
    if watch_meta.get("t3_db"):
        file_paths.append(watch_meta["t3_db"])
        file_paths.append(watch_meta["t3_db"] + "-wal")
    dir_paths.extend(watch_meta.get("watched_dirs") or ())
    file_paths.extend(watch_meta.get("active_files") or ())

    uniq_dirs = list(dict.fromkeys(dir_paths))
    uniq_active_files = list(dict.fromkeys(file_paths))
    active_set = set(uniq_active_files)
    # Track EVERY discovered file & missing transcript without any file-count cutoff!
    uniq_other_files = [
        p for p in dict.fromkeys(watch_meta.get("all_file_paths") or ())
        if p not in active_set
    ]

    had_watch_err = False
    dir_entries: list[tuple[str, int, int, int, int, int]] = []
    for p in uniq_dirs:
        st_t = _path_stat_tuple(p, is_dir=True)
        if st_t[0] == -1 or (st_t[0] != 0 and st_t[4] == 0):
            had_watch_err = True
        dir_entries.append((p, *st_t))

    file_entries: list[tuple[str, int, int, int, int, int]] = []
    for p in uniq_active_files:
        st_t = _path_stat_tuple(p, is_dir=False)
        if st_t[0] == -1 or (st_t[0] != 0 and st_t[4] == 0):
            had_watch_err = True
        file_entries.append((p, *st_t))

    other_entries: list[tuple[str, int, int, int]] = []
    if uniq_other_files:
        pre_fstats = watch_meta.get("pre_file_stats") or {}
        missing_pre: list[str] = []
        for p in uniq_other_files:
            pre_t = pre_fstats.get(p)
            if pre_t is not None:
                other_entries.append((p, int(pre_t[0]), int(pre_t[1]), int(pre_t[2])))
            else:
                missing_pre.append(p)
        if missing_pre:
            raw_off = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
            used_native = False
            if len(missing_pre) >= 64 and not (raw_off and raw_off not in ("0", "false", "no")):
                try:
                    from . import _native as _nat
                    fn = getattr(_nat, "stat_verify_batch", None)
                    if callable(fn):
                        got_list = fn(missing_pre, follow_symlinks=True, realpath=False, home_dir=home)
                        if isinstance(got_list, list) and len(got_list) == len(missing_pre):
                            other_entries.extend(
                                (p, 0, 0, 0) if g is None else (p, int(g[1]), int(g[2]), int(g[3]))
                                for p, g in zip(missing_pre, got_list)
                            )
                            used_native = True
                except Exception as exc:
                    _LOG.debug("Native stat_verify_batch collect failed; falling back to Python stat: %s", exc)
            if not used_native:
                for p in missing_pre:
                    try:
                        st = os.stat(p)
                        other_entries.append((p, int(st.st_ino), int(st.st_mtime_ns), int(st.st_size)))
                    except FileNotFoundError:
                        other_entries.append((p, 0, 0, 0))
                    except OSError:
                        had_watch_err = True
                        other_entries.append((p, -1, -1, -1))
    return dir_entries, file_entries, other_entries, had_watch_err


def _can_cache_projection_result(result: dict) -> bool:
    """B4 / Guardrail 6: NEVER cache errors, malformed reads, layout failures, or non-ok citations."""
    if not isinstance(result, dict):
        return False
    if int(result.get("failed") or 0) > 0 or int(result.get("malformed") or 0) > 0:
        return False
    if result.get("layoutUnavailable"):
        return False
    for ev in (result.get("evidence") or {}).values():
        if not isinstance(ev, dict) or ev.get("status") != "ok":
            return False
    return True


def _clone_value(val):
    if not isinstance(val, (dict, list)):
        return val
    root = {} if isinstance(val, dict) else []
    stack: list[tuple[object, object]] = [(val, root)]
    while stack:
        src, dst = stack.pop()
        if isinstance(src, dict):
            for k, v in src.items():
                if isinstance(v, dict):
                    nv: object = {}
                    dst[k] = nv
                    stack.append((v, nv))
                elif isinstance(v, list):
                    nv = []
                    dst[k] = nv
                    stack.append((v, nv))
                else:
                    dst[k] = v
        else:
            for v in src:
                if isinstance(v, dict):
                    nv = {}
                    dst.append(nv)
                    stack.append((v, nv))
                elif isinstance(v, list):
                    nv = []
                    dst.append(nv)
                    stack.append((v, nv))
                else:
                    dst.append(v)
    return root


def _clone_projection_result(payload: dict, now: float, *, pinned: bool = True) -> dict:
    out = _clone_value(payload)
    out["asOf"] = now
    if not pinned:
        out["end"] = now
    return out


def plan_path(home: Path) -> Path:
    return _archive_path_fast(home).parent / "recent-work.json"


def _check(ok):
    if not ok:
        raise ValueError("Invalid recent-work plan")


def validate(plan):
    def copy(pair):
        _check(isinstance(pair, dict) and set(pair) == {"zh-CN", "en"})
        for phrase in pair.values():
            _check(isinstance(phrase, str) and 0 < len(phrase.strip()) <= 1600)
        return pair

    def stamp(n):
        _check(type(n) in (int, float) and 0 < n < 32503680000 and math.isfinite(n))
        return n

    def key(s):
        _check(isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9:._-]{1,120}", s))
        return s

    def some(values, limit):
        _check(isinstance(values, list) and 0 < len(values) <= limit)
        return values

    _check(isinstance(plan, dict) and set(plan) == {"version", "start", "end", "projects", "refs"})
    _check(type(plan["version"]) is int and plan["version"] == 1)
    start, end = stamp(plan["start"]), stamp(plan["end"])
    _check(0 < end - start <= 32 * 86400)
    refs = plan["refs"]
    _check(isinstance(refs, dict) and 0 < len(refs) <= 600)
    for token, ref in refs.items():
        key(token)
        _check(isinstance(ref, dict) and set(ref) <= {"sid", "turn", "timestamp", "fingerprint"})
        _check(isinstance(ref["sid"], str) and 0 < len(ref["sid"]) <= 300)
        _check(type(ref["turn"]) is int and 0 < ref["turn"] <= 2**31 - 1)
        _check(start <= stamp(ref["timestamp"]) <= end)
        if "fingerprint" in ref:
            _check(isinstance(ref["fingerprint"], str) and re.fullmatch("[0-9a-f]{64}", ref["fingerprint"]))
    used, seen, projects = set(), set(), []
    for group in some(plan["projects"], 60):
        _check(isinstance(group, dict) and set(group) == {"id", "title", "summary", "items"})
        gid = key(group["id"])
        _check(gid not in seen)
        seen.add(gid)
        items = []
        for item in some(group["items"], 50):
            _check(isinstance(item, dict) and set(item) == {"id", "title", "now", "boundary", "events"})
            mid = key(item["id"])
            _check(mid not in seen)
            seen.add(mid)
            events = []
            for event in some(item["events"], 80):
                _check(isinstance(event, dict) and set(event) == {"text", "refs"})
                tokens = some(event["refs"], 40)
                _check(all(key(t) in refs for t in tokens) and len(set(tokens)) == len(tokens))
                used.update(tokens)
                events.append(dict(text=copy(event["text"]), refs=sorted(tokens, key=lambda t: refs[t]["timestamp"]),
                                   at=max(refs[t]["timestamp"] for t in tokens)))
            items.append(dict(id=mid, title=copy(item["title"]), now=copy(item["now"]),
                              boundary=copy(item["boundary"]), events=sorted(events, key=lambda x: x["at"])))
        projects.append(dict(id=gid, title=copy(group["title"]), summary=copy(group["summary"]), items=items))
    _check(used == set(refs))
    return projects


_MATTER_FILTERS_LOADED = False
_DEFAULT_EXCLUDE: Any = None
_DEFAULT_PRIVATE_TOPIC: Any = None


_MATTER_EXPORTS = ("EXCLUDE", "SENSITIVE", "PRIVATE_TOPIC", "redact")


def _ensure_matter_filters() -> None:
    global _MATTER_FILTERS_LOADED, _DEFAULT_EXCLUDE, _DEFAULT_PRIVATE_TOPIC
    g = globals()
    if _MATTER_FILTERS_LOADED and all(k in g for k in _MATTER_EXPORTS):
        return
    from .matter_ledger.goal_replay import PRIVATE_TOPIC as _pt
    from .matter_ledger.replay import redact as _rd
    from .matter_ledger.replay_model import EXCLUDE as _ex, SENSITIVE as _sn
    if "EXCLUDE" not in g:
        g["EXCLUDE"] = _ex
    if "SENSITIVE" not in g:
        g["SENSITIVE"] = _sn
    if "PRIVATE_TOPIC" not in g:
        g["PRIVATE_TOPIC"] = _pt
    if "redact" not in g:
        g["redact"] = _rd
    if _DEFAULT_EXCLUDE is None:
        _DEFAULT_EXCLUDE = _ex
    if _DEFAULT_PRIVATE_TOPIC is None:
        _DEFAULT_PRIVATE_TOPIC = _pt
    _MATTER_FILTERS_LOADED = True


def __getattr__(name: str) -> Any:
    if name in _MATTER_EXPORTS:
        _ensure_matter_filters()
        return globals()[name]
    if name in _ARCHIVE_EXPORTS or name in ("_DEFAULT_SOURCES", "_DEFAULT_READ_MESSAGES"):
        _ensure_archive_hooks()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_EXCLUDE_LITERALS = (
    "考勤", "工资", "薪酬", "报销", "身份证", "银行卡", "简历", "候选人", "绩效",
    "填工时", "周报", "工时表", "个人信息", "招聘", "timesheet", "payroll", "resume review",
)
_PRIVATE_LITERALS = ("工时", "休假", "薪资", "打卡", "timesheet", "薪水", "周报", "绩效")
_ALT_LINEBREAK_RE = re.compile(r"[\r\v\f\x1c-\x1e\x85\u2028\u2029]")


@lru_cache(maxsize=2048)
def _excerpt_cached(text: str) -> str:
    # Display text only. Never render native markup, links or tool results as HTML.
    _ensure_matter_filters()
    clean = redact(text)
    first_sens = SENSITIVE.search(clean)
    has_sens = first_sens is not None
    if EXCLUDE is _DEFAULT_EXCLUDE and PRIVATE_TOPIC is _DEFAULT_PRIVATE_TOPIC:
        low_clean = clean.lower()
        has_excl = any(k in low_clean for k in _EXCLUDE_LITERALS)
        has_priv = any(k in low_clean for k in _PRIVATE_LITERALS)
    else:
        has_excl = bool(EXCLUDE.search(clean))
        has_priv = bool(PRIVATE_TOPIC.search(clean))
    if not has_sens and not has_excl and not has_priv:
        value = clean.strip() if not _ALT_LINEBREAK_RE.search(clean) else "\n".join(clean.splitlines()).strip()
    elif has_sens and not has_excl and not has_priv and not _ALT_LINEBREAK_RE.search(clean):
        kept: list[str] = []
        pos = 0
        clen = len(clean)
        m = first_sens
        while pos < clen:
            if m is None:
                kept.append(clean[pos:])
                break
            ls = clean.rfind("\n", pos, m.start())
            if ls >= pos:
                kept.append(clean[pos:ls])
            le = clean.find("\n", m.end())
            if le < 0:
                break
            pos = le + 1
            m = SENSITIVE.search(clean, pos) if pos < clen else None
        value = "\n".join(kept).strip()
    else:
        lines = [
            line for line in clean.splitlines()
            if (not has_sens or not SENSITIVE.search(line))
            and (not has_excl or not EXCLUDE.search(line))
            and (not has_priv or not PRIVATE_TOPIC.search(line))
        ]
        value = "\n".join(lines).strip()
    if len(value) > 4500:
        return value[:3000] + "\n[…]\n" + value[-1400:]
    return value


def _excerpt(text):
    if isinstance(text, str):
        return _excerpt_cached(text)
    return _excerpt_cached(str(text or ""))


def _turns_from_parsed(parsed_rows, start, end, *, scrub_user: bool = False):
    from .schema import scrub_sensitive_text
    _ensure_matter_filters()
    grouped = defaultdict(list)
    for index, ts, role, text in parsed_rows:
        if start <= ts <= end:
            grouped[index].append((ts, role, text))
    for index, parts in grouped.items():
        parts.sort(key=lambda row: row[0])
        user = next((s for _, role, s in parts if role == "user"), "")
        if scrub_user and user:
            user = scrub_sensitive_text(user)
        if EXCLUDE.search(user) or PRIVATE_TOPIC.search(user) or user.startswith(
                ("<codex_delegation>", "<turn_aborted>", "<environment_context>", "Automation:", "<heartbeat>")):
            continue
        reply = next((s for _, role, s in reversed(parts) if role == "assistant"), "")
        yield index, parts[-1][0], user, reply


def _turns(messages, start, end):
    from .schema import parse_iso_timestamp
    _ensure_matter_filters()
    grouped = defaultdict(list)
    for index, role, text, when in messages:
        ts = parse_iso_timestamp(when)
        if ts and start <= ts <= end and role in ("user", "assistant"):
            grouped[index].append((ts, role, text))
    for index, parts in grouped.items():
        parts.sort(key=lambda row: row[0])
        user = next((s for _, role, s in parts if role == "user"), "")
        if EXCLUDE.search(user) or PRIVATE_TOPIC.search(user) or user.startswith(
                ("<codex_delegation>", "<turn_aborted>", "<environment_context>", "Automation:", "<heartbeat>")):
            continue
        reply = next((s for _, role, s in reversed(parts) if role == "assistant"), "")
        yield index, parts[-1][0], user, reply


def _fingerprint(turn, ts, ask, reply):
    import hashlib
    body = json.dumps([turn, ts, ask, reply], ensure_ascii=False)
    return hashlib.sha256(body.encode()).hexdigest()


def _archived_turns(home, refs, start, end, *, _watch_out=None):
    """Link only to matching archived content, even if an archive reused a turn number."""
    import sqlite3
    _ensure_archive_hooks()
    path = _archive_path_fast(home)
    found = {}
    if refs and path.exists():
        try:
            with closing(read_native(path)) as db:
                for r in refs.values():
                    pair = (r["sid"], r["turn"])
                    rows = db.execute(
                        "SELECT turn,role,body,stamp FROM messages WHERE session=? AND turn=? ORDER BY pos",
                        pair,
                    )
                    for row in _turns(rows, start, end):
                        found[pair] = _fingerprint(*row)
        except (sqlite3.Error, OSError):
            if _watch_out is not None:
                _watch_out["had_discovery_error"] = True
            return {}
    return found


def _week_start(now):
    return (datetime.fromtimestamp(now) - timedelta(days=6)).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp()


def _visible_sources(
    home,
    earliest,
    wanted,
    inventory,
    read,
    diagnostics,
    *,
    _watch_out=None,
    _defer_assistant_scrub=False,
    _deferred_sids_out=None,
):
    _ensure_archive_hooks()
    seen = set()
    use_fast_sources = inventory is None and sources is _DEFAULT_SOURCES
    if use_fast_sources:
        src_list, watch_meta = recent_sources(home, earliest=earliest, wanted=set(wanted))
        if _watch_out is not None:
            prev_err = bool(_watch_out.get("had_discovery_error"))
            _watch_out.update(watch_meta)
            if prev_err:
                _watch_out["had_discovery_error"] = True
    else:
        src_list = list(sources(home)) if inventory is None else list(inventory)

    # Pre-filter eligible sources before optional batch read
    eligible = []
    for source in src_list:
        if source.system or source.id in seen:
            continue
        if not use_fast_sources and source.id not in wanted and not source.inline:
            try:
                if max(source.updated, source.path.stat().st_mtime) < earliest:
                    continue
            except OSError:
                diagnostics["failed"] += 1
                continue
        eligible.append(source)

    prefetched = {}
    deferred_indices: set[int] = set()
    if read is _DEFAULT_READ_MESSAGES and eligible:
        prefetched = read_messages_batch(
            eligible,
            cache_home=home,
            _defer_assistant_scrub=_defer_assistant_scrub,
            _deferred_indices_out=deferred_indices if _defer_assistant_scrub else None,
        )

    for idx, source in enumerate(eligible):
        if source.id in seen:
            continue
        try:
            if idx in prefetched:
                rows, auto, bad = prefetched[idx]
            else:
                rows, auto, bad = read(source)
        except (ValueError, OSError, UnicodeError, *_subprocess_exc_types()):
            diagnostics["failed"] += 1
            continue
        if bad > 0 and _watch_out is not None:
            _watch_out["had_discovery_error"] = True
        if not auto:
            seen.add(source.id)
            diagnostics["malformed"] += bad
            if idx in deferred_indices and _deferred_sids_out is not None:
                _deferred_sids_out.add(source.id)
            if _watch_out is not None and not source.inline:
                _watch_out.setdefault("active_files", []).append(str(source.path))
                for part in source.parts:
                    _watch_out.setdefault("active_files", []).append(str(part))
            yield source, rows


def prepare(home, *, now=None, inventory=None, read=None):
    _ensure_archive_hooks()
    if read is None:
        read = read_messages
    """Build a private, time-bounded source index for a subsequent offline synthesis."""
    now = time.time() if now is None else now
    start = _week_start(now)
    diagnostics = dict(failed=0, malformed=0)
    candidates = []
    for source, rows in _visible_sources(home, start, {}, inventory, read, diagnostics):
        for turn, ts, ask, reply in _turns(rows, start, now):
            question, answer = _excerpt(ask), _excerpt(reply)
            if question or answer:
                candidates.append(dict(
                    app=source.app, question=question, answer=answer,
                    ref=dict(sid=source.id, turn=turn, timestamp=ts,
                             fingerprint=_fingerprint(turn, ts, ask, reply)),
                ))
    candidates.sort(key=lambda c: (c["ref"]["timestamp"], c["ref"]["sid"], c["ref"]["turn"]))
    return dict(version=1, start=start, end=now, diagnostics=diagnostics,
                candidates={f"t{i}": row for i, row in enumerate(candidates, 1)})


def project(home, plan=None, *, now=None, inventory=None, read=None, pin=False, _watch_out=None):
    from .schema import parse_iso_timestamp, scrub_sensitive_text
    _ensure_archive_hooks()
    if read is None:
        read = read_messages
    """Join by session, turn, timestamp and content. Fail closed on a changed citation."""
    home = Path(home)
    now = time.time() if now is None else now
    rolling = _week_start(now)
    projects = validate(plan) if plan is not None else []
    start = plan["start"] if plan else rolling
    end = plan["end"] if plan else now
    _check(end <= now)
    refs = plan["refs"] if plan else {}
    wanted = defaultdict(dict)
    evidence = {}
    origins = {}
    for token, r in refs.items():
        origins.setdefault(r["sid"], len(origins) + 1)
        _check(r["turn"] not in wanted[r["sid"]])
        wanted[r["sid"]][r["turn"]] = token
        evidence[token] = dict(at=r["timestamp"], turn=r["turn"], origin=origins[r["sid"]], status="missing")
    archived = _archived_turns(home, refs, start, end, _watch_out=_watch_out)
    new = []
    diagnostics = dict(failed=0, malformed=0)
    # Keep later activity distinct. A Session may contribute to several matters.
    item_titles = {item["id"]: item["title"] for group in projects for item in group["items"]}
    by_session = defaultdict(set)
    for group in projects:
        for item in group["items"]:
            for event in item["events"]:
                for token in event["refs"]:
                    by_session[refs[token]["sid"]].add(item["id"])
    sessions, turns = set(), 0
    min_future_ts = None
    deferred_sids: set[str] = set()
    later_start = max(rolling, end) if plan else rolling
    same_window = (start == later_start and end == now)
    defer_scrub = _pc_cache_disabled()
    for source, rows in _visible_sources(
        home,
        min(start, rolling),
        wanted,
        inventory,
        read,
        diagnostics,
        _watch_out=_watch_out,
        _defer_assistant_scrub=defer_scrub,
        _deferred_sids_out=deferred_sids if defer_scrub else None,
    ):
        defer_asst = source.id in deferred_sids
        parsed_rows = []
        for index, role, text, when in rows:
            if role in ("user", "assistant"):
                ts_chk = parse_iso_timestamp(when)
                if ts_chk:
                    if _watch_out is not None and ts_chk > now:
                        if min_future_ts is None or ts_chk < min_future_ts:
                            min_future_ts = ts_chk
                    parsed_rows.append((index, ts_chk, role, text))
        main_turns = list(_turns_from_parsed(parsed_rows, start, end, scrub_user=defer_asst))
        for turn, ts, ask, reply in main_turns:
            if not (ask.strip() or reply.strip()):
                continue
            sessions.add(source.id)
            turns += 1
            token = wanted.get(source.id, {}).get(turn)
            if not token:
                continue
            if defer_asst and reply:
                reply = scrub_sensitive_text(reply)
            ref = refs[token]
            stamp = _fingerprint(turn, ts, ask, reply)
            if ts != ref["timestamp"] or stamp != ref.get("fingerprint", stamp if pin else None):
                evidence[token]["status"] = "changed"
                continue
            if pin:
                ref["fingerprint"] = stamp
            question, answer = _excerpt(ask), _excerpt(reply)
            evidence[token] = dict(at=ts, turn=turn, app=source.app, sid=source.id, origin=origins[source.id],
                                   archived=archived.get((source.id, turn)) == stamp, question=question,
                                   answer=answer, status="ok" if question or answer else "hidden")
        # Later messages can complete an old turn, including a reply to an earlier question.
        later = main_turns if same_window else list(_turns_from_parsed(parsed_rows, later_start, now, scrub_user=defer_asst))
        eligible = [v for v in later if (not plan or v[1] > end) and (v[2].strip() or v[3].strip())]
        if eligible:
            turn, ts, question, answer = max(eligible, key=lambda v: v[1])
            if defer_asst and answer:
                answer = scrub_sensitive_text(answer)
            title = _excerpt(source.title) or next(
                (_excerpt(v[2]) for v in eligible if v[2] and _excerpt(v[2])), "")
            response = _excerpt(answer)
            if title or response:
                new.append(dict(
                    at=ts, sid=source.id, turn=turn, app=source.app, title=title[:120],
                    turns=len(eligible), reply=response[:320] + ("…" if len(response) > 320 else ""),
                    previous=[item_titles[mid] for mid in sorted(by_session[source.id])],
                ))
    for group in projects:
        for item in group["items"]:
            keys = {t for e in item["events"] for t in e["refs"]}
            item["sessions"] = len({refs[t]["sid"] for t in keys})
            item["incomplete"] = any(evidence[t]["status"] != "ok" for t in keys)
    if _watch_out is not None:
        _watch_out["valid_until"] = min_future_ts
        _watch_out["rolling"] = rolling
    return dict(start=start, end=end, asOf=now, projects=projects, evidence=evidence,
                sessions=len(sessions), turns=turns, citedSessions=len(origins), **diagnostics,
                later=sorted(new, key=lambda x: x["at"], reverse=True))


def load(home):
    home = Path(home)
    path = plan_path(home)
    has_plan = path.exists()
    if has_plan:
        _check(path.is_file() and not path.is_symlink() and path.stat().st_size <= 3_000_000)
    elif path.is_symlink():
        _check(False)

    can_use_cache = _is_default_archive_hooks()
    now = time.time()
    rolling = _week_start(now)
    plan_stat = _path_stat_tuple(str(path), is_dir=False) if has_plan else (0, 0, 0, 0, 0)
    home_key = os.path.realpath(str(home))
    header_sig = (rolling, plan_stat, int(has_plan))

    if can_use_cache:
        with _LOAD_CACHE_LOCK:
            mem_entry = _LOAD_MEM_CACHE.get(home_key)
        if (
            mem_entry is not None
            and mem_entry["header_sig"] == header_sig
            and mem_entry["end"] <= now
            and (mem_entry["valid_until"] is None or now < mem_entry["valid_until"])
            and _verify_watch_paths(
                mem_entry["dir_entries"],
                mem_entry["file_entries"],
                mem_entry.get("other_entries") or (),
                home=home,
                other_groups=mem_entry.get("other_groups"),
                _plan_cache=mem_entry,
            )
        ):
            return _clone_projection_result(mem_entry["payload"], now, pinned=has_plan)

        disk_entry = cache_get(home, "recent_work_load_v1", "v1", home_key, header_sig)
        if isinstance(disk_entry, dict):
            try:
                end_v = float(disk_entry["end"])
                valid_until = disk_entry.get("valid_until")
                dir_entries = disk_entry["dir_entries"]
                file_entries = disk_entry["file_entries"]
                other_groups = disk_entry.get("other_groups")
                other_entries = () if other_groups is not None else (disk_entry.get("other_entries") or ())
                payload_d = disk_entry["payload"]
                if (
                    end_v <= now
                    and (valid_until is None or now < float(valid_until))
                    and isinstance(payload_d, dict)
                    and isinstance(dir_entries, list)
                    and isinstance(file_entries, list)
                    and _can_cache_projection_result(payload_d)
                ):
                    new_mem = {
                        "header_sig": header_sig,
                        "end": end_v,
                        "valid_until": float(valid_until) if valid_until is not None else None,
                        "dir_entries": dir_entries,
                        "file_entries": file_entries,
                        "other_entries": other_entries,
                        "other_groups": other_groups,
                        "payload": payload_d,
                    }
                    if _verify_watch_paths(
                        dir_entries,
                        file_entries,
                        other_entries,
                        home=home,
                        other_groups=other_groups,
                        _plan_cache=new_mem if "lens_data._native" in sys.modules else None,
                    ):
                        with _LOAD_CACHE_LOCK:
                            if len(_LOAD_MEM_CACHE) >= _MAX_LOAD_MEM_CACHE:
                                _LOAD_MEM_CACHE.clear()
                            _LOAD_MEM_CACHE[home_key] = new_mem
                        return _clone_projection_result(payload_d, now, pinned=has_plan)
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                _LOG.debug("Ignoring malformed recent_work_load_v1 cache entry: %s", exc)

    pre_fixed_dirs: dict[str, tuple[int, int, int, int, int]] = {}
    pre_fixed_files: dict[str, tuple[int, int, int, int, int]] = {}
    if can_use_cache:
        f_dirs, f_files = _fixed_watch_paths(home)
        for p in f_dirs:
            pre_fixed_dirs[p] = _path_stat_tuple(p, is_dir=True)
        for p in f_files:
            pre_fixed_files[p] = _path_stat_tuple(p, is_dir=False)

    watch_meta: dict = {}
    if not has_plan:
        result = project(home, now=now, _watch_out=watch_meta if can_use_cache else None)
    else:
        result = project(home, json.loads(path.read_text(encoding="utf-8")), now=now, _watch_out=watch_meta if can_use_cache else None)

    if can_use_cache and _can_cache_projection_result(result) and not watch_meta.get("had_discovery_error"):
        dir_entries, file_entries, other_entries, had_watch_err = _collect_watch_entries(home, watch_meta)
        stable_snapshot = not had_watch_err
        if stable_snapshot:
            cur_plan_stat = _path_stat_tuple(str(path), is_dir=False) if path.exists() else (0, 0, 0, 0, 0)
            if cur_plan_stat != plan_stat or path.is_symlink():
                stable_snapshot = False
        if stable_snapshot:
            post_dir_map = {e[0]: e[1:] for e in dir_entries}
            for p, exp in pre_fixed_dirs.items():
                if post_dir_map.get(p) != exp:
                    stable_snapshot = False
                    break
        if stable_snapshot:
            post_file_full_map = {e[0]: e[1:] for e in file_entries}
            for p, exp in pre_fixed_files.items():
                if post_file_full_map.get(p) != exp:
                    stable_snapshot = False
                    break
        if stable_snapshot:
            pre_fstats = watch_meta.get("pre_file_stats") or {}
            if pre_fstats:
                post_3_map = {e[0]: (e[1], e[2], e[3]) for e in file_entries}
                for e in other_entries:
                    post_3_map[e[0]] = (e[1], e[2], e[3])
                for p, exp3 in pre_fstats.items():
                    if post_3_map.get(p) != exp3:
                        stable_snapshot = False
                        break
        if stable_snapshot:
            end_v = float(result["end"])
            valid_until = watch_meta.get("valid_until")
            snap_payload = _clone_projection_result(result, now, pinned=has_plan)
            other_groups = _pack_other_entries(other_entries)
            with _LOAD_CACHE_LOCK:
                if len(_LOAD_MEM_CACHE) >= _MAX_LOAD_MEM_CACHE:
                    _LOAD_MEM_CACHE.clear()
                _LOAD_MEM_CACHE[home_key] = {
                    "header_sig": header_sig,
                    "end": end_v,
                    "valid_until": valid_until,
                    "dir_entries": dir_entries,
                    "file_entries": file_entries,
                    "other_entries": other_entries,
                    "other_groups": None,
                    "payload": snap_payload,
                }
            cache_put(
                home,
                "recent_work_load_v1",
                "v1",
                home_key,
                header_sig,
                {
                    "end": end_v,
                    "valid_until": valid_until,
                    "dir_entries": [list(e) for e in dir_entries],
                    "file_entries": [list(e) for e in file_entries],
                    "other_groups": other_groups,
                    "payload": snap_payload,
                },
            )
    return result


def _save(path, body):
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="wb") as tmp:
        tmp.write(body)
    Path(tmp.name).replace(path)


def render_html(data):
    """Only a data-free shell goes into the build or through the Node process."""
    import subprocess
    root = Path(__file__).resolve().parents[1]
    build = root / "scripts/export-recent.mjs"
    if build.is_file():
        template = subprocess.run(["node", str(build)], stdout=subprocess.PIPE, check=True).stdout
    else:
        template = (root / "web/dist/recent-work.template").read_bytes()
    marker = b"__BACKREAD_READING_JSON__"
    _check(template.count(marker) == 1)
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return template.replace(marker, payload.replace("<", r"\u003c").encode())


def main():
    import argparse
    parser = argparse.ArgumentParser(prog="backread recent", description="Read local highlights. No model or network call.")
    parser.add_argument("--prepare", type=Path, help="Write a private seven-day source index for offline synthesis")
    parser.add_argument("--plan", type=Path, help="Import a bilingual plan after checking all cited turns")
    parser.add_argument("--export", type=Path, help="Private offline HTML including cited excerpts")
    parser.add_argument("--replace", action="store_true", help="Replace an existing plan or HTML file")
    args = parser.parse_args()
    home = Path.home()
    path = plan_path(home)
    if args.prepare:
        if args.plan or args.export or args.replace:
            parser.error("Use --prepare on its own, with a new JSON file.")
        target = args.prepare
        if target.exists() or target.is_symlink() or target.suffix != ".json" or target.resolve() == path.resolve():
            parser.error("Choose a new .json file outside the installed plan.")
        packet = prepare(home)
        _save(target, json.dumps(packet, ensure_ascii=False).encode())
        print(len(packet["candidates"]), "candidate turns", packet["diagnostics"])
        return
    if args.export:
        _check(args.export.suffix.lower() == ".html" and not args.export.is_symlink())
        if args.export.exists() and not args.replace:
            parser.error("Export exists. Choose another path or pass --replace.")
    if args.plan:
        if path.exists() and not args.replace:
            parser.error("A plan is already present. Use --replace to change it.")
        _check(args.plan.stat().st_size <= 3_000_000)
        plan = json.loads(args.plan.read_text(encoding="utf-8"))
        data = project(home, plan, pin=True)
        _check(all(e["status"] == "ok" for e in data["evidence"].values()))
        body = json.dumps(plan, ensure_ascii=False).encode()
        _check(len(body) <= 3_000_000 and not path.is_symlink())
        if path.is_file():
            _save(path.with_suffix(".previous.json"), path.read_bytes())
        _save(path, body)
    elif args.export:
        from .reading_context import overview
        data = overview(home)
    else:
        data = load(home)
    if args.export:
        _save(args.export, render_html(data))
    print(len(data["projects"]), "groups,", data["sessions"], "sessions,", len(data["evidence"]), "citations")


if __name__ == "__main__":
    import sqlite3
    _ensure_archive_hooks()
    try:
        main()
    except (ValueError, TypeError, KeyError):
        raise SystemExit("Invalid or stale plan. Check the schema, time window and cited source turns.")
    except (OSError, sqlite3.Error, *_subprocess_exc_types()) as exc:
        raise SystemExit(f"Local read or export failed ({type(exc).__name__}). Check paths and the web build.")
