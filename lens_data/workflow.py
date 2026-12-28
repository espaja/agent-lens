"""Standalone read-only workflow adviser. No model, task runner or persistent state."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path, PurePosixPath
import sys
import time
import subprocess
from typing import Sequence

HOSTS = ("codex", "antigravity", "pi", "claude", "local")
KINDS = ("auto", "review", "debug", "deliver", "synthesize")
SIGNALS = ("independent", "risk", "repeat", "conflict", "blocked", "shared", "verify")


def area(name: bytes) -> str:
    path = PurePosixPath(os.fsdecode(name).lower())
    if path.suffix in (".md", ".rst", ".adoc"):
        return "docs"
    if "tests" in path.parts or path.name.startswith("test_") or ".test." in path.name:
        return "tests"
    if path.name in ("cmakelists.txt", "package.json", "pyproject.toml", "cargo.toml") or path.suffix == ".cmake":
        return "build"
    if path.suffix in (".h", ".hpp", ".proto", ".idl"):
        return "interface"
    if path.suffix in (".tsx", ".jsx", ".vue", ".css", ".swift", ".html"):
        return "ui"
    if path.suffix in (".py", ".js", ".ts", ".cc", ".cpp", ".c", ".go", ".rs", ".java"):
        return "code"
    return "other"


def scope(changes: dict | None = None, *, cwd=None) -> dict:
    """Summarize a trusted worktree without exposing paths or writing the index."""
    try:
        run = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "status",
             "--porcelain=v2", "--branch", "--no-ahead-behind", "--no-renames",
             "--ignore-submodules=dirty", "-z", "-uall", "--", ":/"],
            capture_output=True, check=True, timeout=8, cwd=cwd,
            env={**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                 "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"},
        )
        root = subprocess.run(
            ["git", "--no-optional-locks", "rev-parse", "--show-toplevel"],
            capture_output=True, check=True, timeout=4, cwd=cwd,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        ).stdout.removesuffix(b"\n")
        paths = hashlib.sha256(root)
        state = hashlib.sha256(run.stdout)
        areas = set()
        count = 0
        totals = dict(staged=0, unstaged=0, untracked=0, unresolved=0)
        for row in run.stdout.split(b"\x00"):
            if not row or row.startswith(b"# "):
                continue
            if row.startswith(b"? "):
                name = row[2:]
                state_label = "untracked"
                totals["untracked"] += 1
            elif row.startswith(b"1 "):
                fields = row.split(b" ", 8)
                xy, name = fields[1], fields[8]
                totals["staged"] += xy[0:1] != b"."
                totals["unstaged"] += xy[1:2] != b"."
                state_label = "deleted" if b"D" in xy else "staged" if xy[1:2] == b"." else "modified"
            elif row.startswith(b"u "):
                name = row.split(b" ", 10)[10]
                totals["unresolved"] += 1
                state_label = "conflict"
            else:
                raise ValueError("Unsupported status record")
            areas.add(area(name))
            if changes is not None:
                changes[os.fsdecode(name)] = state_label
            count += 1
            paths.update(b"\0" + name)
            try:
                st = os.lstat(os.path.join(root, name))
                state.update(str((st.st_size, st.st_mtime_ns, st.st_ctime_ns)).encode())
            except FileNotFoundError:
                state.update(b"missing")
        return dict(totals, files=count, areas=sorted(areas), stamp=paths.hexdigest()[:16] + "." + state.hexdigest()[:16])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        if changes is not None:
            changes.clear()
        return {"unavailable": True}


def advise(kind: str, signals: set[str], snapshot: dict | None, since: str | None, host: str, limit: int | None) -> dict:
    """Keep outcomes and authorization with the calling agent."""
    steps = []
    if snapshot and kind == "auto" and (
        snapshot.get("unresolved") or snapshot.get("files", 0) >= 10
        or len(set(snapshot.get("areas", [])) - {"docs", "tests", "other"}) > 1
        or since is not None
    ):
        kind = "review"
    result = {"kind": kind, "next": steps}
    if snapshot is not None:
        result["scope"] = snapshot
        if snapshot.get("unavailable"):
            steps.append("Git scope unavailable. Establish the relevant inputs directly. Do not infer a clean tree.")
        elif since:
            stamp = snapshot["stamp"]
            if stamp.split(".")[0] != since.split(".")[0]:
                steps.append("Path set or checkout changed. Identify added and removed scope, then check affected consumers.")
            elif stamp != since:
                steps.append("Same paths, changed state. Recheck the changed behavior and its nearest normal case.")
            else:
                steps.append("No metadata drift detected. This does not prove unchanged content or a passing check.")
        if snapshot.get("untracked"):
            steps.append("Include relevant new files after excluding unrelated or private material.")
        if snapshot.get("unresolved"):
            steps.append("Treat unresolved Git conflicts as blockers for integration.")
        if kind in ("review", "deliver"):
            areas = set(snapshot.get("areas", []))
            if {"ui", "code"} <= areas:
                steps.append("If connected, trace one changed contract through producer, UI and error state.")
            if areas & {"interface", "build"}:
                steps.append("Check affected consumers against the installed artifact, not just the source build.")
            if areas == {"docs"}:
                steps.append("Check changed claims against the owning source before scheduling new builds.")
    if "blocked" in signals:
        steps.append("Isolate the blocked outcome. Continue independent checks. Retry only when the missing prerequisite changes.")
    if "repeat" in signals:
        steps.append("Group recurring failures by violated invariant. Test boundary combinations and a normal control before another broad pass.")
    if "conflict" in signals:
        steps.append("Trace conflicting claims back to their original evidence and versions. Run only the check that distinguishes them.")
    if "verify" in signals:
        steps.append("Reproduce the old failure against the new revision. Reopen dependent checks if their inputs changed.")
    if "risk" in signals:
        steps.append("Challenge the highest-impact assumption with a counterexample independent of the author's explanation.")
    if "shared" in signals:
        steps.append("Serialize shared mutations, chronological state and measurements on the same resource.")
    if "independent" in signals:
        steps.append("Separate only independently verifiable outcomes. Give each its own evidence and stop condition.")
    if kind == "auto" and not signals and not limit and not (snapshot or {}).get("unavailable"):
        result["mode"] = "direct"
        steps.append("Handle one bounded task directly. Use the normal acceptance check.")
        return result
    result["mode"] = "adaptive"
    strategy = {
        "auto": "Choose the smallest check whose outcome can change the next action.",
        "review": "Map the actual diff and relevant callers to user-visible failure cases. Separate new findings from retests.",
        "debug": "Rank competing explanations and name a falsifier for each. Start with the cheapest discriminating observation.",
        "deliver": "Derive acceptance checks from affected interfaces, artifacts and consumers. Separate build, runtime and release evidence.",
        "synthesize": "Compare sources in time order. Investigate only disputed claims or missing evidence. Use one final editor.",
    }
    steps.append(strategy[kind])
    workers = delegation(kind, signals, snapshot) if limit is None else limit
    stamp = "none" if snapshot is None else snapshot.get("stamp", "unknown")
    code = ticket(host, workers, int(time.time()), stamp)
    result.update(workers=workers, ticket=code)
    result["execution"] = (
        (f"Delegate now to {workers} distinct read-only native subagent(s) if permitted. "
         "Assign separate, bounded questions from the actual scope. Mark each as a leaf: no delegation. "
         "Use clean context where possible. Request evidence and counterexamples. "
         if workers else "Work inline unless further evidence warrants independent readers. ")
        + "One writer. Do primary checks while readers work. Wait for all results. "
        "Independently reproduce consequential findings or have a different reader challenge them. "
        "Resolve disagreements, recheck changed inputs. Do not count approvals or shell jobs as workers. "
        f"Before replying invoke this same script with: close {code} "
        + ("--worker 'ID=OUTCOME' " * workers)
        + "--check 'CHECK and RESULT' --cross 'DISTINCT CHECK and RESULT'. "
        "Use actual child IDs or Codex agent paths. Never invent evidence. Fix gaps and retry. For unavailable workers, failed gates "
        "or other real blockers, finish safe checks, pass --blocked 'reason' and disclose partial coverage. "
        "Accounted means coverage reported, not that tests passed. No secrets."
    )
    return result


def delegation(kind: str, signals: set[str], snapshot: dict | None) -> int:
    if "independent" in signals or kind == "debug":
        return 2
    if kind == "review" and (snapshot or {}).get("files", 0) >= 10:
        return 2
    if kind == "review" or signals & {"risk", "repeat", "conflict"}:
        return 1
    return 0


def thread() -> str:
    return os.environ.get("CODEX_THREAD_ID", "")


def ticket(host: str, workers: int, started: int, stamp: str) -> str:
    # Guard against accidental reuse across projects or threads, not adversarial input.
    identity = json.dumps([host, thread() if host == "codex" else "", os.getcwd(), workers, started, stamp])
    return f"{host}:{workers}:{started}:{stamp}:" + hashlib.sha256(identity.encode()).hexdigest()[:12]


def turn_status(lines, began: float) -> str:
    status, turn = "incomplete", None
    for line in lines:
        if b'"event_msg"' not in line:
            continue
        row = json.loads(line)
        if row.get("type") != "event_msg":
            continue
        event = row["payload"]
        if datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp() < began:
            continue
        kind, key = event.get("type"), event.get("turn_id")
        if kind == "task_started":
            # Forked rollouts can re-stamp inherited rows at child creation.
            # The original turn start is retained in the payload (epoch seconds).
            original = event.get("started_at")
            if original is not None and float(original) < int(began):
                continue
            turn, status = key, "incomplete"
        elif kind in ("turn_aborted", "task_failed") and (not key or key == turn):
            turn, status = None, "interrupted"
        elif kind == "task_complete" and turn and key == turn and status == "incomplete":
            message = event.get("last_agent_message")
            status = "returned" if isinstance(message, str) and message.strip() else "empty"
    return status


def direct_workers(started: int) -> dict:
    """Inspect recent Codex metadata and lifecycle events for this thread's own workers."""
    sessions = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    days = {time.strftime("%Y/%m/%d", time.localtime(t)) for t in
            (started - 86400, started, started + 86400, time.time())}
    workers = {}
    for day in days:
        for path in (sessions / day).glob("rollout-*.jsonl"):
            try:
                if (path.is_symlink() or not path.is_file() or path.stat().st_mtime < started
                        or not path.resolve().is_relative_to(sessions.resolve())):
                    continue
                with path.open("rb") as f:
                    meta = json.loads(f.readline())["payload"]
                    source = meta.get("source")
                    sub = source.get("subagent") if isinstance(source, dict) else None
                    spawn = sub.get("thread_spawn") if isinstance(sub, dict) else None
                    if (not isinstance(spawn, dict) or spawn.get("parent_thread_id") != thread()
                            or meta.get("parent_thread_id", thread()) != thread()):
                        continue
                    began = datetime.fromisoformat(meta["timestamp"].replace("Z", "+00:00")).timestamp()
                    identity = meta["id"]
                    if began < started or not path.name.endswith(f"-{identity}.jsonl"):
                        continue
                    if identity in workers:
                        workers[identity] = ("", "ambiguous")
                        continue
                    workers[identity] = (spawn.get("agent_path"), "unavailable")
                    workers[identity] = (spawn.get("agent_path"), turn_status(f, began))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
    return workers


def evidence(value: str | None) -> str:
    clean = " ".join((value or "").casefold().split())
    if clean in {"check and result", "distinct check and result", "outcome", "result", "reason",
                 "todo", "pending", "n/a", "unknown", "none", "...", "tbd", "id"}:
        return ""
    return clean


def close(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="backread workflow close",
                                     description="Check coverage and return evidence. Never executes a task.")
    parser.add_argument("ticket")
    parser.add_argument("--worker", action="append", default=[], metavar="ID=OUTCOME")
    parser.add_argument("--cross", help="Independent challenge and observed result")
    parser.add_argument("--check", help="Primary validation and observed result")
    parser.add_argument("--recheck", metavar="STAMP=RESULT", help="Changed inputs rechecked at this stamp")
    parser.add_argument("--blocked", action="append", default=[], help="Explicit incomplete check or blocker")
    args = parser.parse_args(argv)
    try:
        host, count, start, baseline, _ = args.ticket.split(":")
        count, start = int(count), int(start)
        if host not in HOSTS or not 0 <= count <= 3 or not 0 <= time.time() - start <= 86400:
            raise ValueError
        if args.ticket != ticket(host, count, start, baseline):
            raise ValueError
    except ValueError:
        parser.error("Invalid, expired or unrelated ticket. Use the original host thread and working directory.")
    gaps, workers = [], {}
    native = host == "codex"
    children = direct_workers(start) if native and thread() else {}
    if native and not thread() and (count or args.worker):
        gaps.append("No parent thread ID available for Codex worker verification.")
    for value in args.worker:
        identity, _, outcome = value.partition("=")
        identity = identity.strip()
        if native and identity.startswith("/"):
            matches = [k for k, (path, _) in children.items() if path == identity]
            if len(matches) == 1:
                identity = matches[0]
        if not evidence(identity) or not evidence(outcome) or identity in workers:
            gaps.append("Each worker needs a distinct ID and a reported outcome.")
            continue
        status = children.get(identity, (None, "not-verified"))[1] if native else "host-reported"
        workers[identity] = status
        if status not in ("returned", "host-reported"):
            gaps.append(f"Worker {identity}: {status}. Wait for a real return or report the gap.")
    for identity in children.keys() - workers.keys():
        gaps.append(f"Unreported worker {identity} ({children[identity][1]}). Include its outcome.")
    if len(workers) < count:
        gaps.append(f"Expected {count} distinct worker results, received {len(workers)}.")
    check, cross = evidence(args.check), evidence(args.cross)
    if not check:
        gaps.append("Supply the main check with its observed outcome.")
    if not cross or cross == check:
        gaps.append("Supply a distinct cross-check with its observed outcome.")
    current = None
    if baseline != "none":
        info = scope()
        current = info.get("stamp")
        if not current or baseline == "unknown":
            gaps.append("Git scope could not be compared. Re-establish inputs.")
        elif current != baseline:
            stamp, _, detail = (args.recheck or "").partition("=")
            if stamp != current or not evidence(detail):
                change = "paths changed" if current.split(".")[0] != baseline.split(".")[0] else "same paths, state changed"
                gaps.append(f"{change}. Inspect the delta and repeat affected checks, then add --recheck '{current}=RESULT'.")
        if info.get("unresolved"):
            gaps.append("Unresolved Git conflicts.")
    status = "incomplete" if gaps else "blocked" if args.blocked else "accounted"
    print(json.dumps(dict(status=status, workers=workers, gaps=gaps, stamp=current,
                          blockers=args.blocked, checks="host-reported"), ensure_ascii=False))
    return 1 if gaps or args.blocked else 0


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["close"]:
        return close(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__, prog="backread workflow",
        epilog="Use close --help to reconcile results. Manage global instructions via backread workflow status, enable or disable. Writes require --apply.")
    parser.add_argument("kind", choices=KINDS, nargs="?", default="auto")
    parser.add_argument("signals", nargs="*", metavar="SIGNAL", help=", ".join(SIGNALS))
    parser.add_argument("--host", choices=HOSTS, default="codex" if thread() else "local")
    parser.add_argument("--workers", type=int, choices=range(4), help="Lead-selected independent reader count")
    parser.add_argument("--scope", action="store_true", help="Inspect Git metadata in a trusted checkout")
    parser.add_argument("--topic", action="append", default=[], help="Recall decisions using short, non-sensitive task keywords")
    parser.add_argument("--path", action="append", default=[], help="Recall by an intended repository-relative file")
    parser.add_argument("--since", help="Compare a previous scope stamp (implies --scope)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if not set(args.signals).issubset(SIGNALS):
        parser.error("signals must be drawn from " + ", ".join(SIGNALS))
    if args.since is not None:
        parts = args.since.split(".")
        if len(parts) != 2 or any(len(s) != 16 or set(s) - set("0123456789abcdef") for s in parts):
            parser.error("expected a scope stamp")
    topic = " ".join(t.strip() for t in args.topic)
    if args.topic and (len(topic.strip()) < 2 or len(topic)>240 or not topic.isprintable()):
        parser.error("Pass short task keywords, not a full prompt")
    if len(args.path)>20 or any(not p.strip() or Path(p).is_absolute() or ".." in Path(p).parts for p in args.path):
        parser.error("Use at most 20 repository-relative paths")
    changed = {}
    snapshot = scope(changed) if args.scope or args.since else None
    result = advise(args.kind, set(args.signals), snapshot, args.since, args.host, args.workers)
    if topic or args.path or snapshot is not None:
        from .decision_recall import explain, recall
        result["recall"] = recall(os.getcwd(), topic, [str(Path(p)) for p in args.path], changed,
                                  scope_failed=bool((snapshot or {}).get("unavailable")))
    if args.json:
        print(json.dumps(result))
    else:
        print(result["mode"], "/", result["kind"])
        if snapshot:
            print("Git:", " ".join(f"{k}={v}" for k, v in snapshot.items()))
        if "recall" in result:
            explain(result["recall"])
        for step in result["next"]:
            print("-", step)
        if "execution" in result:
            print(result["execution"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
