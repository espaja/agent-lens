"""HTTP API projection and mutation handlers for the Matter & Trace Ledger UI (/matters)."""

from __future__ import annotations

import os
import time
from contextlib import closing
import urllib.parse
from http import HTTPStatus
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .discovery import (
    discover_local_candidates,
    dump_repos_json,
    dump_sources_json,
    enrich_matter_sources,
    extract_session_refs_from_matter,
    hydrate_linked_sessions,
    parse_repos_json,
    parse_sources_json,
)
from .policy import (
    PolicyConfigError,
    PolicyOverlay,
    RefVerificationError,
    load_policy_overlay,
    resolve_git_dirs,
    resolve_scope_hint,
    resolve_xdg_paths,
    verify_raw_ref,
    verify_session_ref,
)
from .store import (
    LedgerError,
    MAX_ACTIVE_PINNED_MATTERS,
    MatterLinkRecord,
    MatterProfile,
    SqliteLedgerStore,
    TraceRecord,
    VALID_LINK_RELATIONS,
    VALID_OUTCOMES,
    VALID_STATUS_GATES,
    VALID_TRACE_KINDS,
    generate_ulid,
    is_review_due,
    is_wake_condition_due,
    validate_human_copy,
)

_STALE_PIN_DAYS = 5.0
_HANDOFF_DECAY_SECONDS = 72 * 3600


def _effective_env(home_dir: Optional[os.PathLike[str] | str]) -> Dict[str, str]:
    env = dict(os.environ)
    if home_dir is not None:
        h_str = os.fspath(home_dir).strip()
        if h_str:
            env["HOME"] = h_str
    return env


def _open_store_and_policy(
    home_dir: Optional[os.PathLike[str] | str] = None,
    *,
    keep_open: bool = False,
) -> Tuple[SqliteLedgerStore, PolicyOverlay, str]:
    env = _effective_env(home_dir)
    policy = load_policy_overlay(environ=env)
    xdg = resolve_xdg_paths(env, db_path_override=policy.custom_db_path)
    store = SqliteLedgerStore(xdg.db_path, auto_init=False, keep_open=keep_open)
    return store, policy, xdg.db_path


def _reviewed(item: Dict[str, Any], copies: dict, slots: dict) -> Dict[str, Any]:
    """Only apply a translation while the underlying value is unchanged."""
    from .human_copy import check_human_copy_violations
    localized = {}
    for field, slot in slots.items():
        value = item.get(field)
        if not value:
            continue
        pair = copies.get((slot, value))
        if pair:
            item[field] = pair[1]
            localized[field] = {"en": pair[0], "zh-CN": pair[1]}
        elif check_human_copy_violations(value, slot=slot):
            item[field] = None
            if field in ("displayTitle", "summary"):
                item[field] = "View original note"
                localized[field] = {"en": "View original note", "zh-CN": "查看原始记录"}
    item["copy"] = localized
    return item


def _trace_to_camel(tr: TraceRecord, copies: Optional[dict] = None) -> Dict[str, Any]:
    item = {
        "id": tr.id,
        "idempotencyKey": tr.idempotency_key,
        "matterId": tr.matter_id,
        "actorSource": tr.actor_source,
        "kind": tr.kind,
        "summary": tr.summary,
        "rawRef": tr.raw_ref,
        "scopeHint": tr.scope_hint,
        "visibility": tr.visibility,
        "createdAt": tr.created_at,
        "occurredAt": tr.occurred_at if tr.occurred_at is not None else tr.created_at,
    }

    result = _reviewed(item, copies or {}, {"summary": "trace"})
    if tr.actor_source in ("git", "hook", "import"):
        result["summary"] = "Source note"
        result["copy"] = {"summary": {"en": "Source note", "zh-CN": "来源记录"}}
    if result["summary"] != tr.summary:
        result["originalSummary"] = tr.summary
    return result


def _bilingual_field(item: Dict[str, Any], field: str, fallback: str = "") -> Dict[str, str]:
    pair = (item.get("copy") or {}).get(field)
    if isinstance(pair, dict) and pair.get("en") and pair.get("zh-CN"):
        return {"en": str(pair["en"]), "zh-CN": str(pair["zh-CN"])}
    val = str(item.get(field) or fallback or "").strip()
    return {"en": val, "zh-CN": val}


def _compile_adaptive_block(
    item: Dict[str, Any],
    camel_traces: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Choose controls from the recorded state and available evidence."""
    gate = item.get("statusGate")
    sources = item.get("sources") or []
    title_pair = _bilingual_field(item, "displayTitle")
    action_pair = _bilingual_field(item, "nextAction")
    brief_pair = _bilingual_field(item, "currentBrief")
    done_pair = _bilingual_field(item, "doneWhen")
    zh_title = title_pair["zh-CN"]
    en_title = title_pair["en"].lower()

    meaningful_traces = [
        tr for tr in camel_traces
        if tr.get("actorSource") not in ("git", "hook", "import")
        and not str(tr.get("idempotencyKey") or "").startswith("claim-session:")
        and tr.get("summary") not in ("Linked conversation", "已关联对话", "Source note", "来源记录")
    ]
    dead_ends = [tr for tr in meaningful_traces if tr.get("kind") == "dead_end"]

    is_choice_title = (
        zh_title.startswith(("决定", "选择", "评估", "去留"))
        or en_title.startswith(("decide ", "choose ", "evaluate ", "whether "))
    )
    if gate == "proposed" or (gate == "active" and is_choice_title and not item.get("needsMeReason")):
        commit_action = "promote" if gate == "proposed" else "keep_active"
        return {
            "kind": "decision",
            "options": [
                {
                    "id": "commit",
                    "action": commit_action,
                    "title": {
                        "en": "Keep & advance" if gate == "proposed" else "Commit to this path",
                        "zh-CN": "确认跟进" if gate == "proposed" else "确认继续推进",
                    },
                    "detail": action_pair if action_pair["zh-CN"] else brief_pair,
                },
                {
                    "id": "archive",
                    "action": "drop",
                    "title": {
                        "en": "Archive for now",
                        "zh-CN": "暂不跟进并归档",
                    },
                    "detail": {
                        "en": "Move this matter to the archive.",
                        "zh-CN": "将这件事移到归档。",
                    },
                },
            ],
        }

    # Only concrete sources can be checked. A progress note is not a completed task.
    if gate == "active" and not item.get("wakeCondition") and len(sources) >= 2:
        checks: List[Dict[str, Any]] = []
        if action_pair["zh-CN"]:
            checks.append({
                "id": f"{item['code']}:next",
                "label": action_pair,
                "sub": done_pair if done_pair["zh-CN"] else brief_pair,
                "status": "pending",
                "rawRef": item.get("resumePoint"),
                "path": None,
            })
        for idx, src in enumerate(sources[:4]):
            disp = src.get("displayLabel") or {"en": str(src.get("label") or ""), "zh-CN": str(src.get("label") or "")}
            st_raw = str(src.get("liveStatus") or "present")
            checks.append({
                "id": f"{item['code']}:src:{idx}",
                "label": {"en": str(disp.get("en") or src.get("label") or ""), "zh-CN": str(disp.get("zh-CN") or src.get("label") or "")},
                "sub": {"en": str(src.get("updatedDate") or src.get("note") or ""), "zh-CN": str(src.get("updatedDate") or src.get("note") or "")},
                "status": st_raw,
                "rawRef": None,
                "path": src.get("path") if src.get("previewable") else None,
            })
        return {"kind": "checklist", "items": checks[:5]}

    if gate == "active" and (
        item.get("needsMeReason") is not None
        or item.get("isStaleHandoff")
        or item.get("wakeCondition")
        or len(meaningful_traces) <= 2
    ):
        why_pair = (
            _bilingual_field(item, "latestBlockerSummary")
            if item.get("latestBlockerSummary")
            else (_bilingual_field(item, "wakeCondition") if item.get("wakeCondition") else brief_pair)
        )
        return {
            "kind": "handoff",
            "headline": action_pair if action_pair["zh-CN"] else title_pair,
            "context": why_pair,
            "isStale": bool(item.get("isStaleHandoff")),
            "isWaiting": bool(item.get("wakeCondition") and not item.get("isWakeDue")),
            "rawRef": item.get("resumePoint"),
        }

    points: List[Dict[str, Any]] = []
    for tr in reversed(meaningful_traces):
        if tr.get("kind") == "dead_end":
            continue
        points.append({
            "id": tr["id"],
            "text": _bilingual_field(tr, "summary"),
            "kind": tr.get("kind"),
            "rawRef": tr.get("rawRef"),
        })
        if len(points) >= 4:
            break
    ruled = [
        {
            "id": tr["id"],
            "text": _bilingual_field(tr, "summary"),
            "rawRef": tr.get("rawRef"),
        }
        for tr in reversed(dead_ends[-3:])
    ]
    return {
        "kind": "takeaways",
        "nextStep": action_pair if (gate != "resolved" and action_pair["zh-CN"]) else None,
        "points": points,
        "ruledOut": ruled,
    }


def _build_links_index(
    all_links: Sequence[MatterLinkRecord],
    stubs_by_id: Mapping[str, Mapping[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    by_matter: Dict[str, List[Dict[str, Any]]] = {}
    for link in all_links:
        src = stubs_by_id.get(link.from_matter_id)
        dst = stubs_by_id.get(link.to_matter_id)
        if not src or not dst:
            continue
        if link.relation == "related":
            by_matter.setdefault(link.from_matter_id, []).append(
                {
                    "relation": "related",
                    "direction": "symmetric",
                    "targetId": dst["id"],
                    "targetCode": dst["code"],
                    "targetTitle": dst["displayTitle"],
                    "targetBrief": dst.get("currentBrief"),
                    "targetStatusGate": dst["statusGate"],
                    "targetOutcome": dst.get("outcome"),
                    "targetCategory": dst.get("category"),
                    "createdAt": link.created_at,
                }
            )
            by_matter.setdefault(link.to_matter_id, []).append(
                {
                    "relation": "related",
                    "direction": "symmetric",
                    "targetId": src["id"],
                    "targetCode": src["code"],
                    "targetTitle": src["displayTitle"],
                    "targetBrief": src.get("currentBrief"),
                    "targetStatusGate": src["statusGate"],
                    "targetOutcome": src.get("outcome"),
                    "targetCategory": src.get("category"),
                    "createdAt": link.created_at,
                }
            )
        else:
            by_matter.setdefault(link.from_matter_id, []).append(
                {
                    "relation": link.relation,
                    "direction": "outgoing",
                    "targetId": dst["id"],
                    "targetCode": dst["code"],
                    "targetTitle": dst["displayTitle"],
                    "targetBrief": dst.get("currentBrief"),
                    "targetStatusGate": dst["statusGate"],
                    "targetOutcome": dst.get("outcome"),
                    "targetCategory": dst.get("category"),
                    "createdAt": link.created_at,
                }
            )
            by_matter.setdefault(link.to_matter_id, []).append(
                {
                    "relation": link.relation,
                    "direction": "incoming",
                    "targetId": src["id"],
                    "targetCode": src["code"],
                    "targetTitle": src["displayTitle"],
                    "targetBrief": src.get("currentBrief"),
                    "targetStatusGate": src["statusGate"],
                    "targetOutcome": src.get("outcome"),
                    "targetCategory": src.get("category"),
                    "createdAt": link.created_at,
                }
            )
    return by_matter


def _profile_to_camel(
    prof: MatterProfile,
    *,
    now_ts: int,
    recent_dead_ends: Optional[List[Dict[str, Any]]] = None,
    latest_blocker_summary: Optional[str] = None,
    latest_blocker_ts: Optional[int] = None,
    camel_traces: Optional[Sequence[Dict[str, Any]]] = None,
    sources: Optional[List[Dict[str, Any]]] = None,
    linked_sessions: Optional[List[Dict[str, Any]]] = None,
    linked_session_count: int = 0,
    links: Optional[List[Dict[str, Any]]] = None,
    copies: Optional[dict] = None,
) -> Dict[str, Any]:
    scope_name = os.path.basename(prof.scope_hint.rstrip(os.sep)) if prof.scope_hint else None
    repos = parse_repos_json(prof.repos_json, scope_hint=prof.scope_hint)
    repo_labels = [os.path.basename(r.rstrip(os.sep)) or r for r in repos]
    wake_due = is_wake_condition_due(prof.wake_condition, now_ts)
    review_due = is_review_due(prof.review_due_date, now_ts)
    open_blocker = bool(prof.has_open_blocker)
    stale_handoff = bool(
        prof.status_gate == "active"
        and open_blocker
        and not prof.wake_condition
        and latest_blocker_ts is not None
        and (now_ts - latest_blocker_ts) > _HANDOFF_DECAY_SECONDS
    )
    needs_me_reason: Optional[str] = None
    if prof.status_gate == "active":
        if wake_due:
            needs_me_reason = "wake_due"
        elif open_blocker and not prof.wake_condition and not stale_handoff:
            needs_me_reason = "blocker"

    item: Dict[str, Any] = {
        "id": prof.id,
        "code": prof.code,
        "displayTitle": prof.seed_text,
        "seedText": prof.seed_text,
        "currentBrief": prof.current_brief,
        "nextAction": prof.next_action,
        "doneWhen": prof.done_when,
        "resumePoint": prof.resume_point,
        "briefLocked": bool(prof.brief_locked),
        "foldedTraceId": prof.folded_trace_id,
        "statusGate": prof.status_gate,
        "outcome": prof.outcome,
        "isPinned": bool(prof.is_pinned),
        "isGrounded": bool(prof.is_grounded),
        "visibility": prof.visibility,
        "wakeCondition": prof.wake_condition,
        "scopeHint": prof.scope_hint,
        "scopeLabel": scope_name,
        "repos": repos,
        "repoLabels": repo_labels,
        "category": prof.category,
        "projectGroup": prof.project_group,
        "playbookId": prof.playbook_id,
        "reviewDueDate": prof.review_due_date,
        "reviewIntervalDays": prof.review_interval_days,
        "lastReviewedAt": prof.last_reviewed_at,
        "reviewCount": prof.review_count,
        "isReviewDue": review_due,
        "links": links if links is not None else [],
        "sources": sources if sources is not None else [],
        "linkedSessionCount": linked_session_count,
        "linkedSessionIds": [s["sessionId"] for s in linked_sessions or [] if s.get("kind") != "external"],
        "linkedSessions": linked_sessions if linked_sessions is not None else [],
        "baselineSessions": prof.baseline_sessions,
        "createdAt": prof.created_at,
        "updatedAt": prof.updated_at,
        "traceCount": prof.trace_count,
        "humanPushes": prof.human_pushes,
        "deadEndsHit": prof.dead_ends_hit,
        "totalSessions": prof.total_sessions,
        "ageDays": prof.age_days,
        "idleDays": prof.idle_days,
        "isStalePin": bool(prof.is_pinned and prof.status_gate == "active" and prof.idle_days > _STALE_PIN_DAYS),
        "isWakeDue": wake_due,
        "hasOpenBlocker": open_blocker,
        "isStaleHandoff": stale_handoff,
        "needsMeReason": needs_me_reason,
        "latestBlockerSummary": latest_blocker_summary,
        "recentDeadEnds": recent_dead_ends if recent_dead_ends is not None else [],
    }

    for source in item["sources"]:
        label = (copies or {}).get(("source", source.get("label")))
        if label:
            source["displayLabel"] = {"en": label[0], "zh-CN": label[1]}
    reviewed = _reviewed(item, copies or {}, {
        "displayTitle": "title", "currentBrief": "summary", "nextAction": "next_action",
        "doneWhen": "done_when", "wakeCondition": "wait", "latestBlockerSummary": "trace",
        "category": "label", "projectGroup": "label",
    })
    reviewed["adaptiveBlock"] = _compile_adaptive_block(reviewed, camel_traces or ())
    return reviewed


def list_matters_api_payload(
    *,
    home_dir: Optional[os.PathLike[str] | str] = None,
    include_resolved: bool = True,
) -> Dict[str, Any]:
    store, _policy, db_path = _open_store_and_policy(home_dir, keep_open=True)
    try:
        now_ts = int(time.time())
        if not os.path.isfile(db_path):
            return {
                "ok": True,
                "mockState": None,
                "dbInitialized": False,
                "categories": [],
                "summary": {
                    "needsMeCount": 0,
                    "reviewDueCount": 0,
                    "pinnedCount": 0,
                    "maxPinned": MAX_ACTIVE_PINNED_MATTERS,
                    "activeCount": 0,
                    "ungroundedCount": 0,
                    "waitingCount": 0,
                    "proposedCount": 0,
                    "resolvedCount": 0,
                    "unassignedTraceCount": 0,
                },
                "matters": [],
                "unassignedTraces": [],
            }

        with store.read_snapshot():
            profiles = store.query_profile(
                include_resolved=include_resolved,
                include_sunk_proposed=True,
                now_ts=now_ts,
            )
            matter_ids = [prof.id for prof in profiles]
            traces_by_matter = store.list_traces_by_matters(matter_ids)
            copies_by_matter = store.read_copies_by_matters(matter_ids)
            all_links = store.list_all_links()
            unassigned_raw = store.list_traces(unassigned_only=True, limit=None)

        stubs_by_id: Dict[str, Dict[str, Any]] = {
            prof.id: {
                "id": prof.id,
                "code": prof.code,
                "displayTitle": prof.seed_text,
                "currentBrief": prof.current_brief,
                "statusGate": prof.status_gate,
                "outcome": prof.outcome,
                "category": prof.category,
                "reviewDueDate": prof.review_due_date,
            }
            for prof in profiles
        }
        links_by_matter = _build_links_index(all_links, stubs_by_id)

        items: List[Dict[str, Any]] = []
        categories_seen: List[str] = []
        needs_me_cnt = 0
        review_due_cnt = 0
        pinned_cnt = 0
        active_cnt = 0
        ungrounded_cnt = 0
        waiting_cnt = 0
        proposed_cnt = 0
        resolved_cnt = 0

        for prof in profiles:
            if prof.category and prof.category not in categories_seen:
                categories_seen.append(prof.category)
            if prof.status_gate == "active":
                if prof.is_pinned:
                    pinned_cnt += 1
                if prof.wake_condition:
                    waiting_cnt += 1
                else:
                    active_cnt += 1
                if not prof.is_grounded:
                    ungrounded_cnt += 1
            elif prof.status_gate == "proposed":
                proposed_cnt += 1
            elif prof.status_gate == "resolved":
                resolved_cnt += 1

            m_traces = traces_by_matter.get(prof.id, [])
            copies = copies_by_matter.get(prof.id, {})
            camel_tr_list = [_trace_to_camel(tr, copies) for tr in m_traces]
            dead_ends: List[Dict[str, Any]] = []
            if prof.status_gate != "resolved" and prof.dead_ends_hit > 0:
                dead_ends = [tr for tr in camel_tr_list if tr["kind"] == "dead_end"][-2:]

            blocker_sum: Optional[str] = None
            blocker_ts: Optional[int] = None
            if prof.status_gate == "active" and prof.has_open_blocker:
                blk_traces = [tr for tr in m_traces if tr.kind == "blocker"]
                if blk_traces:
                    blocker_sum = blk_traces[-1].summary
                    blocker_ts = blk_traces[-1].occurred_at if blk_traces[-1].occurred_at is not None else blk_traces[-1].created_at

            parsed_sources = parse_sources_json(prof.sources_json)
            sess_refs = extract_session_refs_from_matter(m_traces, prof.resume_point)

            camel_item = _profile_to_camel(
                prof,
                now_ts=now_ts,
                recent_dead_ends=dead_ends,
                latest_blocker_summary=blocker_sum,
                latest_blocker_ts=blocker_ts,
                camel_traces=camel_tr_list,
                sources=parsed_sources,
                linked_session_count=len(sess_refs),
                links=links_by_matter.get(prof.id, []),
                copies=copies,
            )
            camel_item["linkedSessionIds"] = [
                sid for sid, _, _, ref in sess_refs
                if ref.lower().startswith(("session://", "conversation://"))
            ]
            if camel_item["needsMeReason"] is not None:
                needs_me_cnt += 1
            if camel_item["isReviewDue"]:
                review_due_cnt += 1
            items.append(camel_item)

        unassigned_items = [_trace_to_camel(t) for t in reversed(unassigned_raw)]

        return {
            "ok": True,
            "mockState": None,
            "dbInitialized": True,
            "categories": categories_seen,
            "summary": {
                "needsMeCount": needs_me_cnt,
                "reviewDueCount": review_due_cnt,
                "pinnedCount": pinned_cnt,
                "maxPinned": MAX_ACTIVE_PINNED_MATTERS,
                "activeCount": active_cnt,
                "ungroundedCount": ungrounded_cnt,
                "waitingCount": waiting_cnt,
                "proposedCount": proposed_cnt,
                "resolvedCount": resolved_cnt,
                "unassignedTraceCount": len(unassigned_raw),
            },
            "matters": items,
            "unassignedTraces": unassigned_items,
        }
    finally:
        store.close()


def get_matter_detail_api_payload(
    code_or_id: str,
    *,
    home_dir: Optional[os.PathLike[str] | str] = None,
) -> Tuple[int, Dict[str, Any]]:
    store, _policy, db_path = _open_store_and_policy(home_dir, keep_open=True)
    try:
        if not os.path.isfile(db_path):
            return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": "Ledger is empty."}
        with store.read_snapshot():
            profs = store.query_profile(code_or_id)
            if not profs:
                return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code_or_id}"}
            prof = profs[0]
            traces = store.list_traces(matter_id=prof.id, limit=None)
            copies = store.read_copy(prof.id)
            raw_links = store.list_links_for_matter(prof.id)
            peer_ids = [mid for link in raw_links for mid in (link.from_matter_id, link.to_matter_id)]
            stubs = store.get_matter_stubs_by_ids(peer_ids) if raw_links else {}
    except LedgerError as exc:
        st = HTTPStatus.NOT_FOUND if exc.code == "ERR_MATTER_NOT_FOUND" else HTTPStatus.BAD_REQUEST
        return int(st), {"ok": False, "error": exc.code, "message": exc.message}
    finally:
        # Filesystem and Git lookups must not hold a ledger read transaction.
        store.close()

    now_ts = int(time.time())
    folded_id = prof.folded_trace_id
    unfolded_count = sum(1 for t in traces if not folded_id or t.id > folded_id)
    camel_traces = [_trace_to_camel(t, copies) for t in traces]
    dead_ends = [t for t in camel_traces if t["kind"] == "dead_end"][-3:]
    blocker_traces = [t for t in traces if t.kind == "blocker"]
    blocker_sum = blocker_traces[-1].summary if (prof.has_open_blocker and blocker_traces) else None
    blocker_ts = (
        (blocker_traces[-1].occurred_at if blocker_traces[-1].occurred_at is not None else blocker_traces[-1].created_at)
        if (prof.has_open_blocker and blocker_traces)
        else None
    )

    enriched_sources = enrich_matter_sources(
        prof.sources_json,
        scope_hint=prof.scope_hint,
        repos_json=prof.repos_json,
    )
    linked_sessions = hydrate_linked_sessions(traces, prof.resume_point, home_dir=home_dir)
    detail_links = _build_links_index(raw_links, stubs).get(prof.id, [])

    return int(HTTPStatus.OK), {
        "ok": True,
        "matter": _profile_to_camel(
            prof,
            now_ts=now_ts,
            recent_dead_ends=dead_ends,
            latest_blocker_summary=blocker_sum,
            latest_blocker_ts=blocker_ts,
            camel_traces=camel_traces,
            sources=enriched_sources,
            linked_sessions=linked_sessions,
            linked_session_count=len(linked_sessions),
            links=detail_links,
            copies=copies,
        ),
        "traces": camel_traces,
        "unfoldedCount": unfolded_count,
    }


def list_matter_playbooks_api_payload(
    *,
    home_dir: Optional[os.PathLike[str] | str] = None,
    repo_path: Optional[os.PathLike[str] | str] = None,
) -> Dict[str, Any]:
    from .playbooks import list_playbooks_payload

    return list_playbooks_payload(home_dir=home_dir, repo_path=repo_path)


def discover_matters_api_payload(
    query: str,
    *,
    matter_code: Optional[str] = None,
    home_dir: Optional[os.PathLike[str] | str] = None,
) -> Dict[str, Any]:
    bound_repos: List[str] = []
    if matter_code and matter_code.strip():
        store, _policy, db_path = _open_store_and_policy(home_dir)
        if os.path.isfile(db_path):
            existing = store.get_matter(matter_code.strip())
            if existing is not None:
                bound_repos = parse_repos_json(existing.repos_json, scope_hint=existing.scope_hint)
    return discover_local_candidates(query, repos=bound_repos, home_dir=home_dir)


def _parse_optional_epoch(raw: Any) -> Optional[int]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        v = int(raw)
        return v // 1000 if v > 10_000_000_000 else v
    s = str(raw).strip()
    if s.isdigit():
        v = int(s)
        return v // 1000 if v > 10_000_000_000 else v
    return None


def _merge_sources_list(
    existing_json: Optional[str],
    incoming: Sequence[Mapping[str, Any]],
) -> Optional[str]:
    merged = parse_sources_json(existing_json)
    seen = {
        (str(x.get("kind") or ""), str(x.get("path") or ""), str(x.get("branch") or ""), str(x.get("label") or ""))
        for x in merged
    }
    for cand in incoming:
        if not isinstance(cand, Mapping):
            continue
        norm_list = parse_sources_json(dump_sources_json([cand]))
        for item in norm_list:
            sig = (
                str(item.get("kind") or ""),
                str(item.get("path") or ""),
                str(item.get("branch") or ""),
                str(item.get("label") or ""),
            )
            if sig not in seen:
                seen.add(sig)
                merged.append(item)
    return dump_sources_json(merged)


def handle_matters_post_api(
    path: str,
    payload: Mapping[str, Any],
    *,
    home_dir: Optional[os.PathLike[str] | str] = None,
    default_repo: Optional[os.PathLike[str] | str] = None,
) -> Tuple[int, Dict[str, Any]]:
    env = _effective_env(home_dir)
    eff_cwd = os.path.realpath(os.fspath(default_repo)) if default_repo is not None else os.getcwd()

    try:
        store, policy, _db_path = _open_store_and_policy(home_dir)

        for field in ("seedText", "nextAction", "brief", "doneWhen", "wakeCondition", "summary", "category", "projectGroup", "note", "text", "source", "title", "url", "rawRef", "resumePoint", "playbookId", "statusGate", "targetCode", "relation", "direction", "slug", "prompt"):
            if payload.get(field) is not None and not isinstance(payload[field], str):
                raise LedgerError("ERR_INVALID_FIELD", f"{field} must be text")
        for bfield in ("learning", "isPinned", "localOnly", "dryRun", "setResumePoint", "auto", "force", "clearBrief", "lockBrief"):
            if bfield in payload and not isinstance(payload[bfield], bool):
                raise LedgerError("invalid_boolean_field", f"Field '{bfield}' must be a JSON boolean (true or false).")
        if "scheduleReview" in payload and payload["scheduleReview"] is not None:
            sr_val = payload["scheduleReview"]
            if not isinstance(sr_val, bool) and (not isinstance(sr_val, int) or sr_val < 0):
                raise LedgerError(
                    "invalid_boolean_field",
                    "Field 'scheduleReview' must be a JSON boolean or non-negative integer.",
                )
        from pathlib import Path
        from ..session_archive import snapshot_backup
        if "rawRef" in payload or "resumePoint" in payload or path.endswith("/claim"):
            refs = [payload.get("rawRef"), payload.get("resumePoint")]
            if path.endswith("/claim") and isinstance(payload.get("sessions"), list):
                for session in payload["sessions"]:
                    if not isinstance(session, Mapping) or not isinstance(session.get("sessionId"), str):
                        raise LedgerError("ERR_INVALID_REF", "Choose a local conversation")
                    n = session.get("turnIndex")
                    refs.append("session://" + session["sessionId"] + (f"#turn={n}" if n is not None else ""))
            for ref in refs:
                if not isinstance(ref, str) or not ref.strip().lower().startswith(("session://", "conversation://")):
                    continue
                verify_session_ref(
                    ref.strip(), environ=env, allow_native=True,
                    require_turn=path == "/api/matters/seed" and payload.get("learning") is True,
                )
        if os.path.isfile(_db_path) and not (path.endswith("/import") and payload.get("dryRun") is True):
            snapshot_backup(Path(_db_path))
        if path == "/api/matters/init":
            res = store.init_schema()
            return int(HTTPStatus.OK), {**res, "snapshot": list_matters_api_payload(home_dir=home_dir)}

        if path == "/api/matters/playbooks":
            from .playbooks import delete_custom_playbook, list_playbooks_payload, save_custom_playbook

            pb_action = str(payload.get("action") or "save").strip().lower()
            if pb_action == "delete":
                slug = str(payload.get("slug") or payload.get("id") or "").strip()
                deleted = delete_custom_playbook(slug, home_dir=home_dir)
                return int(HTTPStatus.OK), {
                    "ok": True,
                    "deleted": deleted,
                    **list_playbooks_payload(home_dir=home_dir, repo_path=default_repo),
                }
            if pb_action == "save":
                slug = str(payload.get("slug") or payload.get("id") or "").strip()
                title = str(payload.get("title") or "").strip()
                summary = str(payload.get("summary") or "").strip()
                prompt = str(payload.get("prompt") or "").strip()
                saved = save_custom_playbook(slug, title=title, summary=summary, prompt=prompt, home_dir=home_dir)
                return int(HTTPStatus.OK), {
                    "ok": True,
                    "playbook": saved,
                    **list_playbooks_payload(home_dir=home_dir, repo_path=default_repo),
                }
            return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_INVALID_ACTION", "message": f"Unknown playbook action: {pb_action!r}"}

        if path == "/api/matters/seed":
            store.init_schema()
            seed_text = str(payload.get("seedText") or "").strip()
            if not seed_text:
                return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_EMPTY_SEED", "message": "Seed text is required."}
            raw_scope = str(payload.get("scopeHint") or "").strip()
            git_scope = (
                resolve_scope_hint(raw_scope or eff_cwd, fallback_to_cwd=False, environ=env)
                if raw_scope
                else None
            )
            eff_scope = raw_scope or git_scope
            _gd, common_dir = resolve_git_dirs(eff_scope or eff_cwd, environ=env) if (eff_scope or default_repo) else (None, None)
            next_action = str(payload.get("nextAction") or "").strip() or None
            done_when = str(payload.get("doneWhen") or "").strip() or None
            resume_pt = str(payload.get("resumePoint") or "").strip() or None
            category = str(payload.get("category") or "").strip() or None
            project_group = str(payload.get("projectGroup") or "").strip() or None
            playbook_id = str(payload.get("playbookId") or "").strip() or None
            raw_gate = str(payload.get("statusGate") or "").strip().lower() or None
            if raw_gate is not None and raw_gate not in ("active", "proposed"):
                raise LedgerError("ERR_INVALID_STATUS", "Initial statusGate must be 'active' or 'proposed'")
            raw_sources = payload.get("sources")
            sources_json = dump_sources_json(raw_sources) if isinstance(raw_sources, list) else None
            raw_repos = payload.get("repos")
            repos_json = (
                dump_repos_json([str(r) for r in raw_repos if str(r).strip()], scope_hint=eff_scope)
                if isinstance(raw_repos, list)
                else None
            )
            curated = True
            is_sens = (payload.get("localOnly") is True) or policy.is_sensitive(
                seed_text,
                next_action,
                done_when,
                resume_pt,
                category,
                project_group,
                sources_json,
                repos_json,
                eff_scope,
                paths=(eff_scope, resume_pt, *(raw_repos if isinstance(raw_repos, list) else ())),
                git_common_dir=common_dir,
            )
            # Keep the new topic, its source turn, project relation and review atomic.
            with closing(SqliteLedgerStore(_db_path, keep_open=True)) as writer, writer.transaction() as con:
                created = writer.seed_matter(
                    seed_text,
                    actor_source="human",
                    status_gate=raw_gate,
                    is_pinned=(payload.get("isPinned") is True),
                    is_grounded=True,
                    visibility="local_only" if is_sens else "normal",
                    scope_hint=eff_scope,
                    done_when=done_when,
                    resume_point=resume_pt,
                    category=category,
                    project_group=project_group,
                    sources_json=sources_json,
                    next_action=next_action,
                    repos_json=repos_json,
                    playbook_id=playbook_id,
                    curated=curated,
                )
                if resume_pt and resume_pt.startswith("session://"):
                    writer.append_trace("Linked conversation", kind="context", matter_id=created.id,
                                       raw_ref=resume_pt, visibility=created.visibility,
                                       idempotency_key=f"claim-session:{created.id}:{resume_pt}", curated=True)
                raw_links = payload.get("links")
                if isinstance(raw_links, list):
                    for entry in raw_links:
                        if not isinstance(entry, Mapping):
                            continue
                        t_code = str(entry.get("targetCode") or "").strip()
                        rel = str(entry.get("relation") or "").strip().lower()
                        if t_code and rel in VALID_LINK_RELATIONS:
                            writer.add_link(created.code, t_code, rel)
                sched_raw = payload.get("scheduleReview")
                if sched_raw is True or (isinstance(sched_raw, int) and not isinstance(sched_raw, bool) and sched_raw > 0):
                    days_val = 1 if sched_raw is True else int(sched_raw)
                    writer.update_review(created.code, action="schedule", next_days=days_val)
                if payload.get("learning") is True:
                    from .learning import enroll
                    enroll(con, created.id, created.created_at)
            _, detail = get_matter_detail_api_payload(created.code, home_dir=home_dir)
            return int(HTTPStatus.CREATED), {
                "ok": True,
                "matter": detail.get("matter"),
                "snapshot": list_matters_api_payload(home_dir=home_dir),
            }

        if path == "/api/matters/buffer":
            store.init_schema()
            kind = str(payload.get("kind") or "context").strip().lower()
            if kind not in VALID_TRACE_KINDS:
                return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_INVALID_KIND", "message": f"Invalid kind: {kind!r}"}
            summary = str(payload.get("summary") or "").strip()
            if not summary:
                return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_EMPTY_SUMMARY", "message": "Trace summary is required."}
            raw_ref_in = str(payload.get("rawRef") or "").strip() or None
            verified_ref = verify_raw_ref(raw_ref_in, cwd=eff_cwd, environ=env, allow_native=True)
            raw_scope = str(payload.get("scopeHint") or "").strip() or None
            occurred_at = _parse_optional_epoch(payload.get("occurredAt"))
            is_sens = (payload.get("localOnly") is True) or policy.is_sensitive(
                summary,
                verified_ref,
                raw_scope,
                paths=(raw_scope, verified_ref),
            )
            res_buf = store.append_trace(
                summary,
                kind=kind,
                actor_source="human",
                matter_id=None,
                raw_ref=verified_ref,
                scope_hint=raw_scope,
                visibility="local_only" if is_sens else "normal",
                occurred_at=occurred_at,
                route_source="web_session_turn",
            )
            return int(HTTPStatus.CREATED), {
                "ok": True,
                "trace": _trace_to_camel(res_buf.trace),
                "snapshot": list_matters_api_payload(home_dir=home_dir),
            }

        if path == "/api/matters/import":
            from .sync import import_legacy_text

            raw_content = str(payload.get("content") or payload.get("rawText") or "")
            src_name = str(payload.get("sourceName") or payload.get("sourceLabel") or "clipboard").strip() or "clipboard"
            dry_run = payload.get("dryRun") is True
            db_exists = os.path.isfile(_db_path)
            if not dry_run:
                store.init_schema()
                db_exists = True
            imp_res = import_legacy_text(
                store if db_exists else None,
                raw_content,
                source_name=src_name,
                policy=policy,
                dry_run=dry_run,
                read_existing=db_exists,
            )
            preview_obj = {
                "importedCount": imp_res["imported_count"],
                "pinnedCount": imp_res["pinned_count"],
                "waitingCount": imp_res["waiting_count"],
                "resolvedCount": imp_res["resolved_count"],
                "ungroundedActiveCount": imp_res["ungrounded_active_count"],
                "skippedCount": imp_res["skipped_count"],
                "localOnlyCount": imp_res["local_only_count"],
                "previewTitles": imp_res["preview_titles"],
            }
            if dry_run:
                return int(HTTPStatus.OK), {"ok": True, "dryRun": True, "importResult": preview_obj}
            return int(HTTPStatus.OK), {
                "ok": True,
                "dryRun": False,
                "importResult": preview_obj,
                "snapshot": list_matters_api_payload(home_dir=home_dir),
            }

        if path == "/api/matters/attach":
            trace_id = str(payload.get("traceId") or "").strip()
            target_code = str(payload.get("code") or "").strip()
            if not trace_id or not target_code:
                return int(HTTPStatus.BAD_REQUEST), {
                    "ok": False,
                    "error": "ERR_MISSING_ARGS",
                    "message": "Both traceId and target matter code are required.",
                }
            attached = store.attach_trace(trace_id, target_code)
            _, detail = get_matter_detail_api_payload(target_code, home_dir=home_dir)
            return int(HTTPStatus.OK), {
                "ok": True,
                "trace": _trace_to_camel(attached),
                "detail": detail,
                "snapshot": list_matters_api_payload(home_dir=home_dir),
            }

        if path.startswith("/api/matters/"):
            rest = path[len("/api/matters/") :].strip("/")
            parts = [p for p in rest.split("/") if p]
            if len(parts) == 2:
                code, action = parts[0], parts[1]

                if action == "practice":
                    from .learning import record_practice
                    created = record_practice(_db_path, code, payload)
                    return int(HTTPStatus.OK), {
                        "ok": True, "created": created, "snapshot": list_matters_api_payload(home_dir=home_dir),
                    }

                if action == "focus":
                    mode = str(payload.get("action") or "pin").strip().lower()
                    existing = store.get_matter(code)
                    if existing is None:
                        return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code}"}
                    if mode == "unpin":
                        store.update_gate(existing.code, is_pinned=False)
                    elif mode == "promote":
                        store.update_gate(
                            existing.code,
                            status_gate="active",
                            is_pinned=(payload.get("isPinned") is True),
                            wake_condition=None,
                        )
                    elif mode == "reopen":
                        store.update_gate(existing.code, status_gate="active", outcome=None, is_pinned=False, wake_condition=None)
                    else:
                        if existing.status_gate == "resolved":
                            return int(HTTPStatus.CONFLICT), {"ok": False, "error": "ERR_MATTER_RESOLVED", "message": "Cannot pin a resolved matter."}
                        store.update_gate(existing.code, status_gate="active", is_pinned=True, wake_condition=None)
                    _, detail = get_matter_detail_api_payload(existing.code, home_dir=home_dir)
                    return int(HTTPStatus.OK), {
                        "ok": True,
                        "detail": detail,
                        "snapshot": list_matters_api_payload(home_dir=home_dir),
                    }

                if action == "claim":
                    existing = store.get_matter(code)
                    if existing is None:
                        return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code}"}
                    raw_sources = payload.get("sources") if isinstance(payload.get("sources"), list) else []
                    raw_sessions = payload.get("sessions") if isinstance(payload.get("sessions"), list) else []

                    merged_sources_json = (
                        _merge_sources_list(existing.sources_json, raw_sources)
                        if raw_sources
                        else existing.sources_json
                    )
                    existing_repos = parse_repos_json(existing.repos_json, scope_hint=existing.scope_hint)
                    for src_item in raw_sources:
                        if isinstance(src_item, Mapping) and src_item.get("kind") in ("branch", "repo"):
                            rp_cand = str(src_item.get("path") or "").strip().rstrip("/")
                            if rp_cand and os.path.isdir(rp_cand) and rp_cand not in existing_repos:
                                existing_repos.append(rp_cand)
                    merged_repos_json = dump_repos_json(existing_repos, scope_hint=existing.scope_hint)

                    claimed_sessions = 0
                    for sess_item in raw_sessions:
                        if not isinstance(sess_item, Mapping):
                            continue
                        sid = str(sess_item.get("sessionId") or "").strip()
                        if not sid:
                            continue
                        turn_n = sess_item.get("turnIndex")
                        ref_uri = f"session://{sid}" + (f"#turn={int(turn_n)}" if isinstance(turn_n, int) and turn_n > 0 else "")
                        verified_ref = verify_raw_ref(ref_uri, cwd=eff_cwd, environ=env, allow_native=True)
                        sum_txt = "Linked conversation"
                        is_sens = policy.is_sensitive(sum_txt, verified_ref, existing.scope_hint, paths=(existing.scope_hint,))
                        appended = store.append_trace(
                            sum_txt,
                            kind="context",
                            actor_source="human",
                            matter_id=existing.id,
                            raw_ref=verified_ref,
                            scope_hint=existing.scope_hint,
                            visibility="local_only" if is_sens else "normal",
                            idempotency_key=f"claim-session:{existing.id}:{sid.lower()}",
                            route_source="web_claim",
                            curated=False,
                        )
                        if appended.created:
                            claimed_sessions += 1

                    if merged_sources_json != existing.sources_json or merged_repos_json != existing.repos_json:
                        is_src_sens = policy.is_sensitive(merged_sources_json or "", merged_repos_json or "")
                        store.fold_matter(
                            existing.code,
                            sources_json=merged_sources_json or "",
                            repos_json=merged_repos_json or "",
                            visibility="local_only" if is_src_sens else None,
                            curated=False,
                        )

                    _, detail = get_matter_detail_api_payload(existing.code, home_dir=home_dir)
                    return int(HTTPStatus.OK), {
                        "ok": True,
                        "claimedSessionCount": claimed_sessions,
                        "detail": detail,
                        "snapshot": list_matters_api_payload(home_dir=home_dir),
                    }

                if action == "external-chat":
                    existing = store.get_matter(code)
                    if existing is None:
                        return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code}"}
                    title = str(payload.get("title") or payload.get("summary") or "").strip()
                    if not title:
                        return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_EMPTY_SUMMARY", "message": "External chat summary is required."}
                    validate_human_copy(title, slot="trace", strict_length=True)
                    raw_url = str(payload.get("url") or "").strip()
                    try:
                        link = urllib.parse.urlsplit(raw_url)
                        valid = link.scheme in ("https", "http") and link.hostname and not link.username and not link.password and not any(ch.isspace() for ch in raw_url)
                    except ValueError:
                        valid = False
                    if raw_url and (not valid or "\\" in raw_url):
                        return int(HTTPStatus.BAD_REQUEST), {
                            "ok": False,
                            "error": "ERR_INVALID_URL",
                            "message": "External chat URL must start with https:// or http:// (or leave empty for group chat notes).",
                        }
                    source_lbl = validate_human_copy(str(payload.get("source") or ""), slot="label")
                    if not source_lbl:
                        low_u = raw_url.lower()
                        if "chatgpt.com" in low_u or "openai.com" in low_u:
                            source_lbl = "ChatGPT"
                        elif "gemini.google.com" in low_u:
                            source_lbl = "Gemini"
                        elif "claude.ai" in low_u:
                            source_lbl = "Claude Web"
                        elif "feishu.cn" in low_u or "larksuite.com" in low_u:
                            source_lbl = "飞书讨论"
                        else:
                            source_lbl = "外部对话"
                    source_lbl = source_lbl.replace(":", " ").strip() or "外部对话"
                    kind = str(payload.get("kind") or "context").strip().lower()
                    if kind not in VALID_TRACE_KINDS:
                        raise LedgerError("ERR_INVALID_KIND", "Unknown update type")
                    short_tok = generate_ulid()[-8:].lower()
                    ref_val = raw_url if raw_url else f"extchat://{urllib.parse.quote(source_lbl)}/{short_tok}"
                    occurred_at = _parse_optional_epoch(payload.get("occurredAt"))
                    is_sens = (payload.get("localOnly") is True) or policy.is_sensitive(
                        title,
                        ref_val,
                        source_lbl,
                        existing.scope_hint,
                        paths=(existing.scope_hint,),
                    )
                    store.append_trace(
                        title,
                        kind=kind,
                        actor_source="external_chat",
                        matter_id=existing.id,
                        raw_ref=ref_val,
                        scope_hint=existing.scope_hint,
                        visibility="local_only" if is_sens else "normal",
                        idempotency_key=f"extchat:{source_lbl}:{existing.id}:{raw_url or short_tok}:{title}",
                        occurred_at=occurred_at,
                        route_source="web_external_chat",
                        curated=True,
                    )
                    _, detail = get_matter_detail_api_payload(existing.code, home_dir=home_dir)
                    return int(HTTPStatus.CREATED), {
                        "ok": True,
                        "detail": detail,
                        "snapshot": list_matters_api_payload(home_dir=home_dir),
                    }

                if action == "trace":
                    existing = store.get_matter(code)
                    if existing is None:
                        return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code}"}
                    kind = str(payload.get("kind") or "progress").strip().lower()
                    if kind not in VALID_TRACE_KINDS:
                        return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_INVALID_KIND", "message": f"Invalid kind: {kind!r}"}
                    summary = str(payload.get("summary") or "").strip()
                    if not summary:
                        return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_EMPTY_SUMMARY", "message": "Trace summary is required."}
                    raw_ref_in = str(payload.get("rawRef") or "").strip() or None
                    ref_cwd = existing.scope_hint if (existing.scope_hint and os.path.isdir(existing.scope_hint)) else eff_cwd
                    verified_ref = verify_raw_ref(raw_ref_in, cwd=ref_cwd, environ=env, allow_native=True)
                    occurred_at = _parse_optional_epoch(payload.get("occurredAt"))
                    step = str(payload.get("nextAction") or "").strip()
                    if kind == "blocker" and not step:
                        raise LedgerError("ERR_HUMAN_COPY_DRIFT", "start with an action and name its object")
                    curated = True
                    is_sens = (payload.get("localOnly") is True) or policy.is_sensitive(
                        summary,
                        step,
                        verified_ref,
                        existing.scope_hint,
                        paths=(existing.scope_hint, verified_ref),
                    )
                    store.append_trace(
                        summary,
                        kind=kind,
                        actor_source="human",
                        matter_id=existing.id,
                        raw_ref=verified_ref,
                        scope_hint=existing.scope_hint,
                        visibility="local_only" if is_sens else "normal",
                        occurred_at=occurred_at,
                        route_source="web_ui",
                        next_action=step,
                        curated=curated,
                    )
                    if (payload.get("setResumePoint") is True) and verified_ref:
                        store.fold_matter(
                            existing.code,
                            resume_point=verified_ref,
                            lock_brief=True if existing.brief_locked else None,
                            visibility="local_only" if is_sens else None,
                            curated=False,
                        )
                    _, detail = get_matter_detail_api_payload(existing.code, home_dir=home_dir)
                    return int(HTTPStatus.CREATED), {
                        "ok": True,
                        "detail": detail,
                        "snapshot": list_matters_api_payload(home_dir=home_dir),
                    }

                if action == "wait":
                    existing = store.get_matter(code)
                    if existing is None:
                        return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code}"}
                    cond = str(payload.get("wakeCondition") or "").strip()
                    is_sens = policy.is_sensitive(cond) if cond else False
                    store.update_gate(
                        existing.code,
                        is_pinned=False if cond else None,
                        wake_condition=cond if cond else None,
                        visibility="local_only" if is_sens else None,
                    )
                    _, detail = get_matter_detail_api_payload(existing.code, home_dir=home_dir)
                    return int(HTTPStatus.OK), {
                        "ok": True,
                        "detail": detail,
                        "snapshot": list_matters_api_payload(home_dir=home_dir),
                    }

                if action == "resolve":
                    existing = store.get_matter(code)
                    if existing is None:
                        return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code}"}
                    outcome = str(payload.get("outcome") or "").strip().lower()
                    if outcome not in VALID_OUTCOMES:
                        return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_INVALID_OUTCOME", "message": f"Outcome must be one of {VALID_OUTCOMES}"}
                    note = str(payload.get("note") or "").strip()
                    if note:
                        is_sens = policy.is_sensitive(note, existing.scope_hint, paths=(existing.scope_hint,))
                        close_kind = "dead_end" if outcome == "falsified" else "progress"
                        store.append_trace(
                            note,
                            kind=close_kind,
                            actor_source="human",
                            matter_id=existing.id,
                            scope_hint=existing.scope_hint,
                            visibility="local_only" if is_sens else "normal",
                            route_source="web_resolve",
                            curated=True,
                        )
                    store.update_gate(
                        existing.code,
                        status_gate="resolved",
                        outcome=outcome,
                        is_pinned=False,
                        wake_condition=None,
                    )
                    store.clear_bindings_for_matter(existing.id)
                    _, detail = get_matter_detail_api_payload(existing.code, home_dir=home_dir)
                    return int(HTTPStatus.OK), {
                        "ok": True,
                        "detail": detail,
                        "snapshot": list_matters_api_payload(home_dir=home_dir),
                    }

                if action == "link":
                    existing = store.get_matter(code)
                    if existing is None:
                        return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code}"}
                    link_action = str(payload.get("action") or "add").strip().lower()
                    target_code = str(payload.get("targetCode") or "").strip()
                    relation = str(payload.get("relation") or "").strip().lower()
                    direction = str(payload.get("direction") or "outgoing").strip().lower()
                    if not target_code:
                        return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_MISSING_ARGS", "message": "targetCode is required."}
                    if relation not in VALID_LINK_RELATIONS:
                        return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_INVALID_LINK_RELATION", "message": f"Relation must be one of {VALID_LINK_RELATIONS}"}
                    from_code = target_code if (direction == "incoming" and relation != "related") else existing.code
                    to_code = existing.code if (direction == "incoming" and relation != "related") else target_code
                    if link_action == "remove":
                        store.remove_link(from_code, to_code, relation)
                    elif link_action == "add":
                        store.add_link(from_code, to_code, relation)
                    else:
                        return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_INVALID_ACTION", "message": f"Unknown link action: {link_action!r}"}
                    _, detail = get_matter_detail_api_payload(existing.code, home_dir=home_dir)
                    return int(HTTPStatus.OK), {
                        "ok": True,
                        "detail": detail,
                        "snapshot": list_matters_api_payload(home_dir=home_dir),
                    }

                if action == "review":
                    existing = store.get_matter(code)
                    if existing is None:
                        return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code}"}
                    rev_action = str(payload.get("action") or "pass").strip().lower()
                    raw_days = payload.get("nextDays")
                    next_days_val = int(raw_days) if isinstance(raw_days, int) and not isinstance(raw_days, bool) else None
                    store.update_review(existing.code, action=rev_action, next_days=next_days_val)
                    note_txt = str(payload.get("note") or "").strip()
                    if note_txt and rev_action in ("pass", "miss"):
                        is_sens = policy.is_sensitive(note_txt, existing.scope_hint, paths=(existing.scope_hint,))
                        store.append_trace(
                            note_txt,
                            kind="dead_end" if rev_action == "miss" else "progress",
                            actor_source="human",
                            matter_id=existing.id,
                            scope_hint=existing.scope_hint,
                            visibility="local_only" if is_sens else "normal",
                            route_source="web_review",
                            curated=True,
                        )
                    _, detail = get_matter_detail_api_payload(existing.code, home_dir=home_dir)
                    return int(HTTPStatus.OK), {
                        "ok": True,
                        "detail": detail,
                        "snapshot": list_matters_api_payload(home_dir=home_dir),
                    }

                if action == "fold":
                    existing = store.get_matter(code)
                    if existing is None:
                        return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code}"}
                    preview = store.fold_matter(existing.code)
                    is_auto = payload.get("auto") is True
                    force = payload.get("force") is True
                    has_brief_key = "brief" in payload
                    has_next_act_key = "nextAction" in payload
                    has_done_key = "doneWhen" in payload
                    has_resume_key = "resumePoint" in payload
                    has_cat_key = "category" in payload
                    has_grp_key = "projectGroup" in payload
                    has_src_key = "sources" in payload
                    has_repos_key = "repos" in payload
                    has_playbook_key = "playbookId" in payload
                    has_meta_update = (
                        has_next_act_key
                        or has_done_key
                        or has_resume_key
                        or has_cat_key
                        or has_grp_key
                        or has_src_key
                        or has_repos_key
                        or has_playbook_key
                    )

                    raw_brief = str(payload.get("brief") or "").strip() if has_brief_key else ""
                    if not raw_brief and is_auto and preview.delta_traces:
                        facts = [t for t in preview.delta_traces if t.actor_source not in ("git", "hook", "import") and t.kind in ("progress", "grounding", "blocker")]
                        raw_brief = max(facts, key=lambda t: (t.occurred_at or t.created_at, t.id)).summary if facts else (preview.matter.current_brief or preview.matter.seed_text)

                    allow_clear_brief = payload.get("clearBrief") is True
                    if not has_meta_update and not allow_clear_brief and not raw_brief:
                        return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_EMPTY_BRIEF", "message": "Brief summary text is required."}

                    next_act_arg: Any = str(payload.get("nextAction") or "").strip() if has_next_act_key else ...
                    done_arg: Any = str(payload.get("doneWhen") or "").strip() if has_done_key else ...
                    resume_arg: Any = str(payload.get("resumePoint") or "").strip() if has_resume_key else ...
                    cat_arg: Any = str(payload.get("category") or "").strip() if has_cat_key else ...
                    grp_arg: Any = str(payload.get("projectGroup") or "").strip() if has_grp_key else ...
                    src_arg: Any = (
                        (dump_sources_json(payload.get("sources")) or "")
                        if (has_src_key and isinstance(payload.get("sources"), list))
                        else ...
                    )
                    repos_arg: Any = (
                        (
                            dump_repos_json(
                                [str(r) for r in payload.get("repos", []) if str(r).strip()],
                                scope_hint=existing.scope_hint,
                            )
                            or ""
                        )
                        if (has_repos_key and isinstance(payload.get("repos"), list))
                        else ...
                    )
                    playbook_arg: Any = (
                        (str(payload.get("playbookId") or "").strip() or None)
                        if has_playbook_key
                        else ...
                    )

                    sens_texts = [raw_brief]
                    sens_paths: List[Optional[str]] = [existing.scope_hint]
                    for flag_b, val_s in (
                        (has_next_act_key, next_act_arg),
                        (has_done_key, done_arg),
                        (has_resume_key, resume_arg),
                        (has_cat_key, cat_arg),
                        (has_grp_key, grp_arg),
                        (has_src_key, src_arg),
                        (has_repos_key, repos_arg),
                    ):
                        if flag_b and isinstance(val_s, str):
                            sens_texts.append(val_s)
                    if has_resume_key and isinstance(resume_arg, str):
                        sens_paths.append(resume_arg)
                    is_sens = policy.is_sensitive(*sens_texts, paths=tuple(sens_paths))

                    lock_val: Optional[bool] = None
                    if "lockBrief" in payload:
                        lock_val = payload["lockBrief"] is True
                    elif not is_auto and (has_brief_key or has_next_act_key or has_done_key or has_resume_key):
                        lock_val = True

                    folded = store.fold_matter(
                        existing.code,
                        new_brief=raw_brief if raw_brief else None,
                        clear_brief=bool(has_brief_key and not raw_brief and (allow_clear_brief or has_meta_update)),
                        next_action=next_act_arg,
                        done_when=done_arg,
                        resume_point=resume_arg,
                        category=cat_arg,
                        project_group=grp_arg,
                        sources_json=src_arg,
                        repos_json=repos_arg,
                        playbook_id=playbook_arg,
                        lock_brief=lock_val,
                        is_auto=is_auto,
                        force=force,
                        curated=True,
                        visibility="local_only" if is_sens else None,
                    )
                    _, detail = get_matter_detail_api_payload(existing.code, home_dir=home_dir)
                    return int(HTTPStatus.OK), {
                        "ok": True,
                        "skippedLocked": folded.skipped_locked,
                        "detail": detail,
                        "snapshot": list_matters_api_payload(home_dir=home_dir),
                    }

                if action == "note":
                    from .human_copy import actionable

                    existing = store.get_matter(code)
                    if existing is None:
                        return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code}"}
                    raw_text = " ".join(str(payload.get("text") or payload.get("summary") or "").split()).strip()
                    if not raw_text:
                        return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "ERR_EMPTY_SUMMARY", "message": "Write a short update."}
                    low_t = raw_text.lower()
                    is_sens = (payload.get("localOnly") is True) or policy.is_sensitive(raw_text, existing.scope_hint, paths=(existing.scope_hint,))
                    vis = "local_only" if is_sens else "normal"

                    done_exact = {"已完成", "已办完", "办完了", "发完了", "搞定了", "解决了", "处理完了", "done", "completed", "resolved", "fixed", "shipped"}
                    drop_prefixes = ("不做了", "归档", "已归档", "放弃", "不用跟了", "暂不跟进", "archive", "drop this", "skip this")
                    wait_prefixes = ("等待：", "等待:", "等待 ", "等", "待对方", "waiting for ", "wait for ", "wait until ", "wait: ")
                    dead_prefixes = ("排除了", "已排除", "试过不行", "行不通", "方案不行", "放弃方案", "ruled out", "doesn't work", "didn't work")
                    block_prefixes = ("卡在", "遇到问题", "受阻：", "受阻:", "缺少权限", "blocked by ", "blocked: ", "problem: ")
                    next_prefixes = ("下一步：", "下一步:", "接下来：", "接下来:", "next: ", "next step: ")

                    inferred_action = "progress"
                    if low_t in done_exact or raw_text.startswith(("已完成：", "已完成:", "已办完：", "已办完:", "发完了，", "搞定了，")):
                        note_body = raw_text.split("：", 1)[-1].split(":", 1)[-1].strip() if ("：" in raw_text or ":" in raw_text) else raw_text
                        if low_t not in done_exact and note_body:
                            store.append_trace(note_body, kind="progress", actor_source="human", matter_id=existing.id, scope_hint=existing.scope_hint, visibility=vis, route_source="web_note", curated=True)
                        store.update_gate(existing.code, status_gate="resolved", outcome="achieved", is_pinned=False, wake_condition=None)
                        store.clear_bindings_for_matter(existing.id)
                        inferred_action = "resolved"
                    elif low_t in {"归档", "不做了", "放弃", "archive", "drop"} or low_t.startswith(drop_prefixes):
                        store.update_gate(existing.code, status_gate="resolved", outcome="dropped", is_pinned=False, wake_condition=None)
                        store.clear_bindings_for_matter(existing.id)
                        inferred_action = "archived"
                    elif any(low_t.startswith(p) for p in wait_prefixes) and not actionable(raw_text):
                        cond_txt = raw_text
                        for pref in ("等待：", "等待:", "wait: "):
                            if low_t.startswith(pref):
                                cond_txt = raw_text[len(pref):].strip()
                                break
                        store.update_gate(existing.code, is_pinned=False, wake_condition=cond_txt, visibility="local_only" if is_sens else None)
                        inferred_action = "waiting"
                    elif any(low_t.startswith(p) for p in next_prefixes):
                        step_txt = raw_text.split("：", 1)[-1].split(":", 1)[-1].strip()
                        store.fold_matter(existing.code, next_action=step_txt, visibility="local_only" if is_sens else None, curated=True)
                        store.append_trace(step_txt, kind="intent", actor_source="human", matter_id=existing.id, scope_hint=existing.scope_hint, visibility=vis, route_source="web_note", curated=True)
                        inferred_action = "next_step"
                    elif any(low_t.startswith(p) for p in dead_prefixes):
                        store.append_trace(raw_text, kind="dead_end", actor_source="human", matter_id=existing.id, scope_hint=existing.scope_hint, visibility=vis, route_source="web_note", curated=True)
                        inferred_action = "dead_end"
                    elif any(low_t.startswith(p) for p in block_prefixes):
                        fallback_step = existing.next_action or "查看阻碍原因并确定下一步"
                        store.append_trace(raw_text, kind="blocker", actor_source="human", matter_id=existing.id, scope_hint=existing.scope_hint, visibility=vis, route_source="web_note", next_action=fallback_step, curated=True)
                        inferred_action = "blocker"
                    else:
                        t_kind = "grounding" if not existing.is_grounded else "progress"
                        next_override = raw_text if (not existing.next_action and actionable(raw_text)) else None
                        store.append_trace(raw_text, kind=t_kind, actor_source="human", matter_id=existing.id, scope_hint=existing.scope_hint, visibility=vis, route_source="web_note", next_action=next_override, curated=True)
                        if existing.wake_condition:
                            store.update_gate(existing.code, wake_condition=None)
                        inferred_action = t_kind

                    _, detail = get_matter_detail_api_payload(existing.code, home_dir=home_dir)
                    return int(HTTPStatus.OK), {
                        "ok": True,
                        "inferredAction": inferred_action,
                        "detail": detail,
                        "snapshot": list_matters_api_payload(home_dir=home_dir),
                    }

        return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "unknown_api_endpoint"}
    except (LedgerError, PolicyConfigError, RefVerificationError) as exc:
        code_err = getattr(exc, "code", exc.__class__.__name__)
        msg_err = getattr(exc, "message", str(exc))
        status_code = HTTPStatus.CONFLICT if code_err in ("ERR_PIN_CAP", "ERR_IMMUTABLE_TRACE", "ERR_PRACTICE_CONFLICT") else HTTPStatus.BAD_REQUEST
        return int(status_code), {"ok": False, "error": code_err, "message": msg_err, "field": getattr(exc, "slot", None)}
