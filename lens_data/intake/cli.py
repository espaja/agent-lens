"""CLI entrypoint for `backread intake` (Absorption Adjudicator)."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any, Dict, List, Optional, Sequence

from ..errors import LensApiError
from ..settings import load_settings
from .adjudicator import adjudicate_intake, get_inference_capabilities
from .db import (
    find_deferred_wakeups,
    get_evaluation,
    list_evaluations,
    list_registered_projects,
    open_absorption_db,
    open_absorption_db_ro,
    register_project,
    update_evaluation_status,
)
from .profile import discover_workspace_profiles, load_target_profile


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backread intake",
        description="Default-reject adversarial Absorption Adjudicator for external articles and repositories.",
    )
    parser.add_argument("--agent-lens-home", default=None)
    parser.add_argument("--home", default=None)
    sub = parser.add_subparsers(dest="subcommand")

    p_proj = sub.add_parser("projects", help="List registered and discovered target project profiles")
    p_proj.add_argument("--json", dest="as_json", action="store_true", default=False)

    p_reg = sub.add_parser("register", help="Register a local repository path (strictly read-only)")
    p_reg.add_argument("repo_path", help="Local path to target repository containing .backread.yaml or AGENTS.md block")
    p_reg.add_argument("--json", dest="as_json", action="store_true", default=False)

    p_eval = sub.add_parser("evaluate", help="Adjudicate an external URL or pasted text against a target project")
    p_eval.add_argument("--project", default=None, help="Target project_id")
    p_eval.add_argument("--repo", default=None, help="Direct local repo path containing .backread.yaml")
    p_eval.add_argument("--url", default=None, help="External repository or article URL")
    p_eval.add_argument("--text", default=None, help="Inline pasted article/post text")
    p_eval.add_argument("--text-file", default=None, help="Read pasted text from a local file")
    p_eval.add_argument("--focus", default=None, help="Optional partial-absorption focus_hint")
    p_eval.add_argument("--provider", choices=("codex", "openai"), default=None)
    p_eval.add_argument("--model", default=None)
    p_eval.add_argument("--force", action="store_true", default=False, help="Bypass idempotent SQLite cache")
    p_eval.add_argument("--dry-run", action="store_true", default=False, help="Prepare source & prompt without invoking LLM")
    p_eval.add_argument("--json", dest="as_json", action="store_true", default=False)

    p_list = sub.add_parser("list", help="List recorded absorption evaluations")
    p_list.add_argument("--project", default=None)
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--q", default=None)
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--json", dest="as_json", action="store_true", default=False)

    p_wake = sub.add_parser("wakeups", help="Check DEFERRED evaluations matching live pain_ledger entries")
    p_wake.add_argument("--project", required=True)
    p_wake.add_argument("--json", dest="as_json", action="store_true", default=False)

    p_st = sub.add_parser("status", help="Transition an evaluation status (e.g. mark ADOPTED)")
    p_st.add_argument("evaluation_id")
    p_st.add_argument("--set", dest="new_status", required=True)
    p_st.add_argument("--json", dest="as_json", action="store_true", default=False)

    return parser


def cli_main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    sub = getattr(args, "subcommand", None)
    if not sub:
        parser.print_help(sys.stderr)
        return 2

    home_dir = pathlib.Path(args.home).expanduser() if args.home else None
    cfg = load_settings(home_dir=home_dir)
    al_home = pathlib.Path(args.agent_lens_home).expanduser() if args.agent_lens_home else None
    gemini_dir = cfg.home_dir / ".gemini"

    try:
        if sub == "projects":
            conn = open_absorption_db_ro(al_home)
            registered = list_registered_projects(conn) if conn is not None else []
            if conn is not None:
                conn.close()
            discovered = discover_workspace_profiles(cfg.home_dir, cfg.code_root, gemini_dir)
            payload = {
                "ok": True,
                "capabilities": get_inference_capabilities(),
                "registered": registered,
                "discovered": discovered,
            }
            if args.as_json:
                _print_json(payload)
            else:
                print(f"Registered projects: {len(registered)}")
                for p in registered:
                    print(f"  - {p['project_id']} ({p['repo_root_path']}) hash={p['last_profile_hash'][:10]}")
                with_prof = [d for d in discovered if d["hasProfile"]]
                print(f"Discovered workspaces with profile: {len(with_prof)}/{len(discovered)}")
                for d in with_prof:
                    print(f"  - {d['projectId']} ({d['repoRootPath']}) [{d['sourceFile']}]")
            return 0

        if sub == "register":
            profile = load_target_profile(args.repo_path)
            conn = open_absorption_db(al_home)
            try:
                row, changed = register_project(conn, profile)
                wakeups = find_deferred_wakeups(
                    conn, project_id=profile.project_id, pains=profile.pain_ledger, changed_pain_ids=changed
                )
            finally:
                conn.close()
            payload = {"ok": True, "project": row, "profile": profile.to_dict(), "wakeups": wakeups}
            if args.as_json:
                _print_json(payload)
            else:
                print(f"Registered {profile.project_id} ({profile.repo_root_path}) hash={profile.profile_hash[:12]}")
            return 0

        if sub == "evaluate":
            raw_text = args.text
            if args.text_file:
                raw_text = pathlib.Path(args.text_file).expanduser().read_text(encoding="utf-8")
            result = adjudicate_intake(
                target_project_id=args.project,
                repo_root_path=args.repo,
                url=args.url,
                raw_text=raw_text,
                focus_hint=args.focus,
                provider=args.provider,
                model=args.model,
                force_refresh=bool(args.force),
                dry_run=bool(args.dry_run),
                home_dir=cfg.home_dir,
                code_root=cfg.code_root,
                gemini_dir=gemini_dir,
                agent_lens_home=al_home,
            )
            if args.as_json:
                _print_json(result)
            elif result.get("dryRun"):
                meta = result["sourceMeta"]
                print(f"[DRY RUN] {meta['canonical_url']} ({meta['source_type']}, {meta['fetch_depth']}, clean_room={meta['clean_room_only']})")
                print(result["prompt"])
            else:
                ev = result["evaluation"]
                tag = "CACHED" if result.get("cached") else ev["status"]
                print(f"[{tag}] {ev['evaluation_id']} | verdict={ev['verdict']} | level={ev['absorption_level']} | confidence={ev['evidence_confidence']}")
                print(f"  source: {ev['canonical_url']} ({ev['fetch_depth']}, license={ev['license_spdx']}, clean_room={ev['clean_room_only']})")
                print(f"  tldr:   {ev['archive_tldr']}")
                if ev.get("revisit_trigger"):
                    print(f"  defer:  {ev['revisit_trigger']}")
                if ev.get("handoff_contract"):
                    print("  handoff_prompt:")
                    print(ev["handoff_contract"]["agent_prompt"])
            return 0

        if sub == "list":
            conn = open_absorption_db_ro(al_home)
            items: List[Dict[str, Any]] = []
            if conn is not None:
                try:
                    items = list_evaluations(
                        conn,
                        project_id=args.project,
                        status=args.status,
                        query=args.q,
                        limit=args.limit,
                    )
                finally:
                    conn.close()
            if args.as_json:
                _print_json({"ok": True, "evaluations": items})
            else:
                for ev in items:
                    print(f"{ev['evaluation_id']}  {ev['status']:<17}  {str(ev['verdict'] or '-'):<12}  {ev['project_id']}  {ev['canonical_url']}")
            return 0

        if sub == "wakeups":
            conn = open_absorption_db_ro(al_home)
            if conn is None:
                raise LensApiError("target_project_not_found", f"Project {args.project!r} is not registered.", status_code=404)
            try:
                reg_rows = [p for p in list_registered_projects(conn) if p["project_id"] == args.project]
                if not reg_rows:
                    raise LensApiError("target_project_not_found", f"Project {args.project!r} is not registered.", status_code=404)
                profile = load_target_profile(reg_rows[0]["repo_root_path"])
                if profile.project_id != args.project:
                    raise LensApiError(
                        "project_id_mismatch",
                        f"Registered repo {reg_rows[0]['repo_root_path']} now declares project_id={profile.project_id!r}, expected {args.project!r}.",
                        status_code=409,
                    )
                prev_map = {
                    str(p.get("id") or ""): str(p.get("summary") or "")
                    for p in (reg_rows[0].get("last_pain_snapshot") or [])
                    if isinstance(p, dict) and p.get("id")
                }
                live_changed = [
                    p.id for p in profile.pain_ledger if p.id not in prev_map or prev_map[p.id] != p.summary
                ]
                changed = list(dict.fromkeys([*(reg_rows[0].get("changed_pain_ids") or []), *live_changed]))
                wakeups = find_deferred_wakeups(
                    conn, project_id=profile.project_id, pains=profile.pain_ledger, changed_pain_ids=changed
                )
            finally:
                conn.close()
            if args.as_json:
                _print_json({"ok": True, "project_id": profile.project_id, "wakeups": wakeups})
            else:
                print(f"Deferred wakeups for {profile.project_id}: {len(wakeups)}")
                for w in wakeups:
                    ev = w["evaluation"]
                    pains = ", ".join(p["id"] for p in w["matched_pains"])
                    print(f"  - {ev['evaluation_id']} ({ev['canonical_url']}) matched=[{pains}] trigger={ev['revisit_trigger']}")
            return 0

        if sub == "status":
            conn = open_absorption_db(al_home)
            try:
                ev = update_evaluation_status(conn, evaluation_id=args.evaluation_id, new_status=args.new_status)
                pain_hints: List[Dict[str, str]] = []
                if ev["status"] == "ADOPTED" and ev["matched_pain_ids"]:
                    reg_rows = [p for p in list_registered_projects(conn) if p["project_id"] == ev["project_id"]]
                    if reg_rows:
                        try:
                            prof = load_target_profile(reg_rows[0]["repo_root_path"])
                            pmap = {p.id: p.summary for p in prof.pain_ledger}
                            for pid in ev["matched_pain_ids"]:
                                if pid in pmap:
                                    pain_hints.append({"id": pid, "summary": pmap[pid]})
                        except LensApiError:
                            pain_hints = []
            finally:
                conn.close()
            payload = {"ok": True, "evaluation": ev, "painClosureHints": pain_hints}
            if args.as_json:
                _print_json(payload)
            else:
                print(f"Updated {ev['evaluation_id']} -> {ev['status']}")
                if pain_hints:
                    print("Matched pain_ledger IDs ready to retire in .backread.yaml:")
                    for h in pain_hints:
                        print(f"  - {h['id']}: {h['summary']}")
            return 0
    except (LensApiError, ValueError, KeyError) as exc:
        msg = getattr(exc, "message", str(exc))
        if getattr(args, "as_json", False):
            _print_json({"ok": False, "error": getattr(exc, "code", "intake_error"), "message": msg})
        else:
            print(f"Error: {msg}", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(cli_main())
