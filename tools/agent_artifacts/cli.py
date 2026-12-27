"""Command-line interface for the Unified Multi-Agent Artifacts Toolkit."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, List, Optional, Sequence

from .gate import VALID_ADAPTERS, run_gate
from .host_doctor import run_doctor, run_sync_global
from .schema import VALID_AGENTS, VALID_GATE_MODES, VALID_GIT_MODES, VALID_STATUSES
from .workspace import activate_task, create_task, init_workspace, list_tasks, record_handoff, run_verify


def _emit_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _print_init_human(res: dict) -> None:
    mode = "DRY-RUN" if res["dryRun"] else "OK"
    print(
        f"[{mode}] Initialized workspace artifacts at {res['workspace']} "
        f"(git={res['isGitRepo']}, gitMode={res['gitMode']}, gateMode={res['gateMode']})"
    )
    for act in res["actions"]:
        print(f"  - {act['action']}: {act['path']}")
    if res["backups"]:
        print("Backups created:")
        for b in res["backups"]:
            print(f"  - {b}")
    if res["warnings"]:
        print("Warnings:")
        for w in res["warnings"]:
            print(f"  ! {w}")
    if res["reminders"]:
        print("Next manual trust steps:")
        for r in res["reminders"]:
            print(f"  * {r}")


def _print_doctor_human(res: dict) -> None:
    print(f"Doctor (read-only) — workspace: {res['workspace']} (git={res['isGitRepo']})")
    print("Binaries:")
    for name, info in res["binaries"].items():
        status = info["version"] or "installed" if info["installed"] else "not installed"
        print(f"  - {name}: {status}")
    gr = res["globalRules"]
    print(
        f"Global rules: converged={gr['converged']}, "
        f"missing={gr['missingCliRules'] or 'none'}, "
        f"unlinked={gr['unlinkedRegularFiles'] or 'none'}, "
        f"diverged={gr['contentDiverged']}"
    )
    print(
        f"Codex stale skills: {len(res['codex']['staleSkillPaths'])} | "
        f"Pi workspace trusted: {res['piTrust']['workspaceTrusted']} | "
        f"Claude shadowing risk: {res['claudeShadowing']['shadowingRisk']}"
    )
    b = res["agentsMdBudgets"]
    print(
        f"AGENTS.md chain bytes: {b['chainBytes']} "
        f"(Antigravity cap={b['antigravityPerFileCap']}, Codex cap={b['codexChainCap']})"
    )
    wa = res["workspaceArtifacts"]
    print(
        f"Workspace artifacts: initialized={wa['initialized']}, "
        f"handoffs={wa['handoffLines']}, evidence={wa['evidenceValid']}/{wa['evidenceTotal']} valid"
    )
    if res["issues"]:
        print("Findings:")
        for issue in res["issues"]:
            print(f"  [{issue['severity'].upper()}] ({issue['area']}) {issue['message']}")
    else:
        print("Findings: none (all checks healthy).")


def _print_sync_human(res: dict) -> None:
    print(f"sync-global ({res['mode']}) — home={res['home']}, source={res['source']}")
    for act in res["actions"]:
        print(f"  - {act['action']}: {act.get('target', '')}")
    if res["backups"]:
        print(f"Backups ({res['backupDir']}):")
        for b in res["backups"]:
            print(f"  - {b}")
    for w in res["warnings"]:
        print(f"  WARN: {w}")
    for e in res["errors"]:
        print(f"  ERROR: {e}", file=sys.stderr)
    if res["mode"] == "dry-run" and not res["errors"]:
        print("Dry-run only: pass --apply to execute these changes.")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-artifacts",
        description="Unified Multi-Agent Artifacts Toolkit (Antigravity, Codex, Claude Code, Pi).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize .agent-artifacts/ and hook adapters in a workspace.")
    p_init.add_argument("workspace", nargs="?", default=".", help="Workspace root path (default: '.').")
    p_init.add_argument("--workspace", dest="workspace_opt", default=None, help="Optional workspace path flag.")
    p_init.add_argument("--git-mode", choices=VALID_GIT_MODES, default="local-exclude")
    p_init.add_argument("--gate-mode", choices=VALID_GATE_MODES, default="cli+git")
    p_init.add_argument("--update-agents-md", action="store_true")
    p_init.add_argument("--dry-run", action="store_true")
    p_init.add_argument("--json", action="store_true")

    # task
    p_task = sub.add_parser("task", help="Create, list, or activate tasks.")
    task_sub = p_task.add_subparsers(dest="task_cmd", required=True)

    p_tc = task_sub.add_parser("create", help="Create a task directory with spec.md, plan.md, deliverables/.")
    p_tc.add_argument("task_id", help="Task ID matching ^[a-z0-9][a-z0-9._-]{0,63}$.")
    p_tc.add_argument("--workspace", default=".")
    p_tc.add_argument("--title", default="")
    p_tc.add_argument("--deliverable", action="append", default=[], help="Canonical deliverable key=relpath.")
    p_tc.add_argument("--set-active", action="store_true")
    p_tc.add_argument("--json", action="store_true")

    p_tl = task_sub.add_parser("list", help="List workspace tasks.")
    p_tl.add_argument("--workspace", default=".")
    p_tl.add_argument("--json", action="store_true")

    p_ta = task_sub.add_parser("activate", help="Set the active task in manifest.json.")
    p_ta.add_argument("task_id", help="Task ID to activate.")
    p_ta.add_argument("--workspace", default=".")
    p_ta.add_argument("--json", action="store_true")

    # handoff
    p_ho = sub.add_parser("handoff", help="Append a structured handoff record to handoffs.jsonl.")
    p_ho.add_argument("--task", required=True, help="Task ID.")
    p_ho.add_argument("--agent", required=True, choices=VALID_AGENTS)
    p_ho.add_argument("--status", required=True, choices=VALID_STATUSES)
    p_ho.add_argument("--summary", required=True)
    p_ho.add_argument("--workspace", default=".")
    p_ho.add_argument("--session-id", default="")
    p_ho.add_argument("--base-sha", default="")
    p_ho.add_argument("--deliverable", action="append", default=[])
    p_ho.add_argument("--evidence", action="append", default=[])
    p_ho.add_argument("--next-owner", default="")
    p_ho.add_argument("--next-step", action="append", default=[])
    p_ho.add_argument("--open-question", action="append", default=[])
    p_ho.add_argument("--json", action="store_true")

    # verify
    p_ver = sub.add_parser("verify", help="Run a real command and emit tamper-evident evidence JSON.")
    p_ver.add_argument("--task", required=True, help="Task ID.")
    p_ver.add_argument("--workspace", default=".")
    p_ver.add_argument("--cwd", default=None, help="Subprocess working directory (default: workspace).")
    p_ver.add_argument("--agent", default="", choices=("",) + VALID_AGENTS)
    p_ver.add_argument("--session-id", default="")
    p_ver.add_argument("--json", action="store_true")
    p_ver.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to run (after '--').")

    # gate
    p_gate = sub.add_parser("gate", help="Run the deterministic artifact gate.")
    p_gate.add_argument("--workspace", default=None)
    p_gate.add_argument("--cwd", default=None)
    p_gate.add_argument("--adapter", choices=VALID_ADAPTERS, default="cli")
    p_gate.add_argument("--require-evidence", action="store_true")
    p_gate.add_argument("--json", action="store_true")

    # doctor
    p_doc = sub.add_parser("doctor", help="Strictly read-only host and workspace diagnostics audit.")
    p_doc.add_argument("--workspace", default=".")
    p_doc.add_argument("--home", default=None)
    p_doc.add_argument("--json", action="store_true")

    # sync-global
    p_sync = sub.add_parser("sync-global", help="Converge global rules/skills/config (dry-run by default).")
    p_sync.add_argument("--home", default=None)
    p_sync.add_argument("--source", default=None)
    p_sync.add_argument("--skill-source", default=None)
    p_sync.add_argument("--trust-pi-dir", action="append", default=[])
    p_sync.add_argument("--prune-codex-stale-skills", action="store_true")
    p_sync.add_argument("--backup-dir", default=None)
    p_sync.add_argument("--apply", action="store_true", help="Apply planned changes (default is dry-run).")
    p_sync.add_argument("--json", action="store_true")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    # Pre-split `-- <cmd...>` for `verify` so target command flags never collide with argparse.
    verify_cmd_override: Optional[List[str]] = None
    if raw_argv and raw_argv[0] == "verify" and "--" in raw_argv:
        sep_idx = raw_argv.index("--")
        verify_cmd_override = raw_argv[sep_idx + 1 :]
        raw_argv = raw_argv[:sep_idx]

    parser = _build_parser()
    args = parser.parse_args(raw_argv)

    try:
        if args.command == "init":
            ws = args.workspace_opt if args.workspace_opt is not None else args.workspace
            res = init_workspace(
                ws,
                git_mode=args.git_mode,
                gate_mode=args.gate_mode,
                update_agents_md=args.update_agents_md,
                dry_run=args.dry_run,
            )
            if args.json:
                _emit_json(res)
            else:
                _print_init_human(res)
            return 0

        if args.command == "task":
            if args.task_cmd == "create":
                res = create_task(
                    args.workspace,
                    args.task_id,
                    title=args.title,
                    deliverables=args.deliverable,
                    set_active=args.set_active,
                )
                if args.json:
                    _emit_json(res)
                else:
                    print(f"Created task '{res['taskId']}' at {res['taskDir']} (active={res['activeTaskId']})")
                return 0
            if args.task_cmd == "list":
                res = list_tasks(args.workspace)
                if args.json:
                    _emit_json(res)
                else:
                    print(f"Tasks in {res['workspace']} (active={res['activeTaskId'] or 'none'}):")
                    for t in res["tasks"]:
                        mark = "*" if t["isActive"] else " "
                        print(
                            f"  {mark} {t['taskId']} status={t['latestStatus'] or 'new'} "
                            f"deliverables={len(t['deliverableFiles'])} evidence={t['evidenceCount']}"
                        )
                return 0
            if args.task_cmd == "activate":
                res = activate_task(args.workspace, args.task_id)
                if args.json:
                    _emit_json(res)
                else:
                    print(f"Activated task '{res['activeTaskId']}' in {res['workspace']}")
                return 0

        if args.command == "handoff":
            rec = record_handoff(
                args.workspace,
                task_id=args.task,
                agent=args.agent,
                status=args.status,
                summary=args.summary,
                session_id=args.session_id,
                deliverables=args.deliverable,
                evidence_refs=args.evidence,
                next_owner=args.next_owner,
                next_steps=args.next_step,
                open_questions=args.open_question,
                base_sha=args.base_sha,
            )
            if args.json:
                _emit_json(rec)
            else:
                print(f"Recorded handoff {rec['id']} (task={rec['taskId']}, agent={rec['agent']}, status={rec['status']})")
            return 0

        if args.command == "verify":
            cmd_parts = verify_cmd_override if verify_cmd_override is not None else list(args.cmd or [])
            if cmd_parts and cmd_parts[0] == "--":
                cmd_parts = cmd_parts[1:]
            record, rel_path, exit_code = run_verify(
                args.workspace,
                task_id=args.task,
                command=cmd_parts,
                agent=args.agent,
                session_id=args.session_id,
                run_cwd=args.cwd,
            )
            if args.json:
                _emit_json({"evidencePath": rel_path, "evidence": record})
            else:
                verdict = "PASS" if record["passed"] else "FAIL"
                print(
                    f"[{verdict}] verify {record['runId']} (exit={exit_code}, "
                    f"{record['durationMs']}ms) -> {rel_path}"
                )
            return exit_code

        if args.command == "gate":
            code, out, err = run_gate(
                workspace=args.workspace,
                cwd=args.cwd,
                adapter=args.adapter,
                require_evidence=args.require_evidence,
                json_output=args.json,
            )
            if out:
                sys.stdout.write(out)
            if err:
                sys.stderr.write(err)
            return code

        if args.command == "doctor":
            res = run_doctor(args.workspace, home_path=args.home)
            if args.json:
                _emit_json(res)
            else:
                _print_doctor_human(res)
            return 0

        if args.command == "sync-global":
            res = run_sync_global(
                home_path=args.home,
                source_path=args.source,
                skill_source_path=args.skill_source,
                trust_pi_dirs=args.trust_pi_dir,
                prune_codex_stale_skills=args.prune_codex_stale_skills,
                backup_dir_path=args.backup_dir,
                apply=args.apply,
            )
            if args.json:
                _emit_json(res)
            else:
                _print_sync_human(res)
            return 1 if res["errors"] else 0

    except (ValueError, FileNotFoundError, FileExistsError, NotADirectoryError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    return 2
