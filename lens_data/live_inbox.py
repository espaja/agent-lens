"""Opt-in Durable Inbox consumer and strictly read-only live observation reader.

Zero files, directories, or SQLite databases are created unless ingestion is
explicitly triggered with pending files present.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import pathlib
import re
import secrets
import sqlite3
import stat
import sys
import threading
import time
from contextlib import closing
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, TypeVar

_T = TypeVar("_T")

from .process_utils import get_boot_id, pid_is_alive, proc_matches_and_alive
from .runtime_paths import resolve_agent_lens_home
from .observation import MAX_OBSERVATION_BYTES, canonical_session_key, normalize_observation
from .schema import ts_to_iso

MAX_BATCH_FILES = 200
MAX_QUARANTINE_FILES = 50
MAX_RETAINED_EVENTS = 2000
STALE_LIVE_TTL_SEC = 180.0
RECENT_LIVE_TTL_SEC = 1800.0
_EVENT_ORDER = (
    "COALESCE(occurred_ts, received_ts) DESC, COALESCE(source_sequence, -1) DESC, "
    "received_ts DESC, observation_id DESC"
)
_PROMPT_STARTS = frozenset(("permission_request", "permission_notification", "ui_prompt_start"))
_PROMPT_EVENTS = _PROMPT_STARTS | {
    "ui_prompt_end", "permission_denied", "human_intervention", "turn_stop",
    "session_start", "session_end", "tool_end", "tool_failure",
}
_LOG = logging.getLogger(__name__)
_QUARANTINE_DIAG_RE = re.compile(r"^diag_\d+_[0-9a-f]{10}\.json$")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS live_observations (
    observation_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_instance TEXT NOT NULL DEFAULT '',
    session_key TEXT NOT NULL,
    event_type TEXT NOT NULL,
    occurred_at TEXT NOT NULL DEFAULT '',
    occurred_ts REAL,
    received_at TEXT NOT NULL,
    received_ts REAL NOT NULL,
    source_sequence INTEGER,
    request_id TEXT NOT NULL DEFAULT '',
    tool_call_id TEXT NOT NULL DEFAULT '',
    turn_id TEXT NOT NULL DEFAULT '',
    pid INTEGER,
    pid_start TEXT NOT NULL DEFAULT '',
    boot_id TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    workspace_id TEXT NOT NULL DEFAULT '',
    evidence_ref TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    command TEXT NOT NULL DEFAULT '',
    command_truncated INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_live_obs_session ON live_observations (source, session_key, received_ts DESC);
CREATE INDEX IF NOT EXISTS idx_live_obs_received ON live_observations (received_ts DESC);
CREATE TABLE IF NOT EXISTS inbox_diagnostics (
    diag_id INTEGER PRIMARY KEY AUTOINCREMENT,
    reason TEXT NOT NULL,
    byte_count INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""


def inbox_root(agent_lens_home: Optional[pathlib.Path] = None) -> pathlib.Path:
    return resolve_agent_lens_home(agent_lens_home) / "live_inbox"


def _is_safe_private_dir(path: pathlib.Path) -> bool:
    try:
        st = os.lstat(str(path))
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return False
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return False
    if (st.st_mode & 0o022) != 0:
        return False
    return True


def _is_safe_existing_or_absent_dir(path: pathlib.Path) -> bool:
    """Return True if path does not exist yet (even as a dangling symlink) OR is a safe private dir."""
    try:
        os.lstat(str(path))
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return _is_safe_private_dir(path)


def _is_safe_existing_or_absent_file(path: pathlib.Path) -> bool:
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return False
    if int(st.st_nlink) > 1:
        return False
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return False
    return True


def _db_sidecar_paths(db_path: pathlib.Path) -> Tuple[pathlib.Path, ...]:
    base = str(db_path)
    return (
        db_path,
        pathlib.Path(base + "-wal"),
        pathlib.Path(base + "-shm"),
        pathlib.Path(base + "-journal"),
    )


def _open_safe_dir_fd(path: pathlib.Path) -> Optional[int]:
    if not _is_safe_private_dir(path):
        return None
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            os.close(fd)
            return None
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            os.close(fd)
            return None
        if (st.st_mode & 0o022) != 0:
            os.close(fd)
            return None
        return fd
    except OSError:
        os.close(fd)
        return None


def _ensure_safe_subdir(parent_dir: pathlib.Path, name: str) -> Optional[pathlib.Path]:
    parent_fd = _open_safe_dir_fd(parent_dir)
    if parent_fd is None:
        return None
    sub = parent_dir / name
    try:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError as exc:
            _ = exc
        except OSError:
            return None
        sub_fd = _open_safe_dir_fd(sub)
        if sub_fd is None:
            return None
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(sub_fd, 0o700)
        except OSError as exc:
            _LOG.debug("Subdir fchmod skipped for %s: %s", name, exc)
        finally:
            os.close(sub_fd)
        return sub if _is_safe_private_dir(sub) else None
    finally:
        os.close(parent_fd)


def _db_file_sig(db_path: pathlib.Path) -> Optional[Tuple[int, int, int, bytes]]:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = -1
    try:
        fd = os.open(str(db_path), flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or int(st.st_nlink) > 1:
            return None
        header = os.pread(fd, 28, 0) if hasattr(os, "pread") else os.read(fd, 28)
        change_counter = header[24:28] if len(header) >= 28 else b""
        return int(st.st_ino), int(st.st_mtime_ns), int(st.st_size), change_counter
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError as exc:
                _ = exc


def _has_active_wal_frames(db_path: pathlib.Path) -> bool:
    wal = pathlib.Path(str(db_path) + "-wal")
    try:
        st = os.lstat(str(wal))
        return stat.S_ISREG(st.st_mode) and int(st.st_size) > 0
    except OSError:
        return False


def _has_wal_or_shm(db_path: pathlib.Path) -> bool:
    for sfx in ("-wal", "-shm"):
        try:
            os.lstat(str(db_path) + sfx)
            return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def _validate_ro_db_paths(db_path: pathlib.Path) -> bool:
    """Validate db_path exists safely; returns False if absent, raises sqlite3.OperationalError if unsafe."""
    try:
        st = os.lstat(str(db_path))
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise sqlite3.OperationalError(f"cannot_stat_db: {exc}") from exc
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode) or int(st.st_nlink) > 1:
        raise sqlite3.OperationalError("db_path_not_safe_regular_file")
    for sidecar in _db_sidecar_paths(db_path)[1:]:
        if not _is_safe_existing_or_absent_file(sidecar):
            raise sqlite3.OperationalError(f"unsafe_db_sidecar:{sidecar.name}")
    return True


def _connect_ro_uri(db_path: pathlib.Path, uri_suffix: str) -> sqlite3.Connection:
    c = sqlite3.connect(
        db_path.as_uri() + uri_suffix,
        uri=True,
        timeout=2.0,
        isolation_level=None,
    )
    try:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=ON;")
        c.execute("PRAGMA busy_timeout=2000;")
        c.execute("BEGIN DEFERRED;")
        return c
    except Exception:
        c.close()
        raise


def open_readonly_sqlite(db_path: pathlib.Path) -> Optional[sqlite3.Connection]:
    """Shared strictly read-only SQLite snapshot opener safe under WAL concurrency and zero-sidecar idle reads."""
    if not _validate_ro_db_paths(db_path):
        return None
    if not _has_wal_or_shm(db_path):
        conn = _connect_ro_uri(db_path, "?mode=ro&immutable=1")
        if not _has_wal_or_shm(db_path):
            return conn
        conn.close()
    return _connect_ro_uri(db_path, "?mode=ro")


def with_readonly_sqlite_snapshot(
    db_path: pathlib.Path,
    reader_fn: Callable[[sqlite3.Connection], _T],
) -> Tuple[bool, Optional[_T]]:
    """Run reader_fn against a verified consistent read-only SQLite snapshot.

    Returns (exists, result). When the DB is cleanly closed (no -wal/-shm sidecars), runs under
    `?mode=ro&immutable=1` (creating zero sidecars and working in 0o500 dirs) and verifies post-read
    that neither `-wal`/`-shm` appeared nor the DB inode/mtime/size/SQLite change counter changed;
    if a writer appeared mid-read, transparently discards the result and re-runs under WAL-safe `?mode=ro`.
    """
    for attempt in range(2):
        if not _validate_ro_db_paths(db_path):
            return False, None

        if not _has_wal_or_shm(db_path):
            before_sig = _db_file_sig(db_path)
            if before_sig is not None:
                try:
                    with closing(_connect_ro_uri(db_path, "?mode=ro&immutable=1")) as conn:
                        res = reader_fn(conn)
                    if not _has_wal_or_shm(db_path) and _db_file_sig(db_path) == before_sig:
                        return True, res
                except sqlite3.DatabaseError as exc:
                    _LOG.debug("Immutable read-only snapshot invalidated by concurrent writer on %s: %s", db_path.name, exc)

        if not _validate_ro_db_paths(db_path):
            return False, None
        try:
            with closing(_connect_ro_uri(db_path, "?mode=ro")) as conn:
                return True, reader_fn(conn)
        except sqlite3.OperationalError:
            if attempt == 0 and not _has_wal_or_shm(db_path):
                continue
            raise
    return False, None


def _read_regular_file_bounded(
    name: str, *, dir_fd: int, max_bytes: int, expected: Optional[os.stat_result] = None,
) -> Tuple[Optional[bytes], int, str]:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        return None, 0, f"open_rejected:{exc.errno}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, 0, "not_regular_file"
        if expected is not None and st != expected:
            return None, 0, "changed_file"
        size = int(st.st_size)
        if size > max_bytes:
            return None, size, "oversized_payload"
        chunks: List[bytes] = []
        total = 0
        while total <= max_bytes:
            buf = os.read(fd, max_bytes + 1 - total)
            if not buf:
                break
            chunks.append(buf)
            total += len(buf)
        if total > max_bytes:
            return None, total, "oversized_payload"
        if expected is not None and (total != size or os.fstat(fd).st_ctime_ns != st.st_ctime_ns):
            return None, total, "changed_file"
        data = b"".join(chunks)
        return data, len(data), ""
    finally:
        os.close(fd)


def _prune_quarantine(quarantine_dir: pathlib.Path) -> None:
    """Prune ONLY positively identified Backread diagnostic files via dir_fd."""
    dir_fd = _open_safe_dir_fd(quarantine_dir)
    if dir_fd is None:
        return
    try:
        try:
            names = sorted(
                (n for n in os.listdir(dir_fd) if _QUARANTINE_DIAG_RE.fullmatch(n)),
                reverse=True,
            )
        except OSError:
            return
        for stale_name in names[MAX_QUARANTINE_FILES:]:
            try:
                st = os.lstat(stale_name, dir_fd=dir_fd)
                if stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                    os.unlink(stale_name, dir_fd=dir_fd)
            except OSError:
                continue
    finally:
        os.close(dir_fd)


def _record_quarantine_diagnostic(
    quarantine_dir: pathlib.Path,
    *,
    reason: str,
    byte_count: int,
    digest: str,
) -> None:
    """Persist only a scrubbed diagnostic digest in validated quarantine/ (no raw secret retention)."""
    safe_q = _ensure_safe_subdir(quarantine_dir.parent, quarantine_dir.name)
    if safe_q is None:
        return
    dir_fd = _open_safe_dir_fd(safe_q)
    if dir_fd is None:
        return
    try:
        stamp = time.time_ns() // 1000
        out_name = f"diag_{stamp}_{digest[:10]}.json"
        body = (
            json.dumps(
                {
                    "reason": reason,
                    "byteCount": int(byte_count),
                    "sha256": digest,
                    "quarantinedAt": ts_to_iso(time.time()),
                },
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(out_name, flags, 0o600, dir_fd=dir_fd)
            try:
                os.write(fd, body)
            finally:
                os.close(fd)
        except OSError as exc:
            _LOG.debug("Quarantine diagnostic write skipped: %s", exc)
    finally:
        os.close(dir_fd)
    _prune_quarantine(safe_q)


@contextlib.contextmanager
def _consumer_lock(root: pathlib.Path) -> Iterator[bool]:
    lock_path = root / ".consumer.lock"
    if not _is_safe_existing_or_absent_file(lock_path):
        yield False
        return
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError:
        yield False
        return
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            yield False
            return
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield True
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as exc:
            _LOG.debug("Inbox consumer unlock skipped: %s", exc)
        os.close(fd)


def _open_rw_db(db_path: pathlib.Path) -> sqlite3.Connection:
    for p in _db_sidecar_paths(db_path):
        if not _is_safe_existing_or_absent_file(p):
            raise OSError(f"Unsafe inbox database file path: {p.name}")
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.executescript(_SCHEMA_SQL)
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(live_observations)").fetchall()}
    if "occurred_ts" not in cols:
        conn.execute("ALTER TABLE live_observations ADD COLUMN occurred_ts REAL;")
    if "command_truncated" not in cols:
        conn.execute("ALTER TABLE live_observations ADD COLUMN command_truncated INTEGER NOT NULL DEFAULT 0;")
    return conn


def consume_live_inbox(
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
    max_batch: int = MAX_BATCH_FILES,
) -> Dict[str, Any]:
    """Drain pending/ into processing/, commit valid observations to events.db, and isolate poison pills.

    No-op (creates nothing) when `live_inbox` does not exist or has no claimable files.
    Refuses immediately if any inbox directory or database file is symlinked or unsafe.
    """
    root = inbox_root(agent_lens_home)
    pending_dir = root / "pending"
    processing_dir = root / "processing"
    quarantine_dir = root / "quarantine"
    db_path = root / "events.db"

    try:
        os.lstat(str(root))
    except FileNotFoundError:
        return {"ok": True, "ingested": 0, "quarantined": 0, "duplicates": 0}
    except OSError:
        return {"ok": False, "error": "unsafe_inbox_dir", "ingested": 0, "quarantined": 0, "duplicates": 0}

    if not _is_safe_private_dir(root):
        return {"ok": False, "error": "unsafe_inbox_dir", "ingested": 0, "quarantined": 0, "duplicates": 0}

    for sub in (pending_dir, processing_dir, quarantine_dir):
        if not _is_safe_existing_or_absent_dir(sub):
            return {"ok": False, "error": "unsafe_inbox_dir", "ingested": 0, "quarantined": 0, "duplicates": 0}

    for db_cand in _db_sidecar_paths(db_path):
        if not _is_safe_existing_or_absent_file(db_cand):
            return {"ok": False, "error": "unsafe_inbox_db", "ingested": 0, "quarantined": 0, "duplicates": 0}

    # Fast zero-side-effect bailout when neither pending nor processing has JSON files
    has_proc_files = _count_json_files(processing_dir) > 0
    has_pend_files = _count_json_files(pending_dir) > 0
    if not has_proc_files and not has_pend_files:
        return {"ok": True, "ingested": 0, "quarantined": 0, "duplicates": 0}

    with _consumer_lock(root) as locked:
        if not locked:
            return {"ok": False, "error": "unsafe_inbox_lock", "ingested": 0, "quarantined": 0, "duplicates": 0}

        # Re-validate directories inside lock
        for sub in (pending_dir, processing_dir, quarantine_dir):
            if not _is_safe_existing_or_absent_dir(sub):
                return {"ok": False, "error": "unsafe_inbox_dir", "ingested": 0, "quarantined": 0, "duplicates": 0}

        eff_batch = max(1, int(max_batch))
        safe_proc = _ensure_safe_subdir(root, "processing")
        if safe_proc is None:
            return {"ok": False, "error": "unsafe_inbox_dir", "ingested": 0, "quarantined": 0, "duplicates": 0}

        proc_fd = _open_safe_dir_fd(safe_proc)
        if proc_fd is None:
            return {"ok": False, "error": "unsafe_inbox_dir", "ingested": 0, "quarantined": 0, "duplicates": 0}

        claimed_names: List[str] = []
        pre_bad_rows: List[Tuple[str, int, str]] = []
        try:
            try:
                existing_proc = sorted(
                    n for n in os.listdir(proc_fd) if n.endswith(".json") and not n.startswith(".")
                )
            except OSError:
                existing_proc = []
            claimed_names.extend(existing_proc[:eff_batch])

            if len(claimed_names) < eff_batch and pending_dir.exists():
                pend_fd = _open_safe_dir_fd(pending_dir)
                if pend_fd is None:
                    return {"ok": False, "error": "unsafe_inbox_dir", "ingested": 0, "quarantined": 0, "duplicates": 0}
                try:
                    try:
                        pend_names = sorted(
                            n for n in os.listdir(pend_fd) if n.endswith(".json") and not n.startswith(".")
                        )
                    except OSError:
                        pend_names = []
                    for src_name in pend_names:
                        if len(claimed_names) + len(pre_bad_rows) >= eff_batch:
                            break
                        try:
                            lst = os.lstat(src_name, dir_fd=pend_fd)
                        except OSError:
                            continue
                        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                            reason = "symlink_rejected" if stat.S_ISLNK(lst.st_mode) else "not_regular_file"
                            digest = hashlib.sha256(src_name.encode("utf-8")).hexdigest()
                            pre_bad_rows.append((reason, 0, digest))
                            try:
                                os.unlink(src_name, dir_fd=pend_fd)
                            except OSError as exc:
                                _LOG.debug("Pending invalid entry cleanup skipped: %s", exc)
                            continue
                        safe_tail = (
                            src_name
                            if len(src_name.encode("utf-8", errors="replace")) <= 120
                            else hashlib.sha256(src_name.encode("utf-8", errors="replace")).hexdigest()[:24] + ".json"
                        )
                        dst_name = f"claim_{os.getpid()}_{time.time_ns()}_{secrets.token_hex(4)}_{safe_tail}"
                        try:
                            # Exclusive non-overwriting claim via link+unlink on validated dir_fds
                            os.link(src_name, dst_name, src_dir_fd=pend_fd, dst_dir_fd=proc_fd)
                            try:
                                os.unlink(src_name, dir_fd=pend_fd)
                            except OSError:
                                try:
                                    os.unlink(dst_name, dir_fd=proc_fd)
                                except OSError as exc:
                                    _LOG.debug("Claim rollback unlink skipped: %s", exc)
                                continue
                            claimed_names.append(dst_name)
                        except OSError as exc:
                            _LOG.debug("Pending claim skipped for %s: %s", src_name, exc)
                            continue
                finally:
                    os.close(pend_fd)

            if not claimed_names and not pre_bad_rows:
                return {"ok": True, "ingested": 0, "quarantined": 0, "duplicates": 0}

            valid_rows: List[Tuple[str, Dict[str, Any], float, int, str]] = []
            bad_rows: List[Tuple[str, str, int, str]] = []

            for cname in claimed_names[:eff_batch]:
                bcount = 0
                digest = hashlib.sha256(cname.encode("utf-8", errors="replace")).hexdigest()
                try:
                    raw_bytes, bcount, read_err = _read_regular_file_bounded(cname, dir_fd=proc_fd, max_bytes=MAX_OBSERVATION_BYTES)
                    if read_err or raw_bytes is None:
                        bad_rows.append((cname, read_err or "read_error", bcount, digest))
                        continue
                    digest = hashlib.sha256(raw_bytes).hexdigest()
                    try:
                        parsed = json.loads(raw_bytes.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError, RecursionError, TypeError):
                        bad_rows.append((cname, "malformed_json", bcount, digest))
                        continue
                    now_ts = time.time()
                    norm, norm_err = normalize_observation(parsed, received_ts=now_ts)
                    if norm_err or norm is None:
                        bad_rows.append((cname, norm_err or "schema_invalid", bcount, digest))
                        continue
                    valid_rows.append((cname, norm, now_ts, bcount, digest))
                except Exception:
                    bad_rows.append((cname, "record_processing_error", bcount, digest))

            ingested = duplicates = quarantined = 0
            committed_valid: List[str] = []
            try:
                rw_conn = _open_rw_db(db_path)
            except (OSError, sqlite3.Error):
                return {"ok": False, "error": "unsafe_inbox_db", "ingested": 0, "quarantined": 0, "duplicates": 0}

            with closing(rw_conn) as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    for cname, obs, recv_ts, bcount, digest in valid_rows:
                        proc = obs.get("process") or {}
                        conn.execute("SAVEPOINT row_sp;")
                        try:
                            cur = conn.execute(
                                """INSERT OR IGNORE INTO live_observations (
                                    observation_id, source, source_instance, session_key, event_type,
                                    occurred_at, occurred_ts, received_at, received_ts, source_sequence,
                                    request_id, tool_call_id, turn_id, pid, pid_start, boot_id,
                                    cwd, workspace_id, evidence_ref, tool, summary, command, command_truncated
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                (
                                    obs["observationId"],
                                    obs["source"],
                                    obs["sourceInstance"],
                                    obs["sessionKey"],
                                    obs["eventType"],
                                    obs["occurredAt"],
                                    obs.get("occurredTs"),
                                    obs["receivedAt"],
                                    recv_ts,
                                    obs["sourceSequence"],
                                    obs["requestId"],
                                    obs["toolCallId"],
                                    obs["turnId"],
                                    proc.get("pid"),
                                    proc.get("startIdentity", ""),
                                    proc.get("bootIdentity", ""),
                                    obs["cwd"],
                                    obs["workspaceId"],
                                    obs["evidenceRef"],
                                    obs["tool"],
                                    obs["summary"],
                                    obs["command"],
                                    1 if obs.get("commandTruncated") else 0,
                                ),
                            )
                            conn.execute("RELEASE SAVEPOINT row_sp;")
                            committed_valid.append(cname)
                            if int(cur.rowcount or 0) > 0:
                                ingested += 1
                            else:
                                duplicates += 1
                        except (sqlite3.Error, OverflowError, ValueError):
                            conn.execute("ROLLBACK TO SAVEPOINT row_sp;")
                            conn.execute("RELEASE SAVEPOINT row_sp;")
                            bad_rows.append((cname, "db_bind_error", bcount, digest))

                    for reason, bcount, digest in pre_bad_rows:
                        conn.execute(
                            "INSERT INTO inbox_diagnostics (reason, byte_count, sha256, created_at) VALUES (?, ?, ?, ?)",
                            (reason, bcount, digest, ts_to_iso(time.time())),
                        )
                        quarantined += 1

                    for _cn, reason, bcount, digest in bad_rows:
                        conn.execute(
                            "INSERT INTO inbox_diagnostics (reason, byte_count, sha256, created_at) VALUES (?, ?, ?, ?)",
                            (reason, bcount, digest, ts_to_iso(time.time())),
                        )
                        quarantined += 1

                    _prune_observations(conn)
                    conn.execute(
                        """DELETE FROM inbox_diagnostics WHERE diag_id NOT IN (
                            SELECT diag_id FROM inbox_diagnostics ORDER BY diag_id DESC LIMIT 100
                        )"""
                    )
                    conn.execute("COMMIT;")
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

            # Unlink claimed files from validated proc_fd only AFTER SQLite commit succeeds
            for cname in committed_valid:
                try:
                    os.unlink(cname, dir_fd=proc_fd)
                except OSError as exc:
                    _LOG.debug("Claimed file unlink skipped: %s", exc)
            for reason, bcount, digest in pre_bad_rows:
                _record_quarantine_diagnostic(quarantine_dir, reason=reason, byte_count=bcount, digest=digest)
            for cname, reason, bcount, digest in bad_rows:
                _record_quarantine_diagnostic(quarantine_dir, reason=reason, byte_count=bcount, digest=digest)
                try:
                    os.unlink(cname, dir_fd=proc_fd)
                except OSError as exc:
                    _LOG.debug("Quarantined source unlink skipped: %s", exc)

            return {"ok": True, "ingested": ingested, "quarantined": quarantined, "duplicates": duplicates}
        finally:
            os.close(proc_fd)


def _count_json_files(directory: pathlib.Path) -> int:
    dir_fd = _open_safe_dir_fd(directory)
    if dir_fd is None:
        return 0
    try:
        return sum(1 for n in os.listdir(dir_fd) if n.endswith(".json") and not n.startswith("."))
    except OSError:
        return 0
    finally:
        os.close(dir_fd)


def read_live_inbox_status(*, agent_lens_home: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    """Strictly read-only health summary of the opt-in Durable Inbox."""
    root = inbox_root(agent_lens_home)
    try:
        os.lstat(str(root))
    except OSError:
        return {
            "initialized": False,
            "pendingCount": 0,
            "processingCount": 0,
            "quarantineCount": 0,
            "storedEvents": 0,
            "path": str(root),
        }
    if not _is_safe_private_dir(root):
        return {
            "initialized": True,
            "unsafe": True,
            "pendingCount": 0,
            "processingCount": 0,
            "quarantineCount": 0,
            "storedEvents": 0,
            "path": str(root),
        }

    pending = _count_json_files(root / "pending")
    processing = _count_json_files(root / "processing")
    quarantined = _count_json_files(root / "quarantine")
    stored = 0
    try:
        exists_db, count_val = with_readonly_sqlite_snapshot(
            root / "events.db",
            lambda c: int((c.execute("SELECT COUNT(*) FROM live_observations").fetchone() or [0])[0] or 0),
        )
        stored = int(count_val or 0) if exists_db else 0
    except sqlite3.Error:
        stored = 0
    return {
        "initialized": True,
        "pendingCount": pending,
        "processingCount": processing,
        "quarantineCount": quarantined,
        "storedEvents": stored,
        "path": str(root),
    }


def _parse_ascii_positive_int(raw: Any) -> Optional[int]:
    s = str(raw or "").strip()
    if not s or not s.isascii() or not s.isdigit():
        return None
    try:
        val = int(s)
        return val if val > 0 else None
    except ValueError:
        return None


def prompt_process_status(ev: Dict[str, Any]) -> str:
    """Check a supplied process identity independently of the event age."""
    pid = ev.get("pid")
    boot_id = str(ev.get("bootId") or "")
    pid_start_int = _parse_ascii_positive_int(ev.get("pidStart"))
    pid_dead = False
    pid_verified = False
    if isinstance(pid, int) and pid > 1 and boot_id:
        if boot_id == get_boot_id():
            if pid_start_int is not None:
                if proc_matches_and_alive(
                    pid,
                    pid_start_int,
                    is_pid_alive_fn=pid_is_alive,
                    require_start_match=True,
                ):
                    pid_verified = True
                else:
                    pid_dead = True
            elif not pid_is_alive(pid):
                pid_dead = True
        else:
            pid_dead = True

    return "dead" if pid_dead else "verified" if pid_verified else "unknown"


def _event_freshness(ev: Dict[str, Any], *, now_ts: float) -> Tuple[str, float, float, float]:
    recv_ts = float(ev.get("receivedTs") or 0.0)
    occ_ts = ev.get("occurredTs")
    has_occ_ts = isinstance(occ_ts, (int, float)) and float(occ_ts) > 0.0
    event_ts = float(occ_ts) if has_occ_ts else recv_ts
    event_age_sec = max(0.0, now_ts - event_ts)
    transport_delay_sec = max(0.0, recv_ts - event_ts)

    process_status = prompt_process_status(ev)
    pid_verified = process_status == "verified"
    if process_status == "dead":
        freshness = "stale"
    elif not has_occ_ts:
        freshness = "verified" if pid_verified else "stale"
    elif event_age_sec < STALE_LIVE_TTL_SEC:
        freshness = "verified" if pid_verified else "recent"
    else:
        freshness = "stale"
    return freshness, event_age_sec, transport_delay_sec, event_ts


def _row_to_ev(r: Dict[str, Any]) -> Tuple[Tuple[str, str, str], Dict[str, Any]]:
    src = str(r["source"])
    src_inst = str(r["source_instance"] or "").strip() or src
    raw_sk = str(r["session_key"])
    canon_sk = canonical_session_key(src, raw_sk, source_instance=src_inst)
    occ_ts = r.get("occurred_ts")
    if occ_ts is None and r.get("occurred_at"):
        from .schema import parse_iso_timestamp
        occ_ts = parse_iso_timestamp(r.get("occurred_at"))
    return (src, src_inst, canon_sk), {
        "observationId": str(r["observation_id"]),
        "source": src,
        "sourceInstance": str(r["source_instance"] or ""),
        "sessionKey": canon_sk,
        "rawSessionKey": raw_sk,
        "eventType": str(r["event_type"]),
        "occurredAt": str(r["occurred_at"] or ""),
        "occurredTs": float(occ_ts) if isinstance(occ_ts, (int, float)) else None,
        "receivedAt": str(r["received_at"]),
        "receivedTs": float(r["received_ts"] or 0.0),
        "sourceSequence": r.get("source_sequence"),
        "requestId": str(r["request_id"] or ""),
        "toolCallId": str(r["tool_call_id"] or ""),
        "turnId": str(r.get("turn_id") or ""),
        "pid": r.get("pid"),
        "pidStart": str(r.get("pid_start") or ""),
        "bootId": str(r.get("boot_id") or ""),
        "cwd": str(r["cwd"] or ""),
        "workspaceId": str(r["workspace_id"] or ""),
        "tool": str(r["tool"] or ""),
        "summary": str(r["summary"] or ""),
        "command": str(r["command"] or ""),
        "commandTruncated": bool(r.get("command_truncated")),
    }


def _ev_sort_key(e: Dict[str, Any]) -> Tuple[float, int, float, str]:
    return (
        float(e["occurredTs"]) if isinstance(e.get("occurredTs"), (int, float)) else float(e["receivedTs"] or 0.0),
        int(e["sourceSequence"]) if isinstance(e.get("sourceSequence"), int) else -1,
        float(e["receivedTs"] or 0.0),
        str(e["observationId"]),
    )


def _collect_open_prompts(
    prompt_source: Sequence[Dict[str, Any]], *, closed: Optional[List[Dict[str, Any]]] = None,
    on_end: Optional[Callable[[Optional[dict], dict], None]] = None,
    new_invocation: Optional[Callable[[dict, dict], bool]] = None,
) -> Dict[Tuple[str, ...], Dict[str, Any]]:
    """Chronologically correlate open prompts using explicit turnId when present, with chronological fallback."""
    open_prompts: Dict[Tuple[str, ...], Dict[str, Any]] = {}
    earlier_calls: list[dict] = []
    seen_opened_in_turn: set[Tuple[str, str]] = set()
    early_closures_in_turn: Dict[Tuple[str, str, str], Optional[float]] = {}

    def open_once(key: Tuple[str, ...]) -> None:
        previous = open_prompts.get(key)
        if previous is not None:
            # Never reset the age of a duplicate. An exact result followed by
            # a separate invocation can prove the provider reused all its IDs.
            if not call or not new_invocation or not new_invocation(previous, ev):
                return
            # The replacement has its own occurrence. Keep its predecessor
            # separate from tool callbacks addressed to the reused IDs.
            earlier_calls.append({**previous, "nativeUntil": ev["occurredTs"]})
            del open_prompts[key]
        open_prompts[key] = ev

    def finish(key: Tuple[str, ...]) -> None:
        # Only a positively correlated end can retire an ignore. Missing
        # openers, duplicate deliveries and session restarts are not ends.
        opener = open_prompts.pop(key)
        if closed is not None:
            closed.append(opener)
        if on_end is not None:
            on_end(opener, ev)

    def _close_request(rid: str, tid: str, call: str) -> None:
        # Prefer the exact turn and call. Never guess between parallel calls.
        exact = ("req", tid, rid, call)
        if tid and call and exact in open_prompts:
            finish(exact)
            return
        matching = [k for k in reversed(open_prompts)
                    if k[0] == "req" and k[2] == rid and (not tid or k[1] in ("", tid))
                    and (not call or k[3] in ("", call))]
        if matching:
            # A missing turn on both events is not a stronger match than
            # another candidate with an explicit turn.
            compatible = [k for k in matching if tid and k[1] == tid] or matching
            if len(compatible) == 1:
                finish(compatible[0])
        elif tid:
            if (tid, rid) not in seen_opened_in_turn and ("", rid) not in seen_opened_in_turn:
                early_closures_in_turn[tid, rid, call] = ev.get("occurredTs")
        elif not any(r == rid for _, r in seen_opened_in_turn):
            early_closures_in_turn["", rid, call] = ev.get("occurredTs")

    for ev in reversed(prompt_source):
        et = str(ev["eventType"])
        rid = str(ev.get("requestId") or "").strip()
        tid = str(ev.get("turnId") or "").strip()
        call = str(ev.get("toolCallId") or "")
        if et in _PROMPT_STARTS:
            # Claude can repeat the same request as a delayed anonymous notification.
            if et == "permission_notification" and not rid and not call:
                key = next((k for k in reversed(open_prompts)
                            if open_prompts[k]["eventType"] == "permission_request"
                            and (not tid or k[1] in ("", tid))), None)
                if key:
                    open_prompts[key] = {**open_prompts[key], "notified": True, "notifiedBy": ev["observationId"]}
                    continue
            if rid:
                seen_before = (tid, rid) in seen_opened_in_turn
                seen_opened_in_turn.add((tid, rid))
                # Pi assigns a unique ID per dialog. Its detached close can
                # arrive first. Only a later, named tool call can be a retry.
                retry_at = ev.get("occurredTs") if call and et == "permission_request" else None
                early = [k for k, ended_at in early_closures_in_turn.items() if k[1] == rid
                         and not (ended_at and retry_at and ended_at < retry_at)
                         and (not tid or k[0] in ("", tid)) and (not call or k[2] in ("", call))]
                if early:
                    del early_closures_in_turn[max(early, key=lambda k: (k[0] == tid, k[2] == call, k))]
                else:
                    # Retries can reuse a request ID. Keep distinct known calls
                    # separate, but never reset the age of a duplicate delivery.
                    key = ("req", tid, rid, call)
                    if ("req", tid, rid, "") in open_prompts:
                        continue
                    if not call and seen_before and any(k[:3] == key[:3] for k in open_prompts):
                        continue
                    open_once(key)
            elif call:
                open_once(("call", tid, call))
            else:
                open_prompts[("anon", tid, str(ev.get("observationId") or ""))] = ev
        elif et in ("ui_prompt_end", "permission_denied", "human_intervention", "tool_end", "tool_failure"):
            before = len(open_prompts)
            if rid:
                _close_request(rid, tid, call)
            if call and len(open_prompts) == before:
                matched = [k for k, p in open_prompts.items()
                           if p.get("toolCallId") == call and (not tid or k[1] in ("", tid))
                           and (not rid or p.get("requestId") in (None, "", rid))]
                if len(matched) == 1:
                    finish(matched[0])
                elif matched:
                    if on_end is not None:
                        on_end(None, ev)
                    continue
            if et in ("tool_end", "tool_failure"):
                # A named result must never also dismiss a parallel anonymous request.
                if (not rid and len(open_prompts) == before and ev.get("tool")
                        and (tid or ev.get("source") == "claude_hook")):
                    candidates = [k for k, p in open_prompts.items()
                                  if k[:2] == ("anon", tid) and p.get("tool") == ev["tool"]
                                  and p["eventType"] == "permission_request"]
                    if len(candidates) == 1:
                        finish(candidates[0])
            elif not rid and not call:
                anon_keys = [
                    k for k in open_prompts
                    if k[0] == "anon" and (not tid or k[1] in ("", tid))
                ]
                if len(anon_keys) == 1:
                    finish(anon_keys[0])
            if on_end is not None and len(open_prompts) == before:
                on_end(None, ev)
        elif et == "turn_stop":
            if tid:
                for k in [k for k in open_prompts if k[1] in ("", tid)]:
                    finish(k)
                seen_opened_in_turn = {pair for pair in seen_opened_in_turn if pair[0] not in ("", tid)}
                early_closures_in_turn = {k: t for k, t in early_closures_in_turn.items() if k[0] not in ("", tid)}
            else:
                for key in list(open_prompts):
                    finish(key)
                seen_opened_in_turn.clear()
                early_closures_in_turn.clear()
        elif et == "session_start":
            # Reopening the same conversation does not confirm a decision.
            for key, prompt in open_prompts.items():
                open_prompts[key] = {**prompt, "restartedBy": ev["observationId"]}
            seen_opened_in_turn.clear()
            early_closures_in_turn.clear()
        elif et == "session_end":
            for key in list(open_prompts):
                finish(key)
            seen_opened_in_turn.clear()
            early_closures_in_turn.clear()
        if earlier_calls and et in ("turn_stop", "session_end"):
            for old in earlier_calls[:]:
                if et == "turn_stop" and tid and old.get("turnId") not in ("", tid):
                    continue
                earlier_calls.remove(old)
                if closed is not None:
                    closed.append(old)
    # Native-only closures must remain addressable for review and recovery.
    # Append after folding so they can never swallow a new request's end.
    for old in earlier_calls:
        open_prompts[("prior", old["observationId"])] = old
    return open_prompts


def _prune_observations(conn: sqlite3.Connection) -> None:
    """Keep the recent history plus the unmatched prompts needed to replay it.

    Fold only the prefix about to be pruned. A matching end can still be in
    the retained suffix, followed by a legitimate reuse of the same ID.
    """
    overflow = conn.execute(
        f"SELECT * FROM live_observations ORDER BY {_EVENT_ORDER} LIMIT -1 OFFSET ?",
        (MAX_RETAINED_EVENTS,),
    )
    groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    obsolete = set()
    for row in overflow:
        obsolete.add(row["observation_id"])
        if row["event_type"] in _PROMPT_EVENTS:
            group, event = _row_to_ev(dict(row))
            groups.setdefault(group, []).append(event)
    # Import has no access to conversation sources. Keep possible retries of
    # still-open calls so a read can later distinguish them from duplicates.
    repeats: dict[str, list[str]] = {}

    def remember_repeat(previous: dict, current: dict) -> bool:
        repeats.setdefault(previous["observationId"], []).append(current["observationId"])
        return False

    for events in groups.values():
        for prompt in _collect_open_prompts(events, new_invocation=remember_repeat).values():
            obsolete.discard(prompt["observationId"])
            obsolete.discard(prompt.get("notifiedBy"))
            obsolete.discard(prompt.get("restartedBy"))
            obsolete.difference_update(repeats.get(prompt["observationId"], ()))
    conn.executemany("DELETE FROM live_observations WHERE observation_id = ?", ((k,) for k in obsolete))


def _project_live_session_state(
    events: List[Dict[str, Any]],
    *,
    now_ts: float,
    open_prompts: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Derive 3 independent dimensions (attention, execution, freshness) from contiguous recent events + full prompt-lifecycle events."""
    latest = events[0]
    ev_type = str(latest["eventType"])
    freshness, event_age_sec, transport_delay_sec, event_ts = _event_freshness(latest, now_ts=now_ts)

    # Count consecutive tool_failure/permission_denied events ONLY over the gap-free contiguous recent tail
    fail_streak = 0
    for ev in events:
        if ev["eventType"] in ("tool_failure", "permission_denied"):
            fail_streak += 1
        elif ev["eventType"] in ("tool_end", "turn_stop", "session_end", "human_intervention"):
            break

    if open_prompts:
        newest_prompt = open_prompts[0]
        p_fresh, p_age, p_delay, p_ts = _event_freshness(newest_prompt, now_ts=now_ts)
        waiting = p_fresh != "stale" and not newest_prompt.get("restartedBy")
        attention = "needs_input" if waiting else "review_required"
        execution = "paused" if waiting else "unknown"
        freshness = p_fresh
        event_age_sec = p_age
        transport_delay_sec = p_delay
        event_ts = max(event_ts, p_ts)
    elif fail_streak >= 3:
        attention = "loop_risk"
        execution = "failed"
    elif ev_type in ("tool_failure", "permission_denied"):
        attention = "review_required"
        execution = "failed"
    elif ev_type in ("tool_start", "tool_end", "session_start", "ui_prompt_end", "human_intervention", "status_report"):
        # Note: tool_end closes a single tool call, NOT the whole session turn
        attention = "none"
        execution = "working" if freshness != "stale" else "unknown"
    elif ev_type in ("turn_stop", "session_end"):
        attention = "none"
        execution = "completed"
    else:
        attention = "none"
        execution = "unknown"

    return {
        "openPrompt": newest_prompt if open_prompts else None,
        "openPrompts": open_prompts,
        "attention": attention,
        "execution": execution,
        "freshness": freshness,
        "failStreak": fail_streak,
        "ageSec": round(event_age_sec, 1),
        "transportDelaySec": round(transport_delay_sec, 1),
        "effectiveTs": event_ts,
    }


def without_prompts(
    session: Dict[str, Any], excluded: set[str], now_ts: float,
) -> Optional[Dict[str, Any]]:
    """Hide ignored or natively closed prompts only after correlating observer events."""
    remaining = [p for p in session["openPrompts"] if p["observationId"] not in excluded]
    visible = {p["observationId"] for p in remaining}
    events = [ev for ev in session["recentEvents"]
              if ev["eventType"] not in _PROMPT_STARTS or ev["observationId"] in visible]
    if not events and not remaining:
        return None
    if not events:
        # Internal correlation metadata belongs to the projection only.
        events = [{k: v for k, v in remaining[0].items() if k not in ("callPeers", "uncertainEnd", "nativeUntil")}]
    return {
        **session, "latestEvent": events[0], "recentEvents": events,
        **_project_live_session_state(events, now_ts=now_ts, open_prompts=remaining),
    }


# A scan touches every file in order. An LRU smaller than the inbox evicts
# every entry just before its next use. Retain a bounded slice of the last
# complete scan instead, dropping missing files on the next successful read.
_PENDING_BUDGET = 48 * 1024 * 1024
_PENDING_FILES: dict[tuple, tuple[dict, int]] = {}
_PENDING_LOCK = threading.Lock()


def _pending_file(directory: pathlib.Path, fd: int, name: str, *,
                  lifecycle_before: Optional[float]) -> tuple[tuple, tuple[dict, int]]:
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_mode & 0o022 or info.st_size > MAX_OBSERVATION_BYTES):
        raise ValueError("incomplete inbox")
    historical = lifecycle_before is not None and info.st_mtime <= lifecycle_before
    sig = (directory, name, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size, historical)
    hit = _PENDING_FILES.get(sig)
    if hit is not None:
        return sig, hit
    raw, _, error = _read_regular_file_bounded(name, dir_fd=fd, max_bytes=MAX_OBSERVATION_BYTES, expected=info)
    if error or not raw:
        raise ValueError("invalid event")
    obs, reason = normalize_observation(json.loads(raw), received_ts=info.st_mtime, lifecycle_only=historical)
    if reason or not obs:
        raise ValueError("invalid event")
    proc = obs.pop("process", None) or {}
    obs.update(rawSessionKey=obs["sessionKey"], sessionKey=obs.pop("canonicalSessionKey"),
               receivedTs=info.st_mtime, pid=proc.get("pid"), pidStart=proc.get("startIdentity", ""),
               bootId=proc.get("bootIdentity", ""))
    # Normalized fields are scalars. Allow for the signature, mapping slot
    # and entry tuple, and count every string even if shared between files.
    size = 512 + sys.getsizeof(name) + sys.getsizeof(obs) + sum(map(sys.getsizeof, obs.values()))
    return sig, (obs, size)


def _pending_observations(root: pathlib.Path, now: float, *, metadata_only_ends: bool = False) -> List[Dict[str, Any]]:
    """Read all lifecycle records, even when a close falls outside the recent activity window."""
    # Serialize just the directory scans. Every caller still reconstructs
    # lifecycle ordering, freshness and closures from its own fresh listing.
    with _PENDING_LOCK:
        return _scan_pending(root, now, now - STALE_LIVE_TTL_SEC if metadata_only_ends else None)


def _scan_pending(root: pathlib.Path, now: float, lifecycle_before: Optional[float]) -> List[Dict[str, Any]]:
    global _PENDING_FILES
    events: List[Dict[str, Any]] = []
    retained = {}
    remaining = _PENDING_BUDGET
    for sub in ("pending", "processing"):
        directory = root / sub
        if not _is_safe_existing_or_absent_dir(directory):
            raise ValueError("unsafe inbox")
        if not directory.exists():
            continue
        fd = _open_safe_dir_fd(directory)
        if fd is None:
            raise ValueError("unreadable inbox")
        try:
            for name in os.listdir(fd):
                if not name.endswith(".json") or name.startswith("."):
                    continue
                sig, entry = _pending_file(directory, fd, name, lifecycle_before=lifecycle_before)
                obs, size = entry
                if size <= remaining:
                    retained[sig] = entry
                    remaining -= size
                if obs["eventType"] in _PROMPT_EVENTS or obs["receivedTs"] > now - STALE_LIVE_TTL_SEC:
                    events.append(obs.copy())
        finally:
            os.close(fd)
    _PENDING_FILES = retained
    return events


def read_live_observations(
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
    limit_sessions: int = 40,
    include_pending: bool = False,
    now_ts: Optional[float] = None,
    closed_prompts: Optional[List[Dict[str, Any]]] = None,
    on_end: Optional[Callable[[Optional[dict], dict], None]] = None,
    new_invocation: Optional[Callable[[dict, dict], bool]] = None,
    metadata_only_ends: bool = False,
) -> Dict[str, Any]:
    """Strictly read-only query of live_inbox/events.db grouped by canonical (source, session_key)."""
    root = inbox_root(agent_lens_home)
    db_path = root / "events.db"
    status = read_live_inbox_status(agent_lens_home=agent_lens_home)
    if not status["initialized"]:
        return {"ok": True, "available": False, "status": status, "sessions": [], "error": ""}
    if status.get("unsafe"):
        return {"ok": False, "available": False, "status": status, "sessions": [], "error": "unsafe_inbox_dir"}

    eff_now = float(now_ts) if now_ts is not None else time.time()
    try:
        pending = _pending_observations(root, eff_now, metadata_only_ends=metadata_only_ends) if include_pending else []
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        # A skipped event might be the very one that closed a prompt.
        return {"ok": False, "available": False, "status": status, "sessions": [], "error": "incomplete_inbox"}

    def _read_rows(conn: sqlite3.Connection) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(live_observations)").fetchall()}
        order_sql = (
            _EVENT_ORDER
            if "occurred_ts" in cols
            else "received_ts DESC, COALESCE(source_sequence, -1) DESC, observation_id DESC"
        )
        recent_rows = [
            dict(r)
            for r in conn.execute(f"SELECT * FROM live_observations ORDER BY {order_sql} LIMIT 400").fetchall()
        ]
        placeholders = ",".join("?" for _ in _PROMPT_EVENTS)
        lifecycle_rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM live_observations WHERE event_type IN ({placeholders}) ORDER BY {order_sql}",
                tuple(_PROMPT_EVENTS),
            )
        ]
        return recent_rows, lifecycle_rows

    try:
        exists_db, maybe_pair = with_readonly_sqlite_snapshot(db_path, _read_rows)
    except sqlite3.Error as exc:
        return {"ok": False, "available": False, "status": status, "sessions": [], "error": f"live_inbox_query_error: {exc}"}

    if not exists_db or maybe_pair is None:
        if include_pending and (db_path.exists() or db_path.is_symlink()):
            return {"ok": False, "available": False, "status": status, "sessions": [], "error": "unavailable_inbox_db"}
        if not pending:
            return {"ok": True, "available": False, "status": status, "sessions": [], "error": ""}
    recent_rows, lifecycle_rows = maybe_pair or ([], [])

    recent_by_session: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    for r in recent_rows:
        gkey, ev = _row_to_ev(r)
        recent_by_session.setdefault(gkey, []).append(ev)

    lifecycle_by_session: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    for r in lifecycle_rows:
        gkey, ev = _row_to_ev(r)
        lifecycle_by_session.setdefault(gkey, []).append(ev)

    if pending:
        seen = {r["observation_id"] for r in recent_rows + lifecycle_rows}
        for ev in pending:
            if ev["observationId"] in seen:
                continue
            seen.add(ev["observationId"])
            gkey = (ev["source"], ev["sourceInstance"], ev["sessionKey"])
            if ev["receivedTs"] > eff_now - STALE_LIVE_TTL_SEC:
                recent_by_session.setdefault(gkey, []).append(ev)
            if ev["eventType"] in _PROMPT_EVENTS:
                lifecycle_by_session.setdefault(gkey, []).append(ev)

    all_group_keys: List[Tuple[str, str, str]] = list(recent_by_session.keys())
    for gkey in lifecycle_by_session:
        if gkey not in recent_by_session:
            all_group_keys.append(gkey)

    projected: List[Dict[str, Any]] = []
    for gkey in all_group_keys:
        _src, _src_inst, canon_sk = gkey
        rec_evs = sorted(recent_by_session.get(gkey) or [], key=_ev_sort_key, reverse=True)
        lc_evs = sorted(lifecycle_by_session.get(gkey) or [], key=_ev_sort_key, reverse=True)
        active = _collect_open_prompts(lc_evs, closed=closed_prompts, on_end=on_end, new_invocation=new_invocation)
        prompts = sorted(active.values(), key=_ev_sort_key, reverse=True)
        if not rec_evs:
            # Only outstanding prompts survive displacement from the recent feed.
            if not prompts:
                continue
            rec_evs = prompts[:1]
        latest = rec_evs[0]
        dims = _project_live_session_state(rec_evs, now_ts=eff_now, open_prompts=prompts)
        projected.append(
            {
                "sessionKey": canon_sk,
                "rawSessionKey": latest["rawSessionKey"],
                "source": latest["source"],
                "latestEvent": latest,
                "recentEvents": rec_evs[:8],
                **dims,
            }
        )

    projected.sort(key=lambda s: (s["attention"] == "needs_input", float(s.get("effectiveTs") or 0.0)), reverse=True)
    # The activity limit must not evict an outstanding request from Attention.
    limit = max(1, int(limit_sessions))
    projected = [s for i, s in enumerate(projected) if i < limit or (include_pending and s["openPrompt"])]
    return {
        "ok": True,
        "available": bool(projected or exists_db),
        "status": status,
        "sessions": projected,
        "error": "",
    }
