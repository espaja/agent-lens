"""Unified Attention Inbox and single-confirm batch disposition across anomalies & decisions."""

from __future__ import annotations

import json
import secrets
from typing import Any, Callable, Dict, List, Optional, Sequence

from .models import BountyError, utc_now_iso

_SEVERITY_RANK = {"critical": 0, "high": 1, "normal": 2}
_VALID_CATEGORIES = frozenset({
    "circuit_breaker_high_risk", "circuit_breaker_spin", "paused",
    "gate_blocked", "dependency_blocked", "ready_for_decision",
})
_VALID_BATCH_ACTIONS = frozenset({"approve", "continue", "retry", "terminate", "purge", "merge", "dismiss"})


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
    if category in ("circuit_breaker_high_risk", "circuit_breaker_spin"):
        return ["approve", "retry", "terminate"]
    if status == "PAUSED":
        return ["continue", "retry", "terminate"]
    if status in ("GATE_BLOCKED", "AWAITING_TRIAGE"):
        return ["retry", "terminate"]
    if status == "READY_TO_MERGE":
        return ["merge", "terminate"] if mode == "deliver" else ["terminate"]
    return ["dismiss"]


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
        items.append({
            "attentionId": str(att["attention_id"]), "bountyId": bid, "bountyTitle": str(b_row["title"]),
            "bountyStatus": b_st, "mode": mode, "category": cat, "severity": str(att["severity"]),
            "ruleId": str(att.get("rule_id") or ""), "title": str(att["title"]), "detail": str(att.get("detail") or ""),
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
        items.append({
            "attentionId": f"live-{bid}", "bountyId": bid, "bountyTitle": str(b_row["title"]),
            "bountyStatus": b_st, "mode": mode, "category": cat, "severity": sev, "ruleId": stop_reason,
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


def resolve_inbox_batch(
    ledger: Any, repo_hash: str, *, bounty_ids: Sequence[str], action: str,
    steering_note: str = "", risk_acknowledge: bool = True,
    on_approve: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    on_retry: Callable[[str], Dict[str, Any]],
    on_terminate: Callable[[str], Dict[str, Any]],
    on_merge: Callable[[str], Dict[str, Any]],
) -> Dict[str, Any]:
    clean_action = str(action or "").strip().lower()
    if clean_action not in _VALID_BATCH_ACTIONS:
        raise BountyError("invalid_batch_action", f"Unsupported batch action '{action}'. Expected one of {sorted(_VALID_BATCH_ACTIONS)}.", status_code=400)
    clean_ids = list(dict.fromkeys(str(bid).strip() for bid in bounty_ids if str(bid).strip()))
    if not clean_ids:
        raise BountyError("empty_batch", "At least one bountyId is required for batch disposition.", status_code=400)

    results: List[Dict[str, Any]] = []
    succeeded = failed = 0
    for bid in clean_ids:
        try:
            with ledger._connect() as conn:
                pre_rows = conn.execute(
                    "SELECT attention_id, rule_id, evidence_json FROM attention_items WHERE repo_hash = ? AND bounty_id = ? AND status = 'open'",
                    (repo_hash, bid),
                ).fetchall()
            pre_ids = [str(r["attention_id"]) for r in pre_rows]
            if clean_action in ("approve", "continue"):
                ack: Dict[str, Any] = {"rules": [], "paths": []}
                if risk_acknowledge:
                    rules, paths = [], []
                    for ar in pre_rows:
                        if ar["rule_id"]:
                            rules.append(str(ar["rule_id"]))
                        try:
                            ev = json.loads(str(ar["evidence_json"] or "{}"))
                            if isinstance(ev, dict):
                                paths.extend(str(fp) for fp in (ev.get("files") or ()))
                        except (ValueError, TypeError):
                            rules = rules
                    ack = {"rules": sorted(set(rules)), "paths": sorted(set(paths))}
                outcome = on_approve(bid, {"steeringNote": steering_note, "riskAck": ack})
                close_status, close_disp = "approved", clean_action
            elif clean_action == "retry":
                outcome, close_status, close_disp = on_retry(bid), "retried", "retry"
            elif clean_action in ("terminate", "purge"):
                outcome, close_status, close_disp = on_terminate(bid), "terminated", "terminate"
            elif clean_action == "merge":
                outcome, close_status, close_disp = on_merge(bid), "approved", "merge"
            else:
                outcome = {"dismissed": close_attention_items_for_bounty(ledger, repo_hash, bid, status="dismissed", disposition="dismiss", attention_ids=pre_ids)}
                close_status = ""
                close_disp = ""
            if close_status:
                close_attention_items_for_bounty(ledger, repo_hash, bid, status=close_status, disposition=close_disp, attention_ids=pre_ids)
            succeeded += 1
            results.append({"bountyId": bid, "ok": True, "action": clean_action, "result": outcome})
        except Exception as exc:
            failed += 1
            results.append({"bountyId": bid, "ok": False, "action": clean_action, "error": getattr(exc, "code", "batch_item_failed"), "message": str(exc)})
    return {"ok": failed == 0, "action": clean_action, "total": len(clean_ids), "succeeded": succeeded, "failed": failed, "results": results}
