#!/usr/bin/env python3
"""Ultra-fast headless, zero-daemon CLI for the Event-Sourced Matter & Trace Ledger."""

from __future__ import annotations

import os
import sys
import time
TYPE_CHECKING = False

if TYPE_CHECKING:
    from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from .policy import (
        PolicyConfigError,
        PolicyOverlay,
        RefVerificationError,
        is_subagent_or_background_muted,
        load_policy_overlay,
        resolve_git_dirs,
        resolve_scope_hint,
        resolve_session_binding_key,
        resolve_xdg_paths,
        verify_raw_ref,
    )
    from .store import (
        DEFAULT_SESSION_TTL_SECONDS,
        LedgerError,
        MatterRecord,
        SqliteLedgerStore,
        VALID_OUTCOMES,
        VALID_TRACE_KINDS,
    )
except ImportError:
    _THIS_DIR = os.path.dirname(os.path.abspath(__file__))
    if _THIS_DIR not in sys.path:
        sys.path.insert(0, _THIS_DIR)
    from policy import (  # type: ignore[no-redef]
        PolicyConfigError,
        PolicyOverlay,
        RefVerificationError,
        is_subagent_or_background_muted,
        load_policy_overlay,
        resolve_git_dirs,
        resolve_scope_hint,
        resolve_session_binding_key,
        resolve_xdg_paths,
        verify_raw_ref,
    )
    from store import (  # type: ignore[no-redef]
        DEFAULT_SESSION_TTL_SECONDS,
        LedgerError,
        MatterRecord,
        SqliteLedgerStore,
        VALID_OUTCOMES,
        VALID_TRACE_KINDS,
    )

LEDGER_SUBCOMMANDS = frozenset(
    {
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
    }
)

_STALE_PIN_IDLE_DAYS = 5.0
_USAGE_TEXT = """Usage: backread <subcommand> [options]

Matters and conversations:
  replay --project NAME --until ISO_TIME      Capture local sessions and review their history
  sync-sessions [--dry-run]                   Import local questions and responses
  write-card [--dry-run]                      Read a bilingual matter update from stdin
  init                                        Zero-config SQLite WAL initialization
  brief [--cwd PATH] [--json]                 Emit <300-token startup brief
  brief --topic TEXT [--json]                 Find local decisions, commits and user turns
  brief --changes [--json]                    Show review notes for changed paths only
  seed "<text>" [--pin] [--next-action "..."] Create matter anchor & bind session
  focus <code> [--pin|--no-pin|--unpin]       Focus/promote matter in current session
  unfocus                                     Clear current session sticky binding
  trace "<summary>" --kind <kind> [--next-action "..."] Record an update and a next step
  attach <trace_prefix> <code>                One-way attach buffered trace to matter
  wait <code> "<condition_or_date>"           Park matter on external condition
  resolve <code> --outcome <outcome> [note]   Resolve matter (achieved|falsified|dropped)
  fold [<code>] [--brief "..."|--next-action] Read delta traces or update matter slots
  matters [--all] [--json]                    Query emergent matter profiles
  import-legacy [<csv_or_json>]               Import legacy ledger (is_grounded=0)
  sync-cloud [--brief-out P] [--inbox-file P] Export sanitized brief & drain cloud inbox
  hook <post-commit|agent-stop>               Deterministic Git & Agent Stop hooks
"""


def _emit_json(obj: Any) -> None:
    import json

    print(json.dumps(obj, ensure_ascii=False))


def _encode_repos_arg(
    raw_repos: Sequence[str],
    *,
    primary_scope: Optional[str],
    environ: Mapping[str, str],
) -> Optional[str]:
    if not raw_repos:
        return None
    import json

    normalized: List[str] = []
    seen = set()
    if primary_scope and primary_scope.strip():
        seen.add(primary_scope.strip())
        normalized.append(primary_scope.strip())
    for raw_r in raw_repos:
        for part in str(raw_r).split(","):
            s = part.strip()
            if not s:
                continue
            exp = os.path.realpath(os.path.expanduser(s))
            resolved = resolve_scope_hint(exp, fallback_to_cwd=True, environ=environ) or exp
            if resolved not in seen:
                seen.add(resolved)
                normalized.append(resolved)
    if not normalized:
        return None
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))


def _ungrounded_directive(code: str) -> str:
    return (
        f"[UNGROUNDED] Matter {code} is unverified legacy state (is_grounded=0). "
        f"Verify real repo/branch/files from scratch before trusting prior notes, then run: "
        f'lens trace "<verified baseline & next step>" --kind grounding --matter {code}'
    )


def _clip(text: str, max_chars: int = 96) -> str:
    one_line = " ".join(str(text or "").split())
    return one_line if len(one_line) <= max_chars else (one_line[: max_chars - 1] + "…")


def _extract_iso_date(text: str) -> Optional[str]:
    n = len(text)
    for i in range(n - 9):
        chunk = text[i : i + 10]
        if (
            chunk[4] == "-"
            and chunk[7] == "-"
            and chunk[:4].isdigit()
            and chunk[5:7].isdigit()
            and chunk[8:10].isdigit()
        ):
            return chunk
    return None


def _is_wake_due(wake_condition: Optional[str], now_ts: int) -> bool:
    if not wake_condition:
        return False
    iso_d = _extract_iso_date(wake_condition)
    if not iso_d:
        return False
    today_iso = time.strftime("%Y-%m-%d", time.gmtime(now_ts))
    return iso_d <= today_iso


def build_brief_payload(
    store: SqliteLedgerStore,
    *,
    cwd: str,
    binding_key: Optional[str],
    environ: Optional[Mapping[str, str]] = None,
    now_ts: Optional[int] = None,
) -> Dict[str, Any]:
    ts = int(time.time()) if now_ts is None else int(now_ts)
    scope_hint = resolve_scope_hint(cwd, fallback_to_cwd=False, environ=environ)
    binding = store.get_active_binding(binding_key, now_ts=ts) if binding_key else None

    profiles = store.query_profile(include_resolved=False, include_sunk_proposed=False, now_ts=ts)
    by_id = {p.id: p for p in profiles}

    bound_prof = by_id.get(binding.matter_id) if binding is not None else None
    pinned = [p for p in profiles if p.status_gate == "active" and p.is_pinned == 1]
    scope_needle = f'"{scope_hint}"' if scope_hint else ""
    scope_active = [
        p
        for p in profiles
        if p.status_gate == "active"
        and scope_hint is not None
        and (p.scope_hint == scope_hint or (p.repos_json is not None and scope_needle in p.repos_json))
    ]
    waiting = [p for p in profiles if p.status_gate == "active" and p.wake_condition]
    due_waiting = [p for p in waiting if _is_wake_due(p.wake_condition, ts)]
    proposed = [p for p in profiles if p.status_gate == "proposed"]
    unassigned_count = store.count_unassigned_traces()

    relevant_ids: List[str] = []
    for p in ([bound_prof] if bound_prof else []) + scope_active + pinned:
        if p is not None and p.id not in relevant_ids:
            relevant_ids.append(p.id)

    ungrounded_codes: List[str] = [
        by_id[mid].code for mid in relevant_ids if mid in by_id and by_id[mid].is_grounded == 0
    ]

    dead_ends: List[Dict[str, str]] = []
    for mid in relevant_ids[:4]:
        if by_id[mid].dead_ends_hit <= 0:
            continue
        for tr in store.list_traces(matter_id=mid, kinds=("dead_end",), limit=20)[-2:]:
            dead_ends.append({"code": by_id[mid].code, "summary": tr.summary, "ref": tr.raw_ref or ""})
            if len(dead_ends) >= 4:
                break
        if len(dead_ends) >= 4:
            break

    lines: List[str] = []
    for ug_code in ungrounded_codes[:2]:
        lines.append(_ungrounded_directive(ug_code))

    if bound_prof is not None:
        b_tags = ["SESSION"]
        if not bound_prof.is_grounded:
            b_tags.append("UNGROUNDED")
        if bound_prof.visibility == "local_only":
            b_tags.append("LOCAL_ONLY")
        na_txt = f" -> {_clip(bound_prof.next_action, 44)}" if bound_prof.next_action else ""
        lines.append(
            f"Active Session: {bound_prof.code} [{' '.join(b_tags)}] {_clip(bound_prof.seed_text, 64)}{na_txt} "
            f"(traces={bound_prof.trace_count}, dead_ends={bound_prof.dead_ends_hit})"
        )

    if pinned:
        lines.append(f"Focus ({len(pinned)}/4):")
        for p in pinned:
            flags: List[str] = []
            if p.idle_days > _STALE_PIN_IDLE_DAYS:
                flags.append(f"STALE {p.idle_days:.1f}d")
            if not p.is_grounded:
                flags.append("UNGROUNDED")
            if p.visibility == "local_only":
                flags.append("LOCAL_ONLY")
            f_txt = f" [{' · '.join(flags)}]" if flags else ""
            lead = p.next_action or p.display_title
            lines.append(f"  {p.code}{f_txt} {_clip(p.seed_text, 38)} · {_clip(lead, 48)} (t={p.trace_count}, d={p.dead_ends_hit})")
    elif bound_prof is None and not scope_active:
        lines.append("Focus (0/4): none pinned.")

    extra_scope = [p for p in scope_active if not p.is_pinned and (bound_prof is None or p.id != bound_prof.id)]
    if extra_scope:
        lines.append("Repo Active:")
        for p in extra_scope[:3]:
            ug = " [UNGROUNDED]" if not p.is_grounded else ""
            lead = p.next_action or p.display_title
            lines.append(f"  {p.code}{ug} {_clip(p.seed_text, 38)} · {_clip(lead, 48)}")

    if dead_ends:
        lines.append("Dead-Ends (Do Not Repeat):")
        for de in dead_ends:
            lines.append(f"  ! [{de['code']}] {_clip(de['summary'], 80)}")

    if due_waiting:
        lines.append("Wake Due:")
        for w in due_waiting[:2]:
            lines.append(f"  {w.code} ({_clip(w.wake_condition or '', 32)}) {_clip(w.display_title, 60)}")
    elif waiting:
        lines.append(f"Waiting: {len(waiting)} matter(s) on external wake condition.")

    if proposed:
        codes_str = ", ".join(p.code for p in proposed[:3])
        lines.append(f"Proposed (<48h): {len(proposed)} ({codes_str}; run `lens focus <code>` to promote)")

    if unassigned_count > 0:
        lines.append(f"Buffer: {unassigned_count} unassigned trace(s) (`lens attach <id> <code>`).")

    text = "\n".join(lines) if lines else "Ledger empty (0 active matters)."
    return {
        "ok": True,
        "scope_hint": scope_hint,
        "bound_matter": bound_prof.code if bound_prof else None,
        "ungrounded_codes": ungrounded_codes,
        "pinned": [p.to_dict() for p in pinned],
        "scope_active": [p.to_dict() for p in scope_active],
        "dead_ends": dead_ends,
        "waiting_count": len(waiting),
        "due_waiting": [p.code for p in due_waiting],
        "proposed_count": len(proposed),
        "unassigned_count": unassigned_count,
        "brief_text": text,
    }


def route_trace_target(
    store: SqliteLedgerStore,
    *,
    explicit_matter: Optional[str],
    binding_key: Optional[str],
    git_scope: Optional[str],
    now_ts: Optional[int] = None,
) -> Tuple[Optional[MatterRecord], str]:
    """Deterministic 4-tier trace router without heuristic guessing."""
    if explicit_matter and explicit_matter.strip():
        found = store.get_matter(explicit_matter.strip())
        if found is None:
            raise LedgerError("ERR_MATTER_NOT_FOUND", f"Matter not found: {explicit_matter}")
        return found, "explicit_matter"

    if binding_key:
        binding = store.get_active_binding(binding_key, now_ts=now_ts)
        if binding is not None:
            bound_matter = store.get_matter(binding.matter_id)
            if bound_matter is not None and bound_matter.status_gate == "active":
                return bound_matter, "session_binding"

    if git_scope:
        unique_matter = store.find_unique_active_matter_by_scope(git_scope)
        if unique_matter is not None:
            return unique_matter, "unique_repo_scope"

    return None, "unassigned_buffer"


def _run_hook_post_commit(
    store: SqliteLedgerStore,
    policy: PolicyOverlay,
    *,
    cwd: str,
    binding_key: Optional[str],
    environ: Mapping[str, str],
) -> int:
    import re
    import subprocess

    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "log", "-1", "--format=%H%n%s"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if proc.returncode != 0:
        return 0
    out_lines = proc.stdout.splitlines()
    if len(out_lines) < 2:
        return 0
    sha, subject = out_lines[0].strip(), out_lines[1].strip()
    if not sha or not subject:
        return 0

    git_scope = resolve_scope_hint(cwd, fallback_to_cwd=False, environ=environ)
    _gd, common_dir = resolve_git_dirs(cwd, environ=environ)
    m_code = re.search(r"\[(m-[0-9a-fA-F]{4})\]", subject)
    explicit = m_code.group(1).lower() if m_code else None
    try:
        target_matter, route_src = route_trace_target(
            store,
            explicit_matter=explicit,
            binding_key=binding_key,
            git_scope=git_scope,
        )
    except LedgerError:
        return 0

    if target_matter is None:
        return 0

    kind = "dead_end" if subject.lower().startswith("revert") else "progress"
    vis = (
        "local_only"
        if policy.is_sensitive(subject, sha, git_scope, paths=(cwd, git_scope), git_common_dir=common_dir)
        else "normal"
    )
    try:
        store.append_trace(
            subject,
            kind=kind,
            actor_source="git",
            matter_id=target_matter.id,
            raw_ref=sha,
            scope_hint=git_scope,
            visibility=vis,
            idempotency_key=f"git-commit:{sha}",
            route_source=route_src,
        )
    except LedgerError:
        return 0
    return 0


def _run_hook_agent_stop(
    store: SqliteLedgerStore,
    *,
    cwd: str,
    binding_key: Optional[str],
    environ: Mapping[str, str],
) -> int:
    import subprocess

    git_scope = resolve_scope_hint(cwd, fallback_to_cwd=False, environ=environ)
    target, _src = route_trace_target(
        store,
        explicit_matter=None,
        binding_key=binding_key,
        git_scope=git_scope,
    )
    if target is None or not os.path.isfile(store.db_path):
        return 0

    try:
        st_proc = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if st_proc.returncode != 0 or not st_proc.stdout.strip():
        return 0

    now_ts = int(time.time())
    recent = [t for t in store.list_traces(matter_id=target.id, limit=20) if (now_ts - t.created_at) <= 1800]
    if recent:
        return 0

    sys.stderr.write(
        f"[lens] Unrecorded progress on active matter {target.code}: "
        f'record `lens trace "<outcome_or_next>" --kind progress` (or `--kind dead_end`) before stopping.\n'
    )
    return 2


_VALUE_OPTS = {
    "--topic": "topic",
    "--config": "config",
    "--db": "db",
    "--cwd": "cwd",
    "--session": "session",
    "--actor": "actor",
    "--scope": "scope",
    "--code": "code",
    "--ttl": "ttl",
    "--kind": "kind",
    "--matter": "matter",
    "--ref": "ref",
    "--idempotency-key": "idempotency_key",
    "--idem": "idempotency_key",
    "--outcome": "outcome",
    "--brief": "new_brief",
    "--next-action": "next_action",
    "--done-when": "done_when",
    "--resume-point": "resume_point",
    "--category": "category",
    "--group": "project_group",
    "--project": "project_group",
    "--occurred-at": "occurred_at",
    "--through": "through",
    "--brief-out": "brief_out",
    "--inbox-file": "inbox_file",
}

_LIST_VALUE_OPTS = {
    "--repo": "repos",
    "--repos": "repos",
}

_BOOL_OPTS = {
    "--changes": "changes",
    "--json": "as_json",
    "--no-session": "no_session",
    "--force-interactive": "force_interactive",
    "--pin": "pin",
    "--no-pin": "no_pin",
    "--unpin": "unpin",
    "--local-only": "local_only",
    "--curated": "curated",
    "--auto": "auto",
    "--force": "force",
    "--all": "include_all",
    "--keep-inbox": "keep_inbox",
    "--dry-run": "dry_run",
    "-h": "help",
    "--help": "help",
}


class _CliUsageError(Exception):
    pass


def _parse_fast_argv(tokens: Sequence[str]) -> Tuple[Optional[str], List[str], Dict[str, Any]]:
    opts: Dict[str, Any] = {
        "topic": None,
        "changes": False,
        "config": None,
        "db": None,
        "cwd": None,
        "session": None,
        "no_session": False,
        "force_interactive": False,
        "as_json": False,
        "pin": False,
        "no_pin": False,
        "unpin": False,
        "local_only": False,
        "curated": False,
        "actor": None,
        "scope": None,
        "repos": [],
        "code": None,
        "ttl": DEFAULT_SESSION_TTL_SECONDS,
        "kind": None,
        "matter": None,
        "ref": None,
        "idempotency_key": None,
        "outcome": None,
        "new_brief": None,
        "next_action": None,
        "done_when": None,
        "resume_point": None,
        "category": None,
        "project_group": None,
        "occurred_at": None,
        "auto": False,
        "force": False,
        "through": None,
        "include_all": False,
        "brief_out": None,
        "inbox_file": None,
        "keep_inbox": False,
        "dry_run": False,
        "help": False,
    }
    cmd: Optional[str] = None
    pos: List[str] = []
    idx = 0
    n = len(tokens)
    raw_after_dd = False

    while idx < n:
        tok = tokens[idx]
        idx += 1
        if raw_after_dd:
            pos.append(tok)
            continue
        if tok == "--":
            raw_after_dd = True
            continue
        if tok in _BOOL_OPTS:
            opts[_BOOL_OPTS[tok]] = True
            continue
        if tok.startswith("--") and "=" in tok:
            flag, val = tok.split("=", 1)
            if flag in _LIST_VALUE_OPTS:
                opts[_LIST_VALUE_OPTS[flag]].append(val)
                continue
            if flag not in _VALUE_OPTS:
                raise _CliUsageError(f"Unknown option: {flag}")
            dest = _VALUE_OPTS[flag]
            opts[dest] = int(val) if dest == "ttl" else val
            continue
        if tok in _LIST_VALUE_OPTS:
            if idx >= n:
                raise _CliUsageError(f"Missing value for option: {tok}")
            opts[_LIST_VALUE_OPTS[tok]].append(tokens[idx])
            idx += 1
            continue
        if tok in _VALUE_OPTS:
            if idx >= n:
                raise _CliUsageError(f"Missing value for option: {tok}")
            val = tokens[idx]
            idx += 1
            dest = _VALUE_OPTS[tok]
            try:
                opts[dest] = int(val) if dest == "ttl" else val
            except ValueError as exc:
                raise _CliUsageError(f"Invalid integer for {tok}: {val!r}") from exc
            continue
        if tok.startswith("-"):
            raise _CliUsageError(f"Unknown option: {tok}")
        if cmd is None:
            cmd = tok
        else:
            pos.append(tok)

    return cmd, pos, opts


def cli_main(argv: Optional[Sequence[str]] = None, *, environ: Optional[Mapping[str, str]] = None) -> int:
    env = os.environ if environ is None else environ
    raw_tokens = list(argv) if argv is not None else sys.argv[1:]

    try:
        cmd, pos, opts = _parse_fast_argv(raw_tokens)
    except _CliUsageError as exc:
        sys.stderr.write(f"Error: {exc}\n{_USAGE_TEXT}")
        return 2

    if opts["help"]:
        sys.stdout.write(_USAGE_TEXT)
        return 0
    if not cmd or cmd not in LEDGER_SUBCOMMANDS:
        sys.stderr.write(_USAGE_TEXT)
        return 2

    as_json = bool(opts["as_json"])
    eff_cwd = os.path.realpath(os.path.expanduser(str(opts["cwd"]))) if opts["cwd"] else os.path.realpath(os.getcwd())

    store: Optional[SqliteLedgerStore] = None
    try:
        cfg_ov = opts["config"]
        policy = load_policy_overlay(cfg_ov, environ=env)
        if opts["topic"] is not None or opts["changes"]:
            if cmd != "brief" or pos or (opts["changes"] and opts["topic"] is not None):
                sys.stderr.write("Use brief with either --topic TEXT or --changes.\n")
                return 2
            from lens_data.matter_ledger.context_brief import build_context
            try:
                context = build_context(eff_cwd, opts["topic"], env, policy)
            except (OSError, ValueError) as exc:
                if as_json:
                    _emit_json({"ok": False, "error": "context_unavailable", "message": str(exc)})
                else:
                    print(f"Cannot check local context: {exc}", file=sys.stderr)
                return 1
            if as_json:
                _emit_json(context)
            else:
                print(context["brief_text"])
            return 0
        db_ov = opts["db"] if opts["db"] else policy.custom_db_path
        xdg = resolve_xdg_paths(env, config_path_override=cfg_ov, db_path_override=db_ov)
        store = SqliteLedgerStore(xdg.db_path, keep_open=True)

        if cmd == "init":
            res = store.init_schema()
            res["config_dir"] = xdg.config_dir
            res["data_dir"] = xdg.data_dir
            res["config_loaded"] = policy.loaded
            if as_json:
                _emit_json(res)
            else:
                state_lbl = "Initialized" if res["created"] else "Verified existing"
                print(f"{state_lbl} ledger at {res['db_path']} (WAL)")
            return 0

        binding_key = resolve_session_binding_key(
            env,
            explicit_session=opts["session"],
            no_session=bool(opts["no_session"]),
        )
        default_actor = (env.get("LENS_ACTOR", "").strip() or "human").lower()

        if cmd in ("seed", "trace"):
            muted, mute_reason = is_subagent_or_background_muted(
                env,
                force_interactive=bool(opts["force_interactive"]),
            )
            if muted:
                if as_json:
                    _emit_json({"ok": True, "muted": True, "reason": mute_reason})
                return 0

        if cmd in ("seed", "fold") and str(opts["resume_point"] or "").lower().startswith(("session://", "conversation://")):
            verify_raw_ref(opts["resume_point"], cwd=eff_cwd, environ=env)

        if cmd == "seed":
            if len(pos) != 1:
                sys.stderr.write("Error: `lens seed` requires exactly 1 <text> argument.\n")
                return 2
            seed_text = pos[0]
            actor = (opts["actor"] or default_actor).strip().lower() or "human"
            git_scope = resolve_scope_hint(eff_cwd, fallback_to_cwd=False, environ=env)
            _gd, common_dir = resolve_git_dirs(eff_cwd, environ=env)
            raw_scope = opts["scope"]
            eff_scope = raw_scope.strip() if isinstance(raw_scope, str) and raw_scope.strip() else git_scope
            repos_json = _encode_repos_arg(opts["repos"], primary_scope=eff_scope, environ=env)
            is_sens = bool(opts["local_only"]) or policy.is_sensitive(
                seed_text,
                opts["next_action"],
                opts["done_when"],
                opts["category"],
                opts["project_group"],
                eff_scope,
                repos_json,
                paths=(eff_cwd, eff_scope, *opts["repos"]),
                git_common_dir=common_dir,
            )
            matter = store.seed_matter(
                seed_text,
                actor_source=actor,
                is_pinned=bool(opts["pin"]),
                is_grounded=True,
                visibility="local_only" if is_sens else "normal",
                scope_hint=eff_scope,
                done_when=opts["done_when"],
                resume_point=opts["resume_point"],
                category=opts["category"],
                project_group=opts["project_group"],
                next_action=opts["next_action"],
                repos_json=repos_json,
                curated=True,
                code=opts["code"],
            )
            bound_rec = None
            if matter.status_gate == "active" and binding_key:
                bound_rec = store.bind_session(binding_key, matter.id)
            if as_json:
                _emit_json(
                    {
                        "ok": True,
                        "matter": matter.to_dict(),
                        "bound_session": bound_rec.binding_key if bound_rec else None,
                    }
                )
            else:
                pin_tag = " [PINNED]" if matter.is_pinned else ""
                vis_tag = " [LOCAL_ONLY]" if matter.visibility == "local_only" else ""
                print(f"Seeded {matter.code} ({matter.status_gate}){pin_tag}{vis_tag}: {matter.seed_text}")
            return 0

        if cmd == "focus":
            if len(pos) != 1:
                sys.stderr.write("Error: `lens focus` requires <code>.\n")
                return 2
            if sum(1 for k in ("pin", "no_pin", "unpin") if opts[k]) > 1:
                sys.stderr.write("Error: --pin, --no-pin, and --unpin are mutually exclusive.\n")
                return 2
            code_arg = pos[0]
            existing = store.get_matter(code_arg)
            if existing is None:
                raise LedgerError("ERR_MATTER_NOT_FOUND", f"Matter not found: {code_arg}")
            if opts["unpin"]:
                updated = store.update_gate(existing.code, is_pinned=False)
                if binding_key:
                    cur_b = store.get_active_binding(binding_key)
                    if cur_b and cur_b.matter_id == updated.id:
                        store.clear_session_binding(binding_key)
                if as_json:
                    _emit_json({"ok": True, "matter": updated.to_dict(), "unpinned": True})
                else:
                    print(f"Unpinned {updated.code}: {updated.seed_text}")
                return 0

            if existing.status_gate == "resolved":
                raise LedgerError("ERR_MATTER_RESOLVED", f"Cannot focus resolved matter {existing.code}")
            target_pin = False if opts["no_pin"] else True
            updated = store.update_gate(
                existing.code,
                status_gate="active",
                is_pinned=target_pin,
                wake_condition=None,
            )
            bound_rec = store.bind_session(binding_key, updated.id, ttl_sec=int(opts["ttl"])) if binding_key else None
            warning = _ungrounded_directive(updated.code) if updated.is_grounded == 0 else None
            if as_json:
                _emit_json(
                    {
                        "ok": True,
                        "matter": updated.to_dict(),
                        "bound_session": bound_rec.binding_key if bound_rec else None,
                        "ungrounded_warning": warning,
                    }
                )
            else:
                pin_lbl = " [PINNED]" if updated.is_pinned else ""
                print(f"Focused {updated.code}{pin_lbl}: {updated.current_brief or updated.seed_text}")
                if warning:
                    print(warning)
            return 0

        if cmd == "unfocus":
            cleared = store.clear_session_binding(binding_key) if binding_key else False
            if as_json:
                _emit_json({"ok": True, "cleared": cleared, "binding_key": binding_key})
            else:
                print("Cleared session focus binding." if cleared else "No active session binding.")
            return 0

        if cmd == "trace":
            if len(pos) != 1 or not opts["kind"]:
                sys.stderr.write("Error: `lens trace \"<summary>\" --kind <kind>` is required.\n")
                return 2
            kind_val = str(opts["kind"]).strip().lower()
            if kind_val not in VALID_TRACE_KINDS:
                sys.stderr.write(f"Error: --kind must be one of {VALID_TRACE_KINDS}, got {opts['kind']!r}.\n")
                return 2
            summary_arg = pos[0]
            verified_ref = verify_raw_ref(opts["ref"], cwd=eff_cwd, environ=env)
            git_scope = resolve_scope_hint(eff_cwd, fallback_to_cwd=False, environ=env)
            _gd, common_dir = resolve_git_dirs(eff_cwd, environ=env)
            target_matter, route_src = route_trace_target(
                store,
                explicit_matter=opts["matter"],
                binding_key=binding_key,
                git_scope=git_scope,
            )
            eff_scope = git_scope if git_scope is not None else (eff_cwd if target_matter is None else None)
            is_sens = bool(opts["local_only"]) or policy.is_sensitive(
                summary_arg,
                opts["next_action"],
                verified_ref,
                eff_scope,
                paths=(eff_cwd, eff_scope, verified_ref),
                git_common_dir=common_dir,
            )
            actor = (opts["actor"] or default_actor).strip().lower() or "human"
            occ_ts = int(opts["occurred_at"]) if opts["occurred_at"] and str(opts["occurred_at"]).isdigit() else None
            res_t = store.append_trace(
                summary_arg,
                kind=kind_val,
                actor_source=actor,
                matter_id=target_matter.id if target_matter else None,
                raw_ref=verified_ref,
                scope_hint=eff_scope,
                visibility="local_only" if is_sens else "normal",
                idempotency_key=opts["idempotency_key"],
                occurred_at=occ_ts,
                route_source=route_src,
                next_action=opts["next_action"],
                curated=True,
            )
            refreshed_matter = (
                store.get_matter(res_t.trace.matter_id)
                if (res_t.trace.matter_id and (as_json or target_matter is None))
                else target_matter
            )
            if as_json:
                _emit_json(
                    {
                        "ok": True,
                        "created": res_t.created,
                        "route_source": res_t.route_source,
                        "trace": res_t.trace.to_dict(),
                        "matter": refreshed_matter.to_dict() if refreshed_matter else None,
                    }
                )
            else:
                tgt_lbl = refreshed_matter.code if refreshed_matter else "UNASSIGNED_BUFFER"
                noop_lbl = " (idempotent no-op)" if not res_t.created else ""
                print(f"Trace {res_t.trace.id[:10]} -> {tgt_lbl} [{res_t.trace.kind}]{noop_lbl}: {res_t.trace.summary}")
            return 0

        if cmd == "attach":
            if len(pos) != 2:
                sys.stderr.write("Error: `lens attach <trace_prefix> <code>` requires 2 arguments.\n")
                return 2
            attached = store.attach_trace(pos[0], pos[1])
            parent = store.get_matter(attached.matter_id) if attached.matter_id else None
            if as_json:
                _emit_json(
                    {
                        "ok": True,
                        "trace": attached.to_dict(),
                        "matter": parent.to_dict() if parent else None,
                    }
                )
            else:
                m_lbl = parent.code if parent else str(attached.matter_id)
                print(f"Attached trace {attached.id[:10]} -> {m_lbl}")
            return 0

        if cmd == "wait":
            if len(pos) != 2:
                sys.stderr.write("Error: `lens wait <code> \"<condition>\"` requires 2 arguments.\n")
                return 2
            is_sens = policy.is_sensitive(pos[1], paths=(eff_cwd,))
            updated = store.update_gate(
                pos[0],
                is_pinned=False,
                wake_condition=pos[1],
                visibility="local_only" if is_sens else None,
            )
            if as_json:
                _emit_json({"ok": True, "matter": updated.to_dict()})
            else:
                print(f"Waiting {updated.code} (unpinned) until: {updated.wake_condition}")
            return 0

        if cmd == "resolve":
            if len(pos) < 1 or len(pos) > 2 or not opts["outcome"]:
                sys.stderr.write("Error: `lens resolve <code> --outcome <achieved|falsified|dropped> [note]` required.\n")
                return 2
            outcome_val = str(opts["outcome"]).strip().lower()
            if outcome_val not in VALID_OUTCOMES:
                sys.stderr.write(f"Error: --outcome must be one of {VALID_OUTCOMES}, got {opts['outcome']!r}.\n")
                return 2
            existing = store.get_matter(pos[0])
            if existing is None:
                raise LedgerError("ERR_MATTER_NOT_FOUND", f"Matter not found: {pos[0]}")
            verified_ref = verify_raw_ref(opts["ref"], cwd=eff_cwd, environ=env)
            note = pos[1].strip() if len(pos) == 2 else ""
            if note:
                git_scope = resolve_scope_hint(eff_cwd, fallback_to_cwd=False, environ=env)
                _gd, common_dir = resolve_git_dirs(eff_cwd, environ=env)
                is_sens = policy.is_sensitive(
                    note,
                    verified_ref,
                    git_scope,
                    paths=(eff_cwd, git_scope, verified_ref),
                    git_common_dir=common_dir,
                )
                close_kind = "dead_end" if outcome_val == "falsified" else "progress"
                actor = (opts["actor"] or default_actor).strip().lower() or "human"
                store.append_trace(
                    note,
                    kind=close_kind,
                    actor_source=actor,
                    matter_id=existing.id,
                    raw_ref=verified_ref,
                    scope_hint=git_scope,
                    visibility="local_only" if is_sens else "normal",
                    route_source="resolve_note",
                    curated=True,
                )
            resolved = store.update_gate(
                existing.code,
                status_gate="resolved",
                outcome=outcome_val,
                is_pinned=False,
                wake_condition=None,
            )
            store.clear_bindings_for_matter(resolved.id)
            if as_json:
                _emit_json({"ok": True, "matter": resolved.to_dict()})
            else:
                print(f"Resolved {resolved.code} [{resolved.outcome}]: {resolved.current_brief or resolved.seed_text}")
            return 0

        if cmd == "brief":
            payload = build_brief_payload(store, cwd=eff_cwd, binding_key=binding_key, environ=env)
            if as_json:
                _emit_json(payload)
            else:
                print(payload["brief_text"])
            return 0

        if cmd == "fold":
            target_code = pos[0] if pos else None
            if not target_code:
                git_scope = resolve_scope_hint(eff_cwd, fallback_to_cwd=False, environ=env)
                routed, _src = route_trace_target(
                    store,
                    explicit_matter=None,
                    binding_key=binding_key,
                    git_scope=git_scope,
                )
                if routed is None:
                    raise LedgerError("ERR_NO_ACTIVE_MATTER", "Pass explicit matter code or focus an active matter first")
                target_code = routed.code

            preview = store.fold_matter(target_code)
            is_auto = bool(opts["auto"])
            synth_brief: Optional[str] = opts["new_brief"]
            if synth_brief is None and is_auto and preview.delta_traces:
                facts = [t for t in preview.delta_traces if t.actor_source not in ("git", "hook", "import") and t.kind in ("progress", "grounding", "blocker")]
                synth_brief = max(facts, key=lambda t: (t.occurred_at or t.created_at, t.id)).summary if facts else (preview.matter.current_brief or preview.matter.seed_text)

            next_act_arg: Any = opts["next_action"] if opts["next_action"] is not None else ...
            done_arg: Any = opts["done_when"] if opts["done_when"] is not None else ...
            resume_arg: Any = opts["resume_point"] if opts["resume_point"] is not None else ...
            cat_arg: Any = opts["category"] if opts["category"] is not None else ...
            grp_arg: Any = opts["project_group"] if opts["project_group"] is not None else ...
            repos_arg: Any = (
                (_encode_repos_arg(opts["repos"], primary_scope=preview.matter.scope_hint, environ=env) or "")
                if opts["repos"]
                else ...
            )
            if (
                synth_brief is not None
                or next_act_arg is not ...
                or done_arg is not ...
                or resume_arg is not ...
                or cat_arg is not ...
                or grp_arg is not ...
                or repos_arg is not ...
            ):
                is_sens = policy.is_sensitive(
                    synth_brief,
                    opts["next_action"],
                    opts["done_when"],
                    opts["resume_point"],
                    opts["category"],
                    opts["project_group"],
                    repos_arg if isinstance(repos_arg, str) else None,
                    paths=(eff_cwd, opts["resume_point"], *opts["repos"]),
                )
                should_lock = not is_auto and (
                    synth_brief is not None
                    or next_act_arg is not ...
                    or done_arg is not ...
                    or resume_arg is not ...
                )
                folded = store.fold_matter(
                    target_code,
                    new_brief=synth_brief,
                    next_action=next_act_arg,
                    done_when=done_arg,
                    resume_point=resume_arg,
                    category=cat_arg,
                    project_group=grp_arg,
                    repos_json=repos_arg,
                    lock_brief=True if should_lock else None,
                    is_auto=is_auto,
                    force=bool(opts["force"]),
                    curated=True,
                    through_trace_id=opts["through"],
                    visibility="local_only" if is_sens else None,
                )
            else:
                folded = preview

            if as_json:
                _emit_json(
                    {
                        "ok": True,
                        "updated": folded.updated,
                        "skipped_locked": folded.skipped_locked,
                        "matter": folded.matter.to_dict(),
                        "delta_count": len(folded.delta_traces),
                        "delta_traces": [t.to_dict() for t in folded.delta_traces],
                    }
                )
            else:
                if folded.updated:
                    print(
                        f"Folded {folded.matter.code} (cursor={folded.matter.folded_trace_id or 'none'}): "
                        f"{folded.matter.current_brief or folded.matter.next_action or folded.matter.seed_text}"
                    )
                else:
                    print(
                        f"Matter {folded.matter.code} has {len(folded.delta_traces)} unfolded trace(s) "
                        f"since {folded.matter.folded_trace_id or 'origin'}."
                    )
                    for tr in folded.delta_traces:
                        print(f"  - {tr.id} [{tr.kind}] {tr.summary}")
            return 0

        if cmd == "matters":
            profs = store.query_profile(
                include_resolved=bool(opts["include_all"]),
                include_sunk_proposed=bool(opts["include_all"]),
            )
            if as_json:
                _emit_json({"ok": True, "matters": [p.to_dict() for p in profs]})
            else:
                if not profs:
                    print("No matching matters.")
                for p in profs:
                    tags = [p.status_gate]
                    if p.outcome:
                        tags.append(p.outcome)
                    if p.is_pinned:
                        tags.append("pinned")
                    if not p.is_grounded:
                        tags.append("UNGROUNDED")
                    if p.visibility == "local_only":
                        tags.append("local_only")
                    print(
                        f"{p.code} [{','.join(tags)}] {p.display_title} "
                        f"(traces={p.trace_count}, pushes={p.human_pushes}, dead_ends={p.dead_ends_hit}, "
                        f"sessions={p.total_sessions}, age={p.age_days}d, idle={p.idle_days}d)"
                    )
            return 0

        if cmd == "import-legacy":
            try:
                from .sync import import_legacy_ledger
            except ImportError:
                from sync import import_legacy_ledger  # type: ignore[no-redef]

            src_path = pos[0] if pos else policy.legacy_import_path
            if not src_path:
                raise LedgerError(
                    "ERR_IMPORT_SOURCE_MISSING",
                    "Specify CSV/JSON path on CLI or set [legacy_import] source_path in config.toml",
                )
            imp_res = import_legacy_ledger(store, src_path, policy=policy)
            if as_json:
                _emit_json(imp_res)
            else:
                print(
                    f"Imported {imp_res['imported_count']} matter(s) "
                    f"(ungrounded active: {imp_res['ungrounded_active_count']}, "
                    f"resolved: {imp_res['resolved_count']}, local_only: {imp_res['local_only_count']}, "
                    f"skipped: {imp_res['skipped_count']})."
                )
            return 0

        if cmd == "sync-cloud":
            try:
                from .sync import sync_cloud_mailbox
            except ImportError:
                from sync import sync_cloud_mailbox  # type: ignore[no-redef]

            sync_res = sync_cloud_mailbox(
                store,
                policy=policy,
                brief_output_path=opts["brief_out"],
                inbox_path=opts["inbox_file"],
                keep_inbox=bool(opts["keep_inbox"]),
                dry_run=bool(opts["dry_run"]),
            )
            if as_json:
                _emit_json(sync_res)
            else:
                if sync_res["brief"]["output_path"]:
                    print(
                        f"Synced cloud mailbox: drained {sync_res['inbox']['created_count']} new inbox trace(s), "
                        f"wrote sanitized brief to {sync_res['brief']['output_path']} "
                        f"(normal={sync_res['brief']['normal_count']}, airgapped={sync_res['brief']['local_only_count']})."
                    )
                else:
                    sys.stdout.write(sync_res["brief"]["markdown"])
            return 0

        if cmd == "hook":
            if len(pos) != 1 or pos[0] not in ("post-commit", "agent-stop"):
                sys.stderr.write("Error: `lens hook <post-commit|agent-stop>` required.\n")
                return 2
            if pos[0] == "post-commit":
                return _run_hook_post_commit(store, policy, cwd=eff_cwd, binding_key=binding_key, environ=env)
            return _run_hook_agent_stop(store, cwd=eff_cwd, binding_key=binding_key, environ=env)

        sys.stderr.write(_USAGE_TEXT)
        return 2
    except (LedgerError, PolicyConfigError, RefVerificationError) as exc:
        code = getattr(exc, "code", exc.__class__.__name__)
        msg = getattr(exc, "message", str(exc))
        if as_json:
            _emit_json({"ok": False, "error": code, "message": msg})
        else:
            print(f"Error [{code}]: {msg}", file=sys.stderr)
        return 1
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    sys.exit(cli_main())
