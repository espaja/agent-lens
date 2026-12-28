"""CLI entrypoint for `backread checkup` (`python3 -m lens_data.checkup.cli`)."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any, Mapping, Optional, Sequence

from .engine import (
    DEFAULT_OVERDUE_DAYS,
    load_checkup_view,
    run_checkup,
    suppress_checkup_finding,
    unsuppress_checkup_finding,
    verify_and_build_handoff,
)
from .provenance import DEFAULT_SUPPRESS_TTL_DAYS


def format_checkup_text(view: Mapping[str, Any]) -> str:
    if not view.get("hasSnapshot"):
        return "Backread Weekly Checkup: no persisted snapshot yet. Run `backread checkup` to generate one."
    s = view.get("summary") or {}
    d = view.get("weeklyDelta") or {}
    lr = view.get("lowRiskBundle") or {}
    prof = view.get("profilerSummary") or {}
    scan_failures = list(view.get("scanFailures") or ())
    scan_incomplete = bool(s.get("scanIncomplete") or d.get("scanIncomplete") or scan_failures)
    unverified_cnt = int(d.get("unverifiedCount") or 0)
    failure_cnt = int(s.get("scanFailureCount") or d.get("scanFailureCount") or len(scan_failures))
    lines = [
        f"Backread Weekly Checkup · {view.get('scannedAt') or ''} (age={view.get('ageDays')}d, overdue={view.get('overdue')})",
        f"Active: {s.get('totalActiveCount', 0)} (low-risk={s.get('lowRiskCount', 0)}, manual={s.get('manualDecisionCount', 0)}, high={s.get('highSeverityCount', 0)}, provenance-locked={s.get('reverseLockedCount', 0)}, suppressed={s.get('suppressedCount', 0)})",
        f"Delta: new={d.get('newCount', 0)}, woken={d.get('wokenCount', 0)}, persisting={d.get('persistingCount', 0)}, resolved={d.get('resolvedCount', 0)}, unverified={unverified_cnt}",
        f"Session Evidence: sessions={prof.get('matchedSessions', 0)}, rules-preload=~{prof.get('rulesPreloadTokensPerTurn', 0)} tok/turn, zombies={prof.get('zombieMountCount', 0)}, recurring-failures={prof.get('recurringFailureCount', 0)}",
    ]
    review = view.get("regressionReview")
    if review:
        lines.append(f"CI review (latest {review['limit']} commits per repo, untested candidates)")
        for repo in review["repos"]:
            lines.append(f"  {repo['label']} @ {repo['head'][:10]} · {len(repo['pairs'])} pairs"
                         f" · {repo['examined']} commits · {repo['missingParent']} missing parents")
        for label in review["unavailable"]:
            lines.append(f"  {label} · history unavailable")
    if scan_incomplete:
        scopes = ", ".join(
            f"{sf.get('scope') or 'scan'}({sf.get('displayPath') or sf.get('keyPrefix') or sf.get('error') or 'err'})"
            for sf in scan_failures[:5]
            if isinstance(sf, Mapping)
        )
        lines.append(
            f"Warning: INCOMPLETE SCAN ({failure_cnt} probe failure(s), {unverified_cnt} unverified prior finding(s))"
            + (f" — {scopes}" if scopes else "")
        )
    if int(lr.get("count") or 0) > 0:
        lines.extend(["", f"[Low-Risk Bundle: {lr.get('count')} item(s)]"])
        for it in (lr.get("items") or ())[:10]:
            lines.append(f"  - [{it.get('category')}] {it.get('title')} ({it.get('findingKey')})")
    for grp in view.get("decisionGroups") or ():
        if int(grp.get("count") or 0) == 0:
            continue
        lines.extend(["", f"[{grp.get('titleEn')}: {grp.get('count')} item(s)]"])
        for it in (grp.get("items") or ())[:10]:
            prov = it.get("provenance") or {}
            lock_tag = " [LOCKED]" if prov.get("reverseLocked") else ""
            lines.append(f"  - [{it.get('severity', 'warn').upper()}]{lock_tag} {it.get('title')} ({it.get('findingKey')})")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="backread checkup",
        description="Deterministic local weekly environment and AI governance checkup.",
    )
    sub = ap.add_subparsers(dest="action")

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--json", dest="as_json", action="store_true", default=False)
        p.add_argument("--home", default=None)
        p.add_argument("--code-root", default=None)
        p.add_argument("--agents-dir", default=None)
        p.add_argument("--gemini-dir", "--antigravity-dir", dest="gemini_dir", default=None)
        p.add_argument("--agent-lens-home", default=None)

    guard = sub.add_parser("guard", help="Check committed Python or compare a fix with its parent and HEAD")
    guard.add_argument("--repo", help="Local Git worktree, defaults to the current directory")
    guard.add_argument("--fix", help="Single-parent fix commit (hexadecimal)")
    guard.add_argument("--expect-head", help="Require the exact HEAD recorded by Checkup")
    guard.add_argument("--json", dest="as_json", action="store_true")

    p_run = sub.add_parser("run", help="Run deterministic checkup and persist snapshot (default)")
    _add_common(p_run)
    p_run.add_argument("--days", type=float, default=14.0)
    p_run.add_argument("--no-save", action="store_true", default=False)

    p_status = sub.add_parser("status", help="Cold-read persisted checkup snapshot without rescanning")
    _add_common(p_status)
    p_status.add_argument("--overdue-days", type=float, default=DEFAULT_OVERDUE_DAYS)

    p_sup = sub.add_parser("suppress", help="Suppress a finding by its coarse state fingerprint + expiry")
    _add_common(p_sup)
    p_sup.add_argument("finding_key")
    p_sup.add_argument("--days", type=float, default=DEFAULT_SUPPRESS_TTL_DAYS)
    p_sup.add_argument("--reason", default="")

    p_unsup = sub.add_parser("unsuppress", help="Remove suppression for a finding")
    _add_common(p_unsup)
    p_unsup.add_argument("finding_key")

    p_ho = sub.add_parser("handoff", help="Run live TOCTOU verification and export Decision Handoff")
    _add_common(p_ho)
    p_ho.add_argument("--keys", default="", help="Comma-separated findingKey list")
    p_ho.add_argument("--low-risk", action="store_true", default=False, help="Include low-risk handoff items")

    return ap


def cli_main(argv: Optional[Sequence[str]] = None) -> int:
    eff_argv = list(argv) if argv is not None else sys.argv[1:]
    known_sub = {"guard", "run", "status", "suppress", "unsuppress", "handoff"}
    if not eff_argv or (eff_argv[0] not in known_sub and eff_argv[0] not in ("-h", "--help")):
        eff_argv = ["run", *eff_argv]

    parser = _build_parser()
    args = parser.parse_args(eff_argv)
    action = getattr(args, "action", "run") or "run"

    if action == "guard":
        from .guard import guard_main
        return guard_main(args)

    if action == "status":
        res = load_checkup_view(
            agent_lens_home=args.agent_lens_home,
            overdue_days=float(args.overdue_days),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.as_json else format_checkup_text(res))
        return 0

    if action == "suppress":
        res = suppress_checkup_finding(
            args.agent_lens_home,
            finding_key=args.finding_key,
            reason=args.reason,
            ttl_days=float(args.days),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.as_json else (f"Suppressed {args.finding_key}" if res.get("ok") else str(res.get("message"))))
        return 0 if res.get("ok") else 1

    if action == "unsuppress":
        res = unsuppress_checkup_finding(args.agent_lens_home, finding_key=args.finding_key)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.as_json else f"Unsuppressed {args.finding_key} (removed={res.get('removed')})")
        return 0

    if action == "handoff":
        keys = [k.strip() for k in str(args.keys or "").split(",") if k.strip()]
        if args.low_risk:
            cur = load_checkup_view(agent_lens_home=args.agent_lens_home)
            for it in (cur.get("lowRiskBundle") or {}).get("items") or ():
                if not it.get("fixable") and it.get("findingKey"):
                    keys.append(str(it["findingKey"]))
        res = verify_and_build_handoff(args.agent_lens_home, keys)
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(res.get("handoffMarkdown") if res.get("ok") else str(res.get("message")))
        return 0 if res.get("ok") else 1

    res = run_checkup(
        home_dir=pathlib.Path(args.home).expanduser() if args.home else None,
        code_root=pathlib.Path(args.code_root).expanduser() if args.code_root else None,
        global_agents_dir=pathlib.Path(args.agents_dir).expanduser() if args.agents_dir else None,
        gemini_dir=pathlib.Path(args.gemini_dir).expanduser() if args.gemini_dir else None,
        agent_lens_home=args.agent_lens_home,
        days=float(args.days),
        save=not bool(args.no_save),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2) if args.as_json else format_checkup_text(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(cli_main())
