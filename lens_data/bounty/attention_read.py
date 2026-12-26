"""Strictly read-only SQLite projections for Bounty attention items, metrics, and postmortem sources.

Never instantiates writable BountyLedger, never creates directories or databases,
never reaps leases, never unlocks worktrees, and never writes HANDOFF.md.
"""

from __future__ import annotations

import fcntl
import json
import os
import pathlib
import sqlite3
from contextlib import closing
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..command_risk import analyze_command_risk
from ..live_inbox import with_readonly_sqlite_snapshot
from .inbox import compute_attention_revision
from .leases import get_boot_id, lease_lock_path, mono_now, proc_matches_and_alive
from .ledger import compute_bounty_metrics_from_rows
from .models import compute_repo_hash, resolve_agent_lens_home
from .runner import pid_is_alive

_SEVERITY_RANK = {"critical": 0, "high": 1, "normal": 2}
_DECISION_STATUSES = frozenset({"PAUSED", "GATE_BLOCKED", "READY_TO_MERGE", "AWAITING_TRIAGE"})
_ACTIVE_STATUSES = frozenset({"RUNNING", "PENDING"})
_CLOSED_STATUSES = frozenset({"MERGED", "PURGED", "REVERTED"})


def _empty_metrics() -> Dict[str, Any]:
    return compute_bounty_metrics_from_rows(())


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (name,)).fetchone()
    return row is not None


def _is_dependency_waiting(row: Dict[str, Any]) -> bool:
    """Detect PENDING tasks intentionally queued behind upstream DAG dependencies."""
    if str(row.get("status") or "") != "PENDING":
        return False
    stop_r = str(row.get("stop_reason") or "").strip().lower()
    phase = str(row.get("phase") or "").strip().lower()
    if stop_r == "blocked_by_dependency" or phase in ("waiting_dependency", "waiting_dependencies", "queued_dependency"):
        return True
    raw_deps = str(row.get("depends_on_json") or "").strip()
    if raw_deps and raw_deps != "[]":
        try:
            parsed = json.loads(raw_deps)
            if isinstance(parsed, list) and len(parsed) > 0:
                return True
        except (ValueError, TypeError):
            return False
    return False


def _probe_flock_free_readonly(lock_path: pathlib.Path) -> bool:
    """Side-effect-free read-only probe checking whether an existing lease lock file is unlocked."""
    try:
        if not lock_path.is_file() or lock_path.is_symlink():
            return False
    except OSError:
        return False
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = -1
    try:
        fd = os.open(str(lock_path), flags)
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            return True
        return True
    except OSError:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError as exc:
                _ = exc


def _evaluate_freshness(
    row: Dict[str, Any],
    lease: Optional[Dict[str, Any]],
    *,
    home_dir: pathlib.Path,
) -> str:
    status = str(row.get("status") or "")
    if _is_dependency_waiting(row):
        return "recent"
    if status in _ACTIVE_STATUSES:
        if lease is None:
            return "stale"
        same_boot = bool(lease.get("boot_id")) and str(lease["boot_id"]) == get_boot_id()
        if not same_boot:
            return "stale"
        exp = lease.get("expires_mono")
        if isinstance(exp, (int, float)) and not isinstance(exp, bool) and mono_now() > float(exp):
            return "stale"
        rh = str(row.get("repo_hash") or "")
        bid = str(row.get("id") or "")
        epoch = int(lease.get("lease_epoch") or 0)
        if rh and bid and epoch > 0:
            lpath = lease_lock_path(home_dir, rh, bid, epoch)
            if _probe_flock_free_readonly(lpath):
                return "stale"
        holder_pid = lease.get("holder_pid")
        holder_start_us = int(lease.get("holder_start_us") or 0)
        if not isinstance(holder_pid, int) or holder_pid <= 0 or holder_start_us <= 0:
            return "stale"
        if not proc_matches_and_alive(
            holder_pid,
            holder_start_us,
            is_pid_alive_fn=pid_is_alive,
            require_start_match=True,
        ):
            return "stale"
        return "verified"
    if status in _DECISION_STATUSES:
        return "recent"
    return "recent"


def _map_bounty_dimensions(
    status: str,
    category: str,
    freshness: str,
    *,
    dependency_waiting: bool = False,
) -> Tuple[str, str]:
    """Map bounty row + attention category into (attention, execution)."""
    if dependency_waiting:
        return "none", "paused"
    if status in _ACTIVE_STATUSES:
        if freshness == "stale":
            return "review_required", "unknown"
        return "none", "working"
    if category == "circuit_breaker_spin":
        return "loop_risk", "paused"
    if category in ("circuit_breaker_high_risk", "paused"):
        return "needs_input", "paused"
    if status == "PAUSED":
        return "needs_input", "paused"
    if status == "GATE_BLOCKED":
        return "review_required", "failed"
    if status in ("READY_TO_MERGE", "AWAITING_TRIAGE"):
        return "review_required", "completed" if status == "READY_TO_MERGE" else "paused"
    if status == "MERGED":
        return "none", "completed"
    return "none", "unknown"


def _allowed_safe_actions(status: str, mode: str, category: str) -> List[str]:
    """Conservative action hints surfaced in read-only projections (no bulk purge/override)."""
    actions = ["inspect"]
    if status == "PAUSED":
        actions.append("steer")
    elif status in ("GATE_BLOCKED", "AWAITING_TRIAGE"):
        actions.append("inspect_gate")
    elif status == "READY_TO_MERGE" and mode == "deliver":
        actions.append("review_merge")
    return actions


def read_bounty_attention_multi(
    repos: Sequence[pathlib.Path],
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Read metrics and attention items across discovered repos with zero side effects."""
    home_dir = resolve_agent_lens_home(agent_lens_home)
    db_path = home_dir / "ledger.db"

    repo_by_hash: Dict[str, pathlib.Path] = {}
    ordered_hashes: List[str] = []
    for raw_r in repos:
        try:
            resolved = pathlib.Path(os.path.realpath(str(raw_r)))
        except OSError:
            continue
        rh = compute_repo_hash(resolved)
        if rh not in repo_by_hash:
            repo_by_hash[rh] = resolved
            ordered_hashes.append(rh)

    if not ordered_hashes:
        return {"ok": True, "available": False, "metrics": _empty_metrics(), "items": [], "error": ""}

    def _read_ledger_snapshot(conn: sqlite3.Connection) -> Optional[Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[Tuple[str, str], Dict[str, Any]]]]:
        if not _table_exists(conn, "bounties"):
            return None
        placeholders = ", ".join("?" for _ in ordered_hashes)
        b_rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM bounties WHERE repo_hash IN ({placeholders}) ORDER BY updated_at DESC",
                ordered_hashes,
            ).fetchall()
        ]
        o_attns: List[Dict[str, Any]] = []
        if _table_exists(conn, "attention_items"):
            o_attns = [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM attention_items WHERE repo_hash IN ({placeholders}) AND status = 'open' "
                    "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 ELSE 2 END, created_at DESC",
                    ordered_hashes,
                ).fetchall()
            ]
        l_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
        if _table_exists(conn, "bounty_leases"):
            for lr in conn.execute(
                f"SELECT * FROM bounty_leases WHERE repo_hash IN ({placeholders})",
                ordered_hashes,
            ).fetchall():
                d = dict(lr)
                l_map[(str(d["repo_hash"]), str(d["bounty_id"]))] = d
        return b_rows, o_attns, l_map

    try:
        exists_db, snap = with_readonly_sqlite_snapshot(db_path, _read_ledger_snapshot)
    except sqlite3.Error as exc:
        return {
            "ok": False,
            "available": False,
            "metrics": _empty_metrics(),
            "items": [],
            "error": f"ledger_query_error: {exc}",
        }

    if not exists_db:
        return {"ok": True, "available": False, "metrics": _empty_metrics(), "items": [], "error": ""}
    if snap is None:
        return {"ok": True, "available": True, "metrics": _empty_metrics(), "items": [], "error": ""}
    bounty_rows, open_attns, leases_by_key = snap

    metrics = compute_bounty_metrics_from_rows(bounty_rows)
    open_count_by_key: Dict[Tuple[str, str], int] = {}
    primary_attn_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for att in open_attns:
        k = (str(att["repo_hash"]), str(att["bounty_id"]))
        open_count_by_key[k] = open_count_by_key.get(k, 0) + 1
        if k not in primary_attn_by_key:
            primary_attn_by_key[k] = att

    items: List[Dict[str, Any]] = []
    for b_row in bounty_rows:
        rh = str(b_row["repo_hash"])
        bid = str(b_row["id"])
        status = str(b_row.get("status") or "")
        stop_reason = str(b_row.get("stop_reason") or "")
        if status in _CLOSED_STATUSES:
            continue
        if status == "GATE_BLOCKED" and stop_reason == "blocked_by_dependency":
            continue
        dep_waiting = _is_dependency_waiting(b_row)
        key = (rh, bid)
        att = primary_attn_by_key.get(key)
        lease = leases_by_key.get(key)
        freshness = _evaluate_freshness(b_row, lease, home_dir=home_dir)
        repo_path_obj = repo_by_hash.get(rh) or pathlib.Path(str(b_row.get("repo_path") or ""))
        repo_path_str = str(repo_path_obj)
        repo_name = repo_path_obj.name or "local-repo"

        if att is not None and status not in _ACTIVE_STATUSES:
            category = str(att.get("category") or "gate_blocked")
            severity = str(att.get("severity") or "normal")
            attention_id = str(att.get("attention_id") or f"live-{bid}")
            rule_id = str(att.get("rule_id") or stop_reason)
            title = str(att.get("title") or b_row.get("title") or bid)
            detail = str(att.get("detail") or b_row.get("summary_line") or "")
            created_at = str(att.get("created_at") or b_row.get("updated_at") or "")
            try:
                raw_ev = json.loads(str(att.get("evidence_json") or "{}"))
                ev_dict = raw_ev if isinstance(raw_ev, dict) else {}
            except (ValueError, TypeError):
                ev_dict = {}
        else:
            category = (
                "dependency_blocked"
                if dep_waiting
                else "paused"
                if status == "PAUSED"
                else "gate_blocked"
                if status == "GATE_BLOCKED"
                else "ready_for_decision"
                if status in ("READY_TO_MERGE", "AWAITING_TRIAGE")
                else "running"
            )
            severity = "high" if status in ("PAUSED", "GATE_BLOCKED") else "normal"
            attention_id = f"live-{bid}"
            rule_id = stop_reason
            title = str(b_row.get("title") or bid)
            detail = str(b_row.get("summary_line") or ("Waiting on upstream task dependency" if dep_waiting else ""))
            created_at = str(b_row.get("updated_at") or b_row.get("created_at") or "")
            ev_dict = {}

        attention, execution = _map_bounty_dimensions(status, category, freshness, dependency_waiting=dep_waiting)
        if status in _ACTIVE_STATUSES and not dep_waiting and freshness == "stale":
            severity = "high"
            detail = detail or "Task runner heartbeat or PID is no longer verified."

        cmd_risk = None
        if isinstance(ev_dict.get("matched"), str) and ev_dict["matched"].strip():
            cmd_risk = analyze_command_risk(ev_dict["matched"])

        ev_raw_json = str(att.get("evidence_json") or "") if (att is not None and status not in _ACTIVE_STATUSES) else ""
        revision = compute_attention_revision(rh, b_row, attention_id=attention_id, rule_id=rule_id, evidence_json=ev_raw_json)
        items.append(
            {
                "compositeKey": f"bounty:{rh}:{bid}",
                "kind": "bounty",
                "repoId": rh,
                "repoPath": repo_path_str,
                "repoName": repo_name,
                "bountyId": bid,
                "bountyTitle": str(b_row.get("title") or bid),
                "matterCode": str(b_row.get("matter_code") or "") or None,
                "bountyStatus": status,
                "mode": str(b_row.get("mode") or "deliver"),
                "attentionId": attention_id,
                "revision": revision,
                "category": category,
                "severity": severity,
                "attention": attention,
                "execution": execution,
                "freshness": freshness,
                "signalSource": "bounty_runner",
                "ruleId": rule_id,
                "title": title,
                "detail": detail,
                "openIncidentCount": max(open_count_by_key.get(key, 0), 1 if attention != "none" else 0),
                "evidence": ev_dict,
                "commandRisk": cmd_risk,
                "allowedActions": _allowed_safe_actions(status, str(b_row.get("mode") or "deliver"), category),
                "updatedAt": str(b_row.get("updated_at") or created_at),
                "createdAt": created_at,
                "sessionId": str(b_row.get("session_id") or "") or None,
            }
        )

    items.sort(key=lambda it: str(it.get("updatedAt") or ""), reverse=True)
    items.sort(key=lambda it: _SEVERITY_RANK.get(str(it.get("severity") or "normal"), 9))
    return {
        "ok": True,
        "available": True,
        "metrics": metrics,
        "items": items,
        "error": "",
    }


def read_bounty_postmortem_source(
    repos: Sequence[pathlib.Path],
    bounty_id: str,
    *,
    raw_repo: str = "",
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Tuple[int, Optional[Dict[str, Any]], str]:
    """Strictly read-only bounty postmortem lookup (never initializes or migrates ledger.db)."""
    clean_id = str(bounty_id or "").strip()
    if not clean_id:
        return 400, None, "missing_id"

    home_dir = resolve_agent_lens_home(agent_lens_home)
    db_path = home_dir / "ledger.db"

    repo_by_hash: Dict[str, pathlib.Path] = {}
    ordered_hashes: List[str] = []
    req_norm = os.path.realpath(os.path.expanduser(raw_repo.strip())) if (raw_repo and raw_repo.strip().lower() != "all") else ""

    for raw_r in repos:
        try:
            resolved = pathlib.Path(os.path.realpath(str(raw_r)))
        except OSError:
            continue
        if req_norm and str(resolved) != req_norm:
            continue
        rh = compute_repo_hash(resolved)
        if rh not in repo_by_hash:
            repo_by_hash[rh] = resolved
            ordered_hashes.append(rh)

    if req_norm and not ordered_hashes:
        return 403, None, "repo_not_allowed"
    if not ordered_hashes:
        return 404, None, "bounty_not_found"

    def _read_pm_snapshot(conn: sqlite3.Connection) -> Tuple[int, Optional[Tuple[Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]]], str]:
        if not _table_exists(conn, "bounties"):
            return 404, None, "bounty_not_found"
        placeholders = ", ".join("?" for _ in ordered_hashes)
        matches = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM bounties WHERE repo_hash IN ({placeholders}) AND id = ?",
                (*ordered_hashes, clean_id),
            ).fetchall()
        ]
        if not matches:
            return 404, None, "bounty_not_found"
        if len(matches) > 1 and not req_norm:
            return 409, None, "ambiguous_bounty_id"
        row = matches[0]
        rh = str(row["repo_hash"])

        latest_gate: Dict[str, Any] = {}
        raw_rep = str(row.get("last_gate_report_json") or "").strip()
        if raw_rep:
            try:
                parsed_rep = json.loads(raw_rep)
                if isinstance(parsed_rep, dict):
                    latest_gate = parsed_rep
            except (ValueError, TypeError):
                latest_gate = {}
        if not latest_gate and _table_exists(conn, "gate_runs"):
            gr = conn.execute(
                "SELECT stage, command, exit_code, passed, reason, created_at FROM gate_runs "
                "WHERE repo_hash = ? AND bounty_id = ? ORDER BY run_id DESC LIMIT 1",
                (rh, clean_id),
            ).fetchone()
            if gr is not None:
                latest_gate = {
                    "stage": str(gr["stage"] or ""),
                    "command": str(gr["command"] or ""),
                    "exitCode": gr["exit_code"],
                    "passed": bool(gr["passed"]),
                    "reason": str(gr["reason"] or ""),
                    "createdAt": str(gr["created_at"] or ""),
                }

        attn_row: Optional[Dict[str, Any]] = None
        if _table_exists(conn, "attention_items"):
            ar = conn.execute(
                "SELECT attention_id, category, severity, rule_id, title, detail, evidence_json, status "
                "FROM attention_items WHERE repo_hash = ? AND bounty_id = ? "
                "ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, created_at DESC LIMIT 1",
                (rh, clean_id),
            ).fetchone()
            if ar is not None:
                attn_row = dict(ar)
        return 200, (row, latest_gate, attn_row), ""

    try:
        exists_db, pm_out = with_readonly_sqlite_snapshot(db_path, _read_pm_snapshot)
    except sqlite3.Error:
        return 503, None, "ledger_query_error"

    if not exists_db or pm_out is None:
        return 404, None, "bounty_not_found"
    st_code, snap_tuple, err_code = pm_out
    if st_code != 200 or snap_tuple is None:
        return st_code, None, err_code
    row, latest_gate, attn_row = snap_tuple
    rh = str(row["repo_hash"])

    repo_obj = repo_by_hash.get(rh) or pathlib.Path(str(row.get("repo_path") or ""))
    ev_dict: Dict[str, Any] = {}
    if attn_row and attn_row.get("evidence_json"):
        try:
            pe = json.loads(str(attn_row["evidence_json"]))
            if isinstance(pe, dict):
                ev_dict = pe
        except (ValueError, TypeError):
            ev_dict = {}

    return (
        200,
        {
            "id": clean_id,
            "bountyId": clean_id,
            "repoId": rh,
            "repoPath": str(repo_obj),
            "repoName": repo_obj.name or "local-repo",
            "title": str(row.get("title") or clean_id),
            "status": str(row.get("status") or ""),
            "mode": str(row.get("mode") or "deliver"),
            "stopReason": str(row.get("stop_reason") or ""),
            "summaryLine": str(row.get("summary_line") or ""),
            "lastGateReport": latest_gate,
            "attentionId": str(attn_row.get("attention_id") or "") if attn_row else "",
            "attentionCategory": str(attn_row.get("category") or "") if attn_row else "",
            "attentionRuleId": str(attn_row.get("rule_id") or "") if attn_row else "",
            "attentionTitle": str(attn_row.get("title") or "") if attn_row else "",
            "attentionDetail": str(attn_row.get("detail") or "") if attn_row else "",
            "attentionEvidence": ev_dict,
        },
        "",
    )
