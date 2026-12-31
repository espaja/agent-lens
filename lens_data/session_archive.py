"""Local, incremental conversation archive. Native agent stores are always read-only."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import sys
import threading
from contextlib import closing, ExitStack
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, NamedTuple, Optional

from .parse_cache import cache_get, cache_put, file_stat_sig, is_path_under_home
from .schema import scrub_sensitive_text, parse_iso_timestamp

APP_SUBDIRS = ("antigravity", "antigravity-cli", "antigravity-ide")
_LOG = logging.getLogger(__name__)
_SOURCES_CACHE_LOCK = threading.Lock()
_CODEX_META_CACHE: dict[str, tuple[tuple, dict[str, tuple]]] = {}
_CODEX_ROW_CACHE: dict[tuple[str, str], tuple[tuple, Optional[tuple[str, bool, int, str, str]]]] = {}
_CODEX_TREE_INDEX_CACHE: dict[str, tuple[list[tuple[str, int, int, int, int]], dict[str, list[str]]]] = {}
_T3_THREADS_CACHE: dict[str, tuple[tuple, tuple[tuple[str, object, tuple], ...]]] = {}
_SESSION_STORE_CACHE: dict[str, Any] = {}
_DIR_SCAN_CACHE: dict[tuple[str, tuple[str, ...]], tuple[int, int, int, tuple[str, ...], tuple[Path, ...]]] = {}
_SOURCE_PATH_MEM_CACHE: dict[tuple[str, str], tuple[str, str, tuple]] = {}
_MAX_SOURCES_CACHE = 16
_MAX_CODEX_ROW_CACHE = 512
_MAX_DIR_SCAN_CACHE = 2048
_MAX_SOURCE_PATH_MEM_CACHE = 2048
_EXT_IS_NOISE_FN: Any = None
_CLASSIFY_SESSION_ROW_FN: Any = None


def _subprocess_exc_types() -> tuple:
    mod = sys.modules.get("subprocess")
    if mod is not None:
        exc = getattr(mod, "SubprocessError", None)
        if isinstance(exc, type) and issubclass(exc, BaseException):
            return (exc,)
    return ()


def _find_codex_state_db(codex_dir: Path) -> Optional[Path]:
    cand5 = codex_dir / "state_5.sqlite"
    try:
        if cand5.is_file():
            return cand5
        for cand in sorted(codex_dir.glob("state_*.sqlite"), reverse=True):
            if cand.is_file():
                return cand
        return None
    except OSError:
        return None


def _extract_pi_sid_from_filename(jf: Path) -> str:
    stem = jf.stem
    if "_" in stem:
        tail = stem.rsplit("_", 1)[1].strip()
        if tail:
            return tail
    return stem


def _is_noise_user_text(text: str) -> bool:
    global _EXT_IS_NOISE_FN
    fn = _EXT_IS_NOISE_FN
    if fn is None:
        from .external_sessions import _is_noise_user_text as fn
        _EXT_IS_NOISE_FN = fn
    return bool(fn(text))


def _classify_session_row(row: dict):
    global _CLASSIFY_SESSION_ROW_FN
    fn = _CLASSIFY_SESSION_ROW_FN
    if fn is None:
        from .session_store import classify_session_row as fn
        _CLASSIFY_SESSION_ROW_FN = fn
    return fn(row)


def _sa_cache_get_many(home: Path, namespace: str, version: str, items: list[tuple[str, object]]) -> dict:
    if not items:
        return {}
    try:
        from . import parse_cache as _pc
        fn = getattr(_pc, "cache_get_many", None)
        if callable(fn):
            return fn(namespace, items, home=home, version=version)
    except Exception as exc:
        _LOG.debug("session_archive cache_get_many fallback: %s", exc)
    out = {}
    for ck, sig in items:
        val = cache_get(home, namespace, version, ck, sig)
        if val is not None:
            out[ck] = val
    return out


def _sa_cache_put_many(home: Path, namespace: str, version: str, items: list[tuple[str, object, object]]) -> None:
    if not items:
        return
    try:
        from . import parse_cache as _pc
        fn = getattr(_pc, "cache_put_many", None)
        if callable(fn):
            fn(namespace, items, home=home, version=version)
            return
    except Exception as exc:
        _LOG.debug("session_archive cache_put_many fallback: %s", exc)
    for ck, sig, val in items:
        cache_put(home, namespace, version, ck, sig, val)


def _try_native_extract_messages_batch(home: Path, entries: list[dict]) -> Optional[dict]:
    if not entries:
        return {}
    raw_off = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
    if raw_off and raw_off not in ("0", "false", "no"):
        return None
    try:
        from . import _native as _nat
    except ImportError:
        return None
    fn = getattr(_nat, "extract_messages_batch", None)
    if not callable(fn):
        return None
    try:
        req = [
            {
                "id": str(e["key"]),
                "app": str(e["app"]),
                "path": str(e["path"]),
                "system": bool(e.get("system", False)),
                "start_offset": int(e.get("start_offset", 0)),
                "pending_final": bool(e.get("pending_final", False)),
            }
            for e in entries
        ]
        res_list = fn(req, home_dir=home)
        if not isinstance(res_list, list) or len(res_list) != len(entries):
            return None
        out: dict = {}
        for ent, rec in zip(entries, res_list):
            if isinstance(rec, dict) and not rec.get("fallback") and not rec.get("error"):
                out[str(ent["key"])] = rec
        return out
    except Exception as exc:
        _LOG.debug("native extract_messages_batch fallback: %s", exc)
        return None


def _try_native_scandir_stat_batch(
    home: Path,
    roots: list[str],
    *,
    suffixes: tuple[str, ...],
) -> Optional[dict]:
    if not roots:
        return {"files": [], "dirs": []}
    raw_off = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
    if raw_off and raw_off not in ("0", "false", "no"):
        return None
    try:
        from . import _native as _nat
    except ImportError:
        return None
    fn = getattr(_nat, "scandir_stat_batch", None)
    if not callable(fn):
        return None
    try:
        res = fn(roots, suffixes=suffixes, include_dirs=True, stat_files=True, follow_file_symlinks=True, home_dir=home)
        return res if isinstance(res, dict) else None
    except Exception as exc:
        _LOG.debug("native scandir_stat_batch fallback: %s", exc)
        return None

_CODEX_SKIP_HEAD_TOKENS = (
    b'"custom_tool_call_output"',
    b'"function_call_output"',
    b'"item_completed"',
    b'"reasoning"',
    b'"custom_tool_call"',
    b'"function_call"',
    b'"world_state"',
    b'"additional_tools"',
    b'"task_complete"',
    b'"agent_reasoning"',
)


class Source(NamedTuple):
    id: str
    app: str
    path: Path
    title: str = ""
    system: bool = False
    updated: int = 0
    inline: tuple = ()
    first_question: str = ""
    parts: tuple[Path, ...] = ()


def archive_path(home: Path) -> Path:
    raw_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    if not raw_data_home:
        raw_h = str(home).strip()
        home_str = os.path.expanduser(raw_h) if raw_h else os.path.expanduser("~")
        return Path(os.path.join(home_str, ".local", "share", "agent-lens")) / "conversations.db"
    from .matter_ledger.policy import resolve_xdg_paths
    return Path(resolve_xdg_paths(dict(os.environ, HOME=str(home))).data_dir) / "conversations.db"


def _prune_backups(path: Path, *, keep: int = 3) -> None:
    """Retain only the newest timestamped `.bak` snapshots for `path`."""
    candidates = sorted(
        (
            p
            for p in path.parent.glob(f"{path.stem}.[0-9]*-*.bak")
            if p.is_file() and not p.is_symlink()
        ),
        key=lambda p: p.name,
        reverse=True,
    )
    for stale in candidates[max(1, keep) :]:
        try:
            stale.unlink()
        except OSError:
            continue


def snapshot_backup(path: Path) -> Path:
    dest = path.with_suffix(f".{datetime.now():%Y%m%d-%H%M%S-%f}.bak")
    dest.touch(mode=0o600, exist_ok=False)
    with closing(read_native(path)) as src, closing(sqlite3.connect(dest)) as dst:
        src.backup(dst)
    _prune_backups(path)
    return dest


def read_native(path: Path):
    # Closed WAL databases can be read without creating sidecars in the source directory.
    abs_p = Path(os.path.abspath(str(path)))
    params = "?mode=ro" if Path(str(abs_p) + "-wal").exists() else "?mode=ro&immutable=1"
    return sqlite3.connect(abs_p.as_uri() + params, uri=True)


def _scandir_files(root: Path, suffixes: tuple[str, ...]) -> Iterator[Path]:
    """Fast recursive os.scandir() file walker with per-directory mtime validation."""
    root_str = str(root)
    if not os.path.isdir(root_str):
        return
    stack = [root_str]
    while stack:
        cur = stack.pop()
        try:
            dst = os.stat(cur)
            dsig = (int(dst.st_dev), int(dst.st_ino), int(dst.st_mtime_ns))
        except OSError:
            continue
        dkey = (cur, suffixes)
        with _SOURCES_CACHE_LOCK:
            cached = _DIR_SCAN_CACHE.get(dkey)
        if cached is not None and cached[:3] == dsig:
            stack.extend(cached[3])
            yield from cached[4]
            continue
        subdirs: list[str] = []
        matched: list[Path] = []
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            subdirs.append(entry.path)
                        elif entry.name.endswith(suffixes) and (
                            entry.is_file(follow_symlinks=False)
                            or (entry.is_symlink() and entry.is_file(follow_symlinks=True))
                        ):
                            matched.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
        subdirs_t = tuple(subdirs)
        matched_t = tuple(matched)
        with _SOURCES_CACHE_LOCK:
            if len(_DIR_SCAN_CACHE) >= _MAX_DIR_SCAN_CACHE:
                _DIR_SCAN_CACHE.clear()
            _DIR_SCAN_CACHE[dkey] = (dsig[0], dsig[1], dsig[2], subdirs_t, matched_t)
        stack.extend(subdirs_t)
        yield from matched_t


def _sqlite_sig(path: Path) -> Optional[tuple]:
    try:
        p_str = os.path.realpath(str(path))
        st = os.stat(p_str)
    except OSError:
        return None
    wal_str = p_str + "-wal"
    try:
        wst = os.stat(wal_str)
        wal_sig: Optional[tuple[int, int, int]] = (int(wst.st_ino), int(wst.st_mtime_ns), int(wst.st_size))
    except OSError:
        wal_sig = None
    return (p_str, int(st.st_ino), int(st.st_mtime_ns), int(st.st_size), wal_sig)


def _load_codex_meta_cached(db: Path) -> dict[str, tuple]:
    sig = _sqlite_sig(db)
    if sig is not None:
        with _SOURCES_CACHE_LOCK:
            hit = _CODEX_META_CACHE.get(sig[0])
            if hit is not None and hit[0] == sig:
                return hit[1]
    meta: dict[str, tuple] = {}
    with closing(read_native(db)) as con:
        columns = {r[1] for r in con.execute("pragma table_info(threads)")}
        if "id" in columns:
            fields = ",".join(
                k if k in columns else "NULL"
                for k in ("id", "name", "title", "source", "updated_at", "first_user_message")
            )
            for sid, name, title, origin, updated, first in con.execute(f"SELECT {fields} FROM threads"):
                meta[sid] = (
                    name or title or "",
                    "subagent" in str(origin) or origin == "exec",
                    int(updated or 0),
                    first,
                )
    if sig is not None:
        with _SOURCES_CACHE_LOCK:
            if len(_CODEX_META_CACHE) >= _MAX_SOURCES_CACHE:
                _CODEX_META_CACHE.pop(next(iter(_CODEX_META_CACHE)), None)
            _CODEX_META_CACHE[sig[0]] = (sig, meta)
    return meta


def _load_t3_threads_cached(t3: Path) -> tuple[tuple[str, object, tuple], ...]:
    sig = _sqlite_sig(t3)
    if sig is not None:
        with _SOURCES_CACHE_LOCK:
            hit = _T3_THREADS_CACHE.get(sig[0])
            if hit is not None and hit[0] == sig:
                return hit[1]
    extracted: list[tuple[str, object, tuple]] = []
    with closing(read_native(t3)) as con:
        if con.execute(
            "SELECT 1 FROM sqlite_master WHERE name='orchestration_v2_projection_threads'"
        ).fetchone():
            threads = list(
                con.execute(
                    "SELECT thread_id,title FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL"
                )
            )
            if threads:
                msgs_by_tid: dict[str, list[tuple]] = {}
                for tid, role, data, stamp in con.execute(
                    """
                    SELECT m.thread_id, m.role, m.payload_json, m.created_at
                    FROM orchestration_v2_projection_messages m
                    JOIN orchestration_v2_projection_threads t ON t.thread_id = m.thread_id
                    WHERE t.deleted_at IS NULL
                    ORDER BY m.created_at, m.rowid
                    """
                ):
                    msgs_by_tid.setdefault(tid, []).append((role, json.loads(data).get("text", ""), stamp))
                for tid, title in threads:
                    msgs = msgs_by_tid.get(tid)
                    if msgs:
                        extracted.append((tid, title, tuple(msgs)))
    result = tuple(extracted)
    if sig is not None:
        with _SOURCES_CACHE_LOCK:
            if len(_T3_THREADS_CACHE) >= _MAX_SOURCES_CACHE:
                _T3_THREADS_CACHE.pop(next(iter(_T3_THREADS_CACHE)), None)
            _T3_THREADS_CACHE[sig[0]] = (sig, result)
    return result


def _get_cached_session_store(home: Path) -> Any:
    key = str(home)
    with _SOURCES_CACHE_LOCK:
        store = _SESSION_STORE_CACHE.get(key)
        if store is None:
            from .session_store import SessionStore
            if len(_SESSION_STORE_CACHE) >= _MAX_SOURCES_CACHE:
                _SESSION_STORE_CACHE.pop(next(iter(_SESSION_STORE_CACHE)), None)
            store = SessionStore(home_dir=home)
            _SESSION_STORE_CACHE[key] = store
    return store


def sources(home: Path) -> Iterator[Source]:
    codex = home / ".codex"
    meta: dict[str, tuple] = {}
    db = _find_codex_state_db(codex)
    if db:
        meta = _load_codex_meta_cached(db)
    seen = set()
    for folder in ("sessions", "archived_sessions"):
        for path in _scandir_files(codex / folder, (".jsonl", ".jsonl.zst")):
            stem = path.name.split(".jsonl")[0]
            sid = (
                stem[-36:]
                if stem.startswith("rollout-") and len(stem) >= 44
                else stem.removeprefix("rollout-")
            )
            seen.add("codex:" + sid)
            info = meta.get(sid, ("", False, 0, ""))
            yield Source("codex:" + sid, "Codex", path, *info[:3], first_question=info[3] or "")
    for sid, (title, system, updated, first) in meta.items():
        if "codex:" + sid not in seen and first:
            yield Source("codex:" + sid, "Codex", db, title, system, updated, (("user", first, ""),))
    apps = home / "Library/Application Support"
    if apps.is_dir():
        for path in apps.glob("Claude*/local-agent-mode-sessions/*/*/*/.claude/projects/*/*.jsonl"):
            yield Source("claude:" + path.stem, "Claude", path)
    codem_dir = home / ".codem/sessions"
    if codem_dir.is_dir():
        for path in codem_dir.glob("*/*.jsonl"):
            yield Source("codem:" + path.stem, "CodeM", path)
    for path in _scandir_files(home / ".claude/projects", (".jsonl",)):
        seen.add("claude:" + path.stem)
        yield Source("claude:" + path.stem, "Claude", path, system="subagents" in path.parts)
    for path in _scandir_files(home / ".pi/agent/sessions", (".jsonl",)):
        yield Source("pi:" + _extract_pi_sid_from_filename(path), "Pi", path)
    # Trae CN exports dated summaries even when the original conversation is
    # unavailable. Keep dates together and distinguish these from quoted turns.
    summaries: dict[str, list[Path]] = {}
    trae_dir = home / ".trae-cn/memory/projects"
    if trae_dir.is_dir():
        for path in trae_dir.glob("*/*/session_memory_*.jsonl"):
            if path.is_file() and not path.is_symlink():
                summaries.setdefault(path.stem.removeprefix("session_memory_"), []).append(path)
    for sid, parts in summaries.items():
        parts.sort(key=lambda p: p.parent.name)
        yield Source("trae-summary:" + sid, "Trae CN", parts[0], parts=tuple(parts[1:]))
    t3 = home / ".t3/userdata/statev2.sqlite"
    if t3.is_file():
        for tid, title, msgs in _load_t3_threads_cached(t3):
            if tid.replace("import:claudeAgent:", "claude:").removeprefix("import:") in seen:
                continue
            yield Source("t3:" + tid, "T3 Code", t3, title, inline=msgs)
    store = _get_cached_session_store(home)
    _, _, roots, rows, _, _ = store._build_session_index([], include_system=True)
    human = {s["id"] for s in roots if s["sessionKind"] == "human"}
    transcripts = set()
    for app, brain in store._discover_brain_roots():
        try:
            with os.scandir(str(brain)) as it:
                for entry in it:
                    try:
                        if not entry.is_dir(follow_symlinks=True):
                            continue
                    except OSError:
                        continue
                    t_path_str = os.path.join(entry.path, ".system_generated", "logs", "transcript.jsonl")
                    if not os.path.isfile(t_path_str):
                        continue
                    path = Path(t_path_str)
                    sid = entry.name
                    transcripts.add(sid)
                    row = rows.get(sid, {})
                    yield Source(
                        sid,
                        "Antigravity CLI" if app.endswith("-cli") else "Antigravity",
                        path,
                        row.get("title") or "",
                        sid not in human,
                        int(row.get("mtime") or 0),
                    )
        except OSError:
            continue

    # An interrupted agent can leave a native conversation with a first
    # question but no exported transcript. Do not parse internal tool steps.
    for sid, row in rows.items():
        if sid in transcripts or not row.get("from_db"):
            continue
        app = row.get("source_app") or "antigravity"
        path = store.gemini_dir / app / "conversations" / (sid + ".db")
        if path.is_file():
            preview = (row.get("preview") or "").strip()
            if _is_noise_user_text(preview) or preview.startswith("<SYSTEM_MESSAGE>"):
                preview = ""
            yield Source(
                sid,
                "Antigravity CLI" if app.endswith("-cli") else "Antigravity",
                path,
                row.get("title") or "",
                sid not in human,
                int(row.get("mtime") or 0),
                (("user", preview, ""),),
            )


def _scandir_with_mtime(
    root: Path,
    suffixes: tuple[str, ...],
    watched_dirs: Optional[list[str]] = None,
    *,
    home: Optional[Path] = None,
    pre_file_stats: Optional[dict[str, tuple[int, int, int]]] = None,
    had_err_out: Optional[list[bool]] = None,
) -> list[tuple[str, str, float, int]]:
    """Fast recursive os.scandir() (or C11 scandir_stat_batch) collecting `(path_str, name, mtime_sec, mtime_ns)`."""
    root_str = str(root)
    if not os.path.lexists(root_str):
        return []
    if not os.path.isdir(root_str):
        return []
    if not os.access(root_str, os.R_OK | os.X_OK):
        if watched_dirs is not None:
            watched_dirs.append(root_str)
        if had_err_out is not None:
            had_err_out.append(True)
        return []
    nat = _try_native_scandir_stat_batch(home or Path.home(), [root_str], suffixes=suffixes)
    if nat is not None:
        if watched_dirs is not None:
            for d_rec in nat.get("dirs") or ():
                dp_s = str(d_rec[1])
                watched_dirs.append(dp_s)
                if had_err_out is not None and not os.access(dp_s, os.R_OK | os.X_OK):
                    had_err_out.append(True)
        out_n: list[tuple[str, str, float, int]] = []
        for f_rec in nat.get("files") or ():
            p_s = str(f_rec[1])
            ino = int(f_rec[3])
            mt_ns = int(f_rec[4])
            sz = int(f_rec[5])
            if pre_file_stats is not None:
                pre_file_stats[p_s] = (ino, mt_ns, sz)
            out_n.append((p_s, os.path.basename(p_s), mt_ns / 1_000_000_000.0, mt_ns))
        return out_n
    out: list[tuple[str, str, float, int]] = []
    stack = [root_str]
    while stack:
        cur = stack.pop()
        if watched_dirs is not None:
            watched_dirs.append(cur)
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not os.access(entry.path, os.R_OK | os.X_OK):
                                if watched_dirs is not None:
                                    watched_dirs.append(entry.path)
                                if had_err_out is not None:
                                    had_err_out.append(True)
                                continue
                            stack.append(entry.path)
                        elif entry.name.endswith(suffixes) and (
                            entry.is_file(follow_symlinks=False)
                            or (entry.is_symlink() and entry.is_file(follow_symlinks=True))
                        ):
                            st = entry.stat(follow_symlinks=True)
                            if pre_file_stats is not None:
                                pre_file_stats[entry.path] = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
                            out.append((entry.path, entry.name, float(st.st_mtime), int(st.st_mtime_ns)))
                    except OSError:
                        if had_err_out is not None:
                            had_err_out.append(True)
                        continue
        except OSError:
            if had_err_out is not None:
                had_err_out.append(True)
            continue
    return out


def _load_codex_meta_for_ids(db: Path, raw_ids: list[str], meta: dict[str, tuple]) -> bool:
    """Batch-fetch Codex metadata for specific thread IDs missing from the time-windowed query."""
    missing = [sid for sid in dict.fromkeys(raw_ids) if sid and sid not in meta]
    if not missing:
        return True
    try:
        with closing(read_native(db)) as con:
            columns = {r[1] for r in con.execute("pragma table_info(threads)")}
            if "id" not in columns:
                return True
            fields = ",".join(
                k if k in columns else "NULL"
                for k in ("id", "name", "title", "source", "updated_at", "first_user_message")
            )
            for chunk_i in range(0, len(missing), 200):
                chunk = missing[chunk_i : chunk_i + 200]
                ph = ",".join("?" for _ in chunk)
                for sid, name, title, origin, updated, first in con.execute(
                    f"SELECT {fields} FROM threads WHERE id IN ({ph})",
                    chunk,
                ):
                    meta[sid] = (
                        name or title or "",
                        "subagent" in str(origin) or origin == "exec",
                        int(updated or 0),
                        first,
                    )
        return True
    except (sqlite3.Error, OSError):
        return False


def _load_codex_meta_window(
    db: Path,
    earliest: float,
    wanted_raw_ids: set[str],
) -> dict[str, tuple]:
    """Query only Codex threads updated near/after `earliest` or explicitly in `wanted_raw_ids`."""
    sig = _sqlite_sig(db)
    if sig is not None:
        with _SOURCES_CACHE_LOCK:
            hit = _CODEX_META_CACHE.get(sig[0])
            if hit is not None and hit[0] == sig:
                return hit[1]
    meta: dict[str, tuple] = {}
    with closing(read_native(db)) as con:
        columns = {r[1] for r in con.execute("pragma table_info(threads)")}
        if "id" not in columns:
            return meta
        fields = ",".join(
            k if k in columns else "NULL"
            for k in ("id", "name", "title", "source", "updated_at", "first_user_message")
        )
        # updated_at may be unix seconds or milliseconds; filter safely with 1-day margin
        sec_cut = max(0, int(earliest) - 86400)
        if "updated_at" in columns:
            q_rows = con.execute(
                f"SELECT {fields} FROM threads WHERE updated_at >= ?",
                (sec_cut,),
            ).fetchall()
        else:
            q_rows = con.execute(f"SELECT {fields} FROM threads").fetchall()
        for sid, name, title, origin, updated, first in q_rows:
            meta[sid] = (
                name or title or "",
                "subagent" in str(origin) or origin == "exec",
                int(updated or 0),
                first,
            )
        missing_wanted = [wid for wid in wanted_raw_ids if wid and wid not in meta]
        if missing_wanted:
            for chunk_i in range(0, len(missing_wanted), 200):
                chunk = missing_wanted[chunk_i : chunk_i + 200]
                ph = ",".join("?" for _ in chunk)
                for sid, name, title, origin, updated, first in con.execute(
                    f"SELECT {fields} FROM threads WHERE id IN ({ph})",
                    chunk,
                ):
                    meta[sid] = (
                        name or title or "",
                        "subagent" in str(origin) or origin == "exec",
                        int(updated or 0),
                        first,
                    )
    return meta


def _load_t3_threads_window(t3: Path, earliest: float, wanted_t3_ids: set[str]) -> tuple[tuple[str, object, tuple], ...]:
    sig = _sqlite_sig(t3)
    if sig is not None:
        with _SOURCES_CACHE_LOCK:
            hit = _T3_THREADS_CACHE.get(sig[0])
            if hit is not None and hit[0] == sig:
                return hit[1]
    with closing(read_native(t3)) as con:
        if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE name='orchestration_v2_projection_threads'"
        ).fetchone():
            return ()
        if not wanted_t3_ids:
            max_row = con.execute("SELECT max(created_at) FROM orchestration_v2_projection_messages").fetchone()
            max_created = str(max_row[0] or "") if max_row else ""
            if max_created:
                max_ts = parse_iso_timestamp(max_created)
                if max_ts is not None and max_ts < earliest:
                    return ()
    return _load_t3_threads_cached(t3)


def recent_sources(
    home: Path,
    *,
    earliest: float,
    wanted: set[str],
) -> tuple[list[Source], dict]:
    """Window-pruned equivalent of `sources(home)` for `recent_work`, plus exact watch metadata."""
    watched_dirs: list[str] = []
    all_file_paths: list[str] = []
    pre_file_stats: dict[str, tuple[int, int, int]] = {}
    had_err_flags: list[bool] = []
    out: list[Source] = []

    codex = home / ".codex"
    wanted_codex = {w[6:] for w in wanted if w.startswith("codex:")}
    db = _find_codex_state_db(codex)
    meta: dict[str, tuple] = {}
    if db is not None:
        try:
            meta = _load_codex_meta_window(db, earliest, wanted_codex)
        except (sqlite3.Error, OSError):
            had_err_flags.append(True)
            meta = {}
    seen: set[str] = set()

    # Batch-scan Codex (sessions + archived_sessions), Claude, and Pi roots in ONE native scandir_stat_batch call!
    codex_sess_root = codex / "sessions"
    codex_arch_root = codex / "archived_sessions"
    claude_root = home / ".claude/projects"
    pi_root = home / ".pi/agent/sessions"
    scan_specs: list[tuple[str, Path, tuple[str, ...]]] = []
    for tag, r_path, sfxs in (
        ("codex_sess", codex_sess_root, (".jsonl", ".jsonl.zst")),
        ("codex_arch", codex_arch_root, (".jsonl", ".jsonl.zst")),
        ("claude", claude_root, (".jsonl",)),
        ("pi", pi_root, (".jsonl",)),
    ):
        r_str = str(r_path)
        if os.path.isdir(r_str):
            if not os.access(r_str, os.R_OK | os.X_OK):
                watched_dirs.append(r_str)
                had_err_flags.append(True)
            else:
                scan_specs.append((tag, r_path, sfxs))

    scanned_by_tag: dict[str, list[tuple[str, str, float, int]]] = {t: [] for t, _, _ in scan_specs}
    if scan_specs:
        nat_multi = _try_native_scandir_stat_batch(home, [str(r) for _, r, _ in scan_specs], suffixes=(".jsonl", ".jsonl.zst"))
        if nat_multi is not None:
            for d_ent in nat_multi.get("dirs") or ():
                if isinstance(d_ent, (list, tuple)) and len(d_ent) >= 2:
                    dp_s = str(d_ent[1])
                    watched_dirs.append(dp_s)
                    if not os.access(dp_s, os.R_OK | os.X_OK):
                        had_err_flags.append(True)
            for f_ent in nat_multi.get("files") or ():
                if not isinstance(f_ent, (list, tuple)) or len(f_ent) < 6:
                    continue
                r_idx = int(f_ent[0])
                if not (0 <= r_idx < len(scan_specs)):
                    continue
                tag_i, _, sfxs_i = scan_specs[r_idx]
                p_str = str(f_ent[1])
                fname = p_str.rsplit("/", 1)[-1]
                if not fname.endswith(sfxs_i):
                    continue
                ino = int(f_ent[3])
                mt_ns = int(f_ent[4])
                sz = int(f_ent[5])
                pre_file_stats[p_str] = (ino, mt_ns, sz)
                scanned_by_tag[tag_i].append((p_str, fname, mt_ns * 1e-9, mt_ns))
        else:
            for tag_i, r_path, sfxs_i in scan_specs:
                scanned_by_tag[tag_i] = _scandir_with_mtime(
                    r_path,
                    sfxs_i,
                    watched_dirs,
                    home=home,
                    pre_file_stats=pre_file_stats,
                    had_err_out=had_err_flags,
                )

    codex_candidates: list[tuple[str, str, str, float]] = []
    missing_meta_sids: list[str] = []
    for tag_cx in ("codex_sess", "codex_arch"):
        for p_str, fname, mt_sec, _mt_ns in scanned_by_tag.get(tag_cx, ()):
            all_file_paths.append(p_str)
            stem = fname.split(".jsonl")[0]
            sid = (
                stem[-36:]
                if stem.startswith("rollout-") and len(stem) >= 44
                else stem.removeprefix("rollout-")
            )
            full_sid = "codex:" + sid
            seen.add(full_sid)
            info = meta.get(sid)
            if info is not None:
                if info[1]:
                    continue
                updated = info[2]
                if full_sid in wanted or max(updated, mt_sec) >= earliest:
                    codex_candidates.append((p_str, sid, full_sid, mt_sec))
            else:
                if full_sid in wanted or mt_sec >= earliest:
                    missing_meta_sids.append(sid)
                    codex_candidates.append((p_str, sid, full_sid, mt_sec))

    # Resolve Codex DB classification for any in-window rollout whose DB updated_at predates the window
    if missing_meta_sids and db is not None:
        if not _load_codex_meta_for_ids(db, missing_meta_sids, meta):
            had_err_flags.append(True)

    for p_str, sid, full_sid, mt_sec in codex_candidates:
        info = meta.get(sid)
        if info is not None:
            if info[1]:
                continue
            out.append(Source(full_sid, "Codex", Path(p_str), info[0], False, info[2], first_question=info[3] or ""))
        else:
            out.append(Source(full_sid, "Codex", Path(p_str), "", False, 0, first_question=""))

    for sid, (title, system, updated, first) in meta.items():
        full_sid = "codex:" + sid
        if full_sid not in seen and not system and first and full_sid in wanted and db is not None:
            out.append(Source(full_sid, "Codex", db, title, False, updated, (("user", first, ""),)))

    apps = home / "Library/Application Support"
    if apps.is_dir():
        watched_dirs.append(str(apps))
        try:
            with os.scandir(str(apps)) as apps_it:
                for c_ent in apps_it:
                    if not c_ent.name.startswith("Claude"):
                        continue
                    try:
                        if not c_ent.is_dir(follow_symlinks=True):
                            continue
                    except OSError:
                        had_err_flags.append(True)
                        continue
                    watched_dirs.append(c_ent.path)
                    lams = os.path.join(c_ent.path, "local-agent-mode-sessions")
                    if not os.path.isdir(lams):
                        continue
                    watched_dirs.append(lams)
                    # Watch intermediate dirs + `.claude/projects/*` so adding the first or sibling session invalidates
                    for d_glob in (
                        "Claude*/local-agent-mode-sessions/*",
                        "Claude*/local-agent-mode-sessions/*/*",
                        "Claude*/local-agent-mode-sessions/*/*/*",
                        "Claude*/local-agent-mode-sessions/*/*/*/.claude",
                        "Claude*/local-agent-mode-sessions/*/*/*/.claude/projects",
                        "Claude*/local-agent-mode-sessions/*/*/*/.claude/projects/*",
                    ):
                        for d_cand in apps.glob(d_glob):
                            if d_cand.is_dir():
                                watched_dirs.append(str(d_cand))
        except OSError:
            had_err_flags.append(True)
        for path in apps.glob("Claude*/local-agent-mode-sessions/*/*/*/.claude/projects/*/*.jsonl"):
            p_str = str(path)
            all_file_paths.append(p_str)
            watched_dirs.append(str(path.parent))
            full_sid = "claude:" + path.stem
            try:
                st = path.stat()
                pre_file_stats[p_str] = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
                mt = float(st.st_mtime)
            except OSError:
                had_err_flags.append(True)
                continue
            if full_sid in wanted or mt >= earliest:
                out.append(Source(full_sid, "Claude", path))

    codem_dir = home / ".codem/sessions"
    if codem_dir.is_dir():
        watched_dirs.append(str(codem_dir))
        try:
            with os.scandir(str(codem_dir)) as it:
                for sub in it:
                    if not sub.is_dir(follow_symlinks=True):
                        continue
                    watched_dirs.append(sub.path)
                    try:
                        with os.scandir(sub.path) as sub_it:
                            for f_ent in sub_it:
                                if not f_ent.name.endswith(".jsonl"):
                                    continue
                                all_file_paths.append(f_ent.path)
                                full_sid = "codem:" + f_ent.name[:-6]
                                try:
                                    st = f_ent.stat()
                                    pre_file_stats[f_ent.path] = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
                                    mt = float(st.st_mtime)
                                except OSError:
                                    had_err_flags.append(True)
                                    continue
                                if full_sid in wanted or mt >= earliest:
                                    out.append(Source(full_sid, "CodeM", Path(f_ent.path)))
                    except OSError:
                        had_err_flags.append(True)
                        continue
        except OSError:
            had_err_flags.append(True)

    for p_str, fname, mt_sec, _mt_ns in scanned_by_tag.get("claude", ()):
        all_file_paths.append(p_str)
        stem = fname[:-6]
        full_sid = "claude:" + stem
        seen.add(full_sid)
        if "/subagents/" in p_str or "\\subagents\\" in p_str:
            continue
        if full_sid in wanted or mt_sec >= earliest:
            out.append(Source(full_sid, "Claude", Path(p_str), system=False))

    for p_str, _fname, mt_sec, _mt_ns in scanned_by_tag.get("pi", ()):
        all_file_paths.append(p_str)
        p_obj = Path(p_str)
        full_sid = "pi:" + _extract_pi_sid_from_filename(p_obj)
        if full_sid in wanted or mt_sec >= earliest:
            out.append(Source(full_sid, "Pi", p_obj))

    summaries: dict[str, list[Path]] = {}
    trae_dir = home / ".trae-cn/memory/projects"
    if trae_dir.is_dir():
        watched_dirs.append(str(trae_dir))
        if not os.access(str(trae_dir), os.R_OK | os.X_OK):
            had_err_flags.append(True)
        else:
            for path in trae_dir.glob("*/*/session_memory_*.jsonl"):
                if path.is_file() and not path.is_symlink():
                    watched_dirs.append(str(path.parent))
                    all_file_paths.append(str(path))
                    summaries.setdefault(path.stem.removeprefix("session_memory_"), []).append(path)
    for sid, parts in summaries.items():
        parts.sort(key=lambda p: p.parent.name)
        full_sid = "trae-summary:" + sid
        try:
            st = parts[0].stat()
            pre_file_stats[str(parts[0])] = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
            mt = float(st.st_mtime)
        except OSError:
            had_err_flags.append(True)
            continue
        if full_sid in wanted or mt >= earliest:
            out.append(Source(full_sid, "Trae CN", parts[0], parts=tuple(parts[1:])))

    t3 = home / ".t3/userdata/statev2.sqlite"
    wanted_t3 = {w[3:] for w in wanted if w.startswith("t3:")}
    if t3.is_file():
        try:
            for tid, title, msgs in _load_t3_threads_window(t3, earliest, wanted_t3):
                if tid.replace("import:claudeAgent:", "claude:").removeprefix("import:") in seen:
                    continue
                out.append(Source("t3:" + tid, "T3 Code", t3, title, inline=msgs))
        except (sqlite3.Error, OSError):
            had_err_flags.append(True)

    store = _get_cached_session_store(home)
    broots_p = store._discover_brain_roots()
    for sub in APP_SUBDIRS:
        br_chk = store.gemini_dir / sub / "brain"
        if os.path.isdir(str(br_chk)) and not os.access(str(br_chk), os.R_OK | os.X_OK):
            watched_dirs.append(str(br_chk))
            had_err_flags.append(True)
    _, rows = store._query_db_rows(_had_err_out=had_err_flags)
    rows.update(store._scan_fs_brain_rows(set(rows), broots_p, _had_err_out=had_err_flags))
    from .session_store import _group_root_children
    root_ids, _ = _group_root_children(rows)
    human = {rid for rid in root_ids if _classify_session_row(rows[rid])[0] == "human"}
    transcripts: set[str] = set()
    for app, brain in broots_p:
        watched_dirs.append(str(brain))
        try:
            with os.scandir(str(brain)) as it:
                for entry in it:
                    sid = entry.name
                    if sid.startswith("."):
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=True):
                            continue
                    except OSError:
                        had_err_flags.append(True)
                        continue
                    watched_dirs.append(entry.path)
                    for md_name in ("walkthrough.md", "implementation_plan.md", "task.md"):
                        md_path = os.path.join(entry.path, md_name)
                        try:
                            md_st = os.stat(md_path)
                            all_file_paths.append(md_path)
                            pre_file_stats[md_path] = (int(md_st.st_ino), int(md_st.st_mtime_ns), int(md_st.st_size))
                        except FileNotFoundError:
                            continue
                        except OSError:
                            had_err_flags.append(True)
                            continue
                    sys_gen_dir = os.path.join(entry.path, ".system_generated")
                    logs_dir = os.path.join(sys_gen_dir, "logs")
                    t_path_str = os.path.join(logs_dir, "transcript.jsonl")
                    all_file_paths.append(t_path_str)
                    try:
                        st = os.stat(t_path_str)
                        pre_file_stats[t_path_str] = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
                    except FileNotFoundError:
                        pre_file_stats[t_path_str] = (0, 0, 0)
                        if os.path.isdir(sys_gen_dir):
                            watched_dirs.append(sys_gen_dir)
                        if os.path.isdir(logs_dir):
                            watched_dirs.append(logs_dir)
                        continue
                    except OSError:
                        had_err_flags.append(True)
                        continue
                    transcripts.add(sid)
                    if sid not in human:
                        continue
                    row = rows.get(sid, {})
                    row_mt = int(row.get("mtime") or 0)
                    if sid in wanted or max(row_mt, float(st.st_mtime)) >= earliest:
                        out.append(
                            Source(
                                sid,
                                "Antigravity CLI" if app.endswith("-cli") else "Antigravity",
                                Path(t_path_str),
                                row.get("title") or "",
                                False,
                                row_mt,
                            )
                        )
        except OSError:
            had_err_flags.append(True)
            continue

    for sid, row in rows.items():
        if sid in transcripts or not row.get("from_db") or sid not in human or sid not in wanted:
            continue
        app = row.get("source_app") or "antigravity"
        path = store.gemini_dir / app / "conversations" / (sid + ".db")
        if path.is_file():
            preview = (row.get("preview") or "").strip()
            if _is_noise_user_text(preview) or preview.startswith("<SYSTEM_MESSAGE>"):
                preview = ""
            out.append(
                Source(
                    sid,
                    "Antigravity CLI" if app.endswith("-cli") else "Antigravity",
                    path,
                    row.get("title") or "",
                    False,
                    int(row.get("mtime") or 0),
                    (("user", preview, ""),),
                )
            )

    return out, {
        "watched_dirs": list(dict.fromkeys(watched_dirs)),
        "all_file_paths": all_file_paths,
        "pre_file_stats": pre_file_stats,
        "had_discovery_error": bool(had_err_flags),
        "codex_db": str(db) if db else "",
        "t3_db": str(t3) if t3.is_file() else "",
    }


def lines(path: Path) -> Iterator[bytes]:
    if path.suffix != ".zst":
        with path.open("rb", buffering=1024 * 1024) as stream:
            yield from stream
        return
    import shutil
    import subprocess
    binary = shutil.which("zstd") or "/opt/homebrew/bin/zstd"
    with subprocess.Popen(
        [binary, "-dc", "--", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as proc:
        assert proc.stdout
        yield from proc.stdout
        if proc.wait():
            raise OSError("Could not decompress conversation")


_DEFAULT_LINES = lines


def message_text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "\n".join(
        p["text"]
        for p in content
        if isinstance(p, dict)
        and p.get("type") in ("text", "input_text", "output_text")
        and isinstance(p.get("text"), str)
    ).strip()


def read_summaries(source: Source):
    entries = {}
    malformed = 0
    for part in (source.path, *source.parts):
        for line in lines(part):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("message_id"), str):
                    raise ValueError()
                stamp = datetime.fromisoformat(str(row.get("message_summary_time"))).astimezone().isoformat()
                entries[row["message_id"]] = (stamp, row)
            except (ValueError, UnicodeError):
                malformed += 1
    messages = []
    turn = 0
    for stamp, row in sorted(entries.values(), key=lambda item: item[0]):
        parts = []
        for field in ("intent", "outcome", "actions", "learned"):
            content = row.get(field)
            if isinstance(content, list):
                content = "\n".join("- " + item for item in content if isinstance(item, str) and item)
            if isinstance(content, str) and content.strip():
                parts.append((field, scrub_sensitive_text(content.strip())))
        if parts:
            turn += 1
            messages.extend((turn, role, body, stamp) for role, body in parts)
    return messages, False, malformed


def codex_input(body: str) -> tuple[str, str]:
    """Decode native input envelopes. Keep explicit actions, never injected context."""
    if body.startswith(
        (
            "<recommended_plugins>",
            "<codex_internal_context",
            "<user_instructions>",
            "<codex_delegation>",
            "<in-app-browser-context",
            "<external_codex_",
            "<app-context>",
            "<permissions ",
            "<environment_context>",
            "<external_browser_tabs>",
            "<heartbeat>",
            "<goal_context>",
        )
    ):
        return "", ""
    if body.startswith("<send_user_message_question_reply>"):
        try:
            replies = json.loads(body.partition(">")[2].rpartition("</")[0])
        except ValueError:
            return "", ""
        if not isinstance(replies, list):
            return "", ""
        return "user", "\n\n".join(
            f"{item.get('question', '')}\n{item['answer']}".strip()
            for item in replies
            if isinstance(item, dict) and isinstance(item.get("answer"), str)
        )
    for outer, inner, role in (
        ("skill", "name", "skill"),
        ("user_shell_command", "command", "command"),
        ("realtime_delegation", "input", "user"),
        ("user_action", "action", "user"),
    ):
        if body.startswith(f"<{outer}>"):
            return role, body.partition(f"<{inner}>")[2].partition(f"</{inner}>")[0].strip()
    if "## My request for Codex:" in body:
        body = body.split("## My request for Codex:", 1)[1].strip()
    if "</image>" in body:
        body = re.sub(r"<image\b[^>]*>\s*</image>", "", body).strip()
        if not body:
            return "attachment", "image"
    return "user", body


_READ_MESSAGES_CACHE_LOCK = threading.Lock()
_READ_MESSAGES_CACHE: dict[tuple, tuple[tuple, bool, int]] = {}
_INLINE_MESSAGES_CACHE: dict[tuple, tuple[tuple, tuple, bool, int]] = {}
# Key: (app, bool(system), realpath, st_dev, st_ino)
# Val: (end_size, tail64_bytes, raw_messages, raw_posts, raw_fallback, pending_final, system, scrubbed_by_body)
_READ_MESSAGES_TAIL_STATE: dict[
    tuple[str, bool, str, int, int], tuple[int, bytes, tuple, tuple, tuple, bool, bool, dict[str, str]]
] = {}
_MAX_READ_MESSAGES_CACHE = 512
_MAX_INLINE_MESSAGES_CACHE = 256
_MAX_TAIL_STATE_CACHE = 128
_DISK_TAIL_MIN_BYTES = 1_000_000


def _source_file_sigs(source: Source) -> Optional[tuple[tuple[str, int, int, int, int, int], ...]]:
    if source.inline:
        return None
    sigs = []
    for p in (source.path, *source.parts):
        ps = str(p)
        try:
            st = os.stat(ps)
            if not os.access(ps, os.R_OK):
                return None
            rp = os.path.realpath(ps)
            sigs.append((rp, int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size), int(st.st_mode)))
        except OSError:
            return None
    return tuple(sigs)


def _source_file_cache_key(source: Source) -> tuple | None:
    sigs = _source_file_sigs(source)
    if sigs is None:
        return None
    return (source.app, bool(source.system), sigs)


def _resolve_parse_cache_home(source: Source, cache_home: Optional[Path]) -> Optional[Path]:
    if cache_home is not None:
        return Path(cache_home).expanduser()
    if is_path_under_home(source.path):
        return Path.home()
    return None


def _store_read_messages_cache(
    cache_key: Optional[tuple],
    sigs: Optional[tuple[tuple[str, int, int, int, int, int], ...]],
    disk_key: str,
    eff_cache_home: Optional[Path],
    rows: list,
    is_auto: bool,
    malformed: int,
) -> None:
    if cache_key is None or malformed != 0:
        return
    with _READ_MESSAGES_CACHE_LOCK:
        if len(_READ_MESSAGES_CACHE) >= _MAX_READ_MESSAGES_CACHE:
            _READ_MESSAGES_CACHE.pop(next(iter(_READ_MESSAGES_CACHE)), None)
        _READ_MESSAGES_CACHE[cache_key] = (tuple(rows), is_auto, malformed)
    if eff_cache_home is not None and sigs is not None and disk_key:
        cache_put(
            eff_cache_home,
            "archive_msgs",
            "v2",
            disk_key,
            sigs,
            {"rows": [list(r) for r in rows], "auto": bool(is_auto)},
        )


def _load_tail_resume_candidate(
    tail_mem_key: tuple[str, bool, str, int, int],
    disk_key: str,
    eff_cache_home: Optional[Path],
    cur_size: int,
) -> Optional[tuple[int, Optional[bytes], str, tuple, tuple, tuple, bool, bool, dict[str, str]]]:
    with _READ_MESSAGES_CACHE_LOCK:
        mem_hit = _READ_MESSAGES_TAIL_STATE.get(tail_mem_key)
    if mem_hit is not None:
        old_size, old_tail64, r_msgs, r_posts, r_fb, p_fin, sys_f, scrub_memo = mem_hit
        if 64 <= old_size < cur_size:
            return (old_size, old_tail64, "", r_msgs, r_posts, r_fb, p_fin, sys_f, scrub_memo)
    if eff_cache_home is not None and cur_size >= _DISK_TAIL_MIN_BYTES and disk_key:
        disk_tail = cache_get(
            eff_cache_home,
            "archive_tail",
            "v1",
            disk_key,
            (tail_mem_key[2], tail_mem_key[3], tail_mem_key[4]),
        )
        if isinstance(disk_tail, dict):
            try:
                old_size = int(disk_tail["size"])
                old_sha = str(disk_tail["tail_sha256"])
                if 64 <= old_size < cur_size and len(old_sha) == 64:
                    r_msgs = tuple((str(m[0]), str(m[1]), str(m[2])) for m in disk_tail["messages"])
                    r_posts = tuple((str(p[0]), str(p[1]), str(p[2])) for p in disk_tail["posts"])
                    r_fb = tuple((str(fb[0]), str(fb[1]), str(fb[2])) for fb in disk_tail["fallback"])
                    p_fin = bool(disk_tail["pending_final"])
                    sys_f = bool(disk_tail["system"])
                    return (old_size, None, old_sha, r_msgs, r_posts, r_fb, p_fin, sys_f, {})
            except (KeyError, IndexError, TypeError, ValueError):
                return None
    return None


def _save_tail_resume_state(
    tail_mem_key: tuple[str, bool, str, int, int],
    disk_key: str,
    eff_cache_home: Optional[Path],
    end_pos: int,
    tail64: bytes,
    raw_messages: tuple,
    raw_posts: tuple,
    raw_fallback: tuple,
    pending_final: bool,
    system: bool,
    scrub_memo: dict[str, str],
) -> None:
    if end_pos < 64 or len(tail64) != 64 or tail64[-1] != 10:
        return
    with _READ_MESSAGES_CACHE_LOCK:
        if len(_READ_MESSAGES_TAIL_STATE) >= _MAX_TAIL_STATE_CACHE:
            _READ_MESSAGES_TAIL_STATE.pop(next(iter(_READ_MESSAGES_TAIL_STATE)), None)
        _READ_MESSAGES_TAIL_STATE[tail_mem_key] = (
            end_pos,
            tail64,
            raw_messages,
            raw_posts,
            raw_fallback,
            pending_final,
            system,
            scrub_memo,
        )
    if eff_cache_home is not None and end_pos >= _DISK_TAIL_MIN_BYTES and disk_key:
        cache_put(
            eff_cache_home,
            "archive_tail",
            "v1",
            disk_key,
            (tail_mem_key[2], tail_mem_key[3], tail_mem_key[4]),
            {
                "size": end_pos,
                "tail_sha256": hashlib.sha256(tail64).hexdigest(),
                "messages": [list(m) for m in raw_messages],
                "posts": [list(p) for p in raw_posts],
                "fallback": [list(fb) for fb in raw_fallback],
                "pending_final": bool(pending_final),
                "system": bool(system),
            },
        )


def read_messages(source: Source, *, cache_home: Optional[Path] = None, verify_source: bool = False,
                  records: Optional[Iterator[bytes]] = None):
    """Select visible text only. Never ingest system prompts, reasoning or tool payloads."""
    if source.inline:
        inline_id_key = (source.app, bool(source.system), id(source.inline))
        with _READ_MESSAGES_CACHE_LOCK:
            in_hit = _INLINE_MESSAGES_CACHE.get(inline_id_key)
        if in_hit is not None and (in_hit[0] is source.inline or in_hit[0] == source.inline):
            return list(in_hit[1]), in_hit[2], in_hit[3]

    # A caller observing a bounded stream must see the very same records as
    # the visible transcript. Never serve or populate a file cache in this mode.
    sigs = _source_file_sigs(source) if records is None else None
    cache_key = (source.app, bool(source.system), sigs) if sigs is not None else None
    # A request link binds to the exact user text and turn. A rewritten file
    # can have the same last 64 bytes as an earlier append-only snapshot.
    # Reuse only a full parse of the same file revision for these links.
    if verify_source and cache_key is not None:
        cache_key = (*cache_key, "full", source.path.stat().st_ctime_ns)
    if cache_key is not None:
        with _READ_MESSAGES_CACHE_LOCK:
            hit = _READ_MESSAGES_CACHE.get(cache_key)
        if hit is not None:
            return list(hit[0]), hit[1], hit[2]

    eff_cache_home = _resolve_parse_cache_home(source, cache_home) if sigs is not None and not verify_source else None
    disk_key = (
        f"{source.app}|{int(bool(source.system))}|" + "|".join(s[0] for s in sigs)
        if sigs is not None
        else ""
    )
    if eff_cache_home is not None and sigs is not None:
        disk_hit = cache_get(eff_cache_home, "archive_msgs", "v2", disk_key, sigs)
        if isinstance(disk_hit, dict) and isinstance(disk_hit.get("rows"), list) and isinstance(disk_hit.get("auto"), bool):
            try:
                rows_tuples = tuple(
                    (int(r[0]), str(r[1]), str(r[2]), str(r[3])) for r in disk_hit["rows"]
                )
            except (IndexError, TypeError, ValueError):
                rows_tuples = None
            if rows_tuples is not None:
                is_auto_hit = bool(disk_hit["auto"])
                with _READ_MESSAGES_CACHE_LOCK:
                    if len(_READ_MESSAGES_CACHE) >= _MAX_READ_MESSAGES_CACHE:
                        _READ_MESSAGES_CACHE.pop(next(iter(_READ_MESSAGES_CACHE)), None)
                    _READ_MESSAGES_CACHE[cache_key] = (rows_tuples, is_auto_hit, 0)
                return list(rows_tuples), is_auto_hit, 0

    if source.app == "Trae CN":
        res_rows, res_auto, res_bad = read_summaries(source)
        _store_read_messages_cache(cache_key, sigs, disk_key, eff_cache_home, res_rows, res_auto, res_bad)
        return res_rows, res_auto, res_bad

    messages = list(source.inline)
    posts = []
    fallback = []
    malformed = 0
    system = source.system
    pending_final = False
    app = source.app
    is_codex = app == "Codex"
    is_ag = app in ("Antigravity", "Antigravity CLI")
    is_claude_or_pi = app in ("Claude", "Pi")

    can_tail_resume = bool(
        not verify_source
        and not source.inline
        and not source.parts
        and sigs is not None
        and source.path.suffix != ".zst"
        and lines is _DEFAULT_LINES
    )
    tail_mem_key: Optional[tuple[str, bool, str, int, int]] = None
    tail_end_pos = 0
    tail_end_bytes = b""
    scrub_memo: dict[str, str] = {}
    final_sigs = sigs
    final_cache_key = cache_key

    def _consume_stream(stream_iter: Iterator[bytes]) -> None:
        nonlocal malformed, system, pending_final
        for line in stream_iter:
            line_len = len(line)
            if line_len >= 2 and line[0] == 123 and (
                line[-1] == 125
                or (line[-1] == 10 and (line[-2] == 125 or (line_len >= 3 and line[-2] == 13 and line[-3] == 125)))
            ):
                is_json_obj_line = True
                head = line[:320]
            else:
                stripped = line.strip()
                if not stripped:
                    continue
                is_json_obj_line = stripped.startswith(b"{") and stripped.endswith(b"}")
                head = stripped[:320]
            if is_json_obj_line:
                if is_codex:
                    if (
                        b'"type":"message"' not in head
                        and b'"type": "message"' not in head
                        and b'"user_message"' not in head
                        and b'"agent_message"' not in head
                        and b'"session_meta"' not in head
                        and b'"compacted"' not in head
                    ):
                        if b'"token_usage_record"' in head or b'"token_count"' in head:
                            continue
                        if any(tok in head for tok in _CODEX_SKIP_HEAD_TOKENS):
                            pending_final = False
                            continue
                    elif (
                        not pending_final
                        and b'"compacted"' in head
                        and b'"type":"message"' not in head
                        and b'"type": "message"' not in head
                        and b'"user_message"' not in head
                        and b'"agent_message"' not in head
                        and b'"session_meta"' not in head
                    ):
                        continue
                elif is_ag:
                    if b'"USER_INPUT"' not in head and b'"PLANNER_RESPONSE"' not in head:
                        if line_len <= 320 or b'"type":"' in head or b'"type": "' in head:
                            continue
                elif is_claude_or_pi:
                    if b'"user"' not in head and b'"assistant"' not in head and b'"message"' not in head:
                        if line_len <= 320 or b'"type":"' in head or b'"type": "' in head:
                            continue
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                malformed += 1
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            stamp = str(event.get("timestamp") or event.get("created_at") or "")
            role, body = "", ""
            target = messages
            if is_codex:
                data = event.get("payload") or {}
                if not isinstance(data, dict):
                    continue
                # Some Codex versions write a compaction note as a final message
                # immediately before the matching checkpoint, without task_complete.
                if kind == "compacted" and pending_final and messages:
                    last = messages[-1]
                    if last[0] == "assistant" and last[1][:96] in str(data.get("message") or ""):
                        messages.pop()
                        if fallback and fallback[-1][:2] == last[:2]:
                            fallback.pop()
                if kind != "token_usage_record" and data.get("type") != "token_count":
                    pending_final = False
                if kind == "message":
                    role = event.get("role")
                    body = message_text(event.get("content"))
                elif kind == "session_meta":
                    system |= "subagent" in str(data.get("source"))
                elif kind == "response_item" and data.get("type") == "message":
                    role = data.get("role")
                    body = message_text(data.get("content"))
                    pending_final = bool(role == "assistant" and body and data.get("phase") == "final_answer")
                elif kind == "event_msg" and data.get("type") in ("user_message", "agent_message"):
                    role = "user" if data["type"] == "user_message" else "assistant"
                    body = message_text(data.get("message"))
                    target = fallback
            elif app == "CodeM":
                stamp = str(event.get("at") or "")
                if kind == "user_message":
                    role, body = "user", message_text(event.get("content"))
                elif kind == "assistant_text":
                    role, body = "assistant", message_text(event.get("text"))
            elif is_claude_or_pi:
                if kind not in ("user", "assistant", "message"):
                    continue
                data = event.get("message")
                if not isinstance(data, dict):
                    continue
                role = data.get("role", kind)
                body = message_text(data.get("content"))
            elif kind == "USER_INPUT":
                role = "user"
                body = message_text(event.get("content"))
                if "<USER_REQUEST>" in body:
                    body = body.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0].strip()
            elif kind == "PLANNER_RESPONSE":
                role = "assistant"
                body = message_text(event.get("content"))
                for call in event.get("tool_calls") or ():
                    if (
                        isinstance(call, dict)
                        and call.get("name") == "post_message"
                        and isinstance(call.get("args"), dict)
                    ):
                        text = message_text(call["args"].get("text"))
                        if text.startswith('"') and text.endswith('"'):
                            try:
                                text = json.loads(text)
                            except ValueError:
                                text = text.strip('"')
                        if text:
                            posts.append(("assistant", text, stamp))
            if role not in ("user", "assistant") or not body:
                continue
            if role == "user" and is_codex:
                role, body = codex_input(body)
                if not body:
                    continue
            if role == "assistant" and is_codex:
                if body.endswith("</oai-mem-citation>"):
                    body = body.rpartition("<oai-mem-citation>")[0].rstrip() or body
                if body.startswith("<heartbeat>"):
                    if "<decision>NOTIFY</decision>" not in body:
                        continue
                    body = body.partition("<message>")[2].partition("</message>")[0].strip()
                if body.startswith("<proposed_plan>") and body.endswith("</proposed_plan>"):
                    body = body.removeprefix("<proposed_plan>").removesuffix("</proposed_plan>").strip()
                if not body:
                    continue
            if role == "user" and (
                _is_noise_user_text(body)
                or body.startswith(
                    (
                        "<environment_",
                        "<turn_aborted",
                        "<subagent_notification",
                        "<SYSTEM_MESSAGE>",
                        "<local-command",
                        "<task-notification>",
                    )
                )
            ):
                continue
            target.append((role, body, stamp))

    if can_tail_resume and sigs is not None:
        sig0 = sigs[0]
        tail_mem_key = (app, bool(source.system), sig0[0], sig0[1], sig0[2])
        with source.path.open("rb", buffering=1024 * 1024) as fh:
            fstat0 = os.fstat(fh.fileno())
            cur_size = int(fstat0.st_size)
            cand = _load_tail_resume_candidate(tail_mem_key, disk_key, eff_cache_home, cur_size)
            resumed = False
            if cand is not None:
                old_size, old_tail64, old_sha, r_msgs, r_posts, r_fb, p_fin, sys_f, saved_scrub = cand
                fh.seek(old_size - 64)
                actual_tail64 = fh.read(64)
                if len(actual_tail64) == 64 and actual_tail64[-1] == 10:
                    tail_ok = (
                        actual_tail64 == old_tail64
                        if old_tail64 is not None
                        else hashlib.sha256(actual_tail64).hexdigest() == old_sha
                    )
                    if tail_ok:
                        messages = list(r_msgs)
                        posts = list(r_posts)
                        fallback = list(r_fb)
                        pending_final = p_fin
                        system = sys_f
                        scrub_memo = dict(saved_scrub)
                        resumed = True
            if not resumed:
                fh.seek(0)
            _consume_stream(fh)
            tail_end_pos = fh.tell()
            if malformed == 0 and tail_end_pos >= 64:
                fh.seek(tail_end_pos - 64)
                tail_end_bytes = fh.read(64)
            fstat_end = os.fstat(fh.fileno())
            if tail_end_pos == int(fstat_end.st_size):
                final_sigs = (
                    (
                        sig0[0],
                        int(fstat_end.st_dev),
                        int(fstat_end.st_ino),
                        int(fstat_end.st_mtime_ns),
                        int(fstat_end.st_size),
                        int(fstat_end.st_mode),
                    ),
                )
                final_cache_key = (app, bool(source.system), final_sigs)
            else:
                final_sigs = None
                final_cache_key = None
    elif not source.inline:
        _consume_stream(records if records is not None else lines(source.path))

    # Snapshot raw pre-finalization parser state BEFORE fallback/posts mutation.
    raw_messages_snap = tuple(messages) if (can_tail_resume and tail_mem_key is not None and malformed == 0 and len(tail_end_bytes) == 64) else None
    raw_posts_snap = tuple(posts) if raw_messages_snap is not None else ()
    raw_fallback_snap = tuple(fallback) if raw_messages_snap is not None else ()

    # Codex often repeats the same visible event in two formats. Preserve
    # repeated prompts from different turns and legacy messages in mixed files.
    if fallback:
        from collections import Counter

        available = Counter((r, b) for r, b, _ in messages)
        for role, body, stamp in fallback:
            if available[role, body]:
                available[role, body] -= 1
            else:
                messages.append((role, body, stamp))
        messages.sort(key=lambda m: m[2])
    if source.system and posts:
        messages.extend(posts)
        messages.sort(key=lambda m: m[2])
    turn = 0
    result = []
    next_scrub_memo: dict[str, str] = {}
    for role, body, stamp in messages:
        if (
            role not in ("user", "assistant", "skill", "command", "attachment")
            or not isinstance(body, str)
            or not body.strip()
        ):
            continue
        if role != "assistant":
            turn += 1
        scrubbed = scrub_memo.get(body)
        if scrubbed is None:
            scrubbed = scrub_sensitive_text(body)
        if raw_messages_snap is not None:
            next_scrub_memo[body] = scrubbed
        result.append((max(1, turn), role, scrubbed, stamp))
    if raw_messages_snap is not None and tail_mem_key is not None:
        _save_tail_resume_state(
            tail_mem_key,
            disk_key,
            eff_cache_home,
            tail_end_pos,
            tail_end_bytes,
            raw_messages_snap,
            raw_posts_snap,
            raw_fallback_snap,
            pending_final,
            system,
            next_scrub_memo,
        )
    first = next((body.lower() for _, role, body, _ in result if role == "user"), "")
    automated = first.startswith(
        (
            "automation:",
            "<heartbeat>",
            "a previous agent produced",
            "reply with exact",
            "you are the agent lens flywheel",
            "you are executing agent lens flywheel",
        )
    )
    is_auto = system or automated or not turn
    if source.inline:
        inline_id_key = (source.app, bool(source.system), id(source.inline))
        with _READ_MESSAGES_CACHE_LOCK:
            if len(_INLINE_MESSAGES_CACHE) >= _MAX_INLINE_MESSAGES_CACHE:
                _INLINE_MESSAGES_CACHE.pop(next(iter(_INLINE_MESSAGES_CACHE)), None)
            _INLINE_MESSAGES_CACHE[inline_id_key] = (source.inline, tuple(result), is_auto, malformed)
    else:
        _store_read_messages_cache(final_cache_key, final_sigs, disk_key, eff_cache_home, result, is_auto, malformed)
    return result, is_auto, malformed


def _finalize_extracted_messages(
    source: Source,
    raw_messages: list[tuple[str, str, str]],
    raw_posts: list[tuple[str, str, str]],
    raw_fallback: list[tuple[str, str, str]],
    system: bool,
    malformed: int,
    *,
    defer_assistant_scrub: bool = False,
) -> tuple[list[tuple[int, str, str, str]], bool, int]:
    """Run exact Python codex_input / compaction / noise / fallback dedup / scrubbing / automated classification."""
    app = source.app
    is_codex = app == "Codex"
    messages: list[tuple[str, str, str]] = []
    compacted_pops: list[tuple[str, str, int]] = []

    def _normalize_item(role: str, body: str) -> tuple[str, str]:
        if role not in ("user", "assistant") or not isinstance(body, str):
            return "", ""
        body = body.strip()
        if not body:
            return "", ""
        if role == "user" and is_codex:
            role, body = codex_input(body)
            if not body:
                return "", ""
        if role == "assistant" and is_codex:
            if body.endswith("</oai-mem-citation>"):
                body = body.rpartition("<oai-mem-citation>")[0].rstrip() or body
            if body.startswith("<heartbeat>"):
                if "<decision>NOTIFY</decision>" not in body:
                    return "", ""
                body = body.partition("<message>")[2].partition("</message>")[0].strip()
            if body.startswith("<proposed_plan>") and body.endswith("</proposed_plan>"):
                body = body.removeprefix("<proposed_plan>").removesuffix("</proposed_plan>").strip()
            if not body:
                return "", ""
        if role == "user" and (
            _is_noise_user_text(body)
            or body.startswith(
                (
                    "<environment_",
                    "<turn_aborted",
                    "<subagent_notification",
                    "<SYSTEM_MESSAGE>",
                    "<local-command",
                    "<task-notification>",
                )
            )
        ):
            return "", ""
        return role, body

    for role, body, stamp in raw_messages:
        if role == "__compacted__" and is_codex:
            if messages:
                last = messages[-1]
                if last[0] == "assistant" and last[1][:96] in body:
                    messages.pop()
                    wm = int(stamp) if (isinstance(stamp, str) and stamp.isdigit()) else len(raw_fallback)
                    compacted_pops.append((last[0], last[1], wm))
            continue
        nr, nb = _normalize_item(role, body)
        if nr and nb:
            messages.append((nr, nb, stamp))

    fb_indexed: list[tuple[int, str, str, str]] = []
    for fb_i, (role, body, stamp) in enumerate(raw_fallback):
        nr, nb = _normalize_item(role, body)
        if nr and nb:
            fb_indexed.append((fb_i, nr, nb, stamp))

    for pop_role, pop_body, pop_wm in compacted_pops:
        for idx_f in range(len(fb_indexed) - 1, -1, -1):
            if fb_indexed[idx_f][0] < pop_wm and fb_indexed[idx_f][1] == pop_role and fb_indexed[idx_f][2] == pop_body:
                fb_indexed.pop(idx_f)
                break
    fallback = [(nr, nb, st) for _, nr, nb, st in fb_indexed]

    if fallback:
        from collections import Counter

        available = Counter((r, b) for r, b, _ in messages)
        for role, body, stamp in fallback:
            if available[role, body]:
                available[role, body] -= 1
            else:
                messages.append((role, body, stamp))
        messages.sort(key=lambda m: m[2])
    if source.system and raw_posts:
        messages.extend(raw_posts)
        messages.sort(key=lambda m: m[2])
    turn = 0
    seen_first_user = False
    result: list[tuple[int, str, str, str]] = []
    for role, body, stamp in messages:
        if (
            role not in ("user", "assistant", "skill", "command", "attachment")
            or not isinstance(body, str)
            or not body.strip()
        ):
            continue
        if role != "assistant":
            turn += 1
        if defer_assistant_scrub:
            if role == "user" and not seen_first_user:
                seen_first_user = True
                out_body = scrub_sensitive_text(body)
            elif role in ("user", "assistant"):
                out_body = body
            else:
                out_body = scrub_sensitive_text(body)
        else:
            out_body = scrub_sensitive_text(body)
        result.append((max(1, turn), role, out_body, stamp))
    first = next((body.lower() for _, role, body, _ in result if role == "user"), "")
    automated = first.startswith(
        (
            "automation:",
            "<heartbeat>",
            "a previous agent produced",
            "reply with exact",
            "you are the agent lens flywheel",
            "you are executing agent lens flywheel",
        )
    )
    is_auto = system or automated or not turn
    return result, is_auto, malformed


def read_messages_batch(
    sources_list: list[Source],
    *,
    cache_home: Optional[Path] = None,
    _defer_assistant_scrub: bool = False,
    _deferred_indices_out: Optional[set[int]] = None,
) -> dict[int, tuple[list, bool, int]]:
    """Batch-warm `read_messages` across many sources using ONE parse_cache get_many/put_many + optional native extraction."""
    out: dict[int, tuple[list, bool, int]] = {}
    disk_reqs: list[tuple[int, Source, tuple, tuple, str]] = []
    eff_home: Optional[Path] = None
    for idx, src in enumerate(sources_list):
        if src.inline or src.app == "Trae CN":
            continue
        sigs = _source_file_sigs(src)
        if sigs is None:
            continue
        ck = (src.app, bool(src.system), sigs)
        with _READ_MESSAGES_CACHE_LOCK:
            hit = _READ_MESSAGES_CACHE.get(ck)
        if hit is not None:
            out[idx] = (list(hit[0]), hit[1], hit[2])
            continue
        if eff_home is None:
            eff_home = _resolve_parse_cache_home(src, cache_home)
        dkey = f"{src.app}|{int(bool(src.system))}|" + "|".join(s[0] for s in sigs)
        disk_reqs.append((idx, src, ck, sigs, dkey))

    if eff_home is not None and disk_reqs:
        hits = _sa_cache_get_many(eff_home, "archive_msgs", "v2", [(dk, sigs) for _, _, _, sigs, dk in disk_reqs])
        if hits:
            with _READ_MESSAGES_CACHE_LOCK:
                for idx, _src, ck, _sigs, dk in disk_reqs:
                    dh = hits.get(dk)
                    if isinstance(dh, dict) and isinstance(dh.get("rows"), list) and isinstance(dh.get("auto"), bool):
                        try:
                            rt = tuple((int(r[0]), str(r[1]), str(r[2]), str(r[3])) for r in dh["rows"])
                        except (IndexError, TypeError, ValueError):
                            continue
                        is_auto = bool(dh["auto"])
                        if len(_READ_MESSAGES_CACHE) >= _MAX_READ_MESSAGES_CACHE:
                            _READ_MESSAGES_CACHE.pop(next(iter(_READ_MESSAGES_CACHE)), None)
                        _READ_MESSAGES_CACHE[ck] = (rt, is_auto, 0)
                        out[idx] = (list(rt), is_auto, 0)

    missing_plain = [
        (idx, src, ck, sigs, dk)
        for idx, src, ck, sigs, dk in disk_reqs
        if idx not in out and not src.parts and src.path.suffix != ".zst" and lines is _DEFAULT_LINES
    ]
    batch_puts: list[tuple[str, object, object]] = []
    if missing_plain:
        native_entries = [
            {
                "key": dk,
                "path": str(src.path),
                "app": src.app,
                "system": bool(src.system),
            }
            for _idx, src, _ck, _sigs, dk in missing_plain
        ]
        native_home = cache_home or Path.home()
        native_res = _try_native_extract_messages_batch(native_home, native_entries)
        if native_res:
            for idx, src, ck, sigs, dk in missing_plain:
                item = native_res.get(dk)
                if not isinstance(item, dict):
                    continue
                try:
                    r_msgs = [(str(m[0]), str(m[1]), str(m[2])) for m in (item.get("messages") or ())]
                    r_posts = [(str(p[0]), str(p[1]), str(p[2])) for p in (item.get("posts") or ())]
                    r_fb = [(str(f[0]), str(f[1]), str(f[2])) for f in (item.get("fallbackMsgs") or ())]
                    sys_flag = bool(item.get("system", src.system))
                    bad_cnt = int(item.get("malformed", 0))
                except (IndexError, TypeError, ValueError):
                    continue
                if src.app == "Codex" and r_fb and any(
                    m[0] == "__compacted__" and not (isinstance(m[2], str) and m[2].isdigit())
                    for m in r_msgs
                ):
                    continue
                res_rows, res_auto, res_bad = _finalize_extracted_messages(
                    src,
                    r_msgs,
                    r_posts,
                    r_fb,
                    sys_flag,
                    bad_cnt,
                    defer_assistant_scrub=_defer_assistant_scrub,
                )
                out[idx] = (res_rows, res_auto, res_bad)
                if _defer_assistant_scrub:
                    if _deferred_indices_out is not None:
                        _deferred_indices_out.add(idx)
                    continue
                if res_bad == 0:
                    st_end = item.get("stat")
                    end_off = int(item.get("endOffset") or 0)
                    # Only cache when file did not grow during scan and mode/stat is verified
                    if isinstance(st_end, tuple) and len(st_end) == 4 and end_off == int(st_end[3]):
                        final_sig = ((sigs[0][0], int(st_end[0]), int(st_end[1]), int(st_end[2]), int(st_end[3]), int(sigs[0][5])),)
                        final_ck = (src.app, bool(src.system), final_sig)
                        with _READ_MESSAGES_CACHE_LOCK:
                            if len(_READ_MESSAGES_CACHE) >= _MAX_READ_MESSAGES_CACHE:
                                _READ_MESSAGES_CACHE.pop(next(iter(_READ_MESSAGES_CACHE)), None)
                            _READ_MESSAGES_CACHE[final_ck] = (tuple(res_rows), res_auto, 0)
                        if eff_home is not None:
                            batch_puts.append((dk, final_sig, {"rows": [list(r) for r in res_rows], "auto": bool(res_auto)}))
    if eff_home is not None and batch_puts:
        _sa_cache_put_many(eff_home, "archive_msgs", "v2", batch_puts)
    return out


_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations(
 id TEXT PRIMARY KEY, app TEXT NOT NULL, title TEXT NOT NULL, updated INTEGER NOT NULL,
 system INTEGER NOT NULL, turns INTEGER NOT NULL, fingerprint TEXT NOT NULL, malformed INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS recent ON conversations(system,updated DESC);
CREATE TABLE IF NOT EXISTS messages(
 session TEXT NOT NULL REFERENCES conversations(id), pos INTEGER NOT NULL, turn INTEGER NOT NULL,
 role TEXT NOT NULL, body TEXT NOT NULL, stamp TEXT NOT NULL, PRIMARY KEY(session,pos)
);
"""


def _open_backup(path: Path, stack: ExitStack) -> sqlite3.Connection:
    """Commit only the records being replaced, before the archive transaction commits."""
    dest = path.with_suffix(f".{datetime.now():%Y%m%d-%H%M%S-%f}.bak")
    dest.touch(mode=0o600, exist_ok=False)
    _prune_backups(path)
    backup = stack.enter_context(closing(sqlite3.connect(dest)))
    stack.enter_context(backup)
    backup.executescript(_SCHEMA)
    return backup


def sync_archive(home: Path) -> dict:
    path = archive_path(home)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    inventory = {}
    failures = []
    for source in sources(home):
        if source.path.is_symlink() or not source.path.is_file():
            continue
        try:
            stat = source.path.stat()
            parts = []
            for part in source.parts:
                part_stat = part.stat()
                parts.append((part.parent.name, part_stat.st_mtime_ns, part_stat.st_size))
        except OSError:
            failures.append(source.id)
            continue
        metadata = (source.app, source.title, source.system, source.inline)
        if parts:
            metadata += (parts,)
        digest = hashlib.sha256(json.dumps(metadata, ensure_ascii=False).encode()).hexdigest()
        version = 6 if source.app == "Codex" else 4
        key = (
            f"{version}:{digest}:{stat.st_mtime_ns}:{stat.st_size}"
            if not source.inline
            else f"inline:{digest}"
        )
        if source.id not in inventory or stat.st_mtime_ns > inventory[source.id][2].st_mtime_ns:
            inventory[source.id] = source, key, stat
    with closing(sqlite3.connect(path, timeout=30)) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(_SCHEMA)
        with con, ExitStack() as backups:
            con.execute("BEGIN IMMEDIATE")
            known = dict(con.execute("SELECT id,fingerprint FROM conversations"))
            empty = {r[0] for r in con.execute("SELECT id FROM conversations WHERE turns=0")}
            retry = {r[0] for r in con.execute("SELECT id FROM conversations WHERE malformed>0")}
            changes = [
                v
                for sid, v in inventory.items()
                if known.get(sid, "").removeprefix("partial:") != v[1]
                or sid in retry
                or (sid in empty and v[0].first_question)
            ]
            backup = None
            updated_count = 0
            for source, key, stat in changes:
                try:
                    messages, system, bad = read_messages(source)
                except OSError:
                    failures.append(source.id)
                    continue
                if bad:
                    failures.append(source.id)
                    if source.id in known:
                        continue
                if not messages and source.first_question and not _is_noise_user_text(source.first_question):
                    messages = [(1, "user", scrub_sensitive_text(source.first_question), "")]
                    system = source.system
                    key = "partial:" + key
                first = next((m[2] for m in messages if m[1] in ("user", "intent")), "")
                title = " ".join(scrub_sensitive_text(source.title or first).split())[:160]
                if not title and system and messages:
                    title = (
                        source.app + " · " + datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
                    )
                updated = int(
                    next((ts for m in reversed(messages) if (ts := parse_iso_timestamp(m[3]))), 0)
                    or source.updated
                    or stat.st_mtime
                )
                if updated > 10**10:
                    updated //= 1000
                info = (
                    source.id,
                    source.app,
                    title,
                    updated,
                    int(system),
                    messages[-1][0] if messages else 0,
                )
                if source.id in known:
                    old = con.execute("SELECT * FROM conversations WHERE id=?", (source.id,)).fetchone()
                    rows = con.execute(
                        "SELECT turn,role,body,stamp FROM messages WHERE session=? ORDER BY pos", (source.id,)
                    ).fetchall()
                    # An application can touch the same transcript without new activity.
                    if old[:3] == info[:3] and old[4:6] == info[4:6] and rows == messages and old[7] == bad:
                        con.execute("UPDATE conversations SET fingerprint=? WHERE id=?", (key, source.id))
                        continue
                    if backup is None:
                        backup = _open_backup(path, backups)
                    backup.execute("INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?)", old)
                    backup.executemany(
                        "INSERT INTO messages VALUES(?,?,?,?,?,?)",
                        ((source.id, i, *m) for i, m in enumerate(rows)),
                    )
                    con.execute("DELETE FROM messages WHERE session=?", (source.id,))
                updated_count += 1
                con.execute("INSERT OR REPLACE INTO conversations VALUES(?,?,?,?,?,?,?,?)", (*info, key, bad))
                con.executemany(
                    "INSERT INTO messages VALUES(?,?,?,?,?,?)",
                    ((source.id, i, *m) for i, m in enumerate(messages)),
                )
        return dict(
            found=len(inventory),
            updated=updated_count,
            failures=failures,
            counts=con.execute(
                "SELECT app,count(*),sum(turns>0),sum(system=0),sum(malformed) FROM conversations GROUP BY app"
            ).fetchall(),
            messages=con.execute(
                "SELECT count(*) FROM messages WHERE role IN ('user','assistant')"
            ).fetchone()[0],
            summaries=con.execute(
                "SELECT coalesce(sum(turns),0) FROM conversations WHERE app='Trae CN'"
            ).fetchone()[0],
        )


def lookup(home: Path, ids: list[str]) -> dict:
    path = archive_path(home)
    if not path.exists() or not ids:
        return {}
    with closing(read_native(path)) as con:
        con.row_factory = sqlite3.Row
        return {
            row["id"].lower(): dict(row)
            for row in con.execute(
                "SELECT id,app,title,updated,turns FROM conversations WHERE id IN ("
                + ",".join("?" for _ in ids)
                + ")",
                ids,
            )
        }


def linked_matters(home: Path, sid: str) -> list:
    from .matter_ledger.http_api import _open_store_and_policy, _reviewed

    store, _, path = _open_store_and_policy(home)
    if not os.path.isfile(path):
        return []
    links = []
    with closing(read_native(Path(path))) as con:
        refs = con.execute(
            """
            SELECT DISTINCT id,code,seed_text,ref FROM (
                SELECT m.id,m.code,m.seed_text,t.raw_ref AS ref FROM traces t JOIN matters m ON m.id=t.matter_id
                UNION SELECT id,code,seed_text,resume_point FROM matters
            ) WHERE ref IN (:session, :conversation)
                OR instr(ref, :session || '#turn=')=1
                OR instr(ref, :conversation || '#turn=')=1
        """,
            {"session": "session://" + sid, "conversation": "conversation://" + sid},
        )
        for mid, code, title, ref in refs:
            index = ref.partition("#turn=")[2]
            links.append(
                _reviewed(
                    {"code": code, "displayTitle": title, "turn": int(index) if index.isdigit() else None},
                    store.read_copy(mid),
                    {"displayTitle": "title"},
                )
            )
    return links


_CODEX_ROLLOUT_RE = re.compile(r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)$")


def _is_safe_segment(value: str) -> bool:
    return bool(value) and value not in (".", "..") and "/" not in value and "\\" not in value and "\x00" not in value


def _is_within_dir(path: Path, root: Path) -> bool:
    try:
        root_real = os.path.realpath(str(root)).rstrip(os.sep)
        path_real = os.path.realpath(str(path))
        return path_real.startswith(root_real + os.sep)
    except OSError:
        return False


def _codex_file_matches(path: Path, raw_id: str) -> bool:
    stem = path.name.split(".jsonl")[0]
    file_sid = (
        stem[-36:]
        if stem.startswith("rollout-") and len(stem) >= 44
        else stem.removeprefix("rollout-")
    )
    if file_sid == raw_id:
        return True
    match = _CODEX_ROLLOUT_RE.match(stem)
    return bool(match and match.group(1) == raw_id)


def _dir_stat_sig(d: Path) -> tuple[int, int, int]:
    try:
        st = os.stat(str(d))
        return (int(st.st_ino), int(st.st_mtime_ns), int(st.st_mode))
    except FileNotFoundError:
        return (0, 0, 0)
    except OSError:
        return (-1, -1, -1)


def _codex_dir_tree_candidates(root_dir: Path, raw_id: str) -> list[Path]:
    """Exact recursive directory-tree index for Codex `.jsonl`/`.jsonl.zst` files.

    Verifies `(dev, ino, mtime_ns, mode)` on EVERY directory under `root_dir` on every
    call, so any file/subdir added, removed, or renamed at any nesting depth triggers
    an immediate rebuild, while callers live-stat all returned candidate paths.
    """
    root_str = str(root_dir)
    try:
        rst = os.stat(root_str)
        if not stat.S_ISDIR(rst.st_mode):
            return []
    except OSError:
        return []
    with _SOURCES_CACHE_LOCK:
        hit = _CODEX_TREE_INDEX_CACHE.get(root_str)
    if hit is not None:
        dir_sigs, idx = hit
        valid = True
        for d_path, d_dev, d_ino, d_mt, d_md in dir_sigs:
            try:
                cur_st = os.stat(d_path)
            except OSError:
                valid = False
                break
            if (
                int(cur_st.st_dev) != d_dev
                or int(cur_st.st_ino) != d_ino
                or int(cur_st.st_mtime_ns) != d_mt
                or int(cur_st.st_mode) != d_md
            ):
                valid = False
                break
        if valid:
            return [Path(p) for p in idx.get(raw_id, ())]

    dir_sigs_new: list[tuple[str, int, int, int, int]] = []
    idx_new: dict[str, list[str]] = {}
    had_err = False
    used_native_scan = False
    raw_off_c = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
    use_nat_here = root_dir.name == "sessions" or ("lens_data._native" in sys.modules)
    if use_nat_here and not (raw_off_c and raw_off_c not in ("0", "false", "no")) and os.access(root_str, os.R_OK | os.X_OK):
        try:
            from . import _native as _nat
            fn_sc = getattr(_nat, "scandir_stat_batch", None)
            if callable(fn_sc):
                nat_sc = fn_sc(
                    [root_str],
                    suffixes=(".jsonl", ".jsonl.zst"),
                    include_dirs=True,
                    stat_files=False,
                    follow_file_symlinks=False,
                    include_mode=True,
                    home_dir=root_dir.parent.parent,
                )
                if isinstance(nat_sc, dict) and nat_sc.get("dirs"):
                    nat_dirs_ok = True
                    for d_ent in nat_sc["dirs"]:
                        if len(d_ent) < 7:
                            nat_dirs_ok = False
                            break
                        d_p = str(d_ent[1])
                        d_md = int(d_ent[6])
                        if (d_md & 0o500) != 0o500 and not os.access(d_p, os.R_OK | os.X_OK):
                            nat_dirs_ok = False
                            break
                        dir_sigs_new.append((d_p, int(d_ent[3]), int(d_ent[4]), int(d_ent[5]), d_md))
                    if nat_dirs_ok:
                        for f_ent in nat_sc.get("files") or ():
                            if bool(f_ent[6]):
                                continue
                            f_p = str(f_ent[1])
                            fname = os.path.basename(f_p)
                            stem = fname.split(".jsonl")[0]
                            fsid = (
                                stem[-36:]
                                if stem.startswith("rollout-") and len(stem) >= 44
                                else stem.removeprefix("rollout-")
                            )
                            idx_new.setdefault(fsid, []).append(f_p)
                            m = _CODEX_ROLLOUT_RE.match(stem)
                            if m and m.group(1) != fsid:
                                idx_new.setdefault(m.group(1), []).append(f_p)
                        used_native_scan = True
                    else:
                        dir_sigs_new.clear()
        except Exception as exc:
            _LOG.debug("native scandir_stat_batch in _codex_dir_tree_candidates fallback: %s", exc)
            dir_sigs_new.clear()

    if not used_native_scan:
        stack = [root_str]
        while stack:
            cur = stack.pop()
            try:
                cst = os.stat(cur)
            except OSError:
                had_err = True
                continue
            dir_sigs_new.append((cur, int(cst.st_dev), int(cst.st_ino), int(cst.st_mtime_ns), int(cst.st_mode)))
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.name.endswith((".jsonl", ".jsonl.zst")) and entry.is_file(follow_symlinks=False):
                                f_p = entry.path
                                stem = entry.name.split(".jsonl")[0]
                                fsid = (
                                    stem[-36:]
                                    if stem.startswith("rollout-") and len(stem) >= 44
                                    else stem.removeprefix("rollout-")
                                )
                                idx_new.setdefault(fsid, []).append(f_p)
                                m = _CODEX_ROLLOUT_RE.match(stem)
                                if m and m.group(1) != fsid:
                                    idx_new.setdefault(m.group(1), []).append(f_p)
                        except OSError:
                            had_err = True
                            continue
            except OSError:
                had_err = True
                continue

    if not had_err:
        with _SOURCES_CACHE_LOCK:
            if len(_CODEX_TREE_INDEX_CACHE) >= _MAX_SOURCES_CACHE:
                _CODEX_TREE_INDEX_CACHE.clear()
            _CODEX_TREE_INDEX_CACHE[root_str] = (dir_sigs_new, idx_new)
    return [Path(p) for p in idx_new.get(raw_id, ())]


def _find_codex_recent_source_fast(home: Path, sid: str) -> Optional[Source]:
    """Low-latency Codex lookup for `activity.recent_exchange`: checks DB rollout_path + archived tree first."""
    if not sid.startswith("codex:"):
        return _find_native_source(home, sid)
    raw_id = sid[6:]
    if not _is_safe_segment(raw_id):
        return None
    codex = home / ".codex"
    db = _find_codex_state_db(codex)
    if db is None:
        return _find_native_source(home, sid)
    trow = _lookup_codex_thread_row(db, raw_id)
    if trow is None or not trow[4]:
        return _find_native_source(home, sid)
    sessions_dir = codex / "sessions"
    archived_dir = codex / "archived_sessions"
    rp = Path(trow[4])
    if (
        not _codex_file_matches(rp, raw_id)
        or rp.is_symlink()
        or not rp.is_file()
        or not _is_within_dir(rp, sessions_dir)
    ):
        return _find_native_source(home, sid)
    try:
        best_path = rp
        best_mtime = rp.stat().st_mtime_ns
    except OSError:
        return _find_native_source(home, sid)
    for ap in _codex_dir_tree_candidates(archived_dir, raw_id):
        if ap.is_symlink() or not ap.is_file():
            continue
        try:
            mt = ap.stat().st_mtime_ns
        except OSError:
            continue
        if mt > best_mtime:
            best_mtime = mt
            best_path = ap
    return Source(sid, "Codex", best_path, trow[0], trow[1], trow[2], first_question=trow[3] or "")


def _lookup_codex_thread_row(db: Path, raw_id: str) -> Optional[tuple[str, bool, int, str, str]]:
    """O(1) PK lookup of a single Codex thread row; propagates sqlite3.Error fail-closed on corrupt DB."""
    sig = _sqlite_sig(db)
    if sig is not None:
        rkey = (sig[0], raw_id)
        with _SOURCES_CACHE_LOCK:
            rhit = _CODEX_ROW_CACHE.get(rkey)
        if rhit is not None and rhit[0] == sig:
            return rhit[1]
    with closing(read_native(db)) as con:
        cols = {r[1] for r in con.execute("pragma table_info(threads)")}
        if "id" not in cols:
            res: Optional[tuple[str, bool, int, str, str]] = None
        else:
            fields = ",".join(
                k if k in cols else "NULL"
                for k in ("name", "title", "source", "updated_at", "first_user_message", "rollout_path")
            )
            row = con.execute(f"SELECT {fields} FROM threads WHERE id = ? LIMIT 1", (raw_id,)).fetchone()
            if not row:
                res = None
            else:
                name, title, origin, updated, first, rp = row
                res = (
                    name or title or "",
                    "subagent" in str(origin) or origin == "exec",
                    int(updated or 0),
                    str(first or ""),
                    str(rp or ""),
                )
    if sig is not None:
        with _SOURCES_CACHE_LOCK:
            if len(_CODEX_ROW_CACHE) >= _MAX_CODEX_ROW_CACHE:
                _CODEX_ROW_CACHE.clear()
            _CODEX_ROW_CACHE[(sig[0], raw_id)] = (sig, res)
    return res


def _lookup_codex_rollout_path(db: Path, raw_id: str, codex_root: Path) -> Optional[Path]:
    trow = _lookup_codex_thread_row(db, raw_id)
    if not trow or not trow[4]:
        return None
    cand = Path(trow[4])
    if cand.is_symlink() or not cand.is_file() or not _is_within_dir(cand, codex_root):
        return None
    return cand


def _resolve_source_path_cache_home(home: Path) -> Optional[Path]:
    try:
        cdir = home / ".agent-lens"
        if not cdir.is_symlink() and cdir.is_dir():
            return home
    except OSError:
        return None
    return None


def _get_cached_source_path(home: Path, sid: str, env_sig: tuple = ()) -> Optional[tuple[Path, str]]:
    try:
        home_real = os.path.realpath(str(home))
    except OSError:
        return None
    mkey = (home_real, sid)
    with _SOURCES_CACHE_LOCK:
        hit = _SOURCE_PATH_MEM_CACHE.get(mkey)
    if hit is not None and hit[2] == env_sig:
        return Path(hit[0]), hit[1]
    chome = _resolve_source_path_cache_home(home)
    if chome is not None:
        disk_hit = cache_get(chome, "source_path_v1", "v2", f"{home_real}|{sid}", env_sig)
        if isinstance(disk_hit, dict) and isinstance(disk_hit.get("path"), str) and isinstance(disk_hit.get("app"), str):
            p_str, app_s = disk_hit["path"], disk_hit["app"]
            with _SOURCES_CACHE_LOCK:
                if len(_SOURCE_PATH_MEM_CACHE) >= _MAX_SOURCE_PATH_MEM_CACHE:
                    _SOURCE_PATH_MEM_CACHE.clear()
                _SOURCE_PATH_MEM_CACHE[mkey] = (p_str, app_s, env_sig)
            return Path(p_str), app_s
    return None


def _put_cached_source_path(home: Path, sid: str, path: Path, app: str, env_sig: tuple = ()) -> None:
    try:
        home_real = os.path.realpath(str(home))
        p_str = str(path)
    except OSError:
        return
    mkey = (home_real, sid)
    with _SOURCES_CACHE_LOCK:
        if len(_SOURCE_PATH_MEM_CACHE) >= _MAX_SOURCE_PATH_MEM_CACHE:
            _SOURCE_PATH_MEM_CACHE.clear()
        _SOURCE_PATH_MEM_CACHE[mkey] = (p_str, app, env_sig)
    chome = _resolve_source_path_cache_home(home)
    if chome is not None and is_path_under_home(path, home):
        cache_put(chome, "source_path_v1", "v2", f"{home_real}|{sid}", env_sig, {"path": p_str, "app": app})


def _find_native_source(home: Path, sid: str) -> Optional[Source]:
    """Locate a single native conversation source by ID without scanning unrelated apps."""
    if not sid or len(sid) > 300:
        return None

    if sid.startswith("codex:"):
        raw_id = sid[6:]
        if not _is_safe_segment(raw_id):
            return None
        codex = home / ".codex"
        db = _find_codex_state_db(codex)
        info: tuple = ("", False, 0, "")
        in_meta = False
        db_rollout_path = ""

        # Check warm in-memory meta cache first; otherwise O(1) PK query (propagates sqlite3.Error on corrupt DB!)
        if db is not None:
            sig = _sqlite_sig(db)
            mem_meta = None
            if sig is not None:
                with _SOURCES_CACHE_LOCK:
                    mhit = _CODEX_META_CACHE.get(sig[0])
                    if mhit is not None and mhit[0] == sig:
                        mem_meta = mhit[1]
            if mem_meta is not None:
                if raw_id in mem_meta:
                    info = mem_meta[raw_id]
                    in_meta = True
            else:
                trow = _lookup_codex_thread_row(db, raw_id)
                if trow is not None:
                    info = trow[:4]
                    db_rollout_path = trow[4]
                    in_meta = True

        sessions_dir = codex / "sessions"
        archived_dir = codex / "archived_sessions"
        best_path: Optional[Path] = None
        best_mtime = -1
        for folder_dir in (sessions_dir, archived_dir):
            for cand in _codex_dir_tree_candidates(folder_dir, raw_id):
                if cand.is_symlink() or not cand.is_file():
                    continue
                try:
                    mtime_ns = cand.stat().st_mtime_ns
                except OSError:
                    continue
                if mtime_ns > best_mtime:
                    best_mtime = mtime_ns
                    best_path = cand
        if best_path is None and db is not None:
            if db_rollout_path:
                rp_cand = Path(db_rollout_path)
                if not rp_cand.is_symlink() and rp_cand.is_file() and _is_within_dir(rp_cand, codex):
                    best_path = rp_cand
            else:
                best_path = _lookup_codex_rollout_path(db, raw_id, codex)

        if best_path is not None:
            return Source(sid, "Codex", best_path, *info[:3], first_question=info[3] or "")
        if db is not None and in_meta and info[3]:
            return Source(sid, "Codex", db, info[0], info[1], info[2], (("user", info[3], ""),))
        return None

    if sid.startswith("claude:"):
        raw_id = sid[7:]
        if not _is_safe_segment(raw_id):
            return None
        best_path: Optional[Path] = None
        best_mtime = -1
        best_system = False
        fallback_sub: Optional[Path] = None
        fallback_mtime = -1
        for path in _scandir_files(home / ".claude/projects", (".jsonl",)):
            if path.stem == raw_id:
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    mtime_ns = path.stat().st_mtime_ns
                except OSError:
                    continue
                if mtime_ns > best_mtime:
                    best_mtime = mtime_ns
                    best_path = path
                    best_system = "subagents" in path.parts
            elif path.parent.name == "subagents" and path.parent.parent.name == raw_id:
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    mtime_ns = path.stat().st_mtime_ns
                except OSError:
                    continue
                if mtime_ns > fallback_mtime:
                    fallback_mtime = mtime_ns
                    fallback_sub = path
        apps = home / "Library/Application Support"
        if apps.is_dir():
            for path in apps.glob("Claude*/local-agent-mode-sessions/*/*/*/.claude/projects/*/*.jsonl"):
                if path.stem != raw_id or path.is_symlink() or not path.is_file():
                    continue
                try:
                    mtime_ns = path.stat().st_mtime_ns
                except OSError:
                    continue
                if mtime_ns > best_mtime:
                    best_mtime = mtime_ns
                    best_path = path
                    best_system = False
        if best_path is not None:
            return Source(sid, "Claude", best_path, system=best_system)
        if fallback_sub is not None:
            return Source(sid, "Claude", fallback_sub, system=True)
        return None

    if sid.startswith("pi:"):
        raw_id = sid[3:]
        if not _is_safe_segment(raw_id):
            return None
        best_path: Optional[Path] = None
        best_mtime = -1
        for path in _scandir_files(home / ".pi/agent/sessions", (".jsonl",)):
            if _extract_pi_sid_from_filename(path) != raw_id and path.stem != raw_id:
                continue
            if path.is_symlink() or not path.is_file():
                continue
            try:
                mtime_ns = path.stat().st_mtime_ns
            except OSError:
                continue
            if mtime_ns > best_mtime:
                best_mtime = mtime_ns
                best_path = path
        if best_path is not None:
            return Source(sid, "Pi", best_path)
        return None

    if sid.startswith("codem:"):
        raw_id = sid[6:]
        if not _is_safe_segment(raw_id):
            return None
        codem_dir = home / ".codem/sessions"
        if not codem_dir.is_dir():
            return None
        best_path: Optional[Path] = None
        best_mtime = -1
        try:
            with os.scandir(str(codem_dir)) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    cand = Path(entry.path) / f"{raw_id}.jsonl"
                    if cand.is_symlink() or not cand.is_file() or not _is_within_dir(cand, codem_dir):
                        continue
                    try:
                        mtime_ns = cand.stat().st_mtime_ns
                    except OSError:
                        continue
                    if mtime_ns > best_mtime:
                        best_mtime = mtime_ns
                        best_path = cand
        except OSError:
            return None
        return Source(sid, "CodeM", best_path) if best_path is not None else None

    if sid.startswith("trae-summary:"):
        raw_id = sid[13:]
        if not _is_safe_segment(raw_id):
            return None
        trae_dir = home / ".trae-cn/memory/projects"
        if not trae_dir.is_dir():
            return None
        parts: list[Path] = []
        target_name = f"session_memory_{raw_id}.jsonl"
        for path in _scandir_files(trae_dir, (".jsonl",)):
            if path.name == target_name and not path.is_symlink() and path.is_file():
                parts.append(path)
        if not parts:
            return None
        parts.sort(key=lambda p: p.parent.name)
        return Source(sid, "Trae CN", parts[0], parts=tuple(parts[1:]))

    if sid.startswith("t3:"):
        raw_id = sid[3:]
        t3 = home / ".t3/userdata/statev2.sqlite"
        if t3.is_file() and not t3.is_symlink():
            for tid, title, msgs in _load_t3_threads_cached(t3):
                if tid == raw_id:
                    return Source(sid, "T3 Code", t3, title, inline=msgs)
        return None

    if ":" in sid or not _is_safe_segment(sid):
        return None

    store = _get_cached_session_store(home)
    _, rows = store._query_db_rows()
    row = rows.get(sid, {})
    if row:
        pid = str(row.get("parent_conversation_id") or "").strip()
        is_system = bool((pid and pid in rows) or _classify_session_row(row)[0] != "human")
    else:
        is_system = False

    best_app = ""
    best_path = None
    best_mtime = -1
    for app_sub, brain in store._discover_brain_roots():
        cand_dir = brain / sid
        if not cand_dir.is_dir() or not _is_within_dir(cand_dir, brain):
            continue
        t_path = cand_dir / ".system_generated" / "logs" / "transcript.jsonl"
        if t_path.is_symlink() or not t_path.is_file() or not _is_within_dir(t_path, cand_dir):
            continue
        try:
            mtime_ns = t_path.stat().st_mtime_ns
        except OSError:
            continue
        if mtime_ns > best_mtime:
            best_mtime = mtime_ns
            best_path = t_path
            best_app = app_sub
    if best_path is not None:
        return Source(
            sid,
            "Antigravity CLI" if best_app.endswith("-cli") else "Antigravity",
            best_path,
            row.get("title") or "",
            is_system,
            int(row.get("mtime") or 0),
        )

    pref_app = str(row.get("source_app") or "")
    app_order = [pref_app, *(s for s in APP_SUBDIRS if s != pref_app)] if pref_app in APP_SUBDIRS else list(APP_SUBDIRS)
    for app_sub in app_order:
        conv_dir = store.gemini_dir / app_sub / "conversations"
        conv_path = conv_dir / f"{sid}.db"
        if conv_path.is_symlink() or not conv_path.is_file() or not _is_within_dir(conv_path, conv_dir):
            continue
        preview = (row.get("preview") or "").strip()
        if _is_noise_user_text(preview) or preview.startswith("<SYSTEM_MESSAGE>"):
            preview = ""
        return Source(
            sid,
            "Antigravity CLI" if app_sub.endswith("-cli") else "Antigravity",
            conv_path,
            row.get("title") or "",
            is_system,
            int(row.get("mtime") or 0),
            (("user", preview, ""),),
        )
    return None


def _parse_fingerprint_stat(fp: str) -> Optional[tuple[int, int]]:
    core = fp.removeprefix("partial:")
    if core.startswith("inline:"):
        return None
    parts = core.split(":")
    if len(parts) == 4 and parts[2].isdigit() and parts[3].isdigit():
        return int(parts[2]), int(parts[3])
    return None


def _first_turn(turn: Optional[int], total: int) -> int:
    """Resolve a live link against the same snapshot used to read its messages."""
    return max(1, total if turn is None else min(turn, total))


def _turn_count(view: str) -> int:
    return {"turn": 1, "pair": 2}.get(view, 20)


def native_thread_title(source: Source, messages: list) -> str:
    """Use the same scrubbed conversation title on every surface."""
    first = next((m[2] for m in messages if m[1] in ("user", "intent")), "")
    return " ".join(scrub_sensitive_text(source.title or first).split())[:160]


def _thread_links(home: Path, sid: str) -> dict:
    try:
        return {"links": linked_matters(home, sid)}
    except (OSError, ValueError, sqlite3.Error):
        return {"links": [], "linksUnavailable": True}


def _read_native_thread(
    home: Path, source: Source, turn: Optional[int], *, ready: bool, verify_source: bool = False,
    view: str = "",
) -> Optional[dict]:
    if source.path.is_symlink() or not source.path.is_file():
        return None
    try:
        stat = source.path.stat()
        messages, system, bad = read_messages(source, verify_source=verify_source)
    except (OSError, ValueError, UnicodeError, *_subprocess_exc_types()):
        return None
    used_partial = False
    if not messages and source.first_question and not _is_noise_user_text(source.first_question):
        messages = [(1, "user", scrub_sensitive_text(source.first_question), "")]
        system = source.system
        used_partial = True
    title = native_thread_title(source, messages)
    if not title and system and messages:
        title = source.app + " · " + datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
    updated = int(
        next((ts for m in reversed(messages) if (ts := parse_iso_timestamp(m[3]))), 0)
        or source.updated
        or stat.st_mtime
    )
    if updated > 10**10:
        updated //= 1000
    total_turns = messages[-1][0] if messages else 0
    first_turn = _first_turn(turn, total_turns)
    reviewing = view == "review" and not system and source.app != "Trae CN"
    stop = first_turn + _turn_count(view)
    page_messages = [] if reviewing else [
        {"turn": t_idx, "role": role, "body": body, "stamp": stamp}
        for t_idx, role, body, stamp in messages
        if first_turn <= t_idx < stop
    ]
    item = {
        "id": source.id,
        "app": source.app,
        "title": title,
        "updated": updated,
        "turns": total_turns,
        "system": int(system),
        "partial": int(source.app != "T3 Code" and (bool(source.inline) or used_partial)),
        "summaries": int(source.app == "Trae CN"),
    }
    result = {
        "ready": ready,
        "live": True,
        "item": item,
        "first": first_turn,
        "messages": page_messages,
        **({} if view == "pair" else _thread_links(home, source.id)),
    }
    if reviewing:
        from .session_review import review_turns
        result["reviewTurns"] = review_turns(messages)
    if bad:
        result["malformed"] = bad
    return result


def verified_native_item(home: Path, sid: str, turn: int) -> Optional[dict]:
    """Read an exact, visible local input for a link when the archive is behind."""
    try:
        source = _find_native_source(home, sid)
        if (not source or source.id != sid or source.system or source.inline or source.path.is_symlink()
                or not _is_within_dir(source.path, home)):
            return None
        thread = _read_native_thread(home, source, turn, ready=False, verify_source=True)
        if not thread or thread.get("malformed"):
            return None
        item = thread["item"]
        if item["system"] or item["partial"] or item["summaries"]:
            return None
        if any(m["turn"] == turn and m["role"] == "user" for m in thread["messages"]):
            return item
    except (OSError, sqlite3.Error, ValueError, RecursionError) as exc:
        _LOG.debug("Cannot verify native turn (%s)", type(exc).__name__)
    return None


def browse(
    home: Path,
    *,
    query: str = "",
    system: bool = False,
    app: str = "",
    offset: int = 0,
    sid: str = "",
    turn: Optional[int] = 1,
    view: str = "",
) -> dict:
    path = archive_path(home)
    if sid:
        if path.exists():
            with closing(read_native(path)) as con:
                con.row_factory = sqlite3.Row
                if view == "review":
                    # Conversation metadata and review rows must share a snapshot.
                    con.execute("BEGIN")
                row = con.execute(
                    "SELECT id,app,title,updated,turns,system,fingerprint,malformed,"
                    "(app!='T3 Code' AND (fingerprint LIKE 'inline:%' OR fingerprint LIKE 'partial:%')) AS partial, "
                    "(app='Trae CN') AS summaries FROM conversations WHERE id=?",
                    (sid,),
                ).fetchone()
                if row is not None:
                    fp = str(row["fingerprint"] or "")
                    row_malformed = int(row["malformed"] or 0)
                    item = {
                        k: row[k]
                        for k in ("id", "app", "title", "updated", "turns", "system", "partial", "summaries")
                    }
                    if not sid.startswith(("t3:", "trae-summary:")):
                        live_src = _find_native_source(home, sid)
                        if (
                            live_src is not None
                            and not live_src.inline
                            and not live_src.path.is_symlink()
                            and live_src.path.is_file()
                        ):
                            try:
                                st = live_src.path.stat()
                            except OSError:
                                st = None
                            fp_stat = _parse_fingerprint_stat(fp)
                            if st is not None and (
                                fp_stat is None
                                or int(st.st_mtime_ns) != fp_stat[0]
                                or int(st.st_size) != fp_stat[1]
                            ):
                                live_thread = _read_native_thread(home, live_src, turn, ready=True, view=view)
                                if (
                                    live_thread is not None
                                    and (live_thread["item"]["turns"] > 0 or item["turns"] == 0)
                                    and not (
                                        live_thread.get("malformed")
                                        and live_thread["item"]["turns"] < item["turns"]
                                    )
                                ):
                                    return live_thread
                    first = _first_turn(turn, item["turns"] or 0)
                    reviewing = view == "review" and not item["system"] and not item["summaries"]
                    rows = () if reviewing else con.execute(
                        "SELECT turn,role,body,stamp FROM messages WHERE session=? AND turn>=? AND turn<? ORDER BY pos",
                        (sid, first, first + _turn_count(view)),
                    )
                    res = {
                        "ready": True,
                        "item": item,
                        "first": first,
                        "messages": [dict(r) for r in rows],
                        **({} if view == "pair" else _thread_links(home, sid)),
                    }
                    if reviewing:
                        from .session_review import review_turns
                        res["reviewTurns"] = review_turns(con.execute(
                            "SELECT turn,role,body,stamp FROM messages WHERE session=? ORDER BY pos", (sid,),
                        ))
                    if row_malformed:
                        res["malformed"] = row_malformed
                    return res
        live_src = _find_native_source(home, sid)
        if live_src is not None:
            live_thread = _read_native_thread(home, live_src, turn, ready=path.exists(), view=view)
            if live_thread is not None:
                return live_thread
        return {"ready": path.exists(), "item": None}
    if not path.exists():
        return {"ready": False, "items": [], "total": 0, "apps": []}
    with closing(read_native(path)) as con:
        con.row_factory = sqlite3.Row
        params = {"system": int(system), "app": app, "q": query.strip().lower(), "offset": max(0, offset)}
        match = "NULL"
        where = "system=:system AND (:app='' OR app=:app) AND turns>0"
        if params["q"]:
            match = "(SELECT min(turn) FROM messages WHERE session=c.id AND instr(lower(body),:q)>0)"
            where += " AND (instr(lower(title),:q)>0 OR hit IS NOT NULL)"
        rows = con.execute(
            f"""SELECT id,app,title,updated,turns,(app='Trae CN') AS summaries,{match} AS hit,count(*) OVER() AS total
                              FROM conversations c WHERE {where} ORDER BY updated DESC,id LIMIT 60 OFFSET :offset""",
            params,
        ).fetchall()
        apps = [
            r[0]
            for r in con.execute(
                "SELECT DISTINCT app FROM conversations WHERE system=? AND turns>0 ORDER BY app",
                (int(system),),
            )
        ]
        return {
            "ready": True,
            "items": [dict(r) for r in rows],
            "total": rows[0]["total"] if rows else 0,
            "apps": apps,
        }


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(prog="backread sync-sessions", description="Import local conversation text into a private archive")
    parser.add_argument("--dry-run", action="store_true", help="Count available sources without writing")
    if parser.parse_args().dry_run:
        from collections import Counter

        print(json.dumps(Counter({s.id: s.app for s in sources(Path.home())}.values())))
    else:
        report = sync_archive(Path.home())
        print(json.dumps(report, ensure_ascii=False))
        raise SystemExit(int(bool(report["failures"])))
