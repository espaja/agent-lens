"""Host-isolated SQLite WAL ledger at `${AGENT_LENS_HOME}/ledger.db`."""

from __future__ import annotations

import json
import os
import pathlib
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

from .leases import get_boot_id, mono_now, reap_dead_leases
from .models import (
    ALLOWED_STATUS_TRANSITIONS,
    BountyError,
    CONCRETE_EXECUTION_BACKENDS,
    DEFAULT_IDLE_TIMEOUT_SEC,
    DEFAULT_MAX_TIMEOUT_SEC,
    FORBIDDEN_CARD_FIELDS,
    InvalidStateError,
    VALID_STATUSES,
    _derive_title,
    parse_iso_ts,
    resolve_agent_lens_home,
    utc_now_iso,
    validate_status_transition,
)

_DB_INIT_LOCK = threading.Lock()
_INITIALIZED_DB_INODES: Dict[str, Tuple[int, int]] = {}
_LEDGER_GEN_LOCK = threading.Lock()
_LEDGER_WRITE_GEN: Dict[str, int] = {}

_TRACEBACK_HEADER_RE = re.compile(r"Traceback\s*\(most recent call last\):.*", re.IGNORECASE | re.DOTALL)
_PY_FRAME_RE = re.compile(r'File\s+"[^"]+",\s*line\s+\d+(?:,\s*in\s+\S+)?')
_ABS_POSIX_KNOWN_RE = re.compile(r"(?:file://)?(?<![A-Za-z0-9_])/(?:private|var|tmp|Users|home|Volumes|opt|etc|root|usr|Library|System|mnt|srv)(?:/[^\s'\",;:()\[\]{}]+)*")
_ABS_POSIX_GENERIC_RE = re.compile(r"(?:file://)?(?<![A-Za-z0-9_:/])/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._@+-]+){2,}")
_WINDOWS_ABS_PATH_RE = re.compile(r"\b[A-Za-z]:\\(?:[^\s'\",;:()\[\]{}]+\\?)*")


def _stat_file_sig(path_str: str) -> Tuple[int, int]:
    try:
        st = os.stat(path_str)
        return int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        return 0, 0


def _bump_ledger_generation(db_path: pathlib.Path) -> int:
    try:
        key = os.path.realpath(str(db_path))
    except OSError:
        key = str(db_path)
    with _LEDGER_GEN_LOCK:
        nxt = _LEDGER_WRITE_GEN.get(key, 0) + 1
        _LEDGER_WRITE_GEN[key] = nxt
        return nxt


def get_ledger_version_token(db_path: pathlib.Path) -> Tuple[int, int, int, int, int]:
    try:
        real_db = os.path.realpath(str(db_path))
    except OSError:
        real_db = str(db_path)
    dm, ds = _stat_file_sig(real_db)
    wm, ws = _stat_file_sig(real_db + "-wal")
    with _LEDGER_GEN_LOCK:
        gen = _LEDGER_WRITE_GEN.get(real_db, 0)
    return dm, ds, wm, ws, gen


class BountyConflictError(BountyError):
    def __init__(self, bounty_id: str, existing_status: str = "", *, existing_id: Optional[str] = None) -> None:
        st_sfx = f" (status: {existing_status})" if existing_status else ""
        detail = f"Bounty '{bounty_id}' conflicts with existing bounty '{existing_id}'{st_sfx}." if existing_id and existing_id != bounty_id else f"Bounty '{bounty_id}' already exists{st_sfx}."
        extra: Dict[str, Any] = {"id": bounty_id}
        if existing_status:
            extra["status"] = existing_status
        if existing_id:
            extra["existingId"] = existing_id
        super().__init__("bounty_id_exists", detail, status_code=409, extra=extra)


def sanitize_summary_line(text: str, *, max_len: int = 160, extra_paths: Sequence[str] = ()) -> str:
    if not text:
        return ""
    raw = str(text)
    if "Traceback (most recent call last):" in raw:
        tail = next((ln.strip() for ln in reversed(raw.splitlines()) if ln.strip() and not ln.strip().startswith(("File ", "Traceback "))), "")
        raw = tail or "Execution failed (inspect drawer for details)"
    cleaned = _PY_FRAME_RE.sub("", _TRACEBACK_HEADER_RE.sub("", raw))
    expanded: List[str] = []
    for p in extra_paths:
        if not (s := str(p or "").strip()):
            continue
        expanded.append(s)
        try:
            if (real_s := os.path.realpath(s)) and real_s != s:
                expanded.append(real_s)
        except OSError:
            continue
    for p in sorted(set(expanded), key=len, reverse=True):
        if len(p) >= 2:
            cleaned = cleaned.replace(p, "[path]")
    for rx in (_ABS_POSIX_KNOWN_RE, _ABS_POSIX_GENERIC_RE, _WINDOWS_ABS_PATH_RE):
        cleaned = rx.sub("[path]", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len].rstrip() if max_len > 0 and len(cleaned) > max_len else cleaned


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS bounties (
    id TEXT NOT NULL, repo_hash TEXT NOT NULL, repo_path TEXT NOT NULL, bounty_file TEXT NOT NULL,
    title TEXT NOT NULL, mode TEXT NOT NULL CHECK (mode IN ('explore', 'deliver')), status TEXT NOT NULL,
    strikes INTEGER NOT NULL DEFAULT 0, max_strikes INTEGER NOT NULL DEFAULT 2,
    branch_name TEXT NOT NULL DEFAULT '', worktree_path TEXT NOT NULL DEFAULT '',
    base_commit TEXT NOT NULL DEFAULT '', head_commit TEXT NOT NULL DEFAULT '', merge_commit_sha TEXT,
    summary_line TEXT NOT NULL DEFAULT '', objective TEXT NOT NULL DEFAULT '',
    hard_invariants_json TEXT NOT NULL DEFAULT '[]', last_gate_report_json TEXT,
    impossible_archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    ready_at TEXT, decided_at TEXT, reverted_at TEXT, owner_pid INTEGER, active_pgid INTEGER,
    phase TEXT NOT NULL DEFAULT '', heartbeat_at TEXT, heartbeat_source TEXT NOT NULL DEFAULT '',
    idle_timeout_sec INTEGER NOT NULL DEFAULT 900, max_timeout_sec INTEGER NOT NULL DEFAULT 7200,
    run_started_at TEXT, session_id TEXT NOT NULL DEFAULT '', stop_reason TEXT NOT NULL DEFAULT '',
    stdout_bytes INTEGER NOT NULL DEFAULT 0, stderr_bytes INTEGER NOT NULL DEFAULT 0,
    execution_backend TEXT NOT NULL DEFAULT 'headless_cli', lease_epoch INTEGER NOT NULL DEFAULT 0,
    active_lease_token TEXT NOT NULL DEFAULT '', lease_boot_id TEXT NOT NULL DEFAULT '',
    run_started_mono REAL, heartbeat_mono REAL, lease_expires_mono REAL,
    parent_id TEXT NOT NULL DEFAULT '', dag_id TEXT NOT NULL DEFAULT '',
    depends_on_json TEXT NOT NULL DEFAULT '[]', auto_merge INTEGER NOT NULL DEFAULT 0,
    blocker_json TEXT NOT NULL DEFAULT '{}', allowed_sensitive_paths_json TEXT NOT NULL DEFAULT '[]',
    isolation_mode TEXT NOT NULL DEFAULT 'best_effort', execution_policy TEXT NOT NULL DEFAULT 'turbo',
    risk_ack_json TEXT NOT NULL DEFAULT '{}', touch_scope_json TEXT NOT NULL DEFAULT '[]',
    sensitive_paths_json TEXT NOT NULL DEFAULT '[]', matter_code TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo_hash, id)
);
CREATE TABLE IF NOT EXISTS gate_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT, repo_hash TEXT NOT NULL, bounty_id TEXT NOT NULL,
    strike INTEGER NOT NULL, stage TEXT NOT NULL, command TEXT NOT NULL DEFAULT '',
    exit_code INTEGER NOT NULL, passed INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0, diagnostics TEXT NOT NULL DEFAULT '',
    raw_stdout TEXT NOT NULL DEFAULT '', raw_stderr TEXT NOT NULL DEFAULT '',
    stack_trace TEXT NOT NULL DEFAULT '', transcript TEXT NOT NULL DEFAULT '',
    report_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, started_at TEXT NOT NULL DEFAULT '',
    runner_exit_code INTEGER, runner_duration_ms INTEGER NOT NULL DEFAULT 0,
    timeout_kind TEXT NOT NULL DEFAULT '', retryable INTEGER NOT NULL DEFAULT 1,
    runner_stdout TEXT NOT NULL DEFAULT '', runner_stderr TEXT NOT NULL DEFAULT '',
    gate_stdout TEXT NOT NULL DEFAULT '', gate_stderr TEXT NOT NULL DEFAULT '',
    log_paths_json TEXT NOT NULL DEFAULT '{}', transcript_entry_json TEXT NOT NULL DEFAULT '{}',
    session_id TEXT NOT NULL DEFAULT '', step_range TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (repo_hash, bounty_id) REFERENCES bounties(repo_hash, id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS bounty_leases (
    repo_hash TEXT NOT NULL, bounty_id TEXT NOT NULL, lease_token TEXT NOT NULL, lease_epoch INTEGER NOT NULL,
    holder_pid INTEGER NOT NULL, holder_start_us INTEGER NOT NULL DEFAULT 0, boot_id TEXT NOT NULL,
    ttl_sec INTEGER NOT NULL DEFAULT 30, acquired_mono REAL NOT NULL, heartbeat_mono REAL NOT NULL,
    expires_mono REAL NOT NULL, acquired_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL,
    PRIMARY KEY (repo_hash, bounty_id),
    FOREIGN KEY (repo_hash, bounty_id) REFERENCES bounties(repo_hash, id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS bounty_dependencies (
    repo_hash TEXT NOT NULL, bounty_id TEXT NOT NULL, depends_on_id TEXT NOT NULL,
    dependency_policy TEXT NOT NULL DEFAULT 'merged' CHECK (dependency_policy IN ('merged', 'gate_passed')),
    created_at TEXT NOT NULL, PRIMARY KEY (repo_hash, bounty_id, depends_on_id),
    FOREIGN KEY (repo_hash, bounty_id) REFERENCES bounties(repo_hash, id) ON DELETE CASCADE,
    FOREIGN KEY (repo_hash, depends_on_id) REFERENCES bounties(repo_hash, id) ON DELETE RESTRICT
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    repo_hash TEXT NOT NULL, operation TEXT NOT NULL, idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL, status_code INTEGER NOT NULL, response_json TEXT NOT NULL,
    created_at TEXT NOT NULL, PRIMARY KEY (repo_hash, operation, idempotency_key)
);
CREATE TABLE IF NOT EXISTS bounty_evidence_links (
    link_id INTEGER PRIMARY KEY AUTOINCREMENT, repo_hash TEXT NOT NULL, bounty_id TEXT NOT NULL,
    run_id INTEGER NOT NULL, strike INTEGER NOT NULL, attempt_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '', step_index INTEGER, gate_stage TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL DEFAULT '', line_start INTEGER, line_end INTEGER,
    relation_kind TEXT NOT NULL CHECK (relation_kind IN ('modified_by_step', 'gate_diagnostic_ref', 'annotation_resolved')),
    snippet TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    FOREIGN KEY (repo_hash, bounty_id) REFERENCES bounties(repo_hash, id) ON DELETE CASCADE,
    FOREIGN KEY (run_id) REFERENCES gate_runs(run_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS review_annotations (
    annotation_id TEXT NOT NULL, repo_hash TEXT NOT NULL, bounty_id TEXT NOT NULL,
    file_path TEXT NOT NULL, line_number INTEGER NOT NULL CHECK (line_number >= 1),
    side TEXT NOT NULL CHECK (side IN ('old', 'new')), hunk_header TEXT NOT NULL DEFAULT '',
    code_anchor TEXT NOT NULL DEFAULT '', comment TEXT NOT NULL, author TEXT NOT NULL DEFAULT 'human',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'injected', 'resolved', 'dismissed')),
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, injected_in_strike INTEGER,
    resolved_in_strike INTEGER, resolved_run_id INTEGER, PRIMARY KEY (repo_hash, annotation_id),
    FOREIGN KEY (repo_hash, bounty_id) REFERENCES bounties(repo_hash, id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS bounty_checkpoints (
    checkpoint_id INTEGER PRIMARY KEY AUTOINCREMENT, repo_hash TEXT NOT NULL, bounty_id TEXT NOT NULL,
    strike INTEGER NOT NULL, phase TEXT NOT NULL, session_id TEXT NOT NULL DEFAULT '',
    base_commit TEXT NOT NULL DEFAULT '', worktree_tree_sha TEXT NOT NULL DEFAULT '',
    diff_stat_json TEXT NOT NULL DEFAULT '{}', changed_files_json TEXT NOT NULL DEFAULT '[]',
    runner_stdout_tail TEXT NOT NULL DEFAULT '', runner_stderr_tail TEXT NOT NULL DEFAULT '',
    steering_note TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, resumed_at TEXT,
    FOREIGN KEY (repo_hash, bounty_id) REFERENCES bounties(repo_hash, id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS attention_items (
    attention_id TEXT NOT NULL, repo_hash TEXT NOT NULL, bounty_id TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('circuit_breaker_high_risk', 'circuit_breaker_spin', 'paused', 'gate_blocked', 'dependency_blocked', 'ready_for_decision')),
    severity TEXT NOT NULL CHECK (severity IN ('critical', 'high', 'normal')),
    rule_id TEXT NOT NULL DEFAULT '', title TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'approved', 'retried', 'terminated', 'dismissed')),
    disposition TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, resolved_at TEXT,
    PRIMARY KEY (repo_hash, attention_id),
    FOREIGN KEY (repo_hash, bounty_id) REFERENCES bounties(repo_hash, id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_bounties_repo_id_nocase ON bounties (repo_hash, id COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_bounties_repo_updated ON bounties (repo_hash, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_gate_runs_lookup ON gate_runs (repo_hash, bounty_id, run_id DESC);
CREATE INDEX IF NOT EXISTS idx_bounty_deps_upstream ON bounty_dependencies (repo_hash, depends_on_id);
CREATE INDEX IF NOT EXISTS idx_evidence_bounty_file ON bounty_evidence_links (repo_hash, bounty_id, file_path);
CREATE INDEX IF NOT EXISTS idx_evidence_session ON bounty_evidence_links (repo_hash, session_id, step_index);
CREATE INDEX IF NOT EXISTS idx_annotations_lookup ON review_annotations (repo_hash, bounty_id, status, file_path, line_number);
CREATE INDEX IF NOT EXISTS idx_attention_open ON attention_items (repo_hash, status, severity, created_at DESC);
"""

_UPDATABLE_COLUMNS = frozenset({
    "bounty_file", "title", "mode", "status", "strikes", "max_strikes", "branch_name", "worktree_path",
    "base_commit", "head_commit", "merge_commit_sha", "summary_line", "objective", "hard_invariants_json",
    "last_gate_report_json", "impossible_archived", "updated_at", "ready_at", "decided_at", "reverted_at",
    "owner_pid", "active_pgid", "phase", "heartbeat_at", "heartbeat_source", "idle_timeout_sec", "max_timeout_sec",
    "run_started_at", "session_id", "stop_reason", "stdout_bytes", "stderr_bytes", "execution_backend",
    "lease_epoch", "active_lease_token", "lease_boot_id", "run_started_mono", "heartbeat_mono", "lease_expires_mono",
    "parent_id", "dag_id", "depends_on_json", "auto_merge", "blocker_json", "allowed_sensitive_paths_json",
    "isolation_mode", "execution_policy", "risk_ack_json", "touch_scope_json", "sensitive_paths_json",
    "matter_code",
})

_BOUNTIES_MIGRATIONS = (
    ("owner_pid", "INTEGER"), ("active_pgid", "INTEGER"), ("phase", "TEXT DEFAULT ''"), ("heartbeat_at", "TEXT"),
    ("heartbeat_source", "TEXT DEFAULT ''"), ("idle_timeout_sec", f"INTEGER DEFAULT {DEFAULT_IDLE_TIMEOUT_SEC}"),
    ("max_timeout_sec", f"INTEGER DEFAULT {DEFAULT_MAX_TIMEOUT_SEC}"), ("run_started_at", "TEXT"),
    ("session_id", "TEXT DEFAULT ''"), ("stop_reason", "TEXT DEFAULT ''"), ("stdout_bytes", "INTEGER DEFAULT 0"),
    ("stderr_bytes", "INTEGER DEFAULT 0"), ("execution_backend", "TEXT DEFAULT 'headless_cli'"),
    ("lease_epoch", "INTEGER DEFAULT 0"), ("active_lease_token", "TEXT DEFAULT ''"), ("lease_boot_id", "TEXT DEFAULT ''"),
    ("run_started_mono", "REAL"), ("heartbeat_mono", "REAL"), ("lease_expires_mono", "REAL"),
    ("parent_id", "TEXT DEFAULT ''"), ("dag_id", "TEXT DEFAULT ''"), ("depends_on_json", "TEXT DEFAULT '[]'"),
    ("auto_merge", "INTEGER DEFAULT 0"), ("blocker_json", "TEXT DEFAULT '{}'"),
    ("allowed_sensitive_paths_json", "TEXT DEFAULT '[]'"), ("isolation_mode", "TEXT DEFAULT 'best_effort'"),
    ("execution_policy", "TEXT DEFAULT 'turbo'"), ("risk_ack_json", "TEXT DEFAULT '{}'"),
    ("touch_scope_json", "TEXT DEFAULT '[]'"), ("sensitive_paths_json", "TEXT DEFAULT '[]'"),
    ("matter_code", "TEXT DEFAULT ''"),
)
_GATE_RUNS_MIGRATIONS = (
    ("started_at", "TEXT DEFAULT ''"), ("runner_exit_code", "INTEGER DEFAULT 0"), ("runner_duration_ms", "INTEGER DEFAULT 0"),
    ("timeout_kind", "TEXT DEFAULT ''"), ("retryable", "INTEGER DEFAULT 1"), ("runner_stdout", "TEXT DEFAULT ''"),
    ("runner_stderr", "TEXT DEFAULT ''"), ("gate_stdout", "TEXT DEFAULT ''"), ("gate_stderr", "TEXT DEFAULT ''"),
    ("log_paths_json", "TEXT DEFAULT '{}'"), ("transcript_entry_json", "TEXT DEFAULT '{}'"),
    ("session_id", "TEXT DEFAULT ''"), ("step_range", "TEXT DEFAULT ''"),
)


def build_heartbeat_from_row(row: Dict[str, Any], *, now_ts: Optional[float] = None, now_mono: Optional[float] = None) -> Optional[Dict[str, Any]]:
    status = str(row.get("status") or "")
    if status not in ("PENDING", "RUNNING"):
        return None
    started_at = row.get("run_started_at") or row.get("created_at") or None
    last_activity_at = row.get("heartbeat_at") or started_at or row.get("updated_at") or None
    same_boot = bool(row.get("lease_boot_id")) and str(row.get("lease_boot_id")) == get_boot_id()
    run_mono, hb_mono = row.get("run_started_mono"), row.get("heartbeat_mono")
    if same_boot and isinstance(run_mono, (int, float)) and not isinstance(run_mono, bool):
        eff_mono = mono_now() if now_mono is None else float(now_mono)
        elapsed_sec = max(0, int(eff_mono - float(run_mono)))
        idle_sec = max(0, int(eff_mono - float(hb_mono))) if isinstance(hb_mono, (int, float)) and not isinstance(hb_mono, bool) else elapsed_sec
    else:
        now_ep = time.time() if now_ts is None else float(now_ts)
        s_ep, l_ep = parse_iso_ts(started_at), parse_iso_ts(last_activity_at)
        elapsed_sec = max(0, int(now_ep - s_ep)) if s_ep is not None else 0
        idle_sec = max(0, int(now_ep - l_ep)) if l_ep is not None else 0
    pos_int = lambda v, d: int(v) if isinstance(v, int) and not isinstance(v, bool) and v > 0 else d
    return {
        "active": True, "phase": str(row.get("phase") or "").strip() or ("queued" if status == "PENDING" else "runner"),
        "strike": int(row.get("strikes") or 0), "maxStrikes": int(row.get("max_strikes") or 2),
        "startedAt": str(started_at) if started_at else None, "lastActivityAt": str(last_activity_at) if last_activity_at else None,
        "lastActivitySource": str(row.get("heartbeat_source") or ""), "idleSeconds": idle_sec, "elapsedSeconds": elapsed_sec,
        "idleTimeoutSec": pos_int(row.get("idle_timeout_sec"), DEFAULT_IDLE_TIMEOUT_SEC),
        "maxTimeoutSec": pos_int(row.get("max_timeout_sec"), DEFAULT_MAX_TIMEOUT_SEC),
        "stdoutBytes": max(0, int(row.get("stdout_bytes") or 0)), "stderrBytes": max(0, int(row.get("stderr_bytes") or 0)),
    }


def compute_bounty_metrics_from_rows(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Canonical pure metrics calculation shared by writable ledger and read-only projections."""
    counts = {
        "total": len(rows), "running": 0, "paused": 0, "readyToMerge": 0,
        "awaitingTriage": 0, "gateBlocked": 0, "merged": 0, "mergedEver": 0,
        "purged": 0, "reverted": 0,
    }
    status_map = {
        "PENDING": "running", "RUNNING": "running", "PAUSED": "paused",
        "READY_TO_MERGE": "readyToMerge", "AWAITING_TRIAGE": "awaitingTriage",
        "GATE_BLOCKED": "gateBlocked", "MERGED": "merged", "PURGED": "purged",
        "REVERTED": "reverted",
    }
    latencies: List[float] = []
    for row in rows:
        st = str(row.get("status") or "")
        if st in status_map:
            counts[status_map[st]] += 1
        if (isinstance(row.get("merge_commit_sha"), str) and row["merge_commit_sha"].strip()) or st in ("MERGED", "REVERTED"):
            counts["mergedEver"] += 1
        if st in ("MERGED", "PURGED", "REVERTED"):
            tr, td = parse_iso_ts(row.get("ready_at")), parse_iso_ts(row.get("decided_at"))
            if tr is not None and td is not None:
                latencies.append(max(0.0, td - tr))
    revert_rate = (counts["reverted"] / counts["mergedEver"]) if counts["mergedEver"] > 0 else 0.0
    purge_denom = counts["purged"] + counts["mergedEver"]
    purge_ratio = (counts["purged"] / purge_denom) if purge_denom > 0 else 0.0
    return {
        "revertRate": round(revert_rate, 6), "revertRatePct": round(revert_rate * 100.0, 1),
        "decisionLatencySec": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
        "purgeRatio": round(purge_ratio, 6), "purgeRatioPct": round(purge_ratio * 100.0, 1),
        "entryLocked": revert_rate > 0.10, "counts": counts,
    }


class BountyLedger:
    def __init__(self, agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> None:
        self.home_dir = resolve_agent_lens_home(agent_lens_home)
        self.db_path = self.home_dir / "ledger.db"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _open_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=20.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=20000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = self._open_conn()
        try:
            yield conn
        finally:
            conn.close()

    def db_version_token(self) -> Tuple[int, int, int, int, int]:
        return get_ledger_version_token(self.db_path)

    def has_active_bounties(self, repo_hash: str) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM bounties WHERE repo_hash = ? AND status IN ('PENDING', 'RUNNING') LIMIT 1", (repo_hash,)).fetchone() is not None

    @contextmanager
    def _tx_immediate(self) -> Iterator[sqlite3.Connection]:
        conn = self._open_conn()
        started = False
        try:
            deadline = time.monotonic() + 15.0
            while True:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    started = True
                    break
                except sqlite3.OperationalError as exc:
                    if any(w in str(exc).lower() for w in ("locked", "busy")) and time.monotonic() < deadline:
                        time.sleep(0.01)
                        continue
                    raise
            yield conn
            conn.execute("COMMIT")
            started = False
            _bump_ledger_generation(self.db_path)
        except BaseException:
            if started:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    started = False
            raise
        finally:
            conn.close()

    def _prepare_updates(self, fields: Dict[str, Any]) -> Dict[str, Any]:
        updates: Dict[str, Any] = {}
        for key, val in fields.items():
            if key not in _UPDATABLE_COLUMNS:
                raise ValueError(f"Unsupported bounty column: {key}")
            updates[key] = sanitize_summary_line(str(val or ""), extra_paths=(str(self.home_dir),)) if key == "summary_line" else val
        updates.setdefault("updated_at", utc_now_iso())
        return updates

    def _init_db(self) -> None:
        with _DB_INIT_LOCK:
            try:
                real_db = os.path.realpath(str(self.db_path))
                st = os.stat(real_db)
                if st.st_size > 0 and _INITIALIZED_DB_INODES.get(real_db) == (int(st.st_dev), int(st.st_ino)):
                    return
            except OSError:
                real_db = str(self.db_path)
            deadline = time.monotonic() + 15.0
            while True:
                try:
                    with self._connect() as conn:
                        mr = conn.execute("PRAGMA journal_mode;").fetchone()
                        if not mr or str(mr[0]).lower() != "wal":
                            conn.execute("PRAGMA journal_mode=WAL;")
                    break
                except sqlite3.OperationalError as exc:
                    if any(w in str(exc).lower() for w in ("locked", "busy")) and time.monotonic() < deadline:
                        time.sleep(0.015)
                        continue
                    raise
            with self._tx_immediate() as conn:
                for raw_stmt in _SCHEMA_SQL.split(";"):
                    if (stmt := raw_stmt.strip()):
                        conn.execute(stmt)
                for tbl, migs in (("bounties", _BOUNTIES_MIGRATIONS), ("gate_runs", _GATE_RUNS_MIGRATIONS)):
                    cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                    for col_name, col_def in migs:
                        if col_name not in cols:
                            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {col_def}")
            try:
                final_real = os.path.realpath(str(self.db_path))
                fst = os.stat(final_real)
                if fst.st_size > 0:
                    _INITIALIZED_DB_INODES[final_real] = (int(fst.st_dev), int(fst.st_ino))
            except OSError:
                _INITIALIZED_DB_INODES.pop(real_db, None)

    def create_bounty(
        self, *, repo_hash: str, repo_path: str, bounty_id: str, bounty_file: str, title: str, mode: str,
        status: str, max_strikes: int, objective: str, hard_invariants: Sequence[str], strikes: int = 0,
        branch_name: str = "", worktree_path: str = "", base_commit: str = "", head_commit: str = "",
        summary_line: str = "", owner_pid: Optional[int] = None,
        idle_timeout_sec: int = DEFAULT_IDLE_TIMEOUT_SEC, max_timeout_sec: int = DEFAULT_MAX_TIMEOUT_SEC,
        phase: str = "", run_started_at: Optional[str] = None, heartbeat_at: Optional[str] = None,
        heartbeat_source: str = "", execution_backend: str = "headless_cli", parent_id: str = "", dag_id: str = "",
        depends_on: Sequence[str] = (), auto_merge: bool = False, allowed_sensitive_paths: Sequence[str] = (),
        isolation_mode: str = "best_effort", execution_policy: str = "turbo",
        touch_scope: Sequence[str] = (), sensitive_paths: Sequence[str] = (),
        matter_code: str = "",
    ) -> Dict[str, Any]:
        if not isinstance(status, str) or status not in VALID_STATUSES:
            raise InvalidStateError("invalid_bounty_status", f"Unknown bounty status: {status!r}.", extra={"status": status})
        eff_backend = str(execution_backend or "headless_cli").strip() or "headless_cli"
        if eff_backend not in CONCRETE_EXECUTION_BACKENDS:
            raise ValueError(f"Unsupported execution_backend {execution_backend!r}; expected one of {CONCRETE_EXECUTION_BACKENDS}.")
        now = utc_now_iso()
        jd = lambda v: json.dumps(list(v), ensure_ascii=False)
        safe_summary = sanitize_summary_line(summary_line, extra_paths=(worktree_path, repo_path, str(self.home_dir)))
        with self._tx_immediate() as conn:
            if (ex := conn.execute("SELECT id, status FROM bounties WHERE repo_hash = ? AND id = ? COLLATE NOCASE LIMIT 1", (repo_hash, bounty_id)).fetchone()) is not None:
                raise BountyConflictError(bounty_id, str(ex["status"]), existing_id=str(ex["id"]))
            try:
                conn.execute(
                    """INSERT INTO bounties (
                        id, repo_hash, repo_path, bounty_file, title, mode, status, strikes, max_strikes,
                        branch_name, worktree_path, base_commit, head_commit, summary_line, objective,
                        hard_invariants_json, impossible_archived, owner_pid, phase, heartbeat_at, heartbeat_source,
                        idle_timeout_sec, max_timeout_sec, run_started_at, execution_backend, parent_id, dag_id,
                        depends_on_json, auto_merge, allowed_sensitive_paths_json, isolation_mode, execution_policy,
                        touch_scope_json, sensitive_paths_json, matter_code, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        bounty_id, repo_hash, repo_path, bounty_file, title, mode, status, int(strikes), int(max_strikes),
                        branch_name, worktree_path, base_commit, head_commit, safe_summary, objective, jd(hard_invariants),
                        owner_pid, phase or ("queued" if status in ("PENDING", "RUNNING") else ""),
                        heartbeat_at if heartbeat_at is not None else (now if status == "RUNNING" else None),
                        heartbeat_source, int(idle_timeout_sec), int(max_timeout_sec),
                        run_started_at if run_started_at is not None else (now if status == "RUNNING" else None),
                        eff_backend, str(parent_id or ""), str(dag_id or ""), jd(depends_on), 1 if auto_merge else 0,
                        jd(allowed_sensitive_paths), str(isolation_mode or "best_effort"), str(execution_policy or "turbo"),
                        jd(touch_scope), jd(sensitive_paths), str(matter_code or ""), now, now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                rn = conn.execute("SELECT id, status FROM bounties WHERE repo_hash = ? AND id = ? COLLATE NOCASE LIMIT 1", (repo_hash, bounty_id)).fetchone()
                raise BountyConflictError(bounty_id, str(rn["status"]) if rn else "", existing_id=str(rn["id"]) if rn else None) from exc
        row = self.get_bounty(repo_hash, bounty_id)
        assert row is not None
        return row

    def upsert_bounty(self, **kwargs: Any) -> Dict[str, Any]:
        return self.create_bounty(**kwargs)

    def update_bounty(self, repo_hash: str, bounty_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        if not fields:
            return self.get_bounty(repo_hash, bounty_id)
        updates = self._prepare_updates(fields)
        cols = ", ".join(f"{k} = ?" for k in updates)
        if "status" in updates:
            target = updates["status"]
            if not isinstance(target, str) or target not in VALID_STATUSES:
                raise InvalidStateError("invalid_bounty_status", f"Unknown bounty status: {target!r}.", extra={"status": target})
            with self._tx_immediate() as conn:
                cur_row = conn.execute("SELECT status FROM bounties WHERE repo_hash = ? AND id = ?", (repo_hash, bounty_id)).fetchone()
                if cur_row is None:
                    return None
                cur_st = str(cur_row["status"])
                validate_status_transition(cur_st, target, allow_same=True)
                if conn.execute(f"UPDATE bounties SET {cols} WHERE repo_hash = ? AND id = ? AND status = ?", [*updates.values(), repo_hash, bounty_id, cur_st]).rowcount <= 0:
                    return None
            return self.get_bounty(repo_hash, bounty_id)
        with self._tx_immediate() as conn:
            conn.execute(f"UPDATE bounties SET {cols} WHERE repo_hash = ? AND id = ?", [*updates.values(), repo_hash, bounty_id])
        return self.get_bounty(repo_hash, bounty_id)

    def update_bounty_if_not_status(self, repo_hash: str, bounty_id: str, *, forbidden_statuses: Sequence[str], **fields: Any) -> Optional[Dict[str, Any]]:
        if not fields:
            row = self.get_bounty(repo_hash, bounty_id)
            return None if (row is None or row["status"] in forbidden_statuses) else row
        updates = self._prepare_updates(fields)
        cols = ", ".join(f"{k} = ?" for k in updates)
        forb = [str(s) for s in forbidden_statuses if str(s)]
        if "status" in updates:
            target = updates["status"]
            if not isinstance(target, str) or target not in VALID_STATUSES:
                raise InvalidStateError("invalid_bounty_status", f"Unknown bounty status: {target!r}.", extra={"status": target})
            allowed = [s for s in VALID_STATUSES if (s == target or target in ALLOWED_STATUS_TRANSITIONS[s]) and s not in set(forb)]
            if not allowed:
                return None
            ph = ", ".join("?" for _ in allowed)
            sql, params = f"UPDATE bounties SET {cols} WHERE repo_hash = ? AND id = ? AND status IN ({ph})", [*updates.values(), repo_hash, bounty_id, *allowed]
        elif forb:
            ph = ", ".join("?" for _ in forb)
            sql, params = f"UPDATE bounties SET {cols} WHERE repo_hash = ? AND id = ? AND status NOT IN ({ph})", [*updates.values(), repo_hash, bounty_id, *forb]
        else:
            sql, params = f"UPDATE bounties SET {cols} WHERE repo_hash = ? AND id = ?", [*updates.values(), repo_hash, bounty_id]
        with self._tx_immediate() as conn:
            if conn.execute(sql, params).rowcount <= 0:
                return None
        return self.get_bounty(repo_hash, bounty_id)

    def update_bounty_if_status(self, repo_hash: str, bounty_id: str, *, expected_statuses: Sequence[str], **fields: Any) -> Optional[Dict[str, Any]]:
        expected = [str(s) for s in expected_statuses if str(s)]
        if "status" in fields:
            target = fields["status"]
            if not isinstance(target, str) or target not in VALID_STATUSES:
                raise InvalidStateError("invalid_bounty_status", f"Unknown bounty status: {target!r}.", extra={"status": target})
            for exp in expected:
                validate_status_transition(exp, target, allow_same=True)
        if not expected:
            return None
        if not fields:
            row = self.get_bounty(repo_hash, bounty_id)
            return None if (row is None or row["status"] not in expected) else row
        updates = self._prepare_updates(fields)
        cols = ", ".join(f"{k} = ?" for k in updates)
        ph = ", ".join("?" for _ in expected)
        with self._tx_immediate() as conn:
            if conn.execute(f"UPDATE bounties SET {cols} WHERE repo_hash = ? AND id = ? AND status IN ({ph})", [*updates.values(), repo_hash, bounty_id, *expected]).rowcount <= 0:
                return None
        return self.get_bounty(repo_hash, bounty_id)

    def reconcile_stale_running(self, repo_hash: str, *, active_ids: Sequence[str] = (), current_pid: Optional[int] = None, is_pid_alive_fn: Any = None) -> List[Dict[str, Any]]:
        return reap_dead_leases(self, repo_hash, active_ids=active_ids, current_pid=current_pid, is_pid_alive_fn=is_pid_alive_fn)

    def _hydrate_rows(self, conn: sqlite3.Connection, repo_hash: str, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not rows:
            return rows
        ann_counts: Dict[str, int] = {}
        attn_cats: Dict[str, str] = {}
        deps_map: Dict[str, List[str]] = {}
        single = str(rows[0]["id"]) if len(rows) == 1 else None
        where_b = "AND bounty_id = ?" if single else ""
        p = (repo_hash, single) if single else (repo_hash,)
        for r in conn.execute(f"SELECT bounty_id, COUNT(*) AS cnt FROM review_annotations WHERE repo_hash = ? {where_b} AND status = 'open' GROUP BY bounty_id", p).fetchall():
            ann_counts[str(r["bounty_id"])] = int(r["cnt"] or 0)
        for r in conn.execute(f"SELECT bounty_id, category FROM attention_items WHERE repo_hash = ? {where_b} AND status = 'open' ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 ELSE 2 END, created_at DESC", p).fetchall():
            attn_cats.setdefault(str(r["bounty_id"]), str(r["category"]))
        for r in conn.execute(f"SELECT bounty_id, depends_on_id FROM bounty_dependencies WHERE repo_hash = ? {where_b} ORDER BY depends_on_id ASC", p).fetchall():
            deps_map.setdefault(str(r["bounty_id"]), []).append(str(r["depends_on_id"]))
        for row in rows:
            bid = str(row["id"])
            row["open_annotations_count"] = ann_counts.get(bid, 0)
            row["attention_category"] = attn_cats.get(bid)
            if bid in deps_map:
                row["depends_on_list"] = deps_map[bid]
        return rows

    def get_bounty(self, repo_hash: str, bounty_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM bounties WHERE repo_hash = ? AND id = ?", (repo_hash, bounty_id)).fetchone()
            return self._hydrate_rows(conn, repo_hash, [dict(row)])[0] if row is not None else None

    def find_bounty_case_insensitive(self, repo_hash: str, bounty_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM bounties WHERE repo_hash = ? AND id = ? COLLATE NOCASE LIMIT 1", (repo_hash, bounty_id)).fetchone()
            return self._hydrate_rows(conn, repo_hash, [dict(row)])[0] if row is not None else None

    def list_bounties(self, repo_hash: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM bounties WHERE repo_hash = ? ORDER BY updated_at DESC, created_at DESC, id ASC", (repo_hash,)).fetchall()
            return self._hydrate_rows(conn, repo_hash, [dict(r) for r in rows])

    def list_bounties_multi(self, repo_hashes: Sequence[str]) -> List[Dict[str, Any]]:
        unique = list(dict.fromkeys(str(h) for h in repo_hashes if str(h).strip()))
        all_rows: List[Dict[str, Any]] = []
        with self._connect() as conn:
            for rh in unique:
                if (rows := conn.execute("SELECT * FROM bounties WHERE repo_hash = ? ORDER BY updated_at DESC, created_at DESC, id ASC", (rh,)).fetchall()):
                    all_rows.extend(self._hydrate_rows(conn, rh, [dict(r) for r in rows]))
        all_rows.sort(key=lambda r: str(r.get("id") or ""))
        all_rows.sort(key=lambda r: (str(r.get("updated_at") or ""), str(r.get("created_at") or "")), reverse=True)
        return all_rows

    def find_bounty_repo_hashes(self, bounty_id: str, repo_hashes: Sequence[str]) -> List[str]:
        unique = list(dict.fromkeys(str(h) for h in repo_hashes if str(h).strip()))
        if not unique or not bounty_id:
            return []
        ph = ", ".join("?" for _ in unique)
        with self._connect() as conn:
            found = {str(r["repo_hash"]) for r in conn.execute(f"SELECT repo_hash FROM bounties WHERE id = ? AND repo_hash IN ({ph})", [bounty_id, *unique]).fetchall()}
        return [rh for rh in unique if rh in found]

    def find_bounty_repo_hash(self, bounty_id: str, repo_hashes: Sequence[str]) -> Optional[str]:
        hits = self.find_bounty_repo_hashes(bounty_id, repo_hashes)
        return hits[0] if hits else None

    def record_gate_run(
        self, *, repo_hash: str, bounty_id: str, strike: int, stage: str, command: str, exit_code: int,
        passed: bool, reason: str, duration_ms: int, diagnostics: str, raw_stdout: str, raw_stderr: str,
        stack_trace: str, transcript: str, report_json: str, created_at: Optional[str] = None,
        started_at: str = "", runner_exit_code: Optional[int] = 0, runner_duration_ms: int = 0,
        timeout_kind: str = "", retryable: bool = True, runner_stdout: str = "", runner_stderr: str = "",
        gate_stdout: str = "", gate_stderr: str = "", log_paths_json: str = "{}",
        transcript_entry_json: str = "{}", session_id: str = "", step_range: str = "",
    ) -> int:
        ts = created_at or utc_now_iso()
        sql = """INSERT INTO gate_runs (
            repo_hash, bounty_id, strike, stage, command, exit_code, passed, reason, duration_ms, diagnostics,
            raw_stdout, raw_stderr, stack_trace, transcript, report_json, created_at, started_at,
            runner_exit_code, runner_duration_ms, timeout_kind, retryable, runner_stdout, runner_stderr,
            gate_stdout, gate_stderr, log_paths_json, transcript_entry_json, session_id, step_range
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
        rec_val = None if runner_exit_code is None else int(runner_exit_code)
        params = (
            repo_hash, bounty_id, int(strike), stage, command, int(exit_code), 1 if passed else 0, reason, int(duration_ms),
            diagnostics, raw_stdout, raw_stderr, stack_trace, transcript, report_json, ts, started_at or ts, rec_val,
            max(0, int(runner_duration_ms)), str(timeout_kind or ""), 1 if retryable else 0, runner_stdout, runner_stderr,
            gate_stdout, gate_stderr, log_paths_json or "{}", transcript_entry_json or "{}", str(session_id or ""), str(step_range or ""),
        )
        with self._tx_immediate() as conn:
            try:
                cur = conn.execute(sql, params)
            except sqlite3.IntegrityError:
                if rec_val is None:
                    cur = conn.execute(sql, params[:17] + (-1,) + params[18:])
                else:
                    raise
            return int(cur.lastrowid or 0)

    def get_gate_runs(self, repo_hash: str, bounty_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM gate_runs WHERE repo_hash = ? AND bounty_id = ? ORDER BY run_id ASC", (repo_hash, bounty_id)).fetchall()]

    def get_latest_gate_run(self, repo_hash: str, bounty_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM gate_runs WHERE repo_hash = ? AND bounty_id = ? ORDER BY run_id DESC LIMIT 1", (repo_hash, bounty_id)).fetchone()
            return dict(row) if row is not None else None

    def compute_metrics(self, repo_hash: str, rows: Optional[Sequence[Dict[str, Any]]] = None) -> Dict[str, Any]:
        rows = self.list_bounties(repo_hash) if rows is None else rows
        return compute_bounty_metrics_from_rows(rows)

    @staticmethod
    def to_public_card(row: Dict[str, Any]) -> Dict[str, Any]:
        raw_be = str(row.get("execution_backend") or "headless_cli").strip()
        depends_on: List[str] = []
        if isinstance(row.get("depends_on_list"), list):
            depends_on = [str(x) for x in row["depends_on_list"] if str(x).strip()]
        elif (rd := str(row.get("depends_on_json") or "").strip()) and rd != "[]":
            try:
                if isinstance(pd := json.loads(rd), list):
                    depends_on = [str(x) for x in pd if str(x).strip()]
            except (ValueError, TypeError):
                depends_on = []
        blocked_by: Optional[str] = None
        if (rb := str(row.get("blocker_json") or "").strip()) and rb != "{}":
            try:
                if isinstance(pb := json.loads(rb), dict) and pb.get("rootCauseBountyId"):
                    blocked_by = str(pb["rootCauseBountyId"])
            except (ValueError, TypeError):
                blocked_by = None
        repo_path_str = str(row.get("repo_path") or "")
        card = {
            "id": str(row["id"]),
            "title": _derive_title(str(row.get("title") or ""), "") or _derive_title(str(row.get("objective") or ""), str(row["id"])),
            "mode": str(row["mode"]), "executionBackend": raw_be if raw_be in CONCRETE_EXECUTION_BACKENDS else "headless_cli",
            "status": str(row["status"]), "strikes": int(row["strikes"]), "maxStrikes": int(row["max_strikes"]),
            "summaryLine": sanitize_summary_line(str(row["summary_line"] or ""), extra_paths=(str(row.get("worktree_path") or ""), repo_path_str)),
            "mergeCommitSha": row.get("merge_commit_sha") or None, "impossibleArchived": bool(row.get("impossible_archived")),
            "createdAt": str(row["created_at"]), "updatedAt": str(row["updated_at"]), "heartbeat": build_heartbeat_from_row(row),
            "parentId": str(row.get("parent_id") or "") or None, "dagId": str(row.get("dag_id") or "") or None,
            "matterCode": str(row.get("matter_code") or "") or None,
            "dependsOn": depends_on, "blockedBy": blocked_by, "stopReason": str(row.get("stop_reason") or ""),
            "openAnnotationsCount": max(0, int(row.get("open_annotations_count") or 0)),
            "attentionCategory": str(row["attention_category"]) if row.get("attention_category") else None,
            "repoPath": repo_path_str, "repoName": (pathlib.Path(repo_path_str).name if repo_path_str else "") or "local-repo",
        }
        for forbidden in FORBIDDEN_CARD_FIELDS:
            card.pop(forbidden, None)
        return card
