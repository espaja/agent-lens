"""Local, incremental conversation archive. Native agent stores are always read-only."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from contextlib import closing, ExitStack
from datetime import datetime
from pathlib import Path
from typing import Iterator, NamedTuple, Optional

from .external_sessions import _find_codex_state_db, _is_noise_user_text, _extract_pi_sid_from_filename
from .matter_ledger.policy import resolve_xdg_paths
from .parse_cache import cache_get, cache_put, file_stat_sig, is_path_under_home
from .schema import scrub_sensitive_text, parse_iso_timestamp
from .session_store import SessionStore

_LOG = logging.getLogger(__name__)
_SOURCES_CACHE_LOCK = threading.Lock()
_CODEX_META_CACHE: dict[str, tuple[tuple, dict[str, tuple]]] = {}
_T3_THREADS_CACHE: dict[str, tuple[tuple, tuple[tuple[str, object, tuple], ...]]] = {}
_SESSION_STORE_CACHE: dict[str, SessionStore] = {}
_DIR_SCAN_CACHE: dict[tuple[str, tuple[str, ...]], tuple[int, int, int, tuple[str, ...], tuple[Path, ...]]] = {}
_MAX_SOURCES_CACHE = 16
_MAX_DIR_SCAN_CACHE = 2048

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
    params = "?mode=ro" if Path(str(path) + "-wal").exists() else "?mode=ro&immutable=1"
    return sqlite3.connect(path.as_uri() + params, uri=True)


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


def _get_cached_session_store(home: Path) -> SessionStore:
    key = str(home)
    with _SOURCES_CACHE_LOCK:
        store = _SESSION_STORE_CACHE.get(key)
        if store is None:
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


def lines(path: Path) -> Iterator[bytes]:
    if path.suffix != ".zst":
        with path.open("rb", buffering=1024 * 1024) as stream:
            yield from stream
        return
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


def _source_file_sigs(source: Source) -> Optional[tuple[tuple[str, int, int, int, int], ...]]:
    if source.inline:
        return None
    sigs = []
    for p in (source.path, *source.parts):
        sig = file_stat_sig(p)
        if sig is None:
            return None
        sigs.append(sig)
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
    sigs: Optional[tuple[tuple[str, int, int, int, int], ...]],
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
            "v1",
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


def read_messages(source: Source, *, cache_home: Optional[Path] = None):
    """Select visible text only. Never ingest system prompts, reasoning or tool payloads."""
    if source.inline:
        inline_id_key = (source.app, bool(source.system), id(source.inline))
        with _READ_MESSAGES_CACHE_LOCK:
            in_hit = _INLINE_MESSAGES_CACHE.get(inline_id_key)
        if in_hit is not None and (in_hit[0] is source.inline or in_hit[0] == source.inline):
            return list(in_hit[1]), in_hit[2], in_hit[3]

    sigs = _source_file_sigs(source)
    cache_key = (source.app, bool(source.system), sigs) if sigs is not None else None
    if cache_key is not None:
        with _READ_MESSAGES_CACHE_LOCK:
            hit = _READ_MESSAGES_CACHE.get(cache_key)
        if hit is not None:
            return list(hit[0]), hit[1], hit[2]

    eff_cache_home = _resolve_parse_cache_home(source, cache_home) if sigs is not None else None
    disk_key = (
        f"{source.app}|{int(bool(source.system))}|" + "|".join(s[0] for s in sigs)
        if sigs is not None
        else ""
    )
    if eff_cache_home is not None and sigs is not None:
        disk_hit = cache_get(eff_cache_home, "archive_msgs", "v1", disk_key, sigs)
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
        not source.inline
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
                    ),
                )
                final_cache_key = (app, bool(source.system), final_sigs)
            else:
                final_sigs = None
                final_cache_key = None
    elif not source.inline:
        _consume_stream(lines(source.path))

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


def browse(
    home: Path,
    *,
    query: str = "",
    system: bool = False,
    app: str = "",
    offset: int = 0,
    sid: str = "",
    turn: int = 1,
) -> dict:
    path = archive_path(home)
    if not path.exists():
        return {"ready": False, "items": [], "total": 0, "apps": []}
    with closing(read_native(path)) as con:
        con.row_factory = sqlite3.Row
        if sid:
            item = con.execute(
                "SELECT id,app,title,updated,turns,system,(app!='T3 Code' AND (fingerprint LIKE 'inline:%' OR fingerprint LIKE 'partial:%')) AS partial, (app='Trae CN') AS summaries FROM conversations WHERE id=?",
                (sid,),
            ).fetchone()
            if not item:
                return {"ready": True, "item": None}
            first = max(1, min(turn, item["turns"]))
            rows = con.execute(
                "SELECT turn,role,body,stamp FROM messages WHERE session=? AND turn>=? AND turn<? ORDER BY pos",
                (sid, first, first + 20),
            )
            return {
                "ready": True,
                "item": dict(item),
                "first": first,
                "messages": [dict(r) for r in rows],
                "links": linked_matters(home, sid),
            }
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
    parser = argparse.ArgumentParser(prog="backread sync-sessions", description="Import local conversation text into a private archive")
    parser.add_argument("--dry-run", action="store_true", help="Count available sources without writing")
    if parser.parse_args().dry_run:
        from collections import Counter

        print(json.dumps(Counter({s.id: s.app for s in sources(Path.home())}.values())))
    else:
        report = sync_archive(Path.home())
        print(json.dumps(report, ensure_ascii=False))
        raise SystemExit(int(bool(report["failures"])))
