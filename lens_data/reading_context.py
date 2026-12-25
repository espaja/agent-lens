"""Private reading layouts and full conversation navigation. No inference or archive writes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess

from . import recent_work as recent
from .session_archive import linked_matters, read_messages, sources
from .schema import parse_iso_timestamp, scrub_sensitive_text


def checked_plan(home):
    path = recent.plan_path(home)
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 3_000_000:
        raise ValueError("No readable plan")
    raw = path.read_bytes()
    plan = json.loads(raw)
    recent.validate(plan)
    return plan, hashlib.sha256(raw).hexdigest()


def overview(home: Path):
    """Keep local layouts separate. A failed layout never takes the facts down with it."""
    if not recent.plan_path(home).exists():
        return recent.project(home)
    plan, revision = checked_plan(home)
    result = recent.project(home, plan)
    result["revision"] = revision
    path = recent.plan_path(home).with_name("recent-work.a2ui.json")
    try:
        if not path.exists():
            return result
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 512_000:
            raise ValueError("Invalid layout file")
        wire = json.loads(path.read_bytes(), parse_constant=lambda _: None)
        if (not isinstance(wire, dict) or wire.get("revision") != revision
                or not isinstance(wire.get("messages"), list) or len(wire["messages"]) > 600):
            raise ValueError("Layout does not match this revision")
        # The renderer additionally validates each tree against the local catalog
        # and the exact data paths. No wire message is executed on the server.
        result["layouts"] = wire["messages"]
    except (OSError, ValueError, RecursionError, UnicodeError):
        result["layoutUnavailable"] = True
    return result


def conversation(home: Path, *, revision: str, token: str, sid: str, turn: int):
    """Reopen only a cited local session. Resolve its file through native discovery.

    The citation must still identify the exact visible question/reply in the pinned
    time window, even when paging through other turns in the same conversation.
    """
    plan, current = checked_plan(home)
    if revision != current or not (0 < turn <= 2**31 - 1):
        raise ValueError("Invalid reading or turn")
    ref = plan["refs"].get(token)
    if not ref or not sid or sid != ref["sid"] or not ref.get("fingerprint"):
        raise ValueError("Unrecognized reference")
    for source in sources(home):
        if source.system or source.id != sid:
            continue
        try:
            rows, auto, malformed = read_messages(source)
        except (ValueError, OSError, UnicodeError, subprocess.SubprocessError):
            continue
        if auto:
            continue
        anchor = next((r for r in recent._turns(rows, plan["start"], plan["end"])
                       if r[0] == ref["turn"]), None)
        if (not anchor or anchor[1] != ref["timestamp"] or recent._fingerprint(*anchor) != ref["fingerprint"]
                or not any(recent._excerpt(s) for s in anchor[2:])):
            raise ValueError("Source changed")
        pages = [dict(turn=index, role=role, body=body, stamp=stamp)
                 for index, role, body, stamp in rows if turn <= index < turn + 20]
        if not pages or pages[0]["turn"] != turn:
            raise ValueError("Missing turn")
        title = source.title or next((body for _, role, body, _ in rows if role == "user"), "")
        item = dict(id=sid, app=source.app, title=scrub_sensitive_text(" ".join(title.split())[:160]),
                    turns=max(r[0] for r in rows), partial=int(bool(source.inline) and source.app != "T3 Code"),
                    summaries=int(source.app == "Trae CN"), system=0,
                    updated=max((parse_iso_timestamp(r[3]) or 0 for r in rows), default=0))
        try:
            links = linked_matters(home, sid)
        except (OSError, ValueError, sqlite3.Error):
            links = []
        context = [dict(title=m["title"], change=e["text"], item=m["id"])
                   for group in plan["projects"] for m in group["items"]
                   for e in m["events"] if token in e["refs"]]
        return dict(ready=True, item=item, messages=pages, first=turn, anchor=ref["turn"],
                    context=context, links=links, malformed=malformed)
    raise ValueError("Source unavailable")
