"""Unified Attention Inbox and single-confirm batch disposition across anomalies & decisions."""

from __future__ import annotations

import hashlib
import inspect
import json
import secrets
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from .models import BountyError, utc_now_iso

_SEVERITY_RANK = {"critical": 0, "high": 1, "normal": 2}
_VALID_CATEGORIES = frozenset({
    "circuit_breaker_high_risk", "circuit_breaker_spin", "paused",
    "gate_blocked", "dependency_blocked", "ready_for_decision",
})
_VALID_BATCH_ACTIONS = frozenset({"approve", "continue", "retry", "terminate", "purge", "merge", "dismiss"})


def compute_attention_revision(
    repo_hash: str,
    bounty_row: Mapping[str, Any],
    *,
    attention_id: str = "",
    rule_id: str = "",
    evidence_json: str = "",
) -> str:
    """Canonical revision digest shared across read-only projections and write guards.

    Includes evidence payload hash so updating incident evidence invalidates prior reviews.
    """
    ev_hash = hashlib.sha256(str(evidence_json or "").encode("utf-8")).hexdigest()[:12] if evidence_json else ""
    raw = "|".join(
        str(p or "")
        for p in (
            repo_hash,
            bounty_row.get("id"),
            bounty_row.get("status"),
            bounty_row.get("strikes"),
            bounty_row.get("updated_at"),
            attention_id,
            rule_id,
            ev_hash,
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def compute_bounty_row_revision(repo_hash: str, bounty_row: Mapping[str, Any]) -> str:
    raw = "|".join(
        str(p or "")
        for p in (
            repo_hash,
            bounty_row.get("id"),
            bounty_row.get("status"),
            bounty_row.get("strikes"),
            bounty_row.get("updated_at"),
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def create_attention_item(
    ledger: Any, repo_hash: str, bounty_id: str, *,
    category: str, severity: str, rule_id: str = "", title: str, detail: str = "",
    evidence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    eff_cat = category if category in _VALID_CATEGORIES else "gate_blocked"
    eff_sev = severity if severity in _SEVERITY_RANK else "normal"
    now = utc_now_iso()
    ev_json = json.dumps(evidence or {}, ensure_ascii=False)
    rule_s, title_s, detail_s = str(rule_id or ""), str(title)[:180], str(detail)[:400]

    with ledger._tx_immediate() as conn:
        existing = conn.execute(
            "SELECT attention_id FROM attention_items WHERE repo_hash = ? AND bounty_id = ? AND category = ? AND status = 'open' LIMIT 1",
            (repo_hash, bounty_id, eff_cat),
        ).fetchone()
        if existing is not None:
            aid = str(existing["attention_id"])
            conn.execute(
                "UPDATE attention_items SET severity = ?, rule_id = ?, title = ?, detail = ?, evidence_json = ?, created_at = ? WHERE repo_hash = ? AND attention_id = ?",
                (eff_sev, rule_s, title_s, detail_s, ev_json, now, repo_hash, aid),
            )
        else:
            aid = f"att-{secrets.token_hex(6)}"
            conn.execute(
                """INSERT INTO attention_items (
                    attention_id, repo_hash, bounty_id, category, severity, rule_id,
                    title, detail, evidence_json, status, disposition, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', '', ?)""",
                (aid, repo_hash, bounty_id, eff_cat, eff_sev, rule_s, title_s, detail_s, ev_json, now),
            )
    return {
        "attentionId": aid, "bountyId": bounty_id, "category": eff_cat, "severity": eff_sev,
        "ruleId": rule_s, "title": title_s, "detail": detail_s, "evidence": evidence or {},
        "status": "open", "createdAt": now,
    }


def close_attention_items_for_bounty(
    ledger: Any, repo_hash: str, bounty_id: str, *,
    status: str = "dismissed", disposition: str = "", attention_ids: Optional[Sequence[str]] = None,
) -> int:
    eff_status = status if status in ("approved", "retried", "terminated", "dismissed") else "dismissed"
    disp = str(disposition or eff_status)[:120]
    now = utc_now_iso()
    with ledger._tx_immediate() as conn:
        if attention_ids is not None:
            clean = [str(a).strip() for a in attention_ids if str(a).strip()]
            if not clean:
                return 0
            ph = ", ".join("?" for _ in clean)
            cur = conn.execute(
                f"UPDATE attention_items SET status = ?, disposition = ?, resolved_at = ? WHERE repo_hash = ? AND bounty_id = ? AND status = 'open' AND attention_id IN ({ph})",
                (eff_status, disp, now, repo_hash, bounty_id, *clean),
            )
        else:
            cur = conn.execute(
                "UPDATE attention_items SET status = ?, disposition = ?, resolved_at = ? WHERE repo_hash = ? AND bounty_id = ? AND status = 'open'",
                (eff_status, disp, now, repo_hash, bounty_id),
            )
        return int(cur.rowcount or 0)


def _allowed_actions_for_item(status: str, mode: str, category: str) -> List[str]:
    """Validate eligible bounty status BEFORE considering incident category (R1)."""
    if status in ("RUNNING", "PENDING", "MERGED", "PURGED", "REVERTED"):
        return []
    if status == "PAUSED":
        if category in ("circuit_breaker_high_risk", "circuit_breaker_spin"):
            return ["approve", "retry", "terminate"]
        return ["continue", "retry", "terminate"]
    if status in ("GATE_BLOCKED", "AWAITING_TRIAGE"):
        return ["retry", "terminate"]
    if status == "READY_TO_MERGE":
        return ["merge", "terminate"] if mode == "deliver" else ["terminate"]
    return []


def list_attention_inbox(ledger: Any, repo_hash: str) -> Dict[str, Any]:
    with ledger._connect() as conn:
        open_attn = [dict(r) for r in conn.execute(
            "SELECT * FROM attention_items WHERE repo_hash = ? AND status = 'open' ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 ELSE 2 END, created_at DESC",
            (repo_hash,),
        ).fetchall()]
        bounties = [dict(r) for r in conn.execute("SELECT * FROM bounties WHERE repo_hash = ? ORDER BY updated_at DESC", (repo_hash,)).fetchall()]

    by_id = {str(b["id"]): b for b in bounties}
    items: List[Dict[str, Any]] = []
    seen: set[str] = set()

    for att in open_attn:
        bid = str(att["bounty_id"])
        b_row = by_id.get(bid)
        if b_row is None or bid in seen or str(b_row["status"]) in ("MERGED", "PURGED", "REVERTED", "RUNNING", "PENDING"):
            continue
        seen.add(bid)
        try:
            ev = json.loads(str(att.get("evidence_json") or "{}"))
        except (ValueError, TypeError):
            ev = {}
        cat, b_st, mode = str(att["category"]), str(b_row["status"]), str(b_row["mode"])
        aid = str(att["attention_id"])
        rid = str(att.get("rule_id") or "")
        items.append({
            "attentionId": aid, "repoId": repo_hash, "bountyId": bid, "bountyTitle": str(b_row["title"]),
            "matterCode": str(b_row.get("matter_code") or "") or None,
            "bountyStatus": b_st, "mode": mode, "category": cat, "severity": str(att["severity"]),
            "ruleId": rid, "revision": compute_attention_revision(repo_hash, b_row, attention_id=aid, rule_id=rid, evidence_json=str(att.get("evidence_json") or "")),
            "title": str(att["title"]), "detail": str(att.get("detail") or ""),
            "evidence": ev if isinstance(ev, dict) else {}, "allowedActions": _allowed_actions_for_item(b_st, mode, cat),
            "createdAt": str(att["created_at"]),
        })

    for b_row in bounties:
        bid, b_st, stop_reason = str(b_row["id"]), str(b_row["status"]), str(b_row.get("stop_reason") or "")
        if bid in seen or (b_st == "GATE_BLOCKED" and stop_reason == "blocked_by_dependency") or b_st not in ("PAUSED", "GATE_BLOCKED", "READY_TO_MERGE", "AWAITING_TRIAGE"):
            continue
        seen.add(bid)
        cat, sev, prefix = (
            ("paused", "high", "Paused") if b_st == "PAUSED" else
            ("gate_blocked", "high", "Gate blocked") if b_st == "GATE_BLOCKED" else
            ("ready_for_decision", "normal", "Ready for decision")
        )
        mode = str(b_row["mode"])
        aid = f"live-{bid}"
        items.append({
            "attentionId": aid, "repoId": repo_hash, "bountyId": bid, "bountyTitle": str(b_row["title"]),
            "matterCode": str(b_row.get("matter_code") or "") or None,
            "bountyStatus": b_st, "mode": mode, "category": cat, "severity": sev, "ruleId": stop_reason,
            "revision": compute_attention_revision(repo_hash, b_row, attention_id=aid, rule_id=stop_reason),
            "title": f"{prefix}: {b_row['title']}"[:180], "detail": str(b_row.get("summary_line") or "")[:240],
            "evidence": {}, "allowedActions": _allowed_actions_for_item(b_st, mode, cat),
            "createdAt": str(b_row.get("updated_at") or b_row.get("created_at") or ""),
        })

    items.sort(key=lambda it: (_SEVERITY_RANK.get(it["severity"], 9), it["createdAt"]))
    return {
        "ok": True, "count": len(items),
        "criticalCount": sum(1 for it in items if it["severity"] == "critical"),
        "highCount": sum(1 for it in items if it["severity"] == "high"),
        "items": items,
    }


def _invoke_cb(fn: Callable[..., Dict[str, Any]], bid: str, ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Call callback with (bid, ctx) if supported, else fallback to legacy (bid,) signature."""
    try:
        sig = inspect.signature(fn)
        pos_params = [
            p for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        if has_varargs or len(pos_params) >= 2:
            return fn(bid, ctx)
    except (ValueError, TypeError):
        return fn(bid)
    return fn(bid)


def _normalize_batch_targets(
    bounty_ids: Sequence[str],
    items: Optional[Sequence[Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    targets: List[Dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    if items:
        for raw in items:
            if not isinstance(raw, Mapping):
                continue
            bid = str(raw.get("bountyId") or raw.get("id") or "").strip()
            if not bid:
                continue
            aid = str(raw.get("attentionId") or "").strip()
            key = (bid, aid)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            targets.append({
                "bountyId": bid,
                "repoId": str(raw.get("repoId") or "").strip(),
                "attentionId": aid,
                "expectedRevision": str(raw.get("expectedRevision") or raw.get("revision") or "").strip(),
                "expectedStatus": str(raw.get("expectedStatus") or raw.get("bountyStatus") or "").strip(),
            })
        return targets
    for raw_bid in bounty_ids:
        bid = str(raw_bid).strip()
        if not bid or (bid, "") in seen_keys:
            continue
        seen_keys.add((bid, ""))
        targets.append({
            "bountyId": bid,
            "repoId": "",
            "attentionId": "",
            "expectedRevision": "",
            "expectedStatus": "",
        })
    return targets


def resolve_inbox_batch(
    ledger: Any, repo_hash: str, *, bounty_ids: Sequence[str] = (), action: str,
    steering_note: str = "", risk_acknowledge: bool = False,
    persist_risk_ack: bool = False,
    items: Optional[Sequence[Mapping[str, Any]]] = None,
    repo_path: str = "",
    require_reviewed_state: bool = True,
    on_approve: Callable[..., Dict[str, Any]],
    on_retry: Callable[..., Dict[str, Any]],
    on_terminate: Callable[..., Dict[str, Any]],
    on_merge: Callable[..., Dict[str, Any]],
) -> Dict[str, Any]:
    if not isinstance(risk_acknowledge, bool):
        raise BountyError("invalid_boolean_field", "riskAcknowledge must be a boolean.", status_code=400)
    if not isinstance(persist_risk_ack, bool):
        raise BountyError("invalid_boolean_field", "persistRiskAck must be a boolean.", status_code=400)
    clean_action = str(action or "").strip().lower()
    if clean_action not in _VALID_BATCH_ACTIONS:
        raise BountyError("invalid_batch_action", f"Unsupported batch action '{action}'. Expected one of {sorted(_VALID_BATCH_ACTIONS)}.", status_code=400)

    if require_reviewed_state and clean_action != "dismiss" and not items:
        raise BountyError(
            "reviewed_state_required",
            "Consequential batch actions require structured items with repoId/repoPath, bountyId, attentionId, expectedRevision, and expectedStatus.",
            status_code=400,
        )

    targets = _normalize_batch_targets(bounty_ids, items)
    if not targets:
        raise BountyError("empty_batch", "At least one bounty target is required for batch disposition.", status_code=400)

    results: List[Dict[str, Any]] = []
    succeeded = failed = 0
    for tgt in targets:
        bid = tgt["bountyId"]
        req_repo_id = tgt["repoId"]
        req_aid = tgt["attentionId"]
        req_rev = tgt["expectedRevision"]
        req_status = tgt["expectedStatus"]
        try:
            if clean_action != "dismiss":
                if require_reviewed_state and (not req_aid or not req_rev or not req_status):
                    raise BountyError(
                        "reviewed_state_required",
                        f"Batch action '{clean_action}' for '{bid}' requires attentionId, expectedRevision, and expectedStatus.",
                        status_code=400,
                    )
                if req_aid and not req_rev:
                    raise BountyError(
                        "reviewed_state_required",
                        f"Batch action '{clean_action}' for '{bid}' supplied attentionId '{req_aid}' without expectedRevision.",
                        status_code=400,
                    )
            if req_repo_id and req_repo_id != repo_hash:
                raise BountyError(
                    "repo_mismatch",
                    f"Target repoId '{req_repo_id}' does not match repository '{repo_hash}'.",
                    status_code=409,
                )
            with ledger._connect() as conn:
                b_row = conn.execute(
                    "SELECT * FROM bounties WHERE repo_hash = ? AND id = ? LIMIT 1",
                    (repo_hash, bid),
                ).fetchone()
                pre_rows = conn.execute(
                    """SELECT attention_id, category, severity, rule_id, evidence_json
                       FROM attention_items
                       WHERE repo_hash = ? AND bounty_id = ? AND status = 'open'
                       ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 ELSE 2 END, created_at DESC""",
                    (repo_hash, bid),
                ).fetchall()
            if b_row is None:
                raise BountyError("bounty_not_found", f"Bounty '{bid}' not found in repository.", status_code=404)
            b_dict = dict(b_row)
            cur_status = str(b_dict["status"])
            cur_mode = str(b_dict["mode"])
            stop_reason = str(b_dict.get("stop_reason") or "")

            if req_status and cur_status != req_status:
                raise BountyError(
                    "bounty_state_changed",
                    f"Bounty '{bid}' is now '{cur_status}', expected reviewed status '{req_status}'.",
                    status_code=409,
                )

            selected_attn = None
            if req_aid:
                if req_aid.startswith("live-"):
                    if req_aid != f"live-{bid}":
                        raise BountyError(
                            "attention_item_not_found",
                            f"Synthetic attention item '{req_aid}' does not match bounty '{bid}'.",
                            status_code=409,
                        )
                    if pre_rows:
                        raise BountyError(
                            "attention_item_superseded",
                            f"Bounty '{bid}' has open incident(s); review the active attention item instead of '{req_aid}'.",
                            status_code=409,
                        )
                else:
                    selected_attn = next((r for r in pre_rows if str(r["attention_id"]) == req_aid), None)
                    if selected_attn is None:
                        raise BountyError(
                            "attention_item_not_found",
                            f"Attention item '{req_aid}' is no longer open for bounty '{bid}'.",
                            status_code=409,
                        )
            elif pre_rows:
                selected_attn = pre_rows[0]

            eff_aid = str(selected_attn["attention_id"]) if selected_attn is not None else f"live-{bid}"
            eff_rule = str(selected_attn["rule_id"] or "") if selected_attn is not None else stop_reason
            eff_ev_json = str(selected_attn["evidence_json"] or "") if selected_attn is not None else ""
            eff_cat = (
                str(selected_attn["category"])
                if selected_attn is not None
                else ("paused" if cur_status == "PAUSED" else "gate_blocked" if cur_status == "GATE_BLOCKED" else "ready_for_decision")
            )
            cur_attn_rev = compute_attention_revision(repo_hash, b_dict, attention_id=eff_aid, rule_id=eff_rule, evidence_json=eff_ev_json)
            if req_rev and req_rev != cur_attn_rev:
                raise BountyError(
                    "revision_conflict",
                    f"Bounty '{bid}' changed on disk since review (current revision {cur_attn_rev}). Refresh and retry.",
                    status_code=409,
                )

            allowed = set(_allowed_actions_for_item(cur_status, cur_mode, eff_cat))
            norm_action = "terminate" if clean_action == "purge" else clean_action
            if clean_action != "dismiss" and norm_action not in allowed:
                raise BountyError(
                    "action_not_allowed",
                    f"Action '{clean_action}' is not allowed for bounty '{bid}' in status '{cur_status}'.",
                    status_code=409,
                )

            close_ids = (
                [str(selected_attn["attention_id"])]
                if (req_aid and selected_attn is not None)
                else [str(r["attention_id"]) for r in pre_rows]
            )
            guard_ctx: Dict[str, Any] = {
                "repoId": repo_hash,
                "repoPath": repo_path,
                "attentionId": eff_aid,
                "closeAttentionIds": close_ids,
                "expectedStatus": cur_status,
                "expectedRevision": req_rev or cur_attn_rev,
                "steeringNote": steering_note,
            }

            if clean_action in ("approve", "continue"):
                ack: Dict[str, Any] = {"rules": [], "paths": [], "signatures": [], "deletedFiles": [], "oneShot": True, "persist": False}
                if risk_acknowledge:
                    if not req_aid and len(pre_rows) > 1:
                        raise BountyError(
                            "ambiguous_attention_item",
                            f"Bounty '{bid}' has {len(pre_rows)} open incidents; pass attentionId to acknowledge a specific incident.",
                            status_code=409,
                        )
                    if selected_attn is not None:
                        s_rule = str(selected_attn["rule_id"] or "").strip()
                        s_paths: List[str] = []
                        s_sigs: List[str] = []
                        s_deleted: List[str] = []
                        try:
                            ev = json.loads(str(selected_attn["evidence_json"] or "{}"))
                            if isinstance(ev, dict):
                                s_paths = sorted({str(fp).strip() for fp in (ev.get("files") or ()) if str(fp).strip()})
                                if isinstance(ev.get("signature"), str) and ev["signature"].strip():
                                    s_sigs = [ev["signature"].strip()]
                                s_deleted = sorted({str(fp).strip() for fp in (ev.get("deletedFiles") or ()) if str(fp).strip()})
                        except (ValueError, TypeError):
                            s_paths = []
                        # Fail closed when an evidence-scoped rule lacks its required scope evidence (never widen to blanket rule)
                        evidence_scoped_rules = {
                            "cb_sensitive_path_unrequested": bool(s_paths),
                            "cb_dangerous_shell_cmd": bool(s_sigs),
                            "cb_mass_deletion_churn": bool(s_deleted),
                        }
                        if s_rule in evidence_scoped_rules and not evidence_scoped_rules[s_rule]:
                            raise BountyError(
                                "missing_ack_evidence",
                                f"Incident '{selected_attn['attention_id']}' ({s_rule}) lacks scoped evidence required for acknowledgement.",
                                status_code=409,
                            )
                        ack_rules = [] if s_rule in evidence_scoped_rules else ([s_rule] if s_rule else [])
                        ack = {
                            "rules": ack_rules,
                            "paths": s_paths,
                            "signatures": s_sigs,
                            "deletedFiles": s_deleted,
                            "attentionId": str(selected_attn["attention_id"]),
                            "ruleId": s_rule,
                            "revision": cur_attn_rev,
                            "oneShot": not persist_risk_ack,
                            "persist": bool(persist_risk_ack),
                        }
                guard_ctx["riskAck"] = ack
                outcome = on_approve(bid, guard_ctx)
                close_status, close_disp = "approved", clean_action
            elif clean_action == "retry":
                outcome = _invoke_cb(on_retry, bid, guard_ctx)
                close_status, close_disp = "retried", "retry"
            elif clean_action in ("terminate", "purge"):
                outcome = _invoke_cb(on_terminate, bid, guard_ctx)
                close_status, close_disp = "terminated", "terminate"
            elif clean_action == "merge":
                outcome = _invoke_cb(on_merge, bid, guard_ctx)
                close_status, close_disp = "approved", "merge"
            else:
                outcome = {"dismissed": close_attention_items_for_bounty(ledger, repo_hash, bid, status="dismissed", disposition="dismiss", attention_ids=close_ids)}
                close_status = ""
                close_disp = ""
            if close_status and not (
                isinstance(outcome, dict)
                and (outcome.get("ok") is False or outcome.get("deferredAttentionClose") is True)
            ):
                close_attention_items_for_bounty(ledger, repo_hash, bid, status=close_status, disposition=close_disp, attention_ids=close_ids)
            succeeded += 1
            results.append({
                "repoId": repo_hash,
                "repoPath": repo_path,
                "bountyId": bid,
                "attentionId": eff_aid,
                "ok": True,
                "action": clean_action,
                "result": outcome,
            })
        except Exception as exc:
            failed += 1
            results.append({
                "repoId": repo_hash,
                "repoPath": repo_path,
                "bountyId": bid,
                "attentionId": req_aid,
                "ok": False,
                "action": clean_action,
                "error": getattr(exc, "code", "batch_item_failed"),
                "statusCode": int(getattr(exc, "status_code", 500)),
                "message": str(exc),
            })
    return {"ok": failed == 0, "action": clean_action, "total": len(targets), "succeeded": succeeded, "failed": failed, "results": results}
