"""DAG orchestration, cycle detection, cascading failure attribution, and idempotent replay."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .models import (
    BountyError,
    DependencyCycleError,
    InvalidStateError,
    VALID_DEPENDENCY_POLICIES,
    sanitize_bounty_id,
    utc_now_iso,
)


def _request_hash(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def _parse_json_dict(raw: Any) -> Dict[str, Any]:
    s = str(raw or "").strip()
    if not s or s == "{}":
        return {}
    try:
        v = json.loads(s)
        return v if isinstance(v, dict) else {}
    except (ValueError, TypeError):
        return {}


def _detect_cycle(adj: Dict[str, List[str]]) -> Optional[List[str]]:
    state: Dict[str, int] = {}
    stack: List[str] = []
    pos: Dict[str, int] = {}

    def dfs(node: str) -> Optional[List[str]]:
        state[node], pos[node] = 1, len(stack)
        stack.append(node)
        for nxt in adj.get(node, ()):
            st = state.get(nxt, 0)
            if st == 1:
                return stack[pos[nxt] :] + [nxt]
            if st == 0 and (cyc := dfs(nxt)) is not None:
                return cyc
        stack.pop()
        pos.pop(node, None)
        state[node] = 2
        return None

    for node in sorted(adj):
        if state.get(node, 0) == 0 and (cyc := dfs(node)) is not None:
            return cyc
    return None


def topological_order(nodes: Sequence[str], deps_by_node: Dict[str, Sequence[str]]) -> List[str]:
    node_set = set(nodes)
    indeg = {n: 0 for n in node_set}
    children: Dict[str, List[str]] = {n: [] for n in node_set}
    for n in node_set:
        for dep in deps_by_node.get(n, ()):
            if dep in node_set:
                indeg[n] += 1
                children[dep].append(n)
    q = deque(sorted(n for n, deg in indeg.items() if deg == 0))
    order: List[str] = []
    while q:
        cur = q.popleft()
        order.append(cur)
        for ch in sorted(children.get(cur, ())):
            indeg[ch] -= 1
            if indeg[ch] == 0:
                q.append(ch)
    if len(order) != len(node_set):
        cyc = _detect_cycle({n: [d for d in deps_by_node.get(n, ()) if d in node_set] for n in node_set}) or sorted(node_set - set(order))
        raise DependencyCycleError(f"Dependency cycle detected: {' -> '.join(cyc)}", cycle=cyc)
    return order


def is_dependency_satisfied(upstream_status: str, upstream_mode: str, policy: str) -> bool:
    eff = policy if policy in VALID_DEPENDENCY_POLICIES else "merged"
    if upstream_mode == "explore" or eff == "gate_passed":
        return upstream_status in ("READY_TO_MERGE", "AWAITING_TRIAGE", "MERGED")
    return upstream_status == "MERGED"


def validate_and_insert_dependencies(
    conn: Any, repo_hash: str, bounty_id: str, depends_on: Sequence[str], *,
    dependency_policy: str = "merged", allow_pending_batch_ids: Sequence[str] = (),
) -> List[str]:
    clean_deps = list(dict.fromkeys(sanitize_bounty_id(d) for d in depends_on if str(d).strip()))
    if not clean_deps:
        return []
    if bounty_id in clean_deps:
        raise DependencyCycleError(f"Bounty '{bounty_id}' cannot depend on itself.", cycle=[bounty_id, bounty_id])
    eff_policy = dependency_policy if dependency_policy in VALID_DEPENDENCY_POLICIES else "merged"
    batch_set = set(allow_pending_batch_ids)
    existing = {str(r["id"]): dict(r) for r in conn.execute("SELECT id, status, mode FROM bounties WHERE repo_hash = ?", (repo_hash,)).fetchall()}

    for dep in clean_deps:
        if dep not in existing and dep not in batch_set:
            raise BountyError("unknown_dependency", f"Upstream dependency '{dep}' does not exist.", status_code=400, extra={"dependency": dep})
        if dep in existing and str(existing[dep]["status"]) in ("PURGED", "REVERTED"):
            raise InvalidStateError("dependency_terminated", f"Cannot depend on terminated upstream bounty '{dep}' (status: {existing[dep]['status']}).", extra={"dependency": dep, "status": str(existing[dep]["status"])})

    adj: Dict[str, List[str]] = {}
    for erow in conn.execute("SELECT bounty_id, depends_on_id FROM bounty_dependencies WHERE repo_hash = ?", (repo_hash,)).fetchall():
        adj.setdefault(str(erow["bounty_id"]), []).append(str(erow["depends_on_id"]))
    adj.setdefault(bounty_id, [])
    for dep in clean_deps:
        if dep not in adj[bounty_id]:
            adj[bounty_id].append(dep)
    if (cycle := _detect_cycle(adj)) is not None:
        raise DependencyCycleError(f"Dependency cycle detected: {' -> '.join(cycle)}", cycle=cycle)

    now = utc_now_iso()
    for dep in clean_deps:
        node_policy = "gate_passed" if str(existing.get(dep, {}).get("mode") or "deliver") == "explore" else eff_policy
        conn.execute(
            "INSERT OR REPLACE INTO bounty_dependencies (repo_hash, bounty_id, depends_on_id, dependency_policy, created_at) VALUES (?, ?, ?, ?, ?)",
            (repo_hash, bounty_id, dep, node_policy, now),
        )
    conn.execute("UPDATE bounties SET depends_on_json = ? WHERE repo_hash = ? AND id = ?", (json.dumps(clean_deps, ensure_ascii=False), repo_hash, bounty_id))
    return clean_deps


def are_all_dependencies_satisfied(conn: Any, repo_hash: str, bounty_id: str) -> Tuple[bool, List[str]]:
    rows = conn.execute(
        """SELECT d.depends_on_id, d.dependency_policy, b.status, b.mode FROM bounty_dependencies d
           JOIN bounties b ON b.repo_hash = d.repo_hash AND b.id = d.depends_on_id
           WHERE d.repo_hash = ? AND d.bounty_id = ? ORDER BY d.depends_on_id ASC""",
        (repo_hash, bounty_id),
    ).fetchall()
    unsat = [str(r["depends_on_id"]) for r in rows if not is_dependency_satisfied(str(r["status"]), str(r["mode"]), str(r["dependency_policy"]))]
    return not unsat, unsat


def propagate_upstream_failure(
    ledger: Any, repo_hash: str, failed_bounty_id: str, *, failed_status: str, stage: str = "", reason: str = "",
) -> List[Dict[str, Any]]:
    now = utc_now_iso()
    propagated: List[Dict[str, Any]] = []
    with ledger._tx_immediate() as conn:
        src_raw = conn.execute("SELECT * FROM bounties WHERE repo_hash = ? AND id = ?", (repo_hash, failed_bounty_id)).fetchone()
        if src_raw is None:
            return []
        src = dict(src_raw)
        root_id = failed_bounty_id
        root_stage = stage or str(src.get("stop_reason") or failed_status.lower())
        root_reason = reason or str(src.get("summary_line") or f"Upstream {failed_bounty_id} failed")
        if (parsed_blk := _parse_json_dict(src.get("blocker_json"))) and parsed_blk.get("rootCauseBountyId"):
            root_id = str(parsed_blk["rootCauseBountyId"])
            root_stage = str(parsed_blk.get("rootCauseStage") or root_stage)
            root_reason = str(parsed_blk.get("upstreamReason") or root_reason)

        children_map: Dict[str, List[str]] = {}
        for erow in conn.execute("SELECT bounty_id, depends_on_id FROM bounty_dependencies WHERE repo_hash = ?", (repo_hash,)).fetchall():
            children_map.setdefault(str(erow["depends_on_id"]), []).append(str(erow["bounty_id"]))

        visited: Set[str] = {failed_bounty_id}
        q: deque[Tuple[str, str]] = deque((ch, failed_bounty_id) for ch in children_map.get(failed_bounty_id, ()))
        while q:
            cur_id, direct_up = q.popleft()
            if cur_id in visited:
                continue
            visited.add(cur_id)
            row_raw = conn.execute("SELECT * FROM bounties WHERE repo_hash = ? AND id = ?", (repo_hash, cur_id)).fetchone()
            if row_raw is None:
                continue
            row = dict(row_raw)
            blocker = {
                "kind": "upstream_failed", "rootCauseBountyId": root_id, "rootCauseStage": root_stage,
                "directUpstreamId": direct_up, "upstreamStatus": failed_status,
                "upstreamReason": root_reason[:140], "propagatedAt": now,
            }
            summary = f"Blocked by {root_id} ({root_stage})"
            cur_st = str(row["status"])
            if cur_st == "PENDING":
                cur = conn.execute(
                    """UPDATE bounties SET status = 'GATE_BLOCKED', phase = 'blocked_by_dependency',
                       stop_reason = 'blocked_by_dependency', summary_line = ?, blocker_json = ?,
                       ready_at = COALESCE(ready_at, ?), updated_at = ?
                       WHERE repo_hash = ? AND id = ? AND status = 'PENDING'""",
                    (summary, json.dumps(blocker, ensure_ascii=False), now, now, repo_hash, cur_id),
                )
                if cur.rowcount > 0:
                    propagated.append({"bountyId": cur_id, "blocker": blocker})
            elif cur_st == "GATE_BLOCKED" and str(row.get("stop_reason") or "") == "blocked_by_dependency":
                old = _parse_json_dict(row.get("blocker_json"))
                if any(str(old.get(k) or "") != str(blocker[k]) for k in ("rootCauseBountyId", "rootCauseStage", "directUpstreamId", "upstreamStatus", "upstreamReason")):
                    cur = conn.execute(
                        "UPDATE bounties SET summary_line = ?, blocker_json = ?, updated_at = ? WHERE repo_hash = ? AND id = ? AND status = 'GATE_BLOCKED' AND stop_reason = 'blocked_by_dependency'",
                        (summary, json.dumps(blocker, ensure_ascii=False), now, repo_hash, cur_id),
                    )
                    if cur.rowcount > 0:
                        propagated.append({"bountyId": cur_id, "blocker": blocker})
            for nxt in children_map.get(cur_id, ()):
                if nxt not in visited:
                    q.append((nxt, cur_id))
    return propagated


def find_ready_downstream(ledger: Any, repo_hash: str, completed_bounty_id: str, *, include_recovered_blocked: bool = True) -> List[str]:
    ready_ids: List[str] = []
    with ledger._tx_immediate() as conn:
        cands = [str(r["bounty_id"]) for r in conn.execute("SELECT bounty_id FROM bounty_dependencies WHERE repo_hash = ? AND depends_on_id = ? ORDER BY bounty_id ASC", (repo_hash, completed_bounty_id)).fetchall()]
        for cid in cands:
            row = conn.execute("SELECT status, stop_reason FROM bounties WHERE repo_hash = ? AND id = ?", (repo_hash, cid)).fetchone()
            if row is None:
                continue
            st, stop_r = str(row["status"]), str(row["stop_reason"] or "")
            if not (st == "PENDING" or (include_recovered_blocked and st == "GATE_BLOCKED" and stop_r == "blocked_by_dependency")):
                continue
            if not are_all_dependencies_satisfied(conn, repo_hash, cid)[0]:
                continue
            if st == "GATE_BLOCKED":
                conn.execute(
                    "UPDATE bounties SET blocker_json = '{}', stop_reason = '', phase = 'ready_to_schedule', summary_line = 'Upstream dependencies satisfied', updated_at = ? WHERE repo_hash = ? AND id = ? AND status = 'GATE_BLOCKED' AND stop_reason = 'blocked_by_dependency'",
                    (utc_now_iso(), repo_hash, cid),
                )
            ready_ids.append(cid)
    return ready_ids


def get_dag_status(ledger: Any, repo_hash: str, dag_id: str) -> Dict[str, Any]:
    with ledger._connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM bounties WHERE repo_hash = ? AND dag_id = ? ORDER BY created_at ASC, id ASC", (repo_hash, dag_id)).fetchall()]
        if not rows:
            raise BountyError("dag_not_found", f"DAG '{dag_id}' not found.", status_code=404, extra={"dagId": dag_id})
        node_ids = [str(r["id"]) for r in rows]
        by_id = {str(r["id"]): r for r in rows}
        ph = ", ".join("?" for _ in node_ids)
        edge_rows = conn.execute(f"SELECT bounty_id, depends_on_id, dependency_policy FROM bounty_dependencies WHERE repo_hash = ? AND bounty_id IN ({ph}) ORDER BY bounty_id ASC, depends_on_id ASC", (repo_hash, *node_ids)).fetchall()

    deps_by_node: Dict[str, List[str]] = {nid: [] for nid in node_ids}
    edges = []
    for er in edge_rows:
        deps_by_node.setdefault(str(er["bounty_id"]), []).append(str(er["depends_on_id"]))
        edges.append({"from": str(er["depends_on_id"]), "to": str(er["bounty_id"]), "policy": str(er["dependency_policy"])})
    order = topological_order(node_ids, deps_by_node)
    return {
        "ok": True, "dagId": dag_id, "topologicalOrder": order, "edges": edges,
        "nodes": [
            {
                "id": nid, "title": str(by_id[nid]["title"]), "status": str(by_id[nid]["status"]),
                "mode": str(by_id[nid]["mode"]), "parentId": str(by_id[nid].get("parent_id") or "") or None,
                "dependsOn": deps_by_node.get(nid, []), "stopReason": str(by_id[nid].get("stop_reason") or ""),
                "summaryLine": str(by_id[nid].get("summary_line") or ""),
                "blocker": _parse_json_dict(by_id[nid].get("blocker_json")) or None,
            }
            for nid in order
        ],
    }


def idempotent_replay(
    ledger: Any, repo_hash: str, *, idempotency_key: str,
    dag_id: Optional[str] = None, bounty_id: Optional[str] = None,
    force_reverify: bool = False, launch_fn: Callable[[str], Dict[str, Any]],
) -> Dict[str, Any]:
    clean_key = str(idempotency_key or "").strip()
    if not clean_key:
        raise BountyError("missing_idempotency_key", "idempotencyKey is required for replay.", status_code=400)
    if not dag_id and not bounty_id:
        raise BountyError("missing_replay_target", "Either dagId or bountyId is required.", status_code=400)
    operation = f"replay_dag:{dag_id}" if dag_id else f"replay_bounty:{bounty_id}"
    req_sig = _request_hash({"dagId": dag_id, "bountyId": bounty_id, "forceReverify": bool(force_reverify)})

    with ledger._tx_immediate() as conn:
        existing = conn.execute("SELECT request_hash, status_code, response_json FROM idempotency_keys WHERE repo_hash = ? AND operation = ? AND idempotency_key = ?", (repo_hash, operation, clean_key)).fetchone()
        if existing is not None:
            if str(existing["request_hash"]) != req_sig:
                raise InvalidStateError("idempotency_conflict", f"Idempotency key '{clean_key}' was already used with different parameters.", extra={"idempotencyKey": clean_key})
            raw_resp = str(existing["response_json"] or "")
            if int(existing["status_code"] or 0) == 0 or raw_resp in ("in_progress", '"in_progress"'):
                raise InvalidStateError("replay_in_progress", f"Replay for idempotency key '{clean_key}' is currently in progress.", extra={"idempotencyKey": clean_key})
            cached = json.loads(raw_resp)
            cached["idempotentReplayHit"] = True
            return cached
        conn.execute(
            "INSERT INTO idempotency_keys (repo_hash, operation, idempotency_key, request_hash, status_code, response_json, created_at) VALUES (?, ?, ?, ?, 0, 'in_progress', ?)",
            (repo_hash, operation, clean_key, req_sig, utc_now_iso()),
        )

    try:
        if dag_id:
            target_ids = list(get_dag_status(ledger, repo_hash, dag_id)["topologicalOrder"])
        else:
            assert bounty_id is not None
            if ledger.get_bounty(repo_hash, bounty_id) is None:
                raise BountyError("bounty_not_found", f"Bounty '{bounty_id}' not found.", status_code=404)
            target_ids = [bounty_id]

        skipped_merged, skipped_terminal, skipped_running, preserved_ready, relaunched, waiting_downstream, results = [], [], [], [], [], [], []
        for nid in target_ids:
            row = ledger.get_bounty(repo_hash, nid)
            if row is None:
                continue
            st = str(row["status"])
            if st == "MERGED":
                skipped_merged.append(nid)
            elif st in ("PURGED", "REVERTED"):
                skipped_terminal.append(nid)
            elif st == "RUNNING":
                skipped_running.append(nid)
            elif st == "READY_TO_MERGE" and not force_reverify:
                preserved_ready.append(nid)
            else:
                with ledger._connect() as conn:
                    satisfied, _ = are_all_dependencies_satisfied(conn, repo_hash, nid)
                if not satisfied:
                    if st == "GATE_BLOCKED" and str(row.get("stop_reason") or "") == "blocked_by_dependency":
                        with ledger._tx_immediate() as conn:
                            conn.execute("UPDATE bounties SET status = 'PENDING', phase = 'awaiting_dependencies', stop_reason = '', blocker_json = '{}', summary_line = 'Waiting on upstream replay', updated_at = ? WHERE repo_hash = ? AND id = ? AND status = 'GATE_BLOCKED'", (utc_now_iso(), repo_hash, nid))
                    waiting_downstream.append(nid)
                else:
                    res = launch_fn(nid)
                    if isinstance(res, dict) and res.get("skipped"):
                        skipped_running.append(nid)
                    else:
                        relaunched.append(nid)
                        results.append({"id": nid, "result": res})

        response = {
            "ok": True, "idempotencyKey": clean_key, "idempotentReplayHit": False,
            "dagId": dag_id, "bountyId": bounty_id, "skippedMerged": skipped_merged,
            "skippedTerminal": skipped_terminal, "skippedRunning": skipped_running,
            "preservedReady": preserved_ready, "relaunched": relaunched,
            "waitingDownstream": waiting_downstream, "results": results,
        }
        with ledger._tx_immediate() as conn:
            conn.execute("UPDATE idempotency_keys SET status_code = 200, response_json = ? WHERE repo_hash = ? AND operation = ? AND idempotency_key = ?", (json.dumps(response, ensure_ascii=False), repo_hash, operation, clean_key))
        return response
    except BaseException:
        with ledger._tx_immediate() as conn:
            conn.execute("DELETE FROM idempotency_keys WHERE repo_hash = ? AND operation = ? AND idempotency_key = ? AND status_code = 0 AND response_json = 'in_progress'", (repo_hash, operation, clean_key))
        raise
