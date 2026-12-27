"""Provenance reverse protection lock, coarse bucketed state fingerprints, and suppression ledger.

CRITICAL INVARIANT:
- Provenance (sessions, matters, goal contracts) acts ONLY as a reverse protection lock
  blocking cleanup of active/unresolved items. It is NEVER sufficient justification to
  classify an item as safe to delete.
- Suppressions rely strictly on coarse state-fingerprint equality + expiry timestamp
  (no conditional rule engine). Any cross-bucket transition wakes the item automatically.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import pathlib
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from ..external_sessions import scan_external_session_summaries
from ..goals.db import goals_db_path, open_goals_db_ro
from ..matter_ledger.discovery import parse_repos_json
from ..matter_ledger.policy import resolve_xdg_paths
from ..runtime_paths import resolve_agent_lens_home
from ..schema import WorkspaceNode, parse_iso_timestamp, safe_load_json, ts_to_iso, uri_to_path
from ..session_store import APP_SUBDIRS, SessionStore

DEFAULT_SUPPRESS_TTL_DAYS = 14.0
RECENT_SESSION_LOCK_WINDOW_SEC = 24 * 3600.0
DEFAULT_EXTERNAL_SESSION_LIMIT = 5000
_LOG = logging.getLogger(__name__)
_SUPPRESSIONS_THREAD_LOCK = threading.RLock()

_SIZE_BUCKETS: Tuple[Tuple[int, str], ...] = (
    (1, "0B"),
    (10 * 1024 * 1024, "<10MB"),
    (100 * 1024 * 1024, "10MB-100MB"),
    (500 * 1024 * 1024, "100MB-500MB"),
    (2 * 1024 * 1024 * 1024, "500MB-2GB"),
    (10 * 1024 * 1024 * 1024, "2GB-10GB"),
    (50 * 1024 * 1024 * 1024, "10GB-50GB"),
)


def size_to_bucket(size_bytes: int) -> str:
    n = max(0, int(size_bytes or 0))
    for limit, label in _SIZE_BUCKETS:
        if n < limit:
            return label
    return ">=50GB"


def compute_state_fingerprint(state_buckets: Mapping[str, Any]) -> str:
    canonical = {
        "matterStatus": str(state_buckets.get("matterStatus") or "none"),
        "sizeBucket": str(state_buckets.get("sizeBucket") or ""),
        "nonCacheSuffixes": sorted({str(x) for x in (state_buckets.get("nonCacheSuffixes") or ()) if str(x)}),
        "configHash": str(state_buckets.get("configHash") or ""),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def checkup_suppressions_path(agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    return resolve_agent_lens_home(agent_lens_home) / "checkup_suppressions.json"


def load_suppressions_ro(agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> Dict[str, Dict[str, Any]]:
    """Read suppression ledger strictly read-only. Never creates files or directories."""
    p = checkup_suppressions_path(agent_lens_home)
    data = safe_load_json(p)
    if not isinstance(data, dict):
        return {}
    entries = data.get("suppressions")
    if not isinstance(entries, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for k, v in entries.items():
        if isinstance(k, str) and isinstance(v, dict) and v.get("stateFingerprint"):
            out[k] = dict(v)
    return out


def _atomic_write_json(path: pathlib.Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError as exc:
            _LOG.debug("Cleanup unlink ignored %s: %s", type(exc).__name__, exc)
        raise


@contextlib.contextmanager
def _lock_suppressions(agent_lens_home: Optional[Union[str, pathlib.Path]]) -> Iterator[None]:
    """Serialize suppression ledger read-modify-write updates across threads and processes."""
    lock_path = resolve_agent_lens_home(agent_lens_home) / ".checkup_suppressions.lock"
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _SUPPRESSIONS_THREAD_LOCK:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def save_suppression_entry(
    agent_lens_home: Optional[Union[str, pathlib.Path]],
    *,
    finding_key: str,
    state_fingerprint: str,
    state_buckets: Mapping[str, Any],
    reason: str = "",
    ttl_days: float = DEFAULT_SUPPRESS_TTL_DAYS,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    eff_now = float(now_ts) if now_ts is not None else time.time()
    eff_ttl = max(1.0, min(180.0, float(ttl_days)))
    exp_ts = eff_now + (eff_ttl * 86400.0)
    record = {
        "findingKey": finding_key,
        "stateFingerprint": state_fingerprint,
        "stateBuckets": {
            "matterStatus": str(state_buckets.get("matterStatus") or "none"),
            "sizeBucket": str(state_buckets.get("sizeBucket") or ""),
            "nonCacheSuffixes": sorted({str(x) for x in (state_buckets.get("nonCacheSuffixes") or ()) if str(x)}),
            "configHash": str(state_buckets.get("configHash") or ""),
        },
        "reason": str(reason or "").strip()[:240],
        "suppressedAtTs": eff_now,
        "suppressedAt": ts_to_iso(eff_now),
        "expiresAtTs": exp_ts,
        "expiresAt": ts_to_iso(exp_ts),
        "ttlDays": eff_ttl,
    }
    with _lock_suppressions(agent_lens_home):
        current = load_suppressions_ro(agent_lens_home)
        current[finding_key] = record
        _atomic_write_json(
            checkup_suppressions_path(agent_lens_home),
            {"schemaVersion": 1, "suppressions": current},
        )
    return record


def remove_suppression_entry(
    agent_lens_home: Optional[Union[str, pathlib.Path]],
    *,
    finding_key: str,
) -> bool:
    with _lock_suppressions(agent_lens_home):
        current = load_suppressions_ro(agent_lens_home)
        if finding_key not in current:
            return False
        del current[finding_key]
        _atomic_write_json(
            checkup_suppressions_path(agent_lens_home),
            {"schemaVersion": 1, "suppressions": current},
        )
        return True


def retire_suppression_entries(
    agent_lens_home: Optional[Union[str, pathlib.Path]],
    finding_keys: Iterable[str],
    *,
    expected_records: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> int:
    """Remove expired or fingerprint-mismatched suppression entries under lock.

    When `expected_records` is supplied, each key is only retired if the current on-disk
    record still matches the inspected record (preventing loss of concurrent renewals).
    """
    to_drop = {str(k) for k in finding_keys if str(k)}
    if not to_drop:
        return 0
    with _lock_suppressions(agent_lens_home):
        current = load_suppressions_ro(agent_lens_home)
        removed = 0
        for k in to_drop:
            cur_rec = current.get(k)
            if cur_rec is None:
                continue
            if expected_records is not None and k in expected_records:
                exp = expected_records[k]
                if (
                    str(cur_rec.get("stateFingerprint") or "") != str(exp.get("stateFingerprint") or "")
                    or float(cur_rec.get("suppressedAtTs") or 0.0) != float(exp.get("suppressedAtTs") or 0.0)
                    or float(cur_rec.get("expiresAtTs") or 0.0) != float(exp.get("expiresAtTs") or 0.0)
                ):
                    continue
            del current[k]
            removed += 1
        if removed > 0:
            _atomic_write_json(
                checkup_suppressions_path(agent_lens_home),
                {"schemaVersion": 1, "suppressions": current},
            )
        return removed


def _open_sqlite_ro(db_path: pathlib.Path) -> Optional[sqlite3.Connection]:
    try:
        if not db_path.is_file() or db_path.is_symlink():
            return None
    except OSError:
        return None
    wal_exists = pathlib.Path(str(db_path) + "-wal").exists()
    params = "?mode=ro" if wal_exists else "?mode=ro&immutable=1"
    try:
        conn = sqlite3.connect(db_path.as_uri() + params, uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=3000;")
        return conn
    except sqlite3.Error:
        return None


def _norm_real(path_str: str) -> str:
    s = str(path_str or "").strip()
    if not s:
        return ""
    try:
        return os.path.realpath(os.path.expanduser(s)).rstrip(os.sep)
    except OSError:
        return s.rstrip(os.sep)


def _path_matches_scope(target_real: str, scope_real: str) -> bool:
    if not target_real or not scope_real:
        return False
    return (
        target_real == scope_real
        or target_real.startswith(scope_real + os.sep)
        or scope_real.startswith(target_real + os.sep)
    )


def collect_provenance_index(
    home_dir: pathlib.Path,
    agent_lens_home: Optional[Union[str, pathlib.Path]],
    workspaces: Sequence[WorkspaceNode],
    *,
    now_ts: float,
    code_root: Optional[pathlib.Path] = None,
    global_agents_dir: Optional[pathlib.Path] = None,
    gemini_dir: Optional[pathlib.Path] = None,
    ledger_db_override: Optional[pathlib.Path] = None,
    extra_session_mtimes: Optional[Mapping[str, float]] = None,
    session_store_sessions: Optional[Sequence[Mapping[str, Any]]] = None,
    include_live_sessions: bool = True,
    external_session_limit: int = DEFAULT_EXTERNAL_SESSION_LIMIT,
) -> Dict[str, Any]:
    """Collect read-only matter, goal-contract, and real workspace-associated session timestamps.

    Tracks `sourceErrors` explicitly so unreadable provenance stores fail closed instead of
    being mistaken for an empty active-work set.
    """
    matters: List[Dict[str, Any]] = []
    source_errors: List[str] = []
    xdg = resolve_xdg_paths(dict(os.environ, HOME=str(home_dir)))
    ledger_path = ledger_db_override or pathlib.Path(xdg.db_path)
    ledger_present = False
    try:
        ledger_present = ledger_path.exists() or ledger_path.is_symlink()
    except OSError as exc:
        _LOG.debug("Ledger stat failed %s: %s", type(exc).__name__, exc)
        source_errors.append("matter_ledger_unreadable")
    conn_m = _open_sqlite_ro(ledger_path)
    if ledger_present and conn_m is None:
        source_errors.append("matter_ledger_unreadable")
    if conn_m is not None:
        with closing(conn_m):
            try:
                rows = conn_m.execute(
                    "SELECT code, status_gate, project_group, scope_hint, repos_json, updated_at FROM matters"
                ).fetchall()
                for row in rows:
                    raw_scope = str(row["scope_hint"] or "").strip()
                    repos_raw = parse_repos_json(row["repos_json"], raw_scope)
                    matters.append({
                        "code": str(row["code"] or ""),
                        "statusGate": str(row["status_gate"] or "active"),
                        "projectGroup": str(row["project_group"] or "").strip().lower(),
                        "scopeHint": raw_scope.lower(),
                        "repoPaths": [_norm_real(p) for p in repos_raw if p],
                        "updatedAt": float(row["updated_at"] or 0),
                    })
            except sqlite3.Error as exc:
                _LOG.debug("Ignored ledger sqlite error %s: %s", type(exc).__name__, exc)
                source_errors.append("matter_ledger_unreadable")

    # Active goal contracts & observation worktree windows from goals.db (never creates DB)
    active_goal_repos: List[Tuple[str, str]] = []
    active_goal_worktrees: List[Tuple[str, str]] = []
    g_path = goals_db_path(agent_lens_home)
    goals_present = False
    try:
        goals_present = g_path.exists() or g_path.is_symlink()
    except OSError as exc:
        _LOG.debug("Goals stat failed %s: %s", type(exc).__name__, exc)
        source_errors.append("goals_db_unreadable")
    try:
        conn_g = open_goals_db_ro(agent_lens_home)
    except (sqlite3.Error, OSError) as exc:
        _LOG.debug("Goals DB open failed %s: %s", type(exc).__name__, exc)
        conn_g = None
        source_errors.append("goals_db_unreadable")
    if goals_present and conn_g is None and "goals_db_unreadable" not in source_errors:
        source_errors.append("goals_db_unreadable")
    if conn_g is not None:
        with closing(conn_g):
            try:
                b_rows = conn_g.execute(
                    "SELECT binding_id, matter_code, allowed_repos_json, status FROM goal_bindings WHERE status = 'active'"
                ).fetchall()
                active_ids: Dict[str, str] = {}
                for br in b_rows:
                    bid = str(br["binding_id"] or "")
                    mcode = str(br["matter_code"] or "")
                    active_ids[bid] = mcode
                    if br["allowed_repos_json"]:
                        try:
                            repos_list = json.loads(br["allowed_repos_json"])
                            if isinstance(repos_list, list):
                                for rp in repos_list:
                                    if isinstance(rp, str) and rp.strip():
                                        active_goal_repos.append((mcode, _norm_real(rp)))
                        except (ValueError, TypeError) as exc:
                            _LOG.debug("Ignored invalid allowed_repos_json %s: %s", type(exc).__name__, exc)
                w_rows = conn_g.execute(
                    "SELECT binding_id, worktree_path, repo_common_dir, ended_at FROM observation_windows WHERE ended_at IS NULL"
                ).fetchall()
                for wr in w_rows:
                    bid = str(wr["binding_id"] or "")
                    if bid in active_ids and wr["worktree_path"]:
                        active_goal_worktrees.append((active_ids[bid], _norm_real(str(wr["worktree_path"]))))
            except sqlite3.Error as exc:
                _LOG.debug("Ignored goals sqlite error %s: %s", type(exc).__name__, exc)
                source_errors.append("goals_db_unreadable")

    # Latest session mtime & running-session flags from real workspace-associated session records
    session_mtimes: Dict[str, float] = {}
    running_paths: Set[str] = set()
    ws_by_id = {str(w.get("id") or ""): str(w.get("fullPath") or "") for w in workspaces if w.get("id") and w.get("fullPath")}

    def _record_session_mtime(path_s: str, ts: float, *, running: bool = False) -> None:
        rp = _norm_real(path_s)
        if not rp:
            return
        if ts > 0 and ts > session_mtimes.get(rp, 0.0):
            session_mtimes[rp] = float(ts)
        if running:
            running_paths.add(rp)

    def _consume_session_summary(sess: Mapping[str, Any], extra_uris: Sequence[str] = ()) -> None:
        ts = float(sess.get("lastModifiedTs") or 0.0)
        if ts <= 0 and sess.get("lastModifiedIso"):
            parsed_ts = parse_iso_timestamp(sess.get("lastModifiedIso"))
            ts = float(parsed_ts or 0.0)
        is_running = str(sess.get("status") or "").lower() == "running"
        if ts <= 0 and not is_running:
            return
        ws_ids: List[str] = []
        primary_wid = str(sess.get("workspaceId") or "")
        if primary_wid and primary_wid != "unassigned":
            ws_ids.append(primary_wid)
        for wid in sess.get("workspaceIds") or ():
            if isinstance(wid, str) and wid and wid != "unassigned" and wid not in ws_ids:
                ws_ids.append(wid)
        for wid in ws_ids:
            if (fp := ws_by_id.get(wid)):
                _record_session_mtime(fp, ts, running=is_running)
        for key in ("workspacePath", "fullPath", "cwd", "worktreePath"):
            val = sess.get(key)
            if isinstance(val, str) and val.strip():
                _record_session_mtime(val, ts, running=is_running)
        for uri in extra_uris:
            p_uri = uri_to_path(uri) if isinstance(uri, str) else None
            if p_uri is not None:
                _record_session_mtime(str(p_uri), ts, running=is_running)

    for ws in workspaces:
        ws_full = str(ws.get("fullPath") or "")
        last_ts = float(ws.get("lastSessionTs") or ws.get("lastModifiedTs") or 0.0)
        if ws_full and last_ts > 0:
            _record_session_mtime(ws_full, last_ts)

    for sess in session_store_sessions or ():
        _consume_session_summary(sess)

    # Read real multi-agent session records read-only (Antigravity + Claude + Codex + Pi)
    if include_live_sessions:
        eff_ext_limit = max(20, int(external_session_limit))
        ext_diag: Dict[str, Any] = {"errors": [], "truncated": False}
        try:
            ext_sessions = scan_external_session_summaries(
                home_dir,
                workspaces,
                limit=eff_ext_limit,
                activity=False,
                diagnostics=ext_diag,
            )
            prov_counts: Dict[str, int] = {}
            for es in ext_sessions:
                _consume_session_summary(es)
                src_app = str(es.get("sourceApp") or "")
                if src_app:
                    prov_counts[src_app] = prov_counts.get(src_app, 0) + 1
            for act_cwd, act_ut in ext_diag.get("activityPaths") or ():
                if isinstance(act_cwd, str) and act_cwd.strip():
                    _record_session_mtime(act_cwd, float(act_ut or 0.0))
            for diag_err in ext_diag.get("errors") or ():
                if isinstance(diag_err, str) and diag_err:
                    source_errors.append(diag_err)
            if (
                bool(ext_diag.get("truncated"))
                or len(ext_sessions) >= eff_ext_limit
                or any(c >= eff_ext_limit for c in prov_counts.values())
            ):
                source_errors.append("session_history_truncated")
        except Exception as exc:
            _LOG.debug("Ignored external session provenance scan error %s: %s", type(exc).__name__, exc)
            source_errors.append("external_sessions_unreadable")
        try:
            eff_code = code_root or (home_dir / "code")
            eff_gagents = global_agents_dir or (home_dir / ".agents")
            eff_gdir = gemini_dir or (home_dir / ".gemini")
            # Directly verify any present Antigravity DB so SessionStore's in-memory fallback cannot mask DB errors
            for sub in APP_SUBDIRS:
                ag_db = eff_gdir / sub / "conversation_summaries.db"
                ag_present = False
                try:
                    ag_present = ag_db.exists() or ag_db.is_symlink()
                except OSError as exc:
                    _LOG.debug("Antigravity DB stat failed %s: %s", type(exc).__name__, exc)
                    source_errors.append("antigravity_sessions_unreadable")
                    continue
                if not ag_present:
                    continue
                conn_ag = _open_sqlite_ro(ag_db)
                if conn_ag is None:
                    source_errors.append("antigravity_sessions_unreadable")
                    continue
                with closing(conn_ag):
                    try:
                        ag_cols = {str(r[1]) for r in conn_ag.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
                        if "conversation_id" not in ag_cols:
                            source_errors.append("antigravity_sessions_unreadable")
                    except sqlite3.Error as exc:
                        _LOG.debug("Antigravity DB query failed %s: %s", type(exc).__name__, exc)
                        source_errors.append("antigravity_sessions_unreadable")
            st_ro = SessionStore(
                home_dir=home_dir,
                code_root=eff_code,
                global_agents_dir=eff_gagents,
                gemini_dir=eff_gdir,
            )
            _db_conn, _broots, ag_sessions, rows_by_id, _ch_by_root, _hidden = st_ro._build_session_index(
                list(workspaces), include_system=False
            )
            for ag_s in ag_sessions:
                sid = str(ag_s.get("id") or "")
                uris = list((rows_by_id.get(sid) or {}).get("workspace_uris") or ())
                _consume_session_summary(ag_s, extra_uris=uris)
        except Exception as exc:
            _LOG.debug("Ignored Antigravity session provenance scan error %s: %s", type(exc).__name__, exc)
            source_errors.append("antigravity_sessions_unreadable")

    if extra_session_mtimes:
        for raw_p, ts in extra_session_mtimes.items():
            _record_session_mtime(raw_p, float(ts))

    return {
        "nowTs": float(now_ts),
        "matters": matters,
        "activeGoalRepos": active_goal_repos,
        "activeGoalWorktrees": active_goal_worktrees,
        "sessionMtimes": session_mtimes,
        "runningPaths": sorted(running_paths),
        "sourceErrors": sorted(set(source_errors)),
    }


def apply_provenance_reverse_lock(
    finding: Dict[str, Any],
    provenance_index: Mapping[str, Any],
    *,
    now_ts: float,
) -> Dict[str, Any]:
    """Attach provenance reverse-protection lock and coarse state buckets/fingerprint to a finding.

    Provenance ONLY blocks cleanup (forces manual_decision); never authorizes low_risk.
    """
    out = dict(finding)
    target_path = str(out.get("path") or "")
    target_real = _norm_real(target_path) if target_path else ""
    repo_root = str(out.get("repoRoot") or "")
    repo_real = _norm_real(repo_root) if repo_root else ""
    ws_label = str(out.get("workspaceLabel") or "").strip().lower()

    open_matters: Set[str] = set()
    resolved_matters: Set[str] = set()
    for m in provenance_index.get("matters") or ():
        matched = False
        for rp in m.get("repoPaths") or ():
            if (target_real and _path_matches_scope(target_real, rp)) or (repo_real and _path_matches_scope(repo_real, rp)):
                matched = True
                break
        if not matched and ws_label:
            pg = str(m.get("projectGroup") or "")
            sh = str(m.get("scopeHint") or "")
            if pg == ws_label or sh == ws_label or (len(ws_label) >= 3 and ws_label in sh):
                matched = True
        if matched:
            if m.get("statusGate") == "resolved":
                resolved_matters.add(str(m.get("code") or ""))
            else:
                open_matters.add(str(m.get("code") or ""))

    active_goals: Set[str] = set()
    for mcode, wt_real in provenance_index.get("activeGoalWorktrees") or ():
        if target_real and _path_matches_scope(target_real, wt_real):
            active_goals.add(mcode)
    for mcode, r_real in provenance_index.get("activeGoalRepos") or ():
        if (target_real and _path_matches_scope(target_real, r_real)) or (repo_real and _path_matches_scope(repo_real, r_real)):
            active_goals.add(mcode)

    # Match latest session mtime for this path or its containing repo
    last_session_mtime: Optional[float] = None
    sess_map: Mapping[str, float] = provenance_index.get("sessionMtimes") or {}
    for sp, ts in sess_map.items():
        if (target_real and _path_matches_scope(target_real, sp)) or (repo_real and _path_matches_scope(repo_real, sp)):
            if last_session_mtime is None or ts > last_session_mtime:
                last_session_mtime = float(ts)

    running_session_active = any(
        (target_real and _path_matches_scope(target_real, rp)) or (repo_real and _path_matches_scope(repo_real, rp))
        for rp in (provenance_index.get("runningPaths") or ())
    )
    recent_session_active = running_session_active or bool(
        last_session_mtime is not None and (now_ts - last_session_mtime) <= RECENT_SESSION_LOCK_WINDOW_SEC
    )

    dir_stats = out.get("dirStats") if isinstance(out.get("dirStats"), dict) else None
    latest_file_mtime = float(dir_stats.get("latestMtime") or 0.0) if dir_stats else 0.0
    non_cache_suffixes = list(dir_stats.get("nonCacheSuffixes") or ()) if dir_stats else []
    suffix_dist = dict(dir_stats.get("suffixDistribution") or {}) if dir_stats else {}
    scan_incomplete = bool(dir_stats.get("incomplete")) if dir_stats else False
    unverified_symlinks = int(dir_stats.get("unverifiedSymlinkCount") or 0) if dir_stats else 0

    source_errors = list(provenance_index.get("sourceErrors") or ())
    cat = str(out.get("category") or "")
    action_kind = str(out.get("actionKind") or "")
    is_cleanup_target = (
        cat in ("large_temp_or_cache_dir", "zombie_worktree", "orphan_process", "dangling_symlink", "self_storage_bloat")
        or action_kind in ("cache_clean", "worktree_remove", "process_kill", "symlink_cleanup")
    )
    provenance_incomplete = bool(source_errors and is_cleanup_target)

    # External human/manual write guard: applies to temp/cache directories where
    # a file inside the dir is newer than the last known agent session.
    modified_after_last_session = bool(
        cat in ("large_temp_or_cache_dir", "self_storage_bloat")
        and dir_stats is not None
        and last_session_mtime is not None
        and latest_file_mtime > 0.0
        and latest_file_mtime > last_session_mtime
    )
    wt_meta = out.get("worktreeMeta") if isinstance(out.get("worktreeMeta"), dict) else {}
    wt_ignored_non_cache = list(wt_meta.get("ignoredNonCacheSuffixes") or ()) if cat == "zombie_worktree" else []
    wt_ignored_incomplete = bool(wt_meta.get("ignoredScanIncomplete")) if cat == "zombie_worktree" else False
    git_own = out.get("gitOwnership") if isinstance(out.get("gitOwnership"), dict) else None
    git_own_incomplete = bool(git_own.get("incomplete")) if (cat == "large_temp_or_cache_dir" and git_own) else False
    git_tracked_cnt = int(git_own.get("trackedCount") or 0) if (cat == "large_temp_or_cache_dir" and git_own) else 0
    git_dirty_cnt = int(git_own.get("dirtyOrUnignoredCount") or 0) if (cat == "large_temp_or_cache_dir" and git_own) else 0
    git_not_disposable = bool(git_own is not None and not git_own.get("disposable", True)) if cat == "large_temp_or_cache_dir" else False
    proc_assoc_unverified = bool(cat == "orphan_process" and not out.get("processAssociationVerified", False))

    lock_reasons: List[str] = []
    if open_matters:
        lock_reasons.append(f"Open matter(s): {', '.join(sorted(open_matters))}")
    if active_goals:
        lock_reasons.append(f"Active goal contract(s): {', '.join(sorted(active_goals))}")
    if running_session_active:
        lock_reasons.append("Running agent session associated with this workspace")
    elif recent_session_active:
        lock_reasons.append("Recent session active within 24h")
    if modified_after_last_session:
        lock_reasons.append("Contains file(s) modified after last recorded agent session")
    if scan_incomplete or wt_ignored_incomplete or git_own_incomplete:
        lock_reasons.append("Directory or worktree scan incomplete (truncated or unreadable entries)")
    if git_tracked_cnt > 0:
        lock_reasons.append(f"Contains {git_tracked_cnt} git-tracked file(s)")
    if git_dirty_cnt > 0:
        lock_reasons.append(f"Contains {git_dirty_cnt} locally edited or unignored file(s) in git")
    if git_not_disposable and git_tracked_cnt == 0 and git_dirty_cnt == 0 and not git_own_incomplete:
        lock_reasons.append("Directory disposability could not be verified")
    if proc_assoc_unverified:
        lock_reasons.append("Unable to establish authoritative working directory / workspace association for process")
    if unverified_symlinks > 0 and cat in ("large_temp_or_cache_dir", "self_storage_bloat"):
        lock_reasons.append(f"Directory contains {unverified_symlinks} symlink(s) that cannot be verified as rebuildable")
    if provenance_incomplete:
        lock_reasons.append(f"Provenance source unreadable: {', '.join(source_errors)}")
    if wt_ignored_non_cache:
        lock_reasons.append(f"Worktree contains ignored non-cache file(s): {', '.join(wt_ignored_non_cache[:6])}")
    if non_cache_suffixes and cat in ("large_temp_or_cache_dir", "self_storage_bloat"):
        lock_reasons.append(f"Contains non-cache file suffix(es): {', '.join(non_cache_suffixes[:6])}")

    reverse_locked = bool(
        open_matters
        or active_goals
        or recent_session_active
        or modified_after_last_session
        or scan_incomplete
        or wt_ignored_incomplete
        or git_own_incomplete
        or git_tracked_cnt > 0
        or git_dirty_cnt > 0
        or git_not_disposable
        or proc_assoc_unverified
        or provenance_incomplete
        or wt_ignored_non_cache
        or (unverified_symlinks > 0 and cat in ("large_temp_or_cache_dir", "self_storage_bloat"))
    )

    # Enforce strict Low-Risk eligibility (reverse lock & incomplete scan can ONLY demote to manual_decision!)
    if cat == "large_temp_or_cache_dir":
        is_pure_cache = bool(out.get("isPureCacheDir"))
        if (
            is_pure_cache
            and not non_cache_suffixes
            and not reverse_locked
            and not scan_incomplete
            and not git_own_incomplete
            and not git_not_disposable
            and git_tracked_cnt == 0
            and git_dirty_cnt == 0
            and unverified_symlinks == 0
        ):
            out["riskTier"] = "low_risk"
        else:
            out["riskTier"] = "manual_decision"
            if out.get("severity") == "info":
                out["severity"] = "warn"
    elif cat == "zombie_worktree":
        if (
            wt_meta.get("exists", True)
            and not wt_meta.get("prunable")
            and wt_meta.get("isMerged")
            and wt_meta.get("isClean")
            and not wt_meta.get("locked")
            and not reverse_locked
            and not scan_incomplete
            and not wt_ignored_non_cache
            and not wt_ignored_incomplete
        ):
            out["riskTier"] = "low_risk"
        else:
            out["riskTier"] = "manual_decision"
            if out.get("severity") == "info":
                out["severity"] = "warn"
    elif reverse_locked and out.get("riskTier") == "low_risk" and not out.get("fixable"):
        out["riskTier"] = "manual_decision"

    matter_status = "open" if (open_matters or active_goals) else ("resolved" if resolved_matters else "none")
    size_bytes = int(out.get("sizeBytes") or 0)
    size_bucket = size_to_bucket(size_bytes) if (size_bytes > 0 or dir_stats is not None) else ""
    base_cfg_hash = str(out.get("configHash") or "")
    if scan_incomplete or wt_ignored_incomplete or git_own_incomplete:
        base_cfg_hash = f"{base_cfg_hash}:incomplete"
    if git_tracked_cnt > 0 or git_dirty_cnt > 0 or git_not_disposable:
        base_cfg_hash = f"{base_cfg_hash}:git-owned"
    if provenance_incomplete:
        base_cfg_hash = f"{base_cfg_hash}:prov-err"

    state_buckets = {
        "matterStatus": matter_status,
        "sizeBucket": size_bucket,
        "nonCacheSuffixes": sorted(set(non_cache_suffixes)),
        "configHash": base_cfg_hash,
    }
    state_fp = compute_state_fingerprint(state_buckets)

    out["provenance"] = {
        "matterStatus": matter_status,
        "openMatters": sorted(open_matters),
        "resolvedMatters": sorted(resolved_matters),
        "activeGoals": sorted(active_goals),
        "lastSessionMtime": last_session_mtime,
        "lastSessionMtimeIso": ts_to_iso(last_session_mtime) if last_session_mtime else "",
        "recentSessionActive": recent_session_active,
        "modifiedAfterLastSession": modified_after_last_session,
        "scanIncomplete": bool(scan_incomplete or wt_ignored_incomplete),
        "provenanceIncomplete": provenance_incomplete,
        "sourceErrors": source_errors if provenance_incomplete else [],
        "reverseLocked": reverse_locked,
        "lockReasons": lock_reasons,
        "latestFileMtime": latest_file_mtime if latest_file_mtime > 0 else None,
        "latestFileMtimeIso": ts_to_iso(latest_file_mtime) if latest_file_mtime > 0 else "",
        "suffixDistribution": suffix_dist,
        "nonCacheSuffixes": sorted(set(non_cache_suffixes)),
    }
    out["stateBuckets"] = state_buckets
    out["stateFingerprint"] = state_fp
    if isinstance(out.get("toctou"), dict) and size_bucket:
        out["toctou"] = {**out["toctou"], "sizeBucket": size_bucket}
    return out


def _describe_bucket_diff(old_buckets: Mapping[str, Any], new_buckets: Mapping[str, Any]) -> List[str]:
    diffs: List[str] = []
    for k in ("matterStatus", "sizeBucket", "nonCacheSuffixes", "configHash"):
        ov = old_buckets.get(k)
        nv = new_buckets.get(k)
        if ov != nv:
            diffs.append(f"{k}: {ov} -> {nv}")
    return diffs


def apply_suppressions_and_delta(
    findings: Sequence[Dict[str, Any]],
    suppressions: Mapping[str, Mapping[str, Any]],
    previous_keys: Optional[Mapping[str, str]],
    *,
    now_ts: float,
    snapshot_wakeups: Optional[Mapping[str, Mapping[str, Any]]] = None,
    woken_events_out: Optional[Dict[str, Dict[str, Any]]] = None,
    retired_keys_out: Optional[List[str]] = None,
    unverified_previous_keys: Optional[Iterable[str]] = None,
    scan_failure_count: int = 0,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """Split findings into (active_findings, suppressed_findings) and compute weekly delta.

    When a suppression expires or its coarse state fingerprint changes, its key is recorded in
    `retired_keys_out` (so committing a scan consumes the wakeup once) and the wakeup event is
    recorded in `woken_events_out` (so cold reads of that snapshot preserve the wakeup status).
    """
    active: List[Dict[str, Any]] = []
    suppressed: List[Dict[str, Any]] = []
    new_count = 0
    woken_count = 0
    persisting_count = 0

    prev_map = previous_keys or {}
    has_previous = previous_keys is not None
    current_keys: Set[str] = set()
    retired_seen: Set[str] = set()
    snap_wake_map = snapshot_wakeups or {}

    for item in findings:
        f = dict(item)
        fkey = str(f.get("findingKey") or "")
        current_keys.add(fkey)
        sup_rec = suppressions.get(fkey)
        is_suppressed = False
        wakeup_reason = ""
        wakeup_changes: List[str] = []

        if sup_rec is not None:
            exp_ts = float(sup_rec.get("expiresAtTs") or 0.0)
            old_fp = str(sup_rec.get("stateFingerprint") or "")
            new_fp = str(f.get("stateFingerprint") or "")
            if exp_ts > 0 and now_ts >= exp_ts:
                wakeup_reason = "expired"
                if retired_keys_out is not None and fkey not in retired_seen:
                    retired_seen.add(fkey)
                    retired_keys_out.append(fkey)
            elif old_fp != new_fp:
                wakeup_reason = "state_changed"
                wakeup_changes = _describe_bucket_diff(
                    sup_rec.get("stateBuckets") or {},
                    f.get("stateBuckets") or {},
                )
                if retired_keys_out is not None and fkey not in retired_seen:
                    retired_seen.add(fkey)
                    retired_keys_out.append(fkey)
            else:
                is_suppressed = True
        elif fkey in snap_wake_map and isinstance(snap_wake_map[fkey], Mapping):
            sw = snap_wake_map[fkey]
            wakeup_reason = str(sw.get("wakeupReason") or "")
            wakeup_changes = [str(x) for x in (sw.get("wakeupChanges") or ()) if str(x)]

        if is_suppressed and sup_rec is not None:
            f["suppressed"] = True
            f["suppression"] = {
                "reason": str(sup_rec.get("reason") or ""),
                "suppressedAt": str(sup_rec.get("suppressedAt") or ""),
                "expiresAt": str(sup_rec.get("expiresAt") or ""),
                "stateFingerprint": str(sup_rec.get("stateFingerprint") or ""),
            }
            f["deltaStatus"] = "suppressed"
            suppressed.append(f)
            continue

        f["suppressed"] = False
        if wakeup_reason:
            f["deltaStatus"] = "woken"
            f["wakeupReason"] = wakeup_reason
            f["wakeupChanges"] = wakeup_changes
            if woken_events_out is not None:
                woken_events_out[fkey] = {
                    "wakeupReason": wakeup_reason,
                    "wakeupChanges": list(wakeup_changes),
                }
            woken_count += 1
        elif has_previous and fkey not in prev_map:
            f["deltaStatus"] = "new"
            new_count += 1
        else:
            f["deltaStatus"] = "persisting" if has_previous else "new"
            if has_previous:
                persisting_count += 1
            else:
                new_count += 1
        active.append(f)

    # Also mark any expired suppressions for absent findings as eligible for retirement on commit
    if retired_keys_out is not None:
        for skey, srec in suppressions.items():
            if skey in retired_seen or not isinstance(srec, Mapping):
                continue
            exp_ts = float(srec.get("expiresAtTs") or 0.0)
            if exp_ts > 0 and now_ts >= exp_ts:
                retired_seen.add(skey)
                retired_keys_out.append(skey)

    unverified_set = {str(k) for k in (unverified_previous_keys or ()) if str(k)}
    resolved_count = sum(1 for pk in prev_map if pk not in current_keys and pk not in unverified_set) if has_previous else 0
    unverified_count = sum(1 for pk in prev_map if pk not in current_keys and pk in unverified_set) if has_previous else 0
    eff_failures = max(0, int(scan_failure_count or 0))
    weekly_delta = {
        "hasPrevious": has_previous,
        "newCount": new_count,
        "wokenCount": woken_count,
        "persistingCount": persisting_count,
        "resolvedCount": resolved_count,
        "unverifiedCount": unverified_count,
        "scanFailureCount": eff_failures,
        "scanIncomplete": bool(unverified_count > 0 or eff_failures > 0),
        "suppressedCount": len(suppressed),
    }
    return active, suppressed, weekly_delta
