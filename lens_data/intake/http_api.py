"""Local HTTP API handlers for the Absorption Adjudicator (`/api/intake/*`).

Read-only toward all evaluated target repositories. Never exposes API keys.
"""

from __future__ import annotations

import logging
import pathlib
from http import HTTPStatus
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import unquote

from ..errors import LensApiError
from .adjudicator import adjudicate_intake, get_inference_capabilities
from .db import (
    EVALUATION_STATUSES,
    count_evaluations_by_status,
    find_deferred_wakeups,
    get_evaluation,
    get_registered_project,
    list_evaluations,
    list_registered_projects,
    open_absorption_db,
    open_absorption_db_ro,
    register_project,
    update_evaluation_status,
)
from .profile import discover_workspace_profiles, load_target_profile

_LOGGER = logging.getLogger(__name__)


def build_bookmarklet_href(host: str = "127.0.0.1:4318") -> str:
    """Return a zero-CSRF bookmarklet URL that hands off url/text/focus_hint via `#clip=`."""
    origin = f"http://{host.strip() or '127.0.0.1:4318'}"
    # On GitHub pages, only pass raw_text when the user explicitly selects text so repo URLs
    # default to the no-clone GitHub Tree + SPDX License + Source Sampler.
    script = (
        "(function(){"
        "var sel=(window.getSelection?String(window.getSelection()):'').trim();"
        "var isGh=/^(www\\.)?github\\.com$/i.test(location.hostname);"
        "var art=document.querySelector('article,main');"
        "var body=sel||(isGh?'':(art?art.innerText:(document.body?document.body.innerText:'')).trim());"
        "if(body.length>8000)body=body.slice(0,8000);"
        "var hint=window.prompt('Backread focus_hint (optional):','')||'';"
        "var data=JSON.stringify({url:location.href,raw_text:body,focus_hint:hint});"
        "var b64=btoa(unescape(encodeURIComponent(data))).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'');"
        f"window.open('{origin}/matters?view=intake#clip='+b64,'_blank','noopener');"
        "})();"
    )
    return "javascript:" + script


def _compute_live_changed_pain_ids(
    row: Mapping[str, Any],
    live_pains: Sequence[Any],
) -> List[str]:
    """Compute changed/new pain IDs in memory without mutating SQLite during read-only GETs."""
    prev_pains = row.get("last_pain_snapshot") or []
    prev_map = {
        str(p.get("id") or ""): str(p.get("summary") or "")
        for p in prev_pains
        if isinstance(p, Mapping) and p.get("id")
    }
    prev_changed = [
        str(pid)
        for pid in (row.get("changed_pain_ids") or [])
        if isinstance(pid, str) and pid
    ]
    current_ids = {p.id for p in live_pains}
    live_changed = [
        p.id for p in live_pains if p.id not in prev_map or prev_map[p.id] != p.summary
    ]
    merged = list(dict.fromkeys([*prev_changed, *live_changed]))
    return [pid for pid in merged if pid in current_ids]


def _enrich_registered_projects_ro(
    conn: Any,
    registered: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Strictly read-only live profile inspection and deferred wakeup computation for GET routes."""
    enriched: List[Dict[str, Any]] = []
    all_wakeups: List[Dict[str, Any]] = []
    for row in registered:
        pid = str(row["project_id"])
        repo_path = str(row["repo_root_path"])
        item: Dict[str, Any] = {
            "project_id": pid,
            "repo_root_path": repo_path,
            "last_profile_hash": str(row.get("last_profile_hash") or ""),
            "changed_pain_ids": list(row.get("changed_pain_ids") or []),
            "updated_at": str(row.get("updated_at") or ""),
            "profile": None,
            "profile_error": None,
            "profile_changed": False,
            "wakeups": [],
        }
        try:
            live = load_target_profile(repo_path)
            if live.project_id != pid:
                item["profile_error"] = (
                    f"Repository profile project_id changed to {live.project_id!r} (expected {pid!r}). "
                    "Re-register explicitly."
                )
            else:
                prev_hash = str(row.get("last_profile_hash") or "")
                item["profile_changed"] = bool(prev_hash and prev_hash != live.profile_hash)
                item["profile"] = live.to_dict()
                changed_ids = _compute_live_changed_pain_ids(row, live.pain_ledger)
                item["changed_pain_ids"] = changed_ids
                if conn is not None:
                    wakeups = find_deferred_wakeups(
                        conn,
                        project_id=pid,
                        pains=live.pain_ledger,
                        changed_pain_ids=changed_ids,
                    )
                    item["wakeups"] = wakeups
                    all_wakeups.extend(wakeups)
        except LensApiError as exc:
            item["profile_error"] = exc.message
        enriched.append(item)
    return enriched, all_wakeups


def handle_intake_get(
    path: str,
    query: Mapping[str, List[str]],
    *,
    home_dir: pathlib.Path,
    code_root: pathlib.Path,
    gemini_dir: pathlib.Path,
    repo_path: Optional[pathlib.Path] = None,
    agent_lens_home: Optional[pathlib.Path] = None,
    host: str = "127.0.0.1:4318",
) -> Tuple[int, Dict[str, Any]]:
    def _q1(name: str, default: str = "") -> str:
        vals = query.get(name)
        return str(vals[0]) if vals else default

    extra_paths = [repo_path] if repo_path is not None else None

    if path == "/api/intake/config":
        return int(HTTPStatus.OK), {
            "ok": True,
            "capabilities": get_inference_capabilities(),
            "bookmarkletHref": build_bookmarklet_href(host),
        }

    if path == "/api/intake/projects":
        discovered = discover_workspace_profiles(home_dir, code_root, gemini_dir, extra_paths=extra_paths)
        ro_conn = open_absorption_db_ro(agent_lens_home)
        if ro_conn is None:
            return int(HTTPStatus.OK), {
                "ok": True,
                "projects": [],
                "discovered": discovered,
                "wakeups": [],
                "capabilities": get_inference_capabilities(),
                "bookmarkletHref": build_bookmarklet_href(host),
            }
        try:
            registered = list_registered_projects(ro_conn)
            enriched, wakeups = _enrich_registered_projects_ro(ro_conn, registered)
        finally:
            ro_conn.close()
        return int(HTTPStatus.OK), {
            "ok": True,
            "projects": enriched,
            "discovered": discovered,
            "wakeups": wakeups,
            "capabilities": get_inference_capabilities(),
            "bookmarkletHref": build_bookmarklet_href(host),
        }

    if path == "/api/intake/evaluations":
        project_id = _q1("projectId") or _q1("project_id") or None
        status = _q1("status") or None
        q_str = _q1("q") or None
        try:
            limit = max(1, min(int(_q1("limit", "100") or "100"), 500))
        except ValueError:
            limit = 100
        ro_conn = open_absorption_db_ro(agent_lens_home)
        if ro_conn is None:
            return int(HTTPStatus.OK), {
                "ok": True,
                "evaluations": [],
                "counts": {st: 0 for st in EVALUATION_STATUSES},
                "wakeups": [],
            }
        try:
            items = list_evaluations(ro_conn, project_id=project_id, status=status, query=q_str, limit=limit)
            counts = count_evaluations_by_status(ro_conn, project_id=project_id)
            registered = list_registered_projects(ro_conn)
            if project_id:
                registered = [r for r in registered if r["project_id"] == project_id]
            _, wakeups = _enrich_registered_projects_ro(ro_conn, registered)
        finally:
            ro_conn.close()
        return int(HTTPStatus.OK), {
            "ok": True,
            "evaluations": items,
            "counts": counts,
            "wakeups": wakeups,
        }

    if path.startswith("/api/intake/evaluations/"):
        rest = path[len("/api/intake/evaluations/") :]
        if not rest or "/" in rest:
            return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "unknown_intake_endpoint"}
        ev_id = unquote(rest).strip()
        conn = open_absorption_db_ro(agent_lens_home)
        if conn is None:
            return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "evaluation_not_found"}
        try:
            ev = get_evaluation(conn, ev_id)
        finally:
            conn.close()
        if ev is None:
            return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "evaluation_not_found"}
        return int(HTTPStatus.OK), {"ok": True, "evaluation": ev}

    return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "unknown_intake_endpoint"}


def handle_intake_post(
    path: str,
    payload: Mapping[str, Any],
    *,
    home_dir: pathlib.Path,
    code_root: pathlib.Path,
    gemini_dir: pathlib.Path,
    repo_path: Optional[pathlib.Path] = None,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Tuple[int, Dict[str, Any]]:
    extra_paths = [repo_path] if repo_path is not None else None

    if path == "/api/intake/projects/register":
        raw_repo = str(payload.get("repo_root_path") or payload.get("repoRootPath") or "").strip()
        if not raw_repo:
            return int(HTTPStatus.BAD_REQUEST), {
                "ok": False,
                "error": "missing_repo_path",
                "message": "Field 'repo_root_path' is required.",
            }
        try:
            profile = load_target_profile(raw_repo)
        except LensApiError as exc:
            return exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra}
        conn = open_absorption_db(agent_lens_home)
        try:
            row, changed_ids = register_project(conn, profile)
            wakeups = find_deferred_wakeups(
                conn,
                project_id=profile.project_id,
                pains=profile.pain_ledger,
                changed_pain_ids=changed_ids,
            )
        finally:
            conn.close()
        return int(HTTPStatus.OK), {
            "ok": True,
            "project": {
                **row,
                "profile": profile.to_dict(),
                "profile_error": None,
                "profile_changed": False,
                "wakeups": wakeups,
            },
            "wakeups": wakeups,
        }

    if path == "/api/intake/evaluate":
        url = payload.get("url")
        raw_text = payload.get("raw_text") if "raw_text" in payload else payload.get("rawText")
        target_project_id = payload.get("target_project_id") or payload.get("targetProjectId")
        repo_root = payload.get("repo_root_path") or payload.get("repoRootPath")
        focus_hint = payload.get("focus_hint") if "focus_hint" in payload else payload.get("focusHint")
        provider = payload.get("provider")
        model = payload.get("model")
        force_refresh = bool(payload.get("force_refresh") or payload.get("forceRefresh") or False)
        dry_run = bool(payload.get("dry_run") or payload.get("dryRun") or False)
        paste_recovery = bool(payload.get("paste_recovery") or payload.get("pasteRecovery") or False)
        existing_id = payload.get("evaluation_id") or payload.get("evaluationId")

        try:
            result = adjudicate_intake(
                target_project_id=str(target_project_id).strip() if target_project_id else None,
                repo_root_path=str(repo_root).strip() if repo_root else None,
                url=str(url) if isinstance(url, str) else None,
                raw_text=str(raw_text) if isinstance(raw_text, str) else None,
                focus_hint=str(focus_hint) if isinstance(focus_hint, str) else None,
                provider=str(provider) if isinstance(provider, str) and provider.strip() else None,
                model=str(model) if isinstance(model, str) and model.strip() else None,
                force_refresh=force_refresh,
                dry_run=dry_run,
                paste_recovery=paste_recovery,
                existing_evaluation_id=str(existing_id).strip() if isinstance(existing_id, str) and existing_id.strip() else None,
                home_dir=home_dir,
                code_root=code_root,
                gemini_dir=gemini_dir,
                extra_repo_paths=extra_paths,
                agent_lens_home=agent_lens_home,
            )
            return int(HTTPStatus.OK), result
        except LensApiError as exc:
            return exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra}
        except ValueError as exc:
            return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "invalid_intake_input", "message": str(exc)}

    if path.startswith("/api/intake/evaluations/") and path.endswith("/status"):
        mid = path[len("/api/intake/evaluations/") : -len("/status")]
        if not mid or "/" in mid:
            return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "unknown_intake_endpoint"}
        ev_id = unquote(mid).strip()
        new_status = str(payload.get("status") or "").strip().upper()
        if not new_status:
            return int(HTTPStatus.BAD_REQUEST), {
                "ok": False,
                "error": "missing_status",
                "message": "Field 'status' is required.",
            }
        conn = open_absorption_db(agent_lens_home)
        try:
            ev = update_evaluation_status(conn, evaluation_id=ev_id, new_status=new_status)
            pain_hints: List[Dict[str, str]] = []
            if ev["status"] == "ADOPTED" and ev["matched_pain_ids"]:
                reg = get_registered_project(conn, ev["project_id"])
                pmap: Dict[str, str] = {}
                if reg is not None:
                    try:
                        live = load_target_profile(reg["repo_root_path"])
                        if live.project_id == ev["project_id"]:
                            pmap = {p.id: p.summary for p in live.pain_ledger}
                    except LensApiError:
                        pmap = {}
                for pid in ev["matched_pain_ids"]:
                    if pid in pmap:
                        pain_hints.append({"id": pid, "summary": pmap[pid]})
        except KeyError:
            return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "evaluation_not_found", "message": f"Evaluation {ev_id} not found."}
        except ValueError as exc:
            return int(HTTPStatus.BAD_REQUEST), {"ok": False, "error": "invalid_status_transition", "message": str(exc)}
        finally:
            conn.close()
        return int(HTTPStatus.OK), {
            "ok": True,
            "evaluation": ev,
            "painClosureHints": pain_hints,
        }

    return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": "unknown_intake_endpoint"}
