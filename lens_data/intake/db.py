"""Dedicated WAL SQLite + FTS5 persistence for the Absorption Adjudicator.

Stored at `${AGENT_LENS_HOME:-~/.agent-lens}/absorption.db`, physically isolated
from reviewed Matters (`ledger.db`) and Goal Contracts (`goals.db`).
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from ..runtime_paths import resolve_agent_lens_home
from .profile import PainEntry, TargetProfile

ABSORPTION_SCHEMA_VERSION = 1
_LOGGER = logging.getLogger(__name__)

EVALUATION_STATUSES = (
    "NEEDS_PASTE",
    "PENDING_HANDOFF",
    "ADOPTED",
    "ARCHIVED_COVERED",
    "DEFERRED",
    "ARCHIVED_REJECTED",
)

_ALLOWED_STATUS_TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    "PENDING_HANDOFF": ("ADOPTED", "ARCHIVED_REJECTED", "DEFERRED"),
    "DEFERRED": ("ARCHIVED_REJECTED",),
    "NEEDS_PASTE": ("ARCHIVED_REJECTED",),
    "ADOPTED": ("ARCHIVED_REJECTED",),
    "ARCHIVED_COVERED": (),
    "ARCHIVED_REJECTED": (),
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    repo_root_path TEXT NOT NULL,
    last_profile_hash TEXT NOT NULL DEFAULT '',
    last_pain_snapshot_json TEXT NOT NULL DEFAULT '[]',
    changed_pain_ids_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evaluations (
    evaluation_id TEXT PRIMARY KEY,
    source_fingerprint TEXT NOT NULL,
    project_id TEXT NOT NULL,
    profile_hash TEXT NOT NULL,
    normalized_focus_hint TEXT NOT NULL DEFAULT '',
    input_url TEXT NOT NULL DEFAULT '',
    canonical_url TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL CHECK(source_type IN ('repo', 'article')),
    fetch_depth TEXT NOT NULL CHECK(fetch_depth IN ('readme_only', 'tree_and_core_files', 'full_article', 'insufficient')),
    evidence_origin TEXT NOT NULL DEFAULT 'fetched' CHECK(evidence_origin IN ('fetched', 'pasted')),
    license_spdx TEXT NOT NULL DEFAULT 'UNKNOWN',
    clean_room_only INTEGER NOT NULL DEFAULT 0 CHECK(clean_room_only IN (0, 1)),
    focus_hint TEXT,
    extracted_snapshot TEXT NOT NULL DEFAULT '',
    verdict TEXT CHECK(verdict IS NULL OR verdict IN ('APPLY', 'PARTIAL', 'KEEP_CURRENT', 'SKIP_DEFER', 'SKIP_REJECT')),
    absorption_level TEXT CHECK(absorption_level IS NULL OR absorption_level IN ('L1_RULE_OR_GATE', 'L2_PATTERN_PORT', 'L3_DEPENDENCY_ADOPT', 'NONE')),
    matched_pain_ids_json TEXT NOT NULL DEFAULT '[]',
    evidence_confidence TEXT CHECK(evidence_confidence IS NULL OR evidence_confidence IN ('VERIFIED_BY_CODE', 'CLAIMED_ONLY', 'CONCEPTUAL')),
    extracted_essence TEXT NOT NULL DEFAULT '',
    archive_tldr TEXT NOT NULL DEFAULT '',
    revisit_trigger TEXT,
    verdict_payload_json TEXT,
    handoff_contract_json TEXT,
    status TEXT NOT NULL CHECK(status IN ('NEEDS_PASTE', 'PENDING_HANDOFF', 'ADOPTED', 'ARCHIVED_COVERED', 'DEFERRED', 'ARCHIVED_REJECTED')),
    model_used TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source_fingerprint, project_id, profile_hash, normalized_focus_hint)
);

CREATE INDEX IF NOT EXISTS idx_evaluations_project_status
    ON evaluations(project_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_evaluations_updated
    ON evaluations(updated_at DESC);
"""

_FTS_TRIGRAM_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS deferred_fts USING fts5(
    evaluation_id UNINDEXED,
    project_id UNINDEXED,
    extracted_essence,
    revisit_trigger,
    archive_tldr,
    canonical_url,
    tokenize='trigram'
);
"""

_FTS_UNICODE_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS deferred_fts USING fts5(
    evaluation_id UNINDEXED,
    project_id UNINDEXED,
    extracted_essence,
    revisit_trigger,
    archive_tldr,
    canonical_url,
    tokenize='unicode61'
);
"""

_STOP_EN = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "only",
    "have", "will", "not", "are", "was", "were", "can", "all", "use", "using",
    "more", "than", "over", "under", "based", "need", "needs", "support",
})
_STOP_ZH = frozenset({
    "当前", "目前", "需要", "支持", "实现", "功能", "问题", "痛点", "系统", "模块",
    "处理", "提供", "进行", "以及", "或者", "没有", "缺少", "无法", "容易", "通过",
    "基于", "本地", "项目",
})
_EN_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{1,31}")
_ZH_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_evaluation_id() -> str:
    return f"ev_{uuid.uuid4().hex[:16]}"


def absorption_db_path(agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    return resolve_agent_lens_home(agent_lens_home) / "absorption.db"


def _ensure_fts_table(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='deferred_fts'"
    ).fetchone()
    if row is not None:
        sql_txt = str(row["sql"] or "").lower()
        return "trigram" if "trigram" in sql_txt else "unicode61"
    try:
        conn.execute(_FTS_TRIGRAM_SQL)
        return "trigram"
    except sqlite3.OperationalError:
        conn.execute(_FTS_UNICODE_SQL)
        return "unicode61"


def open_absorption_db_ro(
    agent_lens_home: Optional[Union[str, pathlib.Path]] = None,
) -> Optional[sqlite3.Connection]:
    """Open absorption.db strictly read-only. Returns None without creating files if absent."""
    db_path = absorption_db_path(agent_lens_home)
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


def open_absorption_db(
    agent_lens_home: Optional[Union[str, pathlib.Path]] = None,
) -> sqlite3.Connection:
    """Open or initialize `${AGENT_LENS_HOME}/absorption.db` in WAL mode."""
    root = resolve_agent_lens_home(agent_lens_home)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    db_path = root / "absorption.db"
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(_SCHEMA_SQL)
    cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(evaluations)").fetchall()}
    if "evidence_origin" not in cols:
        conn.execute(
            "ALTER TABLE evaluations ADD COLUMN evidence_origin TEXT NOT NULL DEFAULT 'fetched'"
        )
    tokenizer = _ensure_fts_table(conn)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
        (str(ABSORPTION_SCHEMA_VERSION),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('fts_tokenizer', ?)",
        (tokenizer,),
    )
    conn.commit()
    return conn


def _parse_json_safe(raw: Optional[str], fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return fallback


def _row_to_evaluation_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "evaluation_id": str(row["evaluation_id"]),
        "source_fingerprint": str(row["source_fingerprint"]),
        "project_id": str(row["project_id"]),
        "profile_hash": str(row["profile_hash"]),
        "normalized_focus_hint": str(row["normalized_focus_hint"] or ""),
        "input_url": str(row["input_url"] or ""),
        "canonical_url": str(row["canonical_url"] or ""),
        "source_type": str(row["source_type"]),
        "fetch_depth": str(row["fetch_depth"]),
        "evidence_origin": (
            str(row["evidence_origin"])
            if "evidence_origin" in row.keys() and row["evidence_origin"]
            else ("pasted" if str(row["canonical_url"] or "") == "pasted://inline" else "fetched")
        ),
        "license_spdx": str(row["license_spdx"] or "UNKNOWN"),
        "clean_room_only": bool(row["clean_room_only"]),
        "focus_hint": row["focus_hint"],
        "extracted_snapshot": str(row["extracted_snapshot"] or ""),
        "verdict": row["verdict"],
        "absorption_level": row["absorption_level"],
        "matched_pain_ids": _parse_json_safe(row["matched_pain_ids_json"], []),
        "evidence_confidence": row["evidence_confidence"],
        "extracted_essence": str(row["extracted_essence"] or ""),
        "archive_tldr": str(row["archive_tldr"] or ""),
        "revisit_trigger": row["revisit_trigger"],
        "verdict_payload": _parse_json_safe(row["verdict_payload_json"], None),
        "handoff_contract": _parse_json_safe(row["handoff_contract_json"], None),
        "status": str(row["status"]),
        "model_used": str(row["model_used"] or ""),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _sync_deferred_fts(
    conn: sqlite3.Connection,
    *,
    evaluation_id: str,
    project_id: str,
    status: str,
    extracted_essence: str,
    revisit_trigger: Optional[str],
    archive_tldr: str,
    canonical_url: str,
) -> None:
    conn.execute("DELETE FROM deferred_fts WHERE evaluation_id = ?", (evaluation_id,))
    if status == "DEFERRED":
        conn.execute(
            """
            INSERT INTO deferred_fts(
                evaluation_id, project_id, extracted_essence, revisit_trigger, archive_tldr, canonical_url
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                evaluation_id,
                project_id,
                extracted_essence or "",
                revisit_trigger or "",
                archive_tldr or "",
                canonical_url or "",
            ),
        )


def register_project(
    conn: sqlite3.Connection,
    profile: TargetProfile,
) -> Tuple[Dict[str, Any], List[str]]:
    """Register or sync a project's live profile snapshot in `absorption.db`.

    Returns `(project_row_dict, newly_changed_pain_ids)`.
    """
    now = utc_now_iso()
    pains_payload = [p.to_dict() for p in profile.pain_ledger]
    pains_json = json.dumps(pains_payload, ensure_ascii=False, separators=(",", ":"))
    existing = conn.execute(
        "SELECT * FROM projects WHERE project_id = ?",
        (profile.project_id,),
    ).fetchone()

    changed_ids: List[str] = []
    if existing is None:
        conn.execute(
            """
            INSERT INTO projects(
                project_id, repo_root_path, last_profile_hash, last_pain_snapshot_json,
                changed_pain_ids_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile.project_id,
                os.path.realpath(profile.repo_root_path),
                profile.profile_hash,
                pains_json,
                "[]",
                now,
                now,
            ),
        )
        conn.commit()
    else:
        prev_pains = _parse_json_safe(existing["last_pain_snapshot_json"], [])
        prev_map = {
            str(p.get("id") or ""): str(p.get("summary") or "")
            for p in prev_pains
            if isinstance(p, Mapping) and p.get("id")
        }
        prev_changed = [
            str(pid)
            for pid in _parse_json_safe(existing["changed_pain_ids_json"], [])
            if isinstance(pid, str) and pid
        ]
        for entry in profile.pain_ledger:
            if entry.id not in prev_map or prev_map[entry.id] != entry.summary:
                changed_ids.append(entry.id)
        current_ids = {entry.id for entry in profile.pain_ledger}
        if changed_ids:
            merged_changed = list(dict.fromkeys([*prev_changed, *changed_ids]))
            merged_changed = [pid for pid in merged_changed if pid in current_ids]
        else:
            merged_changed = [pid for pid in prev_changed if pid in current_ids]
        changed_ids = merged_changed
        real_root = os.path.realpath(profile.repo_root_path)
        if (
            str(existing["repo_root_path"]) != real_root
            or str(existing["last_profile_hash"]) != profile.profile_hash
            or str(existing["last_pain_snapshot_json"]) != pains_json
            or str(existing["changed_pain_ids_json"]) != json.dumps(merged_changed, ensure_ascii=False)
        ):
            conn.execute(
                """
                UPDATE projects
                SET repo_root_path = ?,
                    last_profile_hash = ?,
                    last_pain_snapshot_json = ?,
                    changed_pain_ids_json = ?,
                    updated_at = ?
                WHERE project_id = ?
                """,
                (
                    real_root,
                    profile.profile_hash,
                    pains_json,
                    json.dumps(merged_changed, ensure_ascii=False, separators=(",", ":")),
                    now,
                    profile.project_id,
                ),
            )
            conn.commit()

    row = conn.execute(
        "SELECT * FROM projects WHERE project_id = ?",
        (profile.project_id,),
    ).fetchone()
    assert row is not None
    return (
        {
            "project_id": str(row["project_id"]),
            "repo_root_path": str(row["repo_root_path"]),
            "last_profile_hash": str(row["last_profile_hash"]),
            "last_pain_snapshot": _parse_json_safe(row["last_pain_snapshot_json"], []),
            "changed_pain_ids": _parse_json_safe(row["changed_pain_ids_json"], []),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        },
        changed_ids,
    )


def get_registered_project(
    conn: sqlite3.Connection,
    project_id: str,
) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT * FROM projects WHERE project_id = ?",
        (project_id.strip(),),
    ).fetchone()
    if row is None:
        return None
    return {
        "project_id": str(row["project_id"]),
        "repo_root_path": str(row["repo_root_path"]),
        "last_profile_hash": str(row["last_profile_hash"]),
        "last_pain_snapshot": _parse_json_safe(row["last_pain_snapshot_json"], []),
        "changed_pain_ids": _parse_json_safe(row["changed_pain_ids_json"], []),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def list_registered_projects(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM projects ORDER BY updated_at DESC, project_id ASC"
    ).fetchall()
    return [
        {
            "project_id": str(r["project_id"]),
            "repo_root_path": str(r["repo_root_path"]),
            "last_profile_hash": str(r["last_profile_hash"]),
            "last_pain_snapshot": _parse_json_safe(r["last_pain_snapshot_json"], []),
            "changed_pain_ids": _parse_json_safe(r["changed_pain_ids_json"], []),
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }
        for r in rows
    ]


def lookup_cached_evaluation(
    conn: sqlite3.Connection,
    *,
    source_fingerprint: str,
    project_id: str,
    profile_hash: str,
    normalized_focus_hint: str,
) -> Optional[Dict[str, Any]]:
    """Idempotent short-circuit lookup for completed evaluations."""
    row = conn.execute(
        """
        SELECT * FROM evaluations
        WHERE source_fingerprint = ?
          AND project_id = ?
          AND profile_hash = ?
          AND normalized_focus_hint = ?
          AND status != 'NEEDS_PASTE'
        LIMIT 1
        """,
        (source_fingerprint, project_id, profile_hash, normalized_focus_hint),
    ).fetchone()
    return _row_to_evaluation_dict(row) if row is not None else None


def get_prior_competitive_decisions(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    exclude_fingerprint: str = "",
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Fetch up to 5 recent PENDING_HANDOFF / ADOPTED decisions for incremental comparison."""
    rows = conn.execute(
        """
        SELECT evaluation_id, canonical_url, verdict, absorption_level, matched_pain_ids_json,
               archive_tldr, extracted_essence, status, updated_at
        FROM evaluations
        WHERE project_id = ?
          AND status IN ('PENDING_HANDOFF', 'ADOPTED')
          AND source_fingerprint != ?
        ORDER BY updated_at DESC
        LIMIT ?
        """,
        (project_id, exclude_fingerprint, max(1, min(limit, 10))),
    ).fetchall()
    return [
        {
            "evaluation_id": str(r["evaluation_id"]),
            "canonical_url": str(r["canonical_url"] or ""),
            "verdict": r["verdict"],
            "absorption_level": r["absorption_level"],
            "matched_pain_ids": _parse_json_safe(r["matched_pain_ids_json"], []),
            "archive_tldr": str(r["archive_tldr"] or ""),
            "extracted_essence": str(r["extracted_essence"] or ""),
            "status": str(r["status"]),
            "updated_at": str(r["updated_at"]),
        }
        for r in rows
    ]


_ELIGIBLE_REENTRY_STATUSES = frozenset({"NEEDS_PASTE", "DEFERRED"})


def validate_reentry_evaluation(
    conn: sqlite3.Connection,
    *,
    evaluation_id: str,
    project_id: str,
    canonical_url: Optional[str] = None,
    unwrapped_from_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate ownership, eligible re-entry status, and source compatibility before in-place update."""
    ev_id = evaluation_id.strip()
    row = conn.execute(
        "SELECT * FROM evaluations WHERE evaluation_id = ?",
        (ev_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Evaluation {ev_id!r} does not exist.")
    if str(row["project_id"]) != project_id:
        raise ValueError(
            f"Evaluation {ev_id!r} belongs to project {row['project_id']!r}, not {project_id!r}."
        )
    cur_status = str(row["status"])
    if cur_status not in _ELIGIBLE_REENTRY_STATUSES:
        raise ValueError(
            f"Evaluation {ev_id!r} has status {cur_status!r} and cannot be overwritten in place."
        )
    if canonical_url is not None:
        prev_canon = str(row["canonical_url"] or "")
        prev_input = str(row["input_url"] or "")
        same_source = (
            prev_canon == canonical_url
            or (prev_input and prev_input == canonical_url)
            or (unwrapped_from_url and unwrapped_from_url in (prev_canon, prev_input))
            or prev_canon == "pasted://inline"
            or canonical_url == "pasted://inline"
        )
        if not same_source:
            raise ValueError(
                f"Evaluation {ev_id!r} targets {prev_canon!r}, not {canonical_url!r}."
            )
    return _row_to_evaluation_dict(row)


def count_evaluations_by_status(
    conn: sqlite3.Connection,
    *,
    project_id: Optional[str] = None,
) -> Dict[str, int]:
    """Count all evaluations across the entire ledger grouped by status."""
    counts = {st: 0 for st in EVALUATION_STATUSES}
    if project_id and project_id.strip():
        rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM evaluations WHERE project_id = ? GROUP BY status",
            (project_id.strip(),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM evaluations GROUP BY status"
        ).fetchall()
    for r in rows:
        st = str(r["status"] or "")
        if st in counts:
            counts[st] = int(r["cnt"] or 0)
    return counts


def upsert_evaluation(
    conn: sqlite3.Connection,
    *,
    source_fingerprint: str,
    project_id: str,
    profile_hash: str,
    normalized_focus_hint: str,
    input_url: str,
    canonical_url: str,
    source_type: str,
    fetch_depth: str,
    evidence_origin: str = "fetched",
    license_spdx: str,
    clean_room_only: bool,
    focus_hint: Optional[str],
    extracted_snapshot: str,
    verdict: Optional[str],
    absorption_level: Optional[str],
    matched_pain_ids: Sequence[str],
    evidence_confidence: Optional[str],
    extracted_essence: str,
    archive_tldr: str,
    revisit_trigger: Optional[str],
    verdict_payload: Optional[Mapping[str, Any]],
    handoff_contract: Optional[Mapping[str, Any]],
    status: str,
    model_used: str = "",
    existing_evaluation_id: Optional[str] = None,
    unwrapped_from_url: Optional[str] = None,
) -> Dict[str, Any]:
    now = utc_now_iso()
    matched_json = json.dumps(list(matched_pain_ids), ensure_ascii=False, separators=(",", ":"))
    verdict_json = (
        json.dumps(dict(verdict_payload), ensure_ascii=False, separators=(",", ":"))
        if verdict_payload is not None
        else None
    )
    handoff_json = (
        json.dumps(dict(handoff_contract), ensure_ascii=False, separators=(",", ":"))
        if handoff_contract is not None
        else None
    )

    eff_origin = "pasted" if str(evidence_origin).strip().lower() == "pasted" else "fetched"

    started_tx = False
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        if existing_evaluation_id:
            validate_reentry_evaluation(
                conn,
                evaluation_id=existing_evaluation_id,
                project_id=project_id,
                canonical_url=canonical_url,
                unwrapped_from_url=unwrapped_from_url,
            )

        existing = conn.execute(
            """
            SELECT evaluation_id, created_at, status FROM evaluations
            WHERE source_fingerprint = ?
              AND project_id = ?
              AND profile_hash = ?
              AND normalized_focus_hint = ?
            LIMIT 1
            """,
            (source_fingerprint, project_id, profile_hash, normalized_focus_hint),
        ).fetchone()

        is_reentry_update = False
        if existing is not None:
            if existing_evaluation_id and str(existing["evaluation_id"]) != existing_evaluation_id.strip():
                raise ValueError(
                    f"Re-evaluation of {existing_evaluation_id!r} collides with existing evaluation "
                    f"{existing['evaluation_id']!r}; refusing to overwrite a different record."
                )
            if str(existing["status"]) == "ADOPTED":
                raise ValueError(
                    f"Evaluation {existing['evaluation_id']!r} is already ADOPTED and cannot be overwritten."
                )

        if existing is None and existing_evaluation_id:
            by_id = conn.execute(
                """
                SELECT evaluation_id, created_at, status FROM evaluations
                WHERE evaluation_id = ?
                  AND project_id = ?
                  AND status IN ('NEEDS_PASTE', 'DEFERRED')
                """,
                (existing_evaluation_id.strip(), project_id),
            ).fetchone()
            if by_id is not None:
                existing = by_id
                is_reentry_update = True

        if existing is not None:
            ev_id = str(existing["evaluation_id"])
            status_guard = (
                "AND status IN ('NEEDS_PASTE', 'DEFERRED')"
                if is_reentry_update
                else "AND status != 'ADOPTED'"
            )
            cur = conn.execute(
                f"""
                UPDATE evaluations
                SET source_fingerprint = ?,
                    project_id = ?,
                    profile_hash = ?,
                    normalized_focus_hint = ?,
                    input_url = ?,
                    canonical_url = ?,
                    source_type = ?,
                    fetch_depth = ?,
                    evidence_origin = ?,
                    license_spdx = ?,
                    clean_room_only = ?,
                    focus_hint = ?,
                    extracted_snapshot = ?,
                    verdict = ?,
                    absorption_level = ?,
                    matched_pain_ids_json = ?,
                    evidence_confidence = ?,
                    extracted_essence = ?,
                    archive_tldr = ?,
                    revisit_trigger = ?,
                    verdict_payload_json = ?,
                    handoff_contract_json = ?,
                    status = ?,
                    model_used = ?,
                    updated_at = ?
                WHERE evaluation_id = ? AND project_id = ? {status_guard}
                """,
                (
                    source_fingerprint,
                    project_id,
                    profile_hash,
                    normalized_focus_hint,
                    input_url,
                    canonical_url,
                    source_type,
                    fetch_depth,
                    eff_origin,
                    license_spdx,
                    1 if clean_room_only else 0,
                    focus_hint,
                    extracted_snapshot,
                    verdict,
                    absorption_level,
                    matched_json,
                    evidence_confidence,
                    extracted_essence,
                    archive_tldr,
                    revisit_trigger,
                    verdict_json,
                    handoff_json,
                    status,
                    model_used,
                    now,
                    ev_id,
                    project_id,
                ),
            )
            if cur.rowcount != 1:
                raise ValueError(
                    f"Evaluation {ev_id!r} changed status concurrently and could not be overwritten."
                )
        else:
            ev_id = new_evaluation_id()
            conn.execute(
                """
                INSERT INTO evaluations(
                    evaluation_id, source_fingerprint, project_id, profile_hash, normalized_focus_hint,
                    input_url, canonical_url, source_type, fetch_depth, evidence_origin, license_spdx, clean_room_only,
                    focus_hint, extracted_snapshot, verdict, absorption_level, matched_pain_ids_json,
                    evidence_confidence, extracted_essence, archive_tldr, revisit_trigger,
                    verdict_payload_json, handoff_contract_json, status, model_used, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev_id,
                    source_fingerprint,
                    project_id,
                    profile_hash,
                    normalized_focus_hint,
                    input_url,
                    canonical_url,
                    source_type,
                    fetch_depth,
                    eff_origin,
                    license_spdx,
                    1 if clean_room_only else 0,
                    focus_hint,
                    extracted_snapshot,
                    verdict,
                    absorption_level,
                    matched_json,
                    evidence_confidence,
                    extracted_essence,
                    archive_tldr,
                    revisit_trigger,
                    verdict_json,
                    handoff_json,
                    status,
                    model_used,
                    now,
                    now,
                ),
            )

        _sync_deferred_fts(
            conn,
            evaluation_id=ev_id,
            project_id=project_id,
            status=status,
            extracted_essence=extracted_essence,
            revisit_trigger=revisit_trigger,
            archive_tldr=archive_tldr,
            canonical_url=canonical_url,
        )
        if started_tx:
            conn.commit()
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise
    row = conn.execute("SELECT * FROM evaluations WHERE evaluation_id = ?", (ev_id,)).fetchone()
    assert row is not None
    return _row_to_evaluation_dict(row)


def get_evaluation(
    conn: sqlite3.Connection,
    evaluation_id: str,
) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT * FROM evaluations WHERE evaluation_id = ?",
        (evaluation_id.strip(),),
    ).fetchone()
    return _row_to_evaluation_dict(row) if row is not None else None


def list_evaluations(
    conn: sqlite3.Connection,
    *,
    project_id: Optional[str] = None,
    status: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if project_id and project_id.strip():
        clauses.append("project_id = ?")
        params.append(project_id.strip())
    if status and status.strip():
        st = status.strip().upper()
        if st == "ARCHIVED":
            clauses.append("status IN ('ARCHIVED_COVERED', 'ARCHIVED_REJECTED', 'ADOPTED')")
        elif st in EVALUATION_STATUSES:
            clauses.append("status = ?")
            params.append(st)
    if query and query.strip():
        like_pat = f"%{query.strip()}%"
        clauses.append(
            "(canonical_url LIKE ? OR archive_tldr LIKE ? OR extracted_essence LIKE ? OR revisit_trigger LIKE ? OR focus_hint LIKE ?)"
        )
        params.extend([like_pat, like_pat, like_pat, like_pat, like_pat])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(limit, 500)))
    rows = conn.execute(
        f"SELECT * FROM evaluations {where_sql} ORDER BY updated_at DESC LIMIT ?",
        tuple(params),
    ).fetchall()
    return [_row_to_evaluation_dict(r) for r in rows]


def update_evaluation_status(
    conn: sqlite3.Connection,
    *,
    evaluation_id: str,
    new_status: str,
) -> Dict[str, Any]:
    target = new_status.strip().upper()
    if target not in EVALUATION_STATUSES:
        raise ValueError(f"Unsupported evaluation status: {new_status!r}")
    ev_id = evaluation_id.strip()
    started_tx = False
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        row = conn.execute(
            "SELECT * FROM evaluations WHERE evaluation_id = ?",
            (ev_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Evaluation not found: {evaluation_id}")
        current = str(row["status"])
        if current != target:
            allowed = _ALLOWED_STATUS_TRANSITIONS.get(current, ())
            if target not in allowed:
                raise ValueError(f"Transition from {current} to {target} is not allowed.")
            now = utc_now_iso()
            cur = conn.execute(
                "UPDATE evaluations SET status = ?, updated_at = ? WHERE evaluation_id = ? AND status = ?",
                (target, now, ev_id, current),
            )
            if cur.rowcount != 1:
                raise ValueError(f"Evaluation {ev_id!r} changed status concurrently.")
            _sync_deferred_fts(
                conn,
                evaluation_id=ev_id,
                project_id=str(row["project_id"]),
                status=target,
                extracted_essence=str(row["extracted_essence"] or ""),
                revisit_trigger=row["revisit_trigger"],
                archive_tldr=str(row["archive_tldr"] or ""),
                canonical_url=str(row["canonical_url"] or ""),
            )
        if started_tx:
            conn.commit()
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise
    updated = conn.execute(
        "SELECT * FROM evaluations WHERE evaluation_id = ?",
        (ev_id,),
    ).fetchone()
    assert updated is not None
    return _row_to_evaluation_dict(updated)


def _extract_search_terms(text: str) -> List[str]:
    terms: List[str] = []
    seen = set()

    def _add(tok: str) -> None:
        clean = tok.strip()
        low = clean.lower()
        if not clean or low in seen:
            return
        seen.add(low)
        terms.append(clean)

    for m in _EN_TOKEN_RE.findall(text):
        low = m.lower()
        if len(m) >= 3 and low not in _STOP_EN:
            _add(m)
    for run in _ZH_RUN_RE.findall(text):
        # Emit salient 2-char and 3-char overlapping slices for CJK trigram & substring match
        if len(run) <= 4 and run not in _STOP_ZH:
            _add(run)
        for size in (3, 2):
            if len(run) < size:
                continue
            for i in range(0, len(run) - size + 1):
                chunk = run[i : i + size]
                if chunk not in _STOP_ZH:
                    _add(chunk)
    return terms[:40]


def _fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def find_deferred_wakeups(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    pains: Sequence[PainEntry],
    changed_pain_ids: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Query FTS5 index over `DEFERRED` items to surface wakeup candidates matching `pain_ledger`."""
    if not pains:
        return []
    changed_set = set(changed_pain_ids or ())
    meta_row = conn.execute(
        "SELECT value FROM meta WHERE key = 'fts_tokenizer'"
    ).fetchone()
    tokenizer = str(meta_row["value"]) if meta_row else "unicode61"

    # Candidate evaluation IDs gathered via FTS5 first, then scored deterministically.
    candidate_hits: Dict[str, Dict[str, Any]] = {}
    for pain in pains:
        terms = _extract_search_terms(pain.summary)
        if not terms:
            continue
        min_fts_len = 3 if tokenizer == "trigram" else 2
        fts_terms = [t for t in terms if len(t) >= min_fts_len]
        short_terms = [t for t in terms if len(t) < min_fts_len]
        matched_ids = set()
        if fts_terms:
            fts_query = " OR ".join(_fts_quote(t) for t in fts_terms[:16])
            try:
                rows = conn.execute(
                    """
                    SELECT evaluation_id
                    FROM deferred_fts
                    WHERE project_id = ? AND deferred_fts MATCH ?
                    LIMIT 25
                    """,
                    (project_id, fts_query),
                ).fetchall()
                matched_ids.update(str(r["evaluation_id"]) for r in rows)
            except sqlite3.OperationalError as exc:
                _LOGGER.debug("FTS5 wakeup match fallback for %s: %s", project_id, exc)

        # Always union short terms that FTS5 trigram cannot index (e.g. 2-char CJK words)
        # or all terms when FTS returned nothing.
        scan_terms = terms if not matched_ids else short_terms
        if scan_terms:
            deferred_rows = conn.execute(
                """
                SELECT evaluation_id, extracted_essence, revisit_trigger, archive_tldr
                FROM evaluations
                WHERE project_id = ? AND status = 'DEFERRED'
                """,
                (project_id,),
            ).fetchall()
            for dr in deferred_rows:
                hay = (
                    f"{dr['revisit_trigger'] or ''}\n{dr['extracted_essence'] or ''}\n{dr['archive_tldr'] or ''}"
                ).lower()
                if any(t.lower() in hay for t in scan_terms):
                    matched_ids.add(str(dr["evaluation_id"]))

        if not matched_ids:
            continue

        placeholders = ",".join("?" for _ in matched_ids)
        eval_rows = conn.execute(
            f"SELECT * FROM evaluations WHERE status = 'DEFERRED' AND evaluation_id IN ({placeholders})",
            tuple(matched_ids),
        ).fetchall()
        for er in eval_rows:
            ev_id = str(er["evaluation_id"])
            trigger_low = str(er["revisit_trigger"] or "").lower()
            essence_low = str(er["extracted_essence"] or "").lower()
            tldr_low = str(er["archive_tldr"] or "").lower()
            hit_terms = [
                t
                for t in terms
                if t.lower() in trigger_low or t.lower() in essence_low or t.lower() in tldr_low
            ]
            if not hit_terms:
                continue
            trigger_hits = [t for t in hit_terms if t.lower() in trigger_low]
            score = len(trigger_hits) * 3 + len(hit_terms) + (4 if pain.id in changed_set else 0)
            rec = candidate_hits.setdefault(
                ev_id,
                {
                    "evaluation": _row_to_evaluation_dict(er),
                    "matched_pains": [],
                    "matched_terms": [],
                    "has_new_pain_match": False,
                    "score": 0,
                },
            )
            if not any(mp["id"] == pain.id for mp in rec["matched_pains"]):
                rec["matched_pains"].append(pain.to_dict())
            for ht in hit_terms:
                if ht not in rec["matched_terms"] and len(rec["matched_terms"]) < 8:
                    rec["matched_terms"].append(ht)
            if pain.id in changed_set:
                rec["has_new_pain_match"] = True
            rec["score"] += score

    ranked = sorted(
        candidate_hits.values(),
        key=lambda item: (
            1 if item["has_new_pain_match"] else 0,
            item["score"],
            item["evaluation"]["updated_at"],
        ),
        reverse=True,
    )
    return ranked
