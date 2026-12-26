"""Persistent read-only-safe SQLite WAL parse cache for Backread.

Only opens or writes `<home_dir>/.agent-lens/parse_cache_v1.sqlite` when
`<home_dir>/.agent-lens` ALREADY exists on disk and `AGENT_LENS_NO_PARSE_CACHE`
is not set. Clean read-only fixtures without `.agent-lens` perform zero
directory or file creation.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import sqlite3
import threading
import time
import zlib
from typing import Any, Dict, Optional, Tuple

_LOG = logging.getLogger(__name__)

_CACHE_LOCK = threading.Lock()
# Maps real_db_path -> (conn, st_dev, st_ino)
_CONN_POOL: Dict[str, Tuple[sqlite3.Connection, int, int]] = {}
_MAX_CONN_POOL = 16
_MAX_ENTRIES = 3000
_PRUNE_TARGET = 2700
_COMPRESS_THRESHOLD_BYTES = 1024

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS parse_cache (
    namespace TEXT NOT NULL,
    version TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    stat_sig TEXT NOT NULL,
    compressed INTEGER NOT NULL DEFAULT 0,
    payload BLOB NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (namespace, version, cache_key)
);
CREATE INDEX IF NOT EXISTS idx_parse_cache_updated ON parse_cache(updated_at);
"""


def _cache_disabled() -> bool:
    raw = os.environ.get("AGENT_LENS_NO_PARSE_CACHE", "").strip().lower()
    return bool(raw and raw not in ("0", "false", "no"))


def _resolve_db_path(home_dir: pathlib.Path) -> Optional[pathlib.Path]:
    if _cache_disabled():
        return None
    try:
        base = pathlib.Path(home_dir).expanduser()
        cache_dir = base / ".agent-lens"
        if cache_dir.is_symlink() or not cache_dir.is_dir():
            return None
        db_path = cache_dir / "parse_cache_v1.sqlite"
        if db_path.is_symlink():
            return None
        return db_path
    except OSError:
        return None


def file_stat_sig(path: pathlib.Path) -> Optional[Tuple[str, int, int, int, int]]:
    """Return `(realpath, st_dev, st_ino, st_mtime_ns, st_size)` or `None` on OSError."""
    try:
        real = os.path.realpath(str(path))
        st = os.stat(real)
        return (real, int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def is_path_under_home(path: pathlib.Path, home_dir: Optional[pathlib.Path] = None) -> bool:
    """Return True iff `path` resolves inside `home_dir` (defaults to `Path.home()`)."""
    try:
        home_real = os.path.realpath(str((home_dir or pathlib.Path.home()).expanduser())).rstrip(os.sep)
        path_real = os.path.realpath(str(path))
        return path_real.startswith(home_real + os.sep)
    except OSError:
        return False


def _serialize_stat_sig(stat_sig: Any) -> Optional[str]:
    if stat_sig is None:
        return None
    try:
        return json.dumps(stat_sig, separators=(",", ":"), ensure_ascii=False, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        return None


def _drop_conn_locked(pool_key: str) -> None:
    entry = _CONN_POOL.pop(pool_key, None)
    if entry is not None:
        try:
            entry[0].close()
        except sqlite3.Error as exc:
            _LOG.debug("Ignored parse_cache close error: %s", exc)


def _get_conn_locked(db_path: pathlib.Path, *, create: bool) -> Optional[Tuple[str, sqlite3.Connection]]:
    pool_key = os.path.realpath(str(db_path))
    try:
        st = os.stat(pool_key)
        cur_id: Optional[Tuple[int, int]] = (int(st.st_dev), int(st.st_ino))
    except OSError:
        cur_id = None

    if cur_id is None and not create:
        _drop_conn_locked(pool_key)
        return None

    cached = _CONN_POOL.get(pool_key)
    if cached is not None:
        conn, cached_dev, cached_ino = cached
        if cur_id is not None and (cached_dev, cached_ino) == cur_id:
            return pool_key, conn
        _drop_conn_locked(pool_key)

    if create and cur_id is None:
        try:
            fd = os.open(pool_key, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
        except FileExistsError:
            _LOG.debug("parse_cache file already created concurrently: %s", pool_key)
        except OSError as exc:
            _LOG.debug("parse_cache file create skipped (%s): %s", pool_key, exc)
            return None

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(pool_key, timeout=2.0, check_same_thread=False)
        conn.execute("PRAGMA busy_timeout=2000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        if create:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_SCHEMA_SQL)
            conn.commit()
        st_after = os.stat(pool_key)
        if len(_CONN_POOL) >= _MAX_CONN_POOL:
            oldest_key = next(iter(_CONN_POOL))
            _drop_conn_locked(oldest_key)
        _CONN_POOL[pool_key] = (conn, int(st_after.st_dev), int(st_after.st_ino))
        return pool_key, conn
    except (sqlite3.Error, OSError) as exc:
        _LOG.debug("parse_cache open failed (%s): %s", pool_key, exc)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error as close_exc:
                _LOG.debug("Ignored parse_cache close error: %s", close_exc)
        return None


def cache_get(
    home_dir: pathlib.Path,
    namespace: str,
    version: str,
    cache_key: str,
    stat_sig: Any,
) -> Any:
    """Fetch a validated cached payload or return `None` on miss/mismatch/error."""
    sig_str = _serialize_stat_sig(stat_sig)
    if sig_str is None or not namespace or not version or not cache_key:
        return None
    db_path = _resolve_db_path(home_dir)
    if db_path is None:
        return None

    with _CACHE_LOCK:
        opened = _get_conn_locked(db_path, create=False)
        if opened is None:
            return None
        pool_key, conn = opened
        try:
            row = conn.execute(
                """
                SELECT stat_sig, compressed, payload
                FROM parse_cache
                WHERE namespace = ? AND version = ? AND cache_key = ?
                """,
                (namespace, version, cache_key),
            ).fetchone()
        except sqlite3.Error as exc:
            _LOG.debug("parse_cache get error (%s/%s): %s", namespace, cache_key, exc)
            _drop_conn_locked(pool_key)
            return None

    if row is None or str(row[0]) != sig_str:
        return None

    try:
        raw = bytes(row[2])
        if int(row[1]):
            raw = zlib.decompress(raw)
        return json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError, zlib.error) as exc:
        _LOG.debug("parse_cache decode error (%s/%s): %s", namespace, cache_key, exc)
        return None


def cache_put(
    home_dir: pathlib.Path,
    namespace: str,
    version: str,
    cache_key: str,
    stat_sig: Any,
    value: Any,
) -> None:
    """Persist a non-None parsed payload keyed by `(namespace, version, cache_key)`."""
    if value is None:
        return
    sig_str = _serialize_stat_sig(stat_sig)
    if sig_str is None or not namespace or not version or not cache_key:
        return
    db_path = _resolve_db_path(home_dir)
    if db_path is None:
        return

    try:
        raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(raw) >= _COMPRESS_THRESHOLD_BYTES:
            payload = zlib.compress(raw, level=1)
            compressed = 1
        else:
            payload = raw
            compressed = 0
    except (TypeError, ValueError, zlib.error) as exc:
        _LOG.debug("parse_cache encode skipped (%s/%s): %s", namespace, cache_key, exc)
        return

    now_ns = time.time_ns()
    with _CACHE_LOCK:
        opened = _get_conn_locked(db_path, create=True)
        if opened is None:
            return
        pool_key, conn = opened
        try:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO parse_cache
                        (namespace, version, cache_key, stat_sig, compressed, payload, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (namespace, version, cache_key, sig_str, compressed, sqlite3.Binary(payload), now_ns),
                )
                cnt_row = conn.execute("SELECT COUNT(*) FROM parse_cache").fetchone()
                total = int(cnt_row[0]) if cnt_row else 0
                if total > _MAX_ENTRIES:
                    excess = total - _PRUNE_TARGET
                    conn.execute(
                        """
                        DELETE FROM parse_cache
                        WHERE rowid IN (
                            SELECT rowid FROM parse_cache
                            ORDER BY updated_at ASC, rowid ASC
                            LIMIT ?
                        )
                        """,
                        (excess,),
                    )
        except (sqlite3.Error, OSError) as exc:
            _LOG.debug("parse_cache put error (%s/%s): %s", namespace, cache_key, exc)
            _drop_conn_locked(pool_key)
