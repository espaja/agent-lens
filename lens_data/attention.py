"""Unified strictly read-only Attention projection across Activity and opt-in Live Inbox."""

from __future__ import annotations

import hashlib
import pathlib
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .activity import recent_sessions
from .attention_ignores import (
    RequestChoices, change_request_choice, change_selected_choices, ignored_request_ids, occurrence_marker,
    recover_cleared_request, request_choices, valid_request_key,
)
from .clearance_history import Anchor, load_anchors, read_with_anchors, scan_clearances
from .command_risk import analyze_command_risk
from .config_scanner import scan_workspaces
from .goals.attribution import read_open_goal_alerts
from .live_inbox import without_prompts
from .intervention import (
    RECENT_CLEAR_SECONDS, SETTLE_SECONDS, ClearedRequest, NativeSignal, event_prefix, intervention_for_item, menu_projection, prompt_marker,
)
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
    latest = sess.get("openPrompt") or sess["latestEvent"]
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


def _project_goal_alert(alert: Dict[str, Any]) -> Dict[str, Any]:
    aid = str(alert["alertId"])
    mcode = str(alert["matterCode"])
    rule = str(alert["rule"])
    sev = str(alert.get("severity") or "high")
    if sev not in ("critical", "high", "normal"):
        sev = "high"
    is_streak = rule == "error_streak"
    return {
        "compositeKey": f"goal_alert:{aid}",
        "kind": "goal_alert",
        "id": aid,
        "alertId": aid,
        "alertRule": rule,
        "matterCode": mcode,
        "revision": aid[:16],
        "agent": "goal",
        "workspaceId": f"matter:{mcode}",
        "workspaceLabel": mcode,
        "repoPath": "",
        "title": str(alert.get("title") or f"{mcode} ({rule})"),
        "detail": str(alert.get("detail") or ""),
        "attention": "loop_risk" if is_streak else "review_required",
        "execution": "failed" if is_streak else "unknown",
        "freshness": "recent",
        "signalSource": "goal_observer",
        "severity": sev,
        "streak": 0,
        "failures": 1 if is_streak else 0,
        "openIncidentCount": 1,
        "updatedAt": str(alert.get("triggeredAt") or ""),
        "commandRisk": None,
        "allowedActions": ["inspect_matter"],
    }


def _detached_reminder(anchor: Anchor) -> dict:
    """Only an explicit Restore may create a reminder without a verified original."""
    return {
        "compositeKey": "restored:" + anchor.key, "kind": "live_observation", "id": anchor.sid,
        "sessionId": anchor.sid, "revision": anchor.key, "agent": anchor.agent, "workspaceId": "unassigned",
        "workspaceLabel": "", "title": "", "detail": "", "attention": "review_required",
        "execution": "unknown", "freshness": "unavailable", "signalSource": anchor.source,
        "severity": "normal", "openIncidentCount": 1, "updatedAt": ts_to_iso(anchor.observed),
        "intervention": anchor.reminder(), "allowedActions": [],
    }


def build_attention_projection(
    store: SessionStore,
    *,
    allowed_repos: Sequence[pathlib.Path] = (),
    agent_lens_home: Optional[pathlib.Path] = None,
    session_limit: int = 60,
    include_ignored: bool = False,
    on_new_clearance: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Build strictly read-only unified Attention projection with independent source status."""
    _ = allowed_repos
    workspaces = scan_workspaces(store.home_dir, store.code_root, store.gemini_dir)
    source_errors: Dict[str, str] = {}
    items: List[Dict[str, Any]] = []

    # 0. Passive Goal Alerts projection (strictly read-only; zero files created when goals.db absent)
    goals_res = read_open_goal_alerts(agent_lens_home=agent_lens_home)
    if not goals_res["ok"] and goals_res.get("error"):
        source_errors["goals"] = str(goals_res["error"])
    for ga in goals_res.get("items") or ():
        items.append(_project_goal_alert(ga))

    # 1. Opt-in Live Inbox projection (strictly read-only; no-op when uninitialized)
    now = time.time()
    choices = RequestChoices(set(), set(), {})
    anchors: dict[str, Anchor] = {}
    ignored_count: Optional[int] = 0
    try:
        choices = request_choices(agent_lens_home)
        anchors = {k: a for k, a in load_anchors(agent_lens_home).items() if a.current(choices, now)}
    except (OSError, ValueError, RecursionError):
        ignored_count = None
    confirmed: list[dict] = []
    live_res = read_with_anchors(store.home_dir, agent_lens_home, anchors, now, closed_prompts=confirmed)
    if not live_res["ok"]:
        ignored_count = None
        anchors = {}
    for prompt in confirmed:
        anchors.pop(prompt_marker(prompt), None)
    ignored = set() if include_ignored else choices.ignored
    removed, recovered = choices.removed, choices.recovered
    detached = {k: a for k, a in anchors.items() if a.restored(choices)}
    new_clearance = False
    sessions_with_prompts: set[str] = set()
    if not live_res["ok"] and live_res.get("error"):
        source_errors["liveInbox"] = str(live_res["error"])
    live_by_canon: Dict[str, Tuple[Dict[str, Any], float]] = {}
    for sess in live_res.get("sessions") or ():
        # Correlate duplicate deliveries and late ends first. A removal
        # survives a missing or rewritten transcript, including on restore.
        if removed:
            excluded = {
                p["observationId"] for p in sess["openPrompts"]
                if occurrence_marker(sess["sessionKey"], event_prefix(p["observationId"]), p["occurredTs"]) in removed
            }
            if excluded:
                sess = without_prompts(sess, excluded, now)
                if not sess:
                    continue
        canon_k = str(sess["sessionKey"]).lower()
        # Pair each link with its own workspace and command evidence. A newer
        # request may still be inside the six-second settling interval.
        item = _project_live_item(sess, workspaces)
        requests = []
        hidden = set()
        closed: set[str] = set()
        for prompt in sess.get("openPrompts") or ():
            subject = item if prompt is sess["openPrompt"] else _project_live_item(
                {**sess, "openPrompt": prompt}, workspaces,
            )
            marker = prompt_marker(prompt)
            pinned = anchors.get(marker)
            if pinned and prompt.get("successor") and not pinned.successor:
                new_clearance = True
            if pinned and marker not in detached:
                # Even a truncated log that still contains the opener must
                # not raise the same badge again.
                closed.add(prompt["observationId"])
                continue
            signals: list[NativeSignal] = []
            request = intervention_for_item(store.home_dir, subject, prompt, now, closed=closed, recovered=recovered,
                                            signals=signals)
            signal = signals[0] if signals and signals[0].closed else None
            if pinned:
                if pinned.matches(request) or (signal and signal.key == pinned.key and signal.turn == pinned.turn):
                    detached.pop(marker, None)
                else:
                    # A rewrite can mint a different ID at the same ordinal.
                    # Hide that projection and keep only the original gray row.
                    closed.add(prompt["observationId"])
                    continue
            if signal and signal.at - prompt["occurredTs"] >= SETTLE_SECONDS and now - signal.at < RECENT_CLEAR_SECONDS:
                new_clearance = True
            if request and request["status"] == "unverified" and request["id"] in ignored:
                hidden.add(prompt["observationId"])
            elif request:
                requests.append((request, prompt))
        # A native tool result can precede (or replace) the observer's end
        # event. Don't surface its old opener as a new review after cleanup.
        if hidden or closed:
            if ignored_count is not None:
                ignored_count += len(hidden)
            sess = without_prompts(sess, hidden | closed, now)
            if not sess:
                continue
            item = _project_live_item(sess, workspaces)
        eff_ts = float(sess.get("effectiveTs") or 0.0)
        prev = live_by_canon.get(canon_k)
        if prev and eff_ts < prev[1]:
            continue
        if sess.get("openPrompts"):
            sessions_with_prompts.add(canon_k)
        if requests:
            requests.sort(key=lambda pair: pair[0]["status"] != "waiting")
            request, prompt = requests[0]
            if prompt is not sess["openPrompt"]:
                item = _project_live_item({**sess, "openPrompt": prompt}, workspaces)
            item["intervention"] = request
            if len(requests) > 1:
                item["otherInterventions"] = [r for r, _ in requests[1:]]
            if request["status"] == "unverified":
                item.update(attention="review_required", execution="unknown", severity="normal")
                if now >= request["expiresAt"]:
                    item["freshness"] = "stale"
        elif sess.get("openPrompt"):
            # Keep a settled but unlocatable opener visible without asserting
            # that a dialog is live or offering a link to a different turn.
            at = sess["openPrompt"].get("occurredTs")
            if not at or at > now or now - at >= SETTLE_SECONDS:
                item.update(attention="review_required", execution="unknown", severity="normal",
                            unverifiedPrompt=True)
        live_by_canon[canon_k] = (item, eff_ts)

    for anchor in detached.values():
        if anchor.key in ignored:
            if ignored_count is not None:
                ignored_count += 1
        else:
            items.append(_detached_reminder(anchor))
    if new_clearance and on_new_clearance:
        on_new_clearance()

    # 2. Read-only Activity JSONL projection (merge cleanly by canonical provider-qualified key)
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
                l_item["freshness"] == "stale" and (
                    act_item["attention"] != "none" or (
                        act_ts > live_ts and not l_item.get("intervention") and not l_item.get("unverifiedPrompt")
                    )
                )
            ):
                suppressed_live_keys.add(canon_k)
                if l_item.get("intervention"):
                    act_item["otherInterventions"] = [l_item["intervention"], *l_item.get("otherInterventions", [])]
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

    for item in items:
        if item.get("intervention") or str(item.get("sessionId") or "").lower() in sessions_with_prompts:
            continue
        request = intervention_for_item(store.home_dir, item, None, now)
        if request:
            item["intervention"] = request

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
        "ignored": ignored_count,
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
        "workspaces": [{"id": wid, "label": lbl} for wid, lbl in sorted(ws_options.items(), key=lambda x: x[1].lower())],
        "sourceStatus": {
            "activity": {"available": "activity" not in source_errors, "error": source_errors.get("activity", "")},
            "liveInbox": {
                "available": bool(live_res.get("available")),
                "error": source_errors.get("liveInbox", ""),
                **(live_res.get("status") or {}),
            },
            "goals": {
                "available": bool(goals_res.get("available")),
                "error": source_errors.get("goals", ""),
            },
        },
        "items": items,
    }


def ignored_requests_projection(
    store: SessionStore, *, agent_lens_home: Optional[pathlib.Path] = None,
    on_new_clearance: Optional[Callable[[], None]] = None,
) -> dict:
    """List only restorable occurrences. No history, commands or private prompt bodies."""
    try:
        keys = ignored_request_ids(agent_lens_home, strict=True)
    except (OSError, ValueError, RecursionError):
        return {"ok": False, "requests": []}
    if not keys:
        return {"ok": True, "requests": []}
    menu = menu_projection(build_attention_projection(
        store, agent_lens_home=agent_lens_home, include_ignored=True, on_new_clearance=on_new_clearance,
    ))
    return {
        "ok": menu["ok"],
        "requests": [r for r in menu["requests"] if r["id"] in keys and _restorable(r)],
    }


def _recent_clearances(
    store: SessionStore, agent_lens_home: Optional[pathlib.Path], choices: RequestChoices,
    *, target: Optional[Tuple[str, str, int, str]] = None,
    on_new_clearance: Optional[Callable[[], None]] = None,
) -> list[ClearedRequest]:
    """Recheck the pinned original before borrowing labels or offering a deep link."""
    now = time.time()
    workspaces = scan_workspaces(store.home_dir, store.code_root, store.gemini_dir) if not target else ()
    saved = load_anchors(agent_lens_home)
    anchors, originals, _, _ = scan_clearances(
        store.home_dir, agent_lens_home, choices, saved, now, target=target,
        workspace=lambda p: _workspace_from_cwd(str(p.get("cwd") or ""), workspaces)[1],
    )
    if on_new_clearance and any(saved.get(k) != a for k, a in anchors.items()):
        on_new_clearance()
        persisted = load_anchors(agent_lens_home)
        if any(persisted.get(k) != a for k, a in anchors.items() if saved.get(k) != a):
            # Never present uncommitted or superseded evidence as retained history.
            raise OSError("clearance_not_confirmed")
    rows = [a.clearance(originals.get(k)) for k, a in anchors.items() if not a.restored(choices)]
    if target:
        rows = [c for c in rows if (c.request["id"], c.request["sessionId"], c.request["turn"],
                                   c.request["clearing"]["id"]) == target]
    return sorted(rows, key=lambda c: (-c.request["clearing"]["at"], c.request["id"]))


def recent_clearances_projection(
    store: SessionStore, *, agent_lens_home: Optional[pathlib.Path] = None,
    target: Optional[Tuple[str, str, int, str]] = None,
    on_new_clearance: Optional[Callable[[], None]] = None,
) -> dict:
    try:
        rows = _recent_clearances(store, agent_lens_home, request_choices(agent_lens_home),
                                  target=target, on_new_clearance=on_new_clearance)
    except (OSError, ValueError, RecursionError):
        return {"ok": False, "requests": []}
    checked = time.time()
    return {"ok": True, "checkedAt": checked,
            "requests": [c.request for c in rows if c.request["clearing"]["expiresAt"] > checked]}


def _restorable(request: dict) -> bool:
    return request["status"] == "unverified" and request["kind"] in ("permission", "input")


def _valid_target(target: dict) -> bool:
    sid, turn = target.get("sessionId"), target.get("turn")
    return (valid_request_key(target.get("id")) and isinstance(sid, str) and 0 < len(sid) <= 300
            and type(turn) is int and turn >= 1)


def _change_selected_visibility(
    store: SessionStore, payload: dict, agent_lens_home: Optional[pathlib.Path],
) -> Tuple[int, dict]:
    targets, ignored = payload.get("targets"), payload.get("ignored")
    invalid = (400, {"ok": False, "error": "invalid_request_target"})
    if (set(payload) != {"targets", "ignored"} or not isinstance(ignored, bool)
            or not isinstance(targets, list) or not targets):
        return invalid
    selected = {}
    for target in targets:
        if (not isinstance(target, dict) or set(target) != {"id", "sessionId", "turn"}
                or not _valid_target(target) or target["id"] in selected):
            return invalid
        selected[target["id"]] = (target["sessionId"], target["turn"])

    def lookup() -> Optional[list[dict]]:
        # No maintenance callback here: the preference writer lock is already held.
        projection = build_attention_projection(store, agent_lens_home=agent_lens_home, include_ignored=True)
        menu = menu_projection(projection)
        if not menu["ok"] or projection["counts"]["ignored"] is None:
            return None
        # A session and even a turn can have multiple independent openers.
        rows = {r["id"]: r for r in menu["requests"] if r["id"] in selected and _restorable(r)}
        return [rows[key] for key, identity in selected.items()
                if key in rows and (rows[key]["sessionId"], rows[key]["turn"]) == identity]

    try:
        changed = change_selected_choices(agent_lens_home, ignored, lookup)
    except (OSError, ValueError, RecursionError):
        return 503, {"ok": False, "error": "ignore_save_failed"}
    if changed is None:
        return 503, {"ok": False, "error": "attention_unavailable"}
    if not changed:
        return 409, {"ok": False, "error": "request_changed"}
    return 200, {"ok": True, "ids": changed, "ignored": ignored, "skipped": len(selected) - len(changed)}


def change_request_visibility(
    store: SessionStore, payload: dict, *, agent_lens_home: Optional[pathlib.Path] = None,
) -> Tuple[int, dict]:
    """Recheck the exact occurrence. An ignore never records a provider response."""
    if "targets" in payload:
        return _change_selected_visibility(store, payload, agent_lens_home)
    key, sid, turn = payload.get("id"), payload.get("sessionId"), payload.get("turn")
    ignored = payload.get("ignored")
    # Older menu and web clients send a boolean. A permanent removal always
    # requires its own explicit action and cannot be mixed with that flag.
    remove = set(payload) == {"id", "sessionId", "turn", "action"} and payload.get("action") == "remove"
    recover = (set(payload) == {"id", "sessionId", "turn", "action", "clearing"}
               and payload.get("action") == "recover" and valid_request_key(payload["clearing"]))
    toggle = set(payload) == {"id", "sessionId", "turn", "ignored"} and isinstance(ignored, bool)
    if not (toggle or remove or recover) or not _valid_target(payload):
        return 400, {"ok": False, "error": "invalid_request_target"}
    if recover:
        def lookup(choices: RequestChoices) -> Optional[ClearedRequest]:
            rows = _recent_clearances(store, agent_lens_home, choices, target=(key, sid, turn, payload["clearing"]))
            return rows[0] if len(rows) == 1 else None

        try:
            if not recover_cleared_request(agent_lens_home, lookup):
                return 409, {"ok": False, "error": "request_changed"}
        except (OSError, ValueError, RecursionError):
            return 503, {"ok": False, "error": "recovery_unavailable"}
        return 200, {"ok": True, "id": key, "recovered": True}
    menu = menu_projection(build_attention_projection(
        store, agent_lens_home=agent_lens_home, include_ignored=True,
    ))
    if not menu["ok"]:
        return 503, {"ok": False, "error": "attention_unavailable"}
    request = next((r for r in menu["requests"] if r["id"] == key and r["sessionId"] == sid
                    and r["turn"] == turn and _restorable(r)), None)
    action = "remove" if remove else "ignore" if ignored else "restore"
    try:
        if not request or not change_request_choice(agent_lens_home, request, action):
            return 409, {"ok": False, "error": "request_changed"}
    except (OSError, ValueError, RecursionError):
        return 503, {"ok": False, "error": "ignore_save_failed"}
    if remove:
        return 200, {"ok": True, "id": key, "removed": True}
    return 200, {"ok": True, "id": key, "ignored": ignored}
