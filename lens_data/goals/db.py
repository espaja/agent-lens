"""Dedicated WAL SQLite persistence for Goal Contracts & Passive Side-Effects.

Stored at `${AGENT_LENS_HOME:-~/.agent-lens}/goals.db`, physically isolated from
the reviewed Matter ledger (`${XDG_DATA_HOME}/agent-lens/ledger.db`) and any
retired legacy files. Read-only helpers never create directories or databases.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import sqlite3
from datetime import datetime, timezone
from typing import Optional, Union

from ..runtime_paths import resolve_agent_lens_home

GOALS_SCHEMA_VERSION = 1

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS goal_bindings (
    binding_id TEXT PRIMARY KEY,
    ledger_id TEXT NOT NULL,
    matter_id TEXT NOT NULL,
    matter_code TEXT NOT NULL,
    md_path TEXT NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('managed', 'bound_readonly')),
    allowed_repos_json TEXT NOT NULL DEFAULT '[]',
    soft_budget_usd REAL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'paused', 'closed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(ledger_id, matter_id)
);
CREATE INDEX IF NOT EXISTS idx_goal_bindings_matter ON goal_bindings(ledger_id, matter_code);

CREATE TABLE IF NOT EXISTS contract_revisions (
    revision_id TEXT PRIMARY KEY,
    binding_id TEXT NOT NULL REFERENCES goal_bindings(binding_id) ON DELETE CASCADE,
    sha256 TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    summary_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_contract_revisions_binding ON contract_revisions(binding_id, observed_at DESC);

CREATE TABLE IF NOT EXISTS observation_windows (
    window_id TEXT PRIMARY KEY,
    binding_id TEXT NOT NULL REFERENCES goal_bindings(binding_id) ON DELETE CASCADE,
    repo_common_dir TEXT NOT NULL,
    worktree_path TEXT NOT NULL,
    base_head_sha TEXT NOT NULL DEFAULT '',
    base_branch TEXT NOT NULL DEFAULT '',
    baseline_dirty_json TEXT NOT NULL DEFAULT '[]',
    started_at TEXT NOT NULL,
    ended_at TEXT,
    last_seen_at TEXT NOT NULL,
    UNIQUE(binding_id, worktree_path)
);
CREATE INDEX IF NOT EXISTS idx_observation_windows_binding ON observation_windows(binding_id);

CREATE TABLE IF NOT EXISTS observations (
    obs_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_start INTEGER NOT NULL DEFAULT 1,
    turn_end INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_observations_provider_session ON observations(provider, session_id);

CREATE TABLE IF NOT EXISTS attributions (
    attr_id TEXT PRIMARY KEY,
    obs_id TEXT NOT NULL REFERENCES observations(obs_id) ON DELETE CASCADE,
    binding_id TEXT NOT NULL REFERENCES goal_bindings(binding_id) ON DELETE CASCADE,
    revision_id TEXT,
    level TEXT NOT NULL CHECK(level IN ('observed', 'linked', 'confirmed', 'candidate')),
    auto_level TEXT NOT NULL DEFAULT 'candidate' CHECK(auto_level IN ('observed', 'linked', 'candidate')),
    reason TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT 'auto' CHECK(decision IN ('auto', 'confirmed', 'dismissed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(obs_id, binding_id)
);
CREATE INDEX IF NOT EXISTS idx_attributions_binding ON attributions(binding_id, decision);

CREATE TABLE IF NOT EXISTS alert_states (
    alert_id TEXT PRIMARY KEY,
    binding_id TEXT NOT NULL REFERENCES goal_bindings(binding_id) ON DELETE CASCADE,
    rule TEXT NOT NULL,
    window_key TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'high',
    title TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    triggered_at TEXT NOT NULL,
    ack_at TEXT,
    resolved_at TEXT,
    UNIQUE(binding_id, rule, window_key)
);
CREATE INDEX IF NOT EXISTS idx_alert_states_binding ON alert_states(binding_id, resolved_at, ack_at);

CREATE TABLE IF NOT EXISTS source_cursors (
    cursor_key TEXT PRIMARY KEY,
    cursor_value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS goal_prefs (
    pref_key TEXT PRIMARY KEY,
    pref_value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def compute_ledger_id(db_path: Union[str, os.PathLike[str]]) -> str:
    real = os.path.realpath(os.fspath(db_path))
    return hashlib.sha256(real.encode("utf-8")).hexdigest()[:16]


def goals_db_path(agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    return resolve_agent_lens_home(agent_lens_home) / "goals.db"


def open_goals_db_ro(
    agent_lens_home: Optional[Union[str, pathlib.Path]] = None,
) -> Optional[sqlite3.Connection]:
    """Open goals.db strictly read-only. Returns None without creating any files if absent."""
    db_path = goals_db_path(agent_lens_home)
    try:
        if not db_path.is_file() or db_path.is_symlink():
            return None
    except OSError:
        return None
    wal_exists = pathlib.Path(str(db_path) + "-wal").exists()
    params = "?mode=ro" if wal_exists else "?mode=ro&immutable=1"
    conn = sqlite3.connect(db_path.as_uri() + params, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def open_goals_db(
    agent_lens_home: Optional[Union[str, pathlib.Path]] = None,
) -> sqlite3.Connection:
    """Open or initialize `${AGENT_LENS_HOME}/goals.db` in WAL mode."""
    root = resolve_agent_lens_home(agent_lens_home)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    db_path = root / "goals.db"
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(_SCHEMA_SQL)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
        (str(GOALS_SCHEMA_VERSION),),
    )
    conn.commit()
    return conn
