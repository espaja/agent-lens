"""Read-only projection of a local synthesis onto its native session turns.

The plan contains localized claims and pointers, never the underlying conversations.
New activity is not evidence for a claim until a new plan explicitly cites it.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time

from .matter_ledger.goal_replay import PRIVATE_TOPIC
from .matter_ledger.replay import redact
from .matter_ledger.replay_model import EXCLUDE, SENSITIVE
from .schema import parse_iso_timestamp
from .session_archive import archive_path, read_messages, read_native, sources


def plan_path(home: Path) -> Path:
    return archive_path(home).parent / "recent-work.json"


def _check(ok):
    if not ok:
        raise ValueError("Invalid recent-work plan")


def validate(plan):
    def copy(pair):
        _check(isinstance(pair, dict) and set(pair) == {"zh-CN", "en"})
        for phrase in pair.values():
            _check(isinstance(phrase, str) and 0 < len(phrase.strip()) <= 1600)
        return pair

    def stamp(n):
        _check(type(n) in (int, float) and 0 < n < 32503680000 and math.isfinite(n))
        return n

    def key(s):
        _check(isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9:._-]{1,120}", s))
        return s

    def some(values, limit):
        _check(isinstance(values, list) and 0 < len(values) <= limit)
        return values

    _check(isinstance(plan, dict) and set(plan) == {"version", "start", "end", "projects", "refs"})
    _check(type(plan["version"]) is int and plan["version"] == 1)
    start, end = stamp(plan["start"]), stamp(plan["end"])
    _check(0 < end - start <= 32 * 86400)
    refs = plan["refs"]
    _check(isinstance(refs, dict) and 0 < len(refs) <= 600)
    for token, ref in refs.items():
        key(token)
        _check(isinstance(ref, dict) and set(ref) <= {"sid", "turn", "timestamp", "fingerprint"})
        _check(isinstance(ref["sid"], str) and 0 < len(ref["sid"]) <= 300)
        _check(type(ref["turn"]) is int and 0 < ref["turn"] <= 2**31 - 1)
        _check(start <= stamp(ref["timestamp"]) <= end)
        if "fingerprint" in ref:
            _check(isinstance(ref["fingerprint"], str) and re.fullmatch("[0-9a-f]{64}", ref["fingerprint"]))
    used, seen, projects = set(), set(), []
    for group in some(plan["projects"], 60):
        _check(isinstance(group, dict) and set(group) == {"id", "title", "summary", "items"})
        gid = key(group["id"])
        _check(gid not in seen)
        seen.add(gid)
        items = []
        for item in some(group["items"], 50):
            _check(isinstance(item, dict) and set(item) == {"id", "title", "now", "boundary", "events"})
            mid = key(item["id"])
            _check(mid not in seen)
            seen.add(mid)
            events = []
            for event in some(item["events"], 80):
                _check(isinstance(event, dict) and set(event) == {"text", "refs"})
                tokens = some(event["refs"], 40)
                _check(all(key(t) in refs for t in tokens) and len(set(tokens)) == len(tokens))
                used.update(tokens)
                events.append(dict(text=copy(event["text"]), refs=sorted(tokens, key=lambda t: refs[t]["timestamp"]),
                                   at=max(refs[t]["timestamp"] for t in tokens)))
            items.append(dict(id=mid, title=copy(item["title"]), now=copy(item["now"]),
                              boundary=copy(item["boundary"]), events=sorted(events, key=lambda x: x["at"])))
        projects.append(dict(id=gid, title=copy(group["title"]), summary=copy(group["summary"]), items=items))
    _check(used == set(refs))
    return projects


def _excerpt(text):
    # Display text only. Never render native markup, links or tool results as HTML.
    clean = redact(text)
    lines = [line for line in clean.splitlines() if not SENSITIVE.search(line)
             and not EXCLUDE.search(line) and not PRIVATE_TOPIC.search(line)]
    value = "\n".join(lines).strip()
    if len(value) > 4500:
        return value[:3000] + "\n[…]\n" + value[-1400:]
    return value


def _turns(messages, start, end):
    grouped = defaultdict(list)
    for index, role, text, when in messages:
        ts = parse_iso_timestamp(when)
        if ts and start <= ts <= end and role in ("user", "assistant"):
            grouped[index].append((ts, role, text))
    for index, parts in grouped.items():
        parts.sort(key=lambda row: row[0])
        user = next((s for _, role, s in parts if role == "user"), "")
        if EXCLUDE.search(user) or PRIVATE_TOPIC.search(user) or user.startswith(
                ("<codex_delegation>", "<turn_aborted>", "<environment_context>", "Automation:", "<heartbeat>")):
            continue
        reply = next((s for _, role, s in reversed(parts) if role == "assistant"), "")
        yield index, parts[-1][0], user, reply


def _fingerprint(turn, ts, ask, reply):
    body = json.dumps([turn, ts, ask, reply], ensure_ascii=False)
    return hashlib.sha256(body.encode()).hexdigest()


def _archived_turns(home, refs, start, end):
    """Link only to matching archived content, even if an archive reused a turn number."""
    path = archive_path(home)
    found = {}
    if refs and path.exists():
        try:
            with closing(read_native(path)) as db:
                for r in refs.values():
                    pair = (r["sid"], r["turn"])
                    rows = db.execute(
                        "SELECT turn,role,body,stamp FROM messages WHERE session=? AND turn=? ORDER BY pos",
                        pair,
                    )
                    for row in _turns(rows, start, end):
                        found[pair] = _fingerprint(*row)
        except sqlite3.Error:
            return {}
    return found


def _week_start(now):
    return (datetime.fromtimestamp(now) - timedelta(days=6)).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp()


def _visible_sources(home, earliest, wanted, inventory, read, diagnostics):
    seen = set()
    for source in sources(home) if inventory is None else inventory:
        if source.system or source.id in seen:
            continue
        try:
            if source.id not in wanted and not source.inline:
                if max(source.updated, source.path.stat().st_mtime) < earliest:
                    continue
            rows, auto, bad = read(source)
        except (ValueError, OSError, UnicodeError, subprocess.SubprocessError):
            diagnostics["failed"] += 1
            continue
        if not auto:
            seen.add(source.id)
            diagnostics["malformed"] += bad
            yield source, rows


def prepare(home, *, now=None, inventory=None, read=read_messages):
    """Build a private, time-bounded source index for a subsequent offline synthesis."""
    now = time.time() if now is None else now
    start = _week_start(now)
    diagnostics = dict(failed=0, malformed=0)
    candidates = []
    for source, rows in _visible_sources(home, start, {}, inventory, read, diagnostics):
        for turn, ts, ask, reply in _turns(rows, start, now):
            question, answer = _excerpt(ask), _excerpt(reply)
            if question or answer:
                candidates.append(dict(
                    app=source.app, question=question, answer=answer,
                    ref=dict(sid=source.id, turn=turn, timestamp=ts,
                             fingerprint=_fingerprint(turn, ts, ask, reply)),
                ))
    candidates.sort(key=lambda c: (c["ref"]["timestamp"], c["ref"]["sid"], c["ref"]["turn"]))
    return dict(version=1, start=start, end=now, diagnostics=diagnostics,
                candidates={f"t{i}": row for i, row in enumerate(candidates, 1)})


def project(home, plan=None, *, now=None, inventory=None, read=read_messages, pin=False):
    """Join by session, turn, timestamp and content. Fail closed on a changed citation."""
    home = Path(home)
    now = time.time() if now is None else now
    rolling = _week_start(now)
    projects = validate(plan) if plan is not None else []
    start = plan["start"] if plan else rolling
    end = plan["end"] if plan else now
    _check(end <= now)
    refs = plan["refs"] if plan else {}
    wanted = defaultdict(dict)
    evidence = {}
    origins = {}
    for token, r in refs.items():
        origins.setdefault(r["sid"], len(origins) + 1)
        _check(r["turn"] not in wanted[r["sid"]])
        wanted[r["sid"]][r["turn"]] = token
        evidence[token] = dict(at=r["timestamp"], turn=r["turn"], origin=origins[r["sid"]], status="missing")
    archived = _archived_turns(home, refs, start, end)
    new = []
    diagnostics = dict(failed=0, malformed=0)
    # Keep later activity distinct. A Session may contribute to several matters.
    item_titles = {item["id"]: item["title"] for group in projects for item in group["items"]}
    by_session = defaultdict(set)
    for group in projects:
        for item in group["items"]:
            for event in item["events"]:
                for token in event["refs"]:
                    by_session[refs[token]["sid"]].add(item["id"])
    sessions, turns = set(), 0
    for source, rows in _visible_sources(home, min(start, rolling), wanted, inventory, read, diagnostics):
        for turn, ts, ask, reply in _turns(rows, start, end):
            if not (ask.strip() or reply.strip()):
                continue
            sessions.add(source.id)
            turns += 1
            token = wanted.get(source.id, {}).get(turn)
            if not token:
                continue
            ref = refs[token]
            stamp = _fingerprint(turn, ts, ask, reply)
            if ts != ref["timestamp"] or stamp != ref.get("fingerprint", stamp if pin else None):
                evidence[token]["status"] = "changed"
                continue
            if pin:
                ref["fingerprint"] = stamp
            question, answer = _excerpt(ask), _excerpt(reply)
            evidence[token] = dict(at=ts, turn=turn, app=source.app, sid=source.id, origin=origins[source.id],
                                   archived=archived.get((source.id, turn)) == stamp, question=question,
                                   answer=answer, status="ok" if question or answer else "hidden")
        # Later messages can complete an old turn, including a reply to an earlier question.
        later = list(_turns(rows, max(rolling, end) if plan else rolling, now))
        eligible = [v for v in later if (not plan or v[1] > end) and (v[2].strip() or v[3].strip())]
        if eligible:
            turn, ts, question, answer = max(eligible, key=lambda v: v[1])
            title = _excerpt(source.title) or next(
                (_excerpt(v[2]) for v in eligible if v[2] and _excerpt(v[2])), "")
            response = _excerpt(answer)
            if title or response:
                new.append(dict(
                    at=ts, sid=source.id, turn=turn, app=source.app, title=title[:120],
                    turns=len(eligible), reply=response[:320] + ("…" if len(response) > 320 else ""),
                    previous=[item_titles[mid] for mid in sorted(by_session[source.id])],
                ))
    for group in projects:
        for item in group["items"]:
            keys = {t for e in item["events"] for t in e["refs"]}
            item["sessions"] = len({refs[t]["sid"] for t in keys})
            item["incomplete"] = any(evidence[t]["status"] != "ok" for t in keys)
    return dict(start=start, end=end, asOf=now, projects=projects, evidence=evidence,
                sessions=len(sessions), turns=turns, citedSessions=len(origins), **diagnostics,
                later=sorted(new, key=lambda x: x["at"], reverse=True))


def load(home):
    path = plan_path(home)
    if not path.exists():
        return project(home)
    _check(path.is_file() and not path.is_symlink() and path.stat().st_size <= 3_000_000)
    return project(home, json.loads(path.read_text(encoding="utf-8")))


def _save(path, body):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="wb") as tmp:
        tmp.write(body)
    Path(tmp.name).replace(path)


def render_html(data):
    """Only a data-free shell goes into the build or through the Node process."""
    root = Path(__file__).resolve().parents[1]
    build = root / "scripts/export-recent.mjs"
    if build.is_file():
        template = subprocess.run(["node", str(build)], stdout=subprocess.PIPE, check=True).stdout
    else:
        template = (root / "web/dist/recent-work.template").read_bytes()
    marker = b"__BACKREAD_READING_JSON__"
    _check(template.count(marker) == 1)
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return template.replace(marker, payload.replace("<", r"\u003c").encode())


def main():
    parser = argparse.ArgumentParser(prog="backread recent", description="Read local highlights. No model or network call.")
    parser.add_argument("--prepare", type=Path, help="Write a private seven-day source index for offline synthesis")
    parser.add_argument("--plan", type=Path, help="Import a bilingual plan after checking all cited turns")
    parser.add_argument("--export", type=Path, help="Private offline HTML including cited excerpts")
    parser.add_argument("--replace", action="store_true", help="Replace an existing plan or HTML file")
    args = parser.parse_args()
    home = Path.home()
    path = plan_path(home)
    if args.prepare:
        if args.plan or args.export or args.replace:
            parser.error("Use --prepare on its own, with a new JSON file.")
        target = args.prepare
        if target.exists() or target.is_symlink() or target.suffix != ".json" or target.resolve() == path.resolve():
            parser.error("Choose a new .json file outside the installed plan.")
        packet = prepare(home)
        _save(target, json.dumps(packet, ensure_ascii=False).encode())
        print(len(packet["candidates"]), "candidate turns", packet["diagnostics"])
        return
    if args.export:
        _check(args.export.suffix.lower() == ".html" and not args.export.is_symlink())
        if args.export.exists() and not args.replace:
            parser.error("Export exists. Choose another path or pass --replace.")
    if args.plan:
        if path.exists() and not args.replace:
            parser.error("A plan is already present. Use --replace to change it.")
        _check(args.plan.stat().st_size <= 3_000_000)
        plan = json.loads(args.plan.read_text(encoding="utf-8"))
        data = project(home, plan, pin=True)
        _check(all(e["status"] == "ok" for e in data["evidence"].values()))
        body = json.dumps(plan, ensure_ascii=False).encode()
        _check(len(body) <= 3_000_000 and not path.is_symlink())
        if path.is_file():
            _save(path.with_suffix(".previous.json"), path.read_bytes())
        _save(path, body)
    elif args.export:
        from .reading_context import overview
        data = overview(home)
    else:
        data = load(home)
    if args.export:
        _save(args.export, render_html(data))
    print(len(data["projects"]), "groups,", data["sessions"], "sessions,", len(data["evidence"]), "citations")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, TypeError, KeyError):
        raise SystemExit("Invalid or stale plan. Check the schema, time window and cited source turns.")
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise SystemExit(f"Local read or export failed ({type(exc).__name__}). Check paths and the web build.")
