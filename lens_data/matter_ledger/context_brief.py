"""Opt-in local brief. Repository notes, Git observations and user words stay separate."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from ..checkup.scanners import _run_git_ro
from ..decision_recall import clean as _clean, notes as _notes, select as _select
from .policy import resolve_git_dirs

_LIMIT = 24
_GAPS = {
    "antigravity_index": ("Antigravity index unavailable", "Antigravity 索引不可用"),
    "codex_index": ("Codex index unavailable", "Codex 索引不可用"),
    "git_history": ("Git history unavailable", "Git 历史不可用"),
    "session_limit": ("latest 24 sessions only", "仅查最近 24 个会话"),
    "size_limit": ("96 MiB read budget", "已达 96 MiB 读取预算"),
    "policy": ("policy excludes local excerpts", "本地策略限制摘录"),
    "unsupported_source": ("unsupported record format", "有不支持的记录格式"),
    "source_unavailable": ("unreadable records", "部分记录无法读取"),
    "unverified_scope": ("unverified workspace", "部分会话无法确认项目归属"),
    "changed_or_partial": ("changed or partial records", "部分记录有变动或不完整"),
}


def _git(directory, *args):
    raw, error = _run_git_ro(str(directory), ["--no-replace-objects", "--literal-pathspecs", *args])
    if error or raw is None:
        raise ValueError("Git data unavailable")
    return raw


def _changed(root):
    raw = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all",
               "--no-renames", "--ignore-submodules=all")
    return {os.fsdecode(row[3:]) for row in raw.split(b"\0") if row}


def _history(root, terms, paths):
    raw = _git(root, "log", "-200", "--no-notes", "--no-show-signature", "--no-decorate",
               "--no-patch", "--no-color", "--format=%H%x09%s", "HEAD", "--", *paths)
    matches = []
    for line in raw.splitlines():
        commit, _, subject = line.decode("utf-8", "replace").partition("\t")
        if any(t in subject.casefold() for t in terms) and re.fullmatch(r"[a-f0-9]{40,64}", commit):
            matches.append(dict(commit=commit, subject=_clean(subject)))
            if len(matches) == 3:
                break
    return matches


def _project_ids(home, root, current, gaps):
    from ..session_archive import _find_codex_state_db
    from ..session_store import SessionStore, classify_session_row

    candidates = []
    db = _find_codex_state_db(home / ".codex")
    if db and not db.is_symlink():
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as con:
                sql = """SELECT id,updated_at FROM threads WHERE cwd=? AND source IN ('vscode','cli')
                         ORDER BY updated_at DESC LIMIT ?"""
                candidates.extend((int(ts), "codex:" + sid) for sid, ts in con.execute(sql, (str(root), _LIMIT+2))
                                  if sid and sid != current and ts)
        except (sqlite3.Error, ValueError, TypeError):
            gaps.add("codex_index")
    else:
        gaps.add("codex_index")
    errors = []
    connected, rows = SessionStore(home_dir=home)._query_db_rows(_had_err_out=errors)
    if not connected or any(errors):
        gaps.add("antigravity_index")
    for sid, row in rows.items():
        if (row.get("workspace_uris") == [root.as_uri()] and not row.get("nesting_depth")
                and not row.get("parent_conversation_id") and classify_session_row(row)[0] == "human"):
            candidates.append((int(row["mtime"]), sid))
    if len(candidates) > _LIMIT:
        gaps.add("session_limit")
    return sorted(candidates, reverse=True)[:_LIMIT]


def _turns(home, root, terms, current, policy, gaps):
    from ..recent_work import _excerpt
    from ..session_archive import _find_native_source, read_messages

    matches = []
    count = 0
    remaining = 96 * 1024 * 1024
    for stamp, sid in _project_ids(home, root, current, gaps):
        try:
            src = _find_native_source(home, sid)
            if (not src or src.system or src.inline or src.path.suffix != ".jsonl"
                    or src.path.resolve() != src.path or home not in src.path.parents):
                gaps.add("unsupported_source")
                continue
            before = src.path.stat()
            if sid.startswith("codex:"):
                with src.path.open("rb") as fh:
                    first = json.loads(fh.readline(1024 * 1024))
                meta = first.get("payload") if isinstance(first, dict) else None
                if (not isinstance(meta, dict) or first.get("type") != "session_meta"
                        or meta.get("id") != sid[6:] or meta.get("cwd") != str(root)
                        or meta.get("source") not in ("vscode", "cli")):
                    gaps.add("unverified_scope")
                    continue
            if before.st_size > remaining:
                gaps.add("size_limit")
                continue
            remaining -= before.st_size
            rows, auto, malformed = read_messages(src, verify_source=True)
            after = src.path.stat()
            if auto:
                continue
            if malformed or (before.st_ino, before.st_ctime_ns) != (after.st_ino, after.st_ctime_ns):
                gaps.add("changed_or_partial")
                continue
        except (OSError, ValueError, RecursionError, sqlite3.Error):
            gaps.add("source_unavailable")
            continue
        count += 1
        users = [(turn, _excerpt(text)) for turn, role, text, _ in rows if role == "user"
                 and not policy.is_sensitive_text(text)]
        hits = [(i, t, body) for i, (t, body) in enumerate(users) if any(k in body.casefold() for k in terms)]
        if not hits:
            continue
        # Prefer a session whose opening question and title concern this topic.
        # A later clarification may use a pronoun instead of repeating the keyword.
        i, turn, body = hits[-1]
        rank = (any(k in src.title.casefold() for k in terms), hits[0][1] == 1, min(len(hits), 3), stamp)
        # A long prompt can match outside its first paragraph. Scrub the
        # complete text before taking a window around the first occurrence.
        text = _clean(body, len(body)+128)
        folded = text.casefold()
        first = min((pos for term in terms if (pos := folded.find(term)) >= 0), default=0)
        if first > 110:
            text = "…" + text[max(0, first-48):]
        evidence = [{"turn": turn, "text": _clean(text, 145)}]
        if len(hits) > 1 and i+1 < len(users):
            nxt, reply = users[i+1]
            if nxt == turn+1 and 8 <= len(reply) <= 200:
                evidence.append({"turn": nxt, "text": _clean(reply, 145)})
        matches.append((rank, {"session": sid, "turns": evidence}))
    return count, [m for _, m in sorted(matches, key=lambda m: m[0], reverse=True)[:1]]


def _render(data, zh):
    lines = []
    for note in data["notes"]:
        lines.append(f'{note["source"]}  {note["decision"]}')
        lines.append("  " + ", ".join(note.get("changed") or note["paths"]))
        if note["missing"]:
            lines.append(("  未找到 " if zh else "  Missing ") + ", ".join(note["missing"]))
        if note.get("pitfall"):
            lines.append(("  曾遇到 · " if zh else "  Past issue · ") + note["pitfall"])
        lines.append(("  待验证 · " if zh else "  To verify · ") + note["check"])
    if not lines:
        lines.append("没有匹配的项目决定。" if zh else "No matching project decision on file.")
    for row in data["commits"]:
        lines.append(f'{row["commit"][:10]}  {row["subject"]}')
    if data["conversations"]:
        lines.append("用户侧片段 · 可能含转引或提问，请核对上下文" if zh else "User turn · verify quotes and prompts in context")
        for item in data["conversations"]:
            for turn in item["turns"]:
                lines.append(f'  session://{item["session"]}#turn={turn["turn"]}  {turn["text"]}')
    if data["gaps"]:
        lines.append(("范围不全 · " if zh else "Incomplete · ") +
                     ", ".join(_GAPS[g][int(zh)] for g in data["gaps"]))
    return "\n".join(lines)


def build_context(cwd, topic, env, policy):
    if topic is not None:
        topic = topic.strip()
        if not 2 <= len(topic) <= 80 or not topic.isprintable():
            raise ValueError("Use 2 to 80 printable characters for the topic")
    root = Path(os.fsdecode(_git(cwd, "rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve()
    zh = any("\u3400" <= c <= "\u9fff" for c in (topic or "")) or env.get("LANG", "").startswith("zh")
    changes = _changed(root) if topic is None else set()
    notes = list(_select(_notes(root, zh), topic, changes))
    gaps = set()
    commits, conversations, scanned = [], [], 0
    if topic:
        terms = {topic.casefold()}
        for note in notes:
            # Keep aliases in both languages when a display name is renamed.
            tags = note["tags"]
            for ascii_only in (True, False):
                aliases = (t.casefold() for t in tags if t.isascii() == ascii_only)
                terms.update(list(dict.fromkeys(aliases))[:4])
        _, common = resolve_git_dirs(root)
        if policy.is_sensitive(topic, paths=[root], git_common_dir=common):
            gaps.add("policy")
        else:
            try:
                commits = _history(root, terms, [p for n in notes for p in n["paths"]])
            except ValueError:
                gaps.add("git_history")
            home = Path(env.get("HOME") or Path.home()).resolve()
            scanned, conversations = _turns(home, root, terms, env.get("CODEX_THREAD_ID"), policy, gaps)
    data = dict(ok=True, notes=notes, commits=commits, conversations=conversations, scanned=scanned,
                changedCount=len(changes), gaps=sorted(gaps))
    return {**data, "brief_text": _render(data, zh)}
