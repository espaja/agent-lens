"""CLI entrypoint for `python3 -m lens_data.cli` (serve and profile subcommands)."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import List, Optional, Sequence

_MATTER_LEDGER_COMMANDS = frozenset({
    "init",
    "brief",
    "seed",
    "focus",
    "unfocus",
    "trace",
    "attach",
    "wait",
    "resolve",
    "fold",
    "matters",
    "import-legacy",
    "sync-cloud",
    "hook",
})


def _parse_cli_log_level(raw: str) -> str:
    up = str(raw).strip().upper()
    if up not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise argparse.ArgumentTypeError(f"invalid log level: {raw!r} (choose from DEBUG, INFO, WARNING, ERROR)")
    return up


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backread",
        description="Backread local workbench and session profiler.",
        epilog=(
            "Also available: checkup, goal, intake, recent, usage, menubar, sync-sessions, matters, "
            "write-card, replay, workflow, release:host. Run a command with --help for details."
        ),
    )
    sub = parser.add_subparsers(dest="command")

    def _add(name: str, *, with_json: bool = True) -> argparse.ArgumentParser:
        p = sub.add_parser(name)
        p.add_argument("--repo", default=None)
        p.add_argument("--agent-lens-home", default=None)
        if with_json:
            p.add_argument("--json", dest="as_json", action="store_true", default=False)
        return p

    ps = _add("serve", with_json=False)
    for opt in ("--host", "--static-dir", "--home", "--code-root", "--agents-dir", "--store-dir", "--backup-root"):
        ps.add_argument(opt, default=None)
    ps.add_argument("--port", type=int, default=None)
    ps.add_argument("--no-menubar", action="store_true", help="Skip the macOS menu bar for this launch")
    ps.add_argument("--mock-only", action="store_true", default=False)
    ps.add_argument("--log-level", type=_parse_cli_log_level, default=None)
    ps.add_argument("--no-log-file", action="store_true", default=False)
    ps.add_argument("--telemetry", dest="telemetry", action="store_true", default=None)
    ps.add_argument("--no-telemetry", dest="telemetry", action="store_false", default=None)
    ps.add_argument("--gemini-dir", "--antigravity-dir", dest="gemini_dir", default=None)

    pp = _add("profile")
    pp.add_argument("--days", type=float, default=14.0)
    pp.add_argument("--limit", type=int, default=100)
    pp.add_argument("--min-sessions", type=int, default=5)
    pp.add_argument("--all-workspaces", action="store_true", default=False)
    pp.add_argument("--include-bounties", action="store_true", default=False)
    for opt in ("--home", "--code-root", "--agents-dir"):
        pp.add_argument(opt, default=None)
    pp.add_argument("--gemini-dir", "--antigravity-dir", dest="gemini_dir", default=None)

    return parser


def cli_main(argv: Optional[Sequence[str]] = None) -> int:
    eff_argv = list(argv) if argv is not None else sys.argv[1:]
    if eff_argv and eff_argv[0] == "workflow":
        if len(eff_argv) > 1 and eff_argv[1] in ("status", "enable", "disable"):
            from .workflow_rules import main as configure_workflow

            return configure_workflow(eff_argv[1:])
        from .workflow import main as advise_workflow

        return advise_workflow(eff_argv[1:])
    if eff_argv and eff_argv[0] in _MATTER_LEDGER_COMMANDS:
        from .matter_ledger.cli import cli_main as ledger_cli_main

        return ledger_cli_main(eff_argv)

    parser = _build_cli_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    command = getattr(args, "command", None)
    if not command:
        parser.print_help(sys.stderr)
        return 2

    if command == "serve":
        from .server import main as server_main

        srv_argv: List[str] = []
        for attr, flg in (
            ("repo", "--repo"),
            ("host", "--host"),
            ("port", "--port"),
            ("static_dir", "--static-dir"),
            ("agent_lens_home", "--agent-lens-home"),
            ("home", "--home"),
            ("code_root", "--code-root"),
            ("gemini_dir", "--gemini-dir"),
            ("agents_dir", "--agents-dir"),
            ("store_dir", "--store-dir"),
            ("backup_root", "--backup-root"),
        ):
            if (val := getattr(args, attr, None)) is not None:
                srv_argv.extend([flg, str(val)])
        if args.no_menubar:
            srv_argv.append("--no-menubar")
        if args.mock_only:
            srv_argv.append("--mock-only")
        if getattr(args, "log_level", None) is not None:
            srv_argv.extend(["--log-level", str(args.log_level)])
        if getattr(args, "no_log_file", False):
            srv_argv.append("--no-log-file")
        if getattr(args, "telemetry", None) is True:
            srv_argv.append("--telemetry")
        elif getattr(args, "telemetry", None) is False:
            srv_argv.append("--no-telemetry")
        return server_main(srv_argv)

    if command == "profile":
        from .profiler import format_profile_report, profile_sessions

        rep_p = profile_sessions(
            repo_path=pathlib.Path(args.repo).expanduser() if args.repo else None,
            all_workspaces=bool(args.all_workspaces),
            days=float(args.days),
            limit=int(args.limit),
            include_bounties=bool(args.include_bounties),
            min_sessions_for_zombie=int(args.min_sessions),
            home_dir=pathlib.Path(args.home).expanduser() if args.home else None,
            code_root=pathlib.Path(args.code_root).expanduser() if args.code_root else None,
            global_agents_dir=pathlib.Path(args.agents_dir).expanduser() if args.agents_dir else None,
            gemini_dir=pathlib.Path(args.gemini_dir).expanduser() if args.gemini_dir else None,
        )
        print(
            json.dumps(rep_p, ensure_ascii=False, indent=2)
            if bool(getattr(args, "as_json", False))
            else format_profile_report(rep_p)
        )
        return 0

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(cli_main())
