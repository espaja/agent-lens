"""Unified strictly read-only Attention projection across Bounty, Activity, and opt-in Live Inbox."""

from __future__ import annotations

import hashlib
import pathlib
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .activity import recent_sessions
from .bounty.attention_read import read_bounty_attention_multi
from .command_risk import analyze_command_risk
from .config_scanner import scan_workspaces
from .live_inbox import read_live_observations
from .observation import canonical_session_key
from .schema import parse_iso_timestamp, scrub_sensitive_text, ts_to_iso
from .session_store import SessionStore

_ATTENTION_RANK = {
    "needs_input": 0,
    "loop_risk": 1,
    "review_required": 2,
    "none": 3,
}
_EXECUTION_RANK = {
    "paused": 0,
    "failed": 1,
    "working": 2,
    "unknown": 3,
    "completed": 4,
}
_SEVERITY_RANK = {"critical": 0, "high": 1, "normal": 2}
_SOURCE_AGENT_MAP = {
    "claude_hook": "claude",
    "codex_hook": "codex",
    "pi_extension": "pi",
    "osc_7501": "terminal",
}


def _workspace_from_cwd(
    cwd: str,
    workspaces: Sequence[Dict[str, Any]],
) -> Tuple[str, str]:
    clean = str(cwd or "").strip().rstrip("/")
    if not clean:
        return "unassigned", "Unbound workspace"
    best_id, best_lbl, best_len = "", "", -1
    for ws in workspaces:
        fp = str(ws.get("fullPath") or "").rstrip("/")
        if fp and (clean == fp or clean.startswith(fp + "/")) and len(fp) > best_len:
            best_id = str(ws.get("id") or "")
            best_lbl = str(ws.get("label") or fp.rsplit("/", 1)[-1])
            best_len = len(fp)
    if best_id:
        return best_id, best_lbl
    tail = clean.rsplit("/", 1)[-1] or clean
    return f"cwd:{hashlib.sha256(clean.encode('utf-8')).hexdigest()[:10]}", scrub_sensitive_text(tail)


def _canonical_activity_key(row: Dict[str, Any]) -> str:
    sid = str(row.get("id") or "").strip()
    source_app = str(row.get("sourceApp") or "").strip().lower()
    if ":" in sid:
        return sid.lower()
    if source_app in ("claude", "codex", "pi", "antigravity"):
        return f"{source_app}:{sid}".lower()
    return canonical_session_key(source_app or "session", sid).lower()


def _project_activity_session(
    row: Dict[str, Any],
    workspaces: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    act = row.get("activity") or {}
    state = str(act.get("state") or "unknown")
    streak = int(act.get("streak") or 0)
    failures = int(act.get("failures") or 0)
    latest_ev = act.get("latest") if isinstance(act.get("latest"), dict) else None
    latest_fail = act.get("latestFailure") if isinstance(act.get("latestFailure"), dict) else None

    # Historical JSONL evidence can never prove an external process is actively waiting on a live prompt.
    if state == "failure" and streak >= 3:
        attention = "loop_risk"
        execution = "failed"
        severity = "high"
    elif state in ("failure", "interrupted"):
        attention = "review_required"
        execution = "failed" if state == "failure" else "paused"
        severity = "high"
    elif state == "reply":
        attention = "none"
        execution = "completed"
        severity = "normal"
    elif state in ("call", "request", "result"):
        attention = "none"
        execution = "unknown"
        severity = "normal"
    else:
        attention = "none"
        execution = "unknown"
        severity = "normal"

    ws_label = str(row.get("workspaceLabel") or "Unbound workspace")
    ws_id = "unassigned"
    ws_short = ws_label.rsplit("/", 1)[-1] if "/" in ws_label else ws_label
    for ws in workspaces:
        lbl = str(ws.get("label") or "")
        fp = str(ws.get("fullPath") or "")
        if ws_label == lbl or ws_short == lbl or (fp and ws_label.endswith(lbl)):
            ws_id = str(ws.get("id") or "unassigned")
            ws_short = lbl or ws_short
            break

    sid = str(row.get("id") or "")
    detail_parts: List[str] = []
    if latest_fail:
        tool_n = str(latest_fail.get("tool") or "tool")
        res_n = str(latest_fail.get("result") or "error")
        code = latest_fail.get("code")
        detail_parts.append(f"{tool_n} · {res_n}" + (f" (exit {code})" if code is not None else ""))
        if state == "failure" and streak > 1:
            detail_parts.append(f"×{streak}")
    elif latest_ev:
        detail_parts.append(f"{latest_ev.get('tool') or 'tool'} · {latest_ev.get('result') or 'recorded'}")
    if failures and not detail_parts:
        detail_parts.append(f"{failures} failure(s)")

    updated = str(row.get("lastModifiedIso") or "")
    rev = hashlib.sha256(f"{sid}|{updated}|{state}|{failures}|{streak}".encode("utf-8")).hexdigest()[:16]
    return {
        "compositeKey": f"session:{sid}",
        "kind": "session",
        "id": sid,
        "sessionId": sid,
        "revision": rev,
        "agent": str(row.get("sourceApp") or "agent"),
        "workspaceId": ws_id,
        "workspaceLabel": ws_short,
        "repoPath": "",
        "title": str(row.get("title") or sid),
        "detail": " · ".join(detail_parts),
        "attention": attention,
        "execution": execution,
        "freshness": "recent" if act else "unavailable",
        "signalSource": "jsonl_poll",
        "severity": severity,
        "streak": streak,
        "failures": failures,
        "openIncidentCount": failures if attention != "none" else 0,
        "updatedAt": updated,
        "archivedAt": row.get("archivedAt"),
        "activity": act if act else None,
        "commandRisk": None,
        "allowedActions": ["inspect_session"],
    }


def _project_live_item(
    sess: Dict[str, Any],
    workspaces: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    latest = sess["latestEvent"]
    sk = str(sess["sessionKey"])
    ws_id, ws_lbl = _workspace_from_cwd(str(latest.get("cwd") or ""), workspaces)
    cmd = str(latest.get("command") or "")
    cmd_truncated = bool(latest.get("commandTruncated"))
    cmd_risk = analyze_command_risk(cmd, truncated=cmd_truncated) if cmd else None
    attention = str(sess["attention"])
    severity = "critical" if (attention == "needs_input" and cmd_risk and cmd_risk["highestRisk"] == "danger") else (
        "high" if attention in ("needs_input", "loop_risk", "review_required") else "normal"
    )
    updated = str(latest.get("occurredAt") or latest.get("receivedAt") or "")
    rev = hashlib.sha256(f"live|{sk}|{latest['observationId']}|{attention}".encode("utf-8")).hexdigest()[:16]
    return {
        "compositeKey": f"live:{latest['source']}:{sk}",
        "kind": "live_observation",
        "id": sk,
        "sessionId": sk,
        "observationId": str(latest["observationId"]),
        "revision": rev,
        "agent": _SOURCE_AGENT_MAP.get(str(latest["source"]), str(latest["source"])),
        "workspaceId": ws_id,
        "workspaceLabel": ws_lbl,
        "repoPath": str(latest.get("cwd") or ""),
        "title": str(latest.get("summary") or f"{latest['eventType']} ({sk})"),
        "detail": f"{latest['eventType']}" + (f" · {latest['tool']}" if latest.get("tool") else ""),
        "attention": attention,
        "execution": str(sess["execution"]),
        "freshness": str(sess["freshness"]),
        "signalSource": str(latest["source"]),
        "severity": severity,
        "streak": int(sess.get("failStreak") or 0),
        "failures": int(sess.get("failStreak") or 0),
        "openIncidentCount": 1 if attention != "none" else 0,
        "updatedAt": updated,
        "commandRisk": cmd_risk,
        "liveEvents": sess.get("recentEvents") or [],
        "allowedActions": ["focus_terminal", "inspect_session"],
    }


def _project_bounty_item(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "compositeKey": item["compositeKey"],
        "kind": "bounty",
        "id": item["bountyId"],
        "bountyId": item["bountyId"],
        "matterCode": item.get("matterCode"),
        "attentionId": item["attentionId"],
        "repoId": item["repoId"],
        "repoPath": item["repoPath"],
        "repoName": item["repoName"],
        "revision": item["revision"],
        "agent": "task",
        "workspaceId": item["repoId"],
        "workspaceLabel": item["repoName"],
        "title": item["bountyTitle"],
        "detail": item["detail"] or item["title"],
        "category": item["category"],
        "ruleId": item["ruleId"],
        "bountyStatus": item["bountyStatus"],
        "mode": item["mode"],
        "attention": item["attention"],
        "execution": item["execution"],
        "freshness": item["freshness"],
        "signalSource": item["signalSource"],
        "severity": item["severity"],
        "openIncidentCount": item["openIncidentCount"],
        "updatedAt": item["updatedAt"],
        "sessionId": item.get("sessionId"),
        "commandRisk": item.get("commandRisk"),
        "allowedActions": item["allowedActions"],
    }


def build_attention_projection(
    store: SessionStore,
    *,
    allowed_repos: Sequence[pathlib.Path] = (),
    agent_lens_home: Optional[pathlib.Path] = None,
    session_limit: int = 60,
) -> Dict[str, Any]:
    """Build strictly read-only unified Attention projection with independent source status."""
    workspaces = scan_workspaces(store.home_dir, store.code_root, store.gemini_dir)
    source_errors: Dict[str, str] = {}
    items: List[Dict[str, Any]] = []

    # 1. Read-only Bounty projection (metrics + items)
    bounty_res = read_bounty_attention_multi(allowed_repos, agent_lens_home=agent_lens_home)
    if not bounty_res["ok"] and bounty_res.get("error"):
        source_errors["bounty"] = str(bounty_res["error"])
    bounty_items = [_project_bounty_item(it) for it in bounty_res.get("items") or ()]
    items.extend(bounty_items)

    # 2. Opt-in Live Inbox projection (strictly read-only; no-op when uninitialized)
    live_res = read_live_observations(agent_lens_home=agent_lens_home)
    if not live_res["ok"] and live_res.get("error"):
        source_errors["liveInbox"] = str(live_res["error"])
    live_by_canon: Dict[str, Tuple[Dict[str, Any], float]] = {}
    for sess in live_res.get("sessions") or ():
        l_item = _project_live_item(sess, workspaces)
        canon_k = str(sess["sessionKey"]).lower()
        eff_ts = float(sess.get("effectiveTs") or 0.0)
        prev = live_by_canon.get(canon_k)
        if prev is None or eff_ts >= prev[1]:
            live_by_canon[canon_k] = (l_item, eff_ts)

    # 3. Read-only Activity JSONL projection (merge cleanly by canonical provider-qualified key)
    activity_sessions: List[Dict[str, Any]] = []
    try:
        feed = recent_sessions(store, limit=session_limit)
        activity_sessions = list(feed.get("sessions") or ())
    except Exception as exc:
        source_errors["activity"] = f"activity_scan_error: {type(exc).__name__}"

    suppressed_live_keys: set[str] = set()
    activity_items: List[Dict[str, Any]] = []
    for srow in activity_sessions:
        act_item = _project_activity_session(srow, workspaces)
        canon_k = _canonical_activity_key(srow)
        live_match = live_by_canon.get(canon_k)
        if live_match is not None:
            l_item, live_ts = live_match
            act_ts = parse_iso_timestamp(act_item.get("updatedAt")) or 0.0
            act_obj = act_item.get("activity") if isinstance(act_item.get("activity"), dict) else {}
            for ev_key in ("latestFailure", "latest"):
                ev_obj = act_obj.get(ev_key)
                if isinstance(ev_obj, dict) and ev_obj.get("ts"):
                    ev_ts = parse_iso_timestamp(ev_obj.get("ts")) or 0.0
                    if ev_ts > act_ts:
                        act_ts = ev_ts
            # Never allow an older live event (even if within TTL) to hide a newer historical failure,
            # and never allow a stale live observation to hide a newer activity record or failure.
            if (act_ts > live_ts and act_item["attention"] != "none") or (
                l_item["freshness"] == "stale" and (act_ts > live_ts or act_item["attention"] != "none")
            ):
                suppressed_live_keys.add(canon_k)
                activity_items.append(act_item)
                continue
            # Live item is fresh and current: enrich it with recorded activity summary without duplicating
            if act_item.get("activity") and not l_item.get("activity"):
                l_item["activity"] = act_item["activity"]
            continue
        activity_items.append(act_item)

    for canon_k, (l_item, _ts) in live_by_canon.items():
        if canon_k not in suppressed_live_keys:
            items.append(l_item)
    items.extend(activity_items)

    # Deterministic priority sort: attention -> execution -> severity -> updatedAt desc
    items.sort(key=lambda it: str(it.get("updatedAt") or ""), reverse=True)
    items.sort(
        key=lambda it: (
            _ATTENTION_RANK.get(str(it.get("attention") or "none"), 9),
            _EXECUTION_RANK.get(str(it.get("execution") or "unknown"), 9),
            _SEVERITY_RANK.get(str(it.get("severity") or "normal"), 9),
        )
    )

    ws_options: Dict[str, str] = {}
    for it in items:
        wid = str(it.get("workspaceId") or "")
        wlbl = str(it.get("workspaceLabel") or "")
        if wid and wlbl and wid not in ws_options:
            ws_options[wid] = wlbl

    counts = {
        "needsInput": sum(1 for it in items if it["attention"] == "needs_input"),
        "loopRisk": sum(1 for it in items if it["attention"] == "loop_risk"),
        "reviewRequired": sum(1 for it in items if it["attention"] == "review_required"),
        "working": sum(1 for it in items if it["attention"] == "none" and it["execution"] == "working"),
        "totalAttention": sum(1 for it in items if it["attention"] != "none"),
        "total": len(items),
    }

    return {
        "ok": True,
        "scannedAt": ts_to_iso(time.time()),
        "counts": counts,
        "metrics": bounty_res["metrics"],
        "workspaces": [{"id": wid, "label": lbl} for wid, lbl in sorted(ws_options.items(), key=lambda x: x[1].lower())],
        "sourceStatus": {
            "bounty": {"available": bool(bounty_res.get("available")), "error": source_errors.get("bounty", "")},
            "activity": {"available": "activity" not in source_errors, "error": source_errors.get("activity", "")},
            "liveInbox": {
                "available": bool(live_res.get("available")),
                "error": source_errors.get("liveInbox", ""),
                **(live_res.get("status") or {}),
            },
        },
        "items": items,
    }
