"""CLI entrypoint for `backread goal <m-xxxx>` (`python3 -m lens_data.goals.cli`).

Default invocation prints the handoff prompt without mutating disk.
`--init` explicitly creates the managed Goal Markdown file idempotently.
`--path` prints the Goal Markdown path without mutating disk.
`--copy` copies the prompt to clipboard with explicit error + stdout fallback.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import subprocess
import sys
from typing import Any, Dict, Optional, Sequence, Tuple

from ..errors import LensApiError
from .adapters import VALID_GOAL_AGENTS, VALID_GOAL_TIERS, build_adapters_for_goal, get_goal_prefs
from .contract import (
    enable_managed_goal,
    get_matter_goal_payload,
    load_matter_readonly,
    parse_goal_markdown,
    render_initial_goal_markdown,
    resolve_managed_goal_path,
)


def _copy_to_clipboard(text: str) -> Tuple[bool, str]:
    candidates = []
    if sys.platform == "darwin":
        candidates.append(["pbcopy"])
    else:
        if shutil.which("wl-copy"):
            candidates.append(["wl-copy"])
        if shutil.which("xclip"):
            candidates.append(["xclip", "-selection", "clipboard"])
        if shutil.which("pbcopy"):
            candidates.append(["pbcopy"])

    if not candidates:
        return False, "clipboard_tool_unavailable"

    cmd = candidates[0]
    try:
        proc = subprocess.run(
            cmd,
            input=text.encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"clipboard_error:{type(exc).__name__}"
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return False, err or f"clipboard_exit_{proc.returncode}"
    return True, ""


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backread goal",
        description="Inspect, initialize, or generate native Agent handoff prompts for a Matter Goal contract.",
    )
    parser.add_argument("matter_code", help="Matter short code (e.g. m-a1b2) or Matter ID")
    parser.add_argument("--init", action="store_true", default=False, help="Explicitly create managed Goal Markdown idempotently")
    parser.add_argument("--path", action="store_true", default=False, help="Print the Goal Markdown file path without mutating disk")
    parser.add_argument("--copy", action="store_true", default=False, help="Copy generated prompt to clipboard (always prints stdout fallback)")
    parser.add_argument("--agent", choices=VALID_GOAL_AGENTS, default=None, help="Target coding agent adapter")
    parser.add_argument("--tier", choices=VALID_GOAL_TIERS, default=None, help="Prompt detail tier (default: minimal)")
    parser.add_argument("--inline", action="store_true", default=False, help="Embed Goal Markdown body inline for sandboxed/remote agents")
    parser.add_argument("--allow-local-only", action="store_true", default=False, help="Explicitly allow exporting a local_only matter")
    parser.add_argument("--json", dest="as_json", action="store_true", default=False, help="Emit structured JSON output")
    parser.add_argument("--home", default=None, help="Override HOME directory")
    parser.add_argument("--repo", default=None, help="Optional repository path for initial binding")
    parser.add_argument("--agent-lens-home", default=None, help="Override AGENT_LENS_HOME directory")
    return parser


def cli_main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    home_dir = pathlib.Path(args.home).expanduser() if args.home else None
    repo_dir = pathlib.Path(args.repo).expanduser() if args.repo else None
    lens_home = pathlib.Path(args.agent_lens_home).expanduser() if args.agent_lens_home else None

    try:
        pref_agent, pref_tier = get_goal_prefs(agent_lens_home=lens_home)
        eff_agent = args.agent or pref_agent
        eff_tier = args.tier or pref_tier

        created = False
        if args.init:
            payload = enable_managed_goal(
                args.matter_code,
                allow_local_only=bool(args.allow_local_only),
                home_dir=home_dir,
                default_repo=repo_dir,
                agent_lens_home=lens_home,
            )
            created = bool(payload.get("created"))
            # Re-render adapters with requested agent/tier/inline
            goal_dto = payload["goal"]
            matter = load_matter_readonly(args.matter_code, home_dir=home_dir)
            adapters = build_adapters_for_goal(
                matter=matter,
                goal_dto=goal_dto,
                agent=eff_agent,
                tier=eff_tier,
                inline=bool(args.inline),
                allow_local_only=bool(args.allow_local_only),
            )
            md_path = str(goal_dto["mdPath"])
            rev_short = goal_dto.get("revisionShort")
            bound = True
        else:
            payload = get_matter_goal_payload(
                args.matter_code,
                home_dir=home_dir,
                agent_lens_home=lens_home,
                agent=eff_agent,
                tier=eff_tier,
                inline=bool(args.inline),
                allow_local_only=bool(args.allow_local_only),
            )
            bound = bool(payload.get("bound"))
            if bound and payload.get("goal") is not None:
                goal_dto = payload["goal"]
                adapters = payload["adapters"]
                md_path = str(goal_dto["mdPath"])
                rev_short = goal_dto.get("revisionShort")
            else:
                matter = load_matter_readonly(args.matter_code, home_dir=home_dir)
                planned_path = resolve_managed_goal_path(matter["matterCode"], home_dir=home_dir)
                md_path = str(planned_path)
                rev_short = None
                preview_md = render_initial_goal_markdown(matter)
                parsed_preview = parse_goal_markdown(preview_md, expected_matter_code=matter["matterCode"])
                preview_dto = {
                    "matterCode": matter["matterCode"],
                    "mdPath": md_path,
                    "revisionShort": None,
                    "content": preview_md,
                    "parsed": parsed_preview,
                }
                adapters = build_adapters_for_goal(
                    matter=matter,
                    goal_dto=preview_dto,
                    agent=eff_agent,
                    tier=eff_tier,
                    inline=bool(args.inline),
                    allow_local_only=bool(args.allow_local_only),
                )

        if args.path:
            if args.as_json:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "matterCode": payload["matterCode"],
                            "matterId": payload["matterId"],
                            "bound": bound,
                            "created": created,
                            "path": md_path,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(md_path)
            return 0

        if adapters.get("localOnlyBlocked"):
            raise LensApiError(
                "local_only_confirmation_required",
                "Matter is marked local_only; pass --allow-local-only to export a prompt.",
                status_code=403,
            )

        prompt_text = str(adapters["prompt"])
        copied = False
        copy_error = ""
        if args.copy:
            copied, copy_error = _copy_to_clipboard(prompt_text)

        out_obj: Dict[str, Any] = {
            "ok": True,
            "matterCode": payload["matterCode"],
            "matterId": payload["matterId"],
            "visibility": payload["visibility"],
            "bound": bound,
            "created": created,
            "path": md_path,
            "agent": adapters["agent"],
            "tier": adapters["tier"],
            "inline": bool(adapters["inline"]),
            "command": adapters["command"],
            "prompt": prompt_text,
            "revisionShort": rev_short,
            "copied": copied,
            "copyError": copy_error,
        }
        if args.as_json:
            print(json.dumps(out_obj, ensure_ascii=False, indent=2))
        else:
            print(prompt_text)
            if copy_error:
                print(f"[backread goal] Warning: clipboard copy failed ({copy_error}); prompt printed to stdout.", file=sys.stderr)
        return 1 if (args.copy and not copied) else 0
    except LensApiError as exc:
        if args.as_json:
            print(
                json.dumps(
                    {"ok": False, "error": exc.code, "message": exc.message, **exc.extra},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"[backread goal] Error ({exc.code}): {exc.message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(cli_main())
