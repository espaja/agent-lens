"""Local, incremental conversation archive. Native agent stores are always read-only."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from contextlib import closing, ExitStack
from datetime import datetime
from pathlib import Path
from typing import Iterator, NamedTuple

from .external_sessions import _find_codex_state_db, _is_noise_user_text, _extract_pi_sid_from_filename
from .matter_ledger.policy import resolve_xdg_paths
from .schema import scrub_sensitive_text, parse_iso_timestamp
from .session_store import SessionStore


class Source(NamedTuple):
    id: str
    app: str
    path: Path
    title: str = ""
    system: bool = False
    updated: int = 0
    inline: tuple = ()
    first_question: str = ""
    parts: tuple[Path, ...] = ()


def archive_path(home: Path) -> Path:
    return Path(resolve_xdg_paths(dict(os.environ, HOME=str(home))).data_dir) / "conversations.db"


def _prune_backups(path: Path, *, keep: int = 3) -> None:
    """Retain only the newest timestamped `.bak` snapshots for `path`."""
    candidates = sorted(
        (
            p
            for p in path.parent.glob(f"{path.stem}.[0-9]*-*.bak")
            if p.is_file() and not p.is_symlink()
        ),
        key=lambda p: p.name,
        reverse=True,
    )
    for stale in candidates[max(1, keep) :]:
        try:
            stale.unlink()
        except OSError:
            continue


def snapshot_backup(path: Path) -> Path:
    dest = path.with_suffix(f".{datetime.now():%Y%m%d-%H%M%S-%f}.bak")
    dest.touch(mode=0o600, exist_ok=False)
    with closing(read_native(path)) as src, closing(sqlite3.connect(dest)) as dst:
        src.backup(dst)
    _prune_backups(path)
    return dest


def read_native(path: Path):
    # Closed WAL databases can be read without creating sidecars in the source directory.
    params = "?mode=ro" if Path(str(path) + "-wal").exists() else "?mode=ro&immutable=1"
    return sqlite3.connect(path.as_uri() + params, uri=True)


def sources(home: Path) -> Iterator[Source]:
    codex = home / ".codex"
    meta = {}
    db = _find_codex_state_db(codex)
    if db:
        with closing(read_native(db)) as con:
            columns = {r[1] for r in con.execute("pragma table_info(threads)")}
            if "id" in columns:
                fields = ",".join(
                    k if k in columns else "NULL"
                    for k in ("id", "name", "title", "source", "updated_at", "first_user_message")
                )
                for sid, name, title, origin, updated, first in con.execute(f"SELECT {fields} FROM threads"):
                    meta[sid] = (
                        name or title or "",
                        "subagent" in str(origin) or origin == "exec",
                        int(updated or 0),
                        first,
                    )
    seen = set()
    for folder in ("sessions", "archived_sessions"):
        for path in (codex / folder).rglob("*.jsonl*"):
            if not path.name.endswith((".jsonl", ".jsonl.zst")):
                continue
            stem = path.name.split(".jsonl")[0]
            sid = (
                stem[-36:]
                if stem.startswith("rollout-") and len(stem) >= 44
                else stem.removeprefix("rollout-")
            )
            seen.add("codex:" + sid)
            info = meta.get(sid, ("", False, 0, ""))
            yield Source("codex:" + sid, "Codex", path, *info[:3], first_question=info[3] or "")
    for sid, (title, system, updated, first) in meta.items():
        if "codex:" + sid not in seen and first:
            yield Source("codex:" + sid, "Codex", db, title, system, updated, (("user", first, ""),))
    apps = home / "Library/Application Support"
    for path in apps.glob("Claude*/local-agent-mode-sessions/*/*/*/.claude/projects/*/*.jsonl"):
        yield Source("claude:" + path.stem, "Claude", path)
    for path in (home / ".codem/sessions").glob("*/*.jsonl"):
        yield Source("codem:" + path.stem, "CodeM", path)
    for path in (home / ".claude/projects").rglob("*.jsonl"):
        seen.add("claude:" + path.stem)
        yield Source("claude:" + path.stem, "Claude", path, system="subagents" in path.parts)
    for path in (home / ".pi/agent/sessions").rglob("*.jsonl"):
        yield Source("pi:" + _extract_pi_sid_from_filename(path), "Pi", path)
    # Trae CN exports dated summaries even when the original conversation is
    # unavailable. Keep dates together and distinguish these from quoted turns.
    summaries: dict[str, list[Path]] = {}
    for path in (home / ".trae-cn/memory/projects").glob("*/*/session_memory_*.jsonl"):
        if path.is_file() and not path.is_symlink():
            summaries.setdefault(path.stem.removeprefix("session_memory_"), []).append(path)
    for sid, parts in summaries.items():
        parts.sort(key=lambda p: p.parent.name)
        yield Source("trae-summary:" + sid, "Trae CN", parts[0], parts=tuple(parts[1:]))
    t3 = home / ".t3/userdata/statev2.sqlite"
    if t3.is_file():
        with closing(read_native(t3)) as con:
            if con.execute(
                "SELECT 1 FROM sqlite_master WHERE name='orchestration_v2_projection_threads'"
            ).fetchone():
                for tid, title in con.execute(
                    "SELECT thread_id,title FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL"
                ):
                    if tid.replace("import:claudeAgent:", "claude:").removeprefix("import:") in seen:
                        continue
                    msgs = tuple(
                        (r, json.loads(data).get("text", ""), stamp)
                        for r, data, stamp in con.execute(
                            "SELECT role,payload_json,created_at FROM orchestration_v2_projection_messages WHERE thread_id=? ORDER BY created_at,rowid",
                            (tid,),
                        )
                    )
                    if msgs:
                        yield Source("t3:" + tid, "T3 Code", t3, title, inline=msgs)
    store = SessionStore(home_dir=home)
    _, _, roots, rows, _, _ = store._build_session_index([], include_system=True)
    human = {s["id"] for s in roots if s["sessionKind"] == "human"}
    transcripts = set()
    for app, brain in store._discover_brain_roots():
        for path in brain.glob("*/.system_generated/logs/transcript.jsonl"):
            sid = path.parents[2].name
            transcripts.add(sid)
            row = rows.get(sid, {})
            yield Source(
                sid,
                "Antigravity CLI" if app.endswith("-cli") else "Antigravity",
                path,
                row.get("title") or "",
                sid not in human,
                int(row.get("mtime") or 0),
            )

    # An interrupted agent can leave a native conversation with a first
    # question but no exported transcript. Do not parse internal tool steps.
    for sid, row in rows.items():
        if sid in transcripts or not row.get("from_db"):
            continue
        app = row.get("source_app") or "antigravity"
        path = store.gemini_dir / app / "conversations" / (sid + ".db")
        if path.is_file():
            preview = (row.get("preview") or "").strip()
            if _is_noise_user_text(preview) or preview.startswith("<SYSTEM_MESSAGE>"):
                preview = ""
            yield Source(
                sid,
                "Antigravity CLI" if app.endswith("-cli") else "Antigravity",
                path,
                row.get("title") or "",
                sid not in human,
                int(row.get("mtime") or 0),
                (("user", preview, ""),),
            )


def lines(path: Path) -> Iterator[bytes]:
    if path.suffix != ".zst":
        with path.open("rb") as stream:
            yield from stream
        return
    binary = shutil.which("zstd") or "/opt/homebrew/bin/zstd"
    with subprocess.Popen(
        [binary, "-dc", "--", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as proc:
        assert proc.stdout
        yield from proc.stdout
        if proc.wait():
            raise OSError("Could not decompress conversation")


def message_text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "\n".join(
        p["text"]
        for p in content
        if isinstance(p, dict)
        and p.get("type") in ("text", "input_text", "output_text")
        and isinstance(p.get("text"), str)
    ).strip()


def read_summaries(source: Source):
    entries = {}
    malformed = 0
    for part in (source.path, *source.parts):
        for line in lines(part):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("message_id"), str):
                    raise ValueError()
                stamp = datetime.fromisoformat(str(row.get("message_summary_time"))).astimezone().isoformat()
                entries[row["message_id"]] = (stamp, row)
            except (ValueError, UnicodeError):
                malformed += 1
    messages = []
    turn = 0
    for stamp, row in sorted(entries.values(), key=lambda item: item[0]):
        parts = []
        for field in ("intent", "outcome", "actions", "learned"):
            content = row.get(field)
            if isinstance(content, list):
                content = "\n".join("- " + item for item in content if isinstance(item, str) and item)
            if isinstance(content, str) and content.strip():
                parts.append((field, scrub_sensitive_text(content.strip())))
        if parts:
            turn += 1
            messages.extend((turn, role, body, stamp) for role, body in parts)
    return messages, False, malformed


def codex_input(body: str) -> tuple[str, str]:
    """Decode native input envelopes. Keep explicit actions, never injected context."""
    if body.startswith(
        (
            "<recommended_plugins>",
            "<codex_internal_context",
            "<user_instructions>",
            "<codex_delegation>",
            "<in-app-browser-context",
            "<external_codex_",
            "<app-context>",
            "<permissions ",
            "<environment_context>",
            "<external_browser_tabs>",
            "<heartbeat>",
            "<goal_context>",
        )
    ):
        return "", ""
    if body.startswith("<send_user_message_question_reply>"):
        try:
            replies = json.loads(body.partition(">")[2].rpartition("</")[0])
        except ValueError:
            return "", ""
        if not isinstance(replies, list):
            return "", ""
        return "user", "\n\n".join(
            f"{item.get('question', '')}\n{item['answer']}".strip()
            for item in replies
            if isinstance(item, dict) and isinstance(item.get("answer"), str)
        )
    for outer, inner, role in (
        ("skill", "name", "skill"),
        ("user_shell_command", "command", "command"),
        ("realtime_delegation", "input", "user"),
        ("user_action", "action", "user"),
    ):
        if body.startswith(f"<{outer}>"):
            return role, body.partition(f"<{inner}>")[2].partition(f"</{inner}>")[0].strip()
    if "## My request for Codex:" in body:
        body = body.split("## My request for Codex:", 1)[1].strip()
    if "</image>" in body:
        body = re.sub(r"<image\b[^>]*>\s*</image>", "", body).strip()
        if not body:
            return "attachment", "image"
    return "user", body


_READ_MESSAGES_CACHE_LOCK = threading.Lock()
_READ_MESSAGES_CACHE: dict[tuple, tuple[tuple, bool, int]] = {}
_MAX_READ_MESSAGES_CACHE = 256


def _source_file_cache_key(source: Source) -> tuple | None:
    if source.inline:
        return None
    paths = (source.path, *source.parts)
    sigs = []
    for p in paths:
        try:
            st = os.stat(str(p))
            sigs.append((str(p), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            return None
    return (source.app, bool(source.system), tuple(sigs))


def read_messages(source: Source):
    """Select visible text only. Never ingest system prompts, reasoning or tool payloads."""
    cache_key = _source_file_cache_key(source)
    if cache_key is not None:
        with _READ_MESSAGES_CACHE_LOCK:
            hit = _READ_MESSAGES_CACHE.get(cache_key)
        if hit is not None:
            return list(hit[0]), hit[1], hit[2]

    if source.app == "Trae CN":
        res_rows, res_auto, res_bad = read_summaries(source)
        if cache_key is not None and res_bad == 0:
            with _READ_MESSAGES_CACHE_LOCK:
                if len(_READ_MESSAGES_CACHE) >= _MAX_READ_MESSAGES_CACHE:
                    _READ_MESSAGES_CACHE.pop(next(iter(_READ_MESSAGES_CACHE)), None)
                _READ_MESSAGES_CACHE[cache_key] = (tuple(res_rows), res_auto, res_bad)
        return res_rows, res_auto, res_bad
    messages = list(source.inline)
    posts = []
    fallback = []
    malformed = 0
    system = source.system
    pending_final = False
    for line in () if source.inline else lines(source.path):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            malformed += 1
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        stamp = str(event.get("timestamp") or event.get("created_at") or "")
        role, body = "", ""
        target = messages
        if source.app == "Codex":
            data = event.get("payload") or {}
            if not isinstance(data, dict):
                continue
            # Some Codex versions write a compaction note as a final message
            # immediately before the matching checkpoint, without task_complete.
            if kind == "compacted" and pending_final and messages:
                last = messages[-1]
                if last[0] == "assistant" and last[1][:96] in str(data.get("message") or ""):
                    messages.pop()
                    if fallback and fallback[-1][:2] == last[:2]:
                        fallback.pop()
            if kind != "token_usage_record" and data.get("type") != "token_count":
                pending_final = False
            if kind == "message":
                role = event.get("role")
                body = message_text(event.get("content"))
            elif kind == "session_meta":
                system |= "subagent" in str(data.get("source"))
            elif kind == "response_item" and data.get("type") == "message":
                role = data.get("role")
                body = message_text(data.get("content"))
                pending_final = bool(role == "assistant" and body and data.get("phase") == "final_answer")
            elif kind == "event_msg" and data.get("type") in ("user_message", "agent_message"):
                role = "user" if data["type"] == "user_message" else "assistant"
                body = message_text(data.get("message"))
                target = fallback
        elif source.app == "CodeM":
            stamp = str(event.get("at") or "")
            if kind == "user_message":
                role, body = "user", message_text(event.get("content"))
            elif kind == "assistant_text":
                role, body = "assistant", message_text(event.get("text"))
        elif source.app in ("Claude", "Pi"):
            if kind not in ("user", "assistant", "message"):
                continue
            data = event.get("message")
            if not isinstance(data, dict):
                continue
            role = data.get("role", kind)
            body = message_text(data.get("content"))
        elif kind == "USER_INPUT":
            role = "user"
            body = message_text(event.get("content"))
            if "<USER_REQUEST>" in body:
                body = body.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0].strip()
        elif kind == "PLANNER_RESPONSE":
            role = "assistant"
            body = message_text(event.get("content"))
            for call in event.get("tool_calls") or ():
                if (
                    isinstance(call, dict)
                    and call.get("name") == "post_message"
                    and isinstance(call.get("args"), dict)
                ):
                    text = message_text(call["args"].get("text"))
                    if text.startswith('"') and text.endswith('"'):
                        try:
                            text = json.loads(text)
                        except ValueError:
                            text = text.strip('"')
                    if text:
                        posts.append(("assistant", text, stamp))
        if role not in ("user", "assistant") or not body:
            continue
        if role == "user" and source.app == "Codex":
            role, body = codex_input(body)
            if not body:
                continue
        if role == "assistant" and source.app == "Codex":
            if body.endswith("</oai-mem-citation>"):
                body = body.rpartition("<oai-mem-citation>")[0].rstrip() or body
            if body.startswith("<heartbeat>"):
                if "<decision>NOTIFY</decision>" not in body:
                    continue
                body = body.partition("<message>")[2].partition("</message>")[0].strip()
            if body.startswith("<proposed_plan>") and body.endswith("</proposed_plan>"):
                body = body.removeprefix("<proposed_plan>").removesuffix("</proposed_plan>").strip()
            if not body:
                continue
        if role == "user" and (
            _is_noise_user_text(body)
            or body.startswith(
                (
                    "<environment_",
                    "<turn_aborted",
                    "<subagent_notification",
                    "<SYSTEM_MESSAGE>",
                    "<local-command",
                    "<task-notification>",
                )
            )
        ):
            continue
        target.append((role, body, stamp))
    # Codex often repeats the same visible event in two formats. Preserve
    # repeated prompts from different turns and legacy messages in mixed files.
    if fallback:
        from collections import Counter

        available = Counter((r, b) for r, b, _ in messages)
        for role, body, stamp in fallback:
            if available[role, body]:
                available[role, body] -= 1
            else:
                messages.append((role, body, stamp))
        messages.sort(key=lambda m: m[2])
    if source.system and posts:
        messages.extend(posts)
        messages.sort(key=lambda m: m[2])
    turn = 0
    result = []
    for role, body, stamp in messages:
        if (
            role not in ("user", "assistant", "skill", "command", "attachment")
            or not isinstance(body, str)
            or not body.strip()
        ):
            continue
        if role != "assistant":
            turn += 1
        result.append((max(1, turn), role, scrub_sensitive_text(body), stamp))
    first = next((body.lower() for _, role, body, _ in result if role == "user"), "")
    automated = first.startswith(
        (
            "automation:",
            "<heartbeat>",
            "a previous agent produced",
            "reply with exact",
            "you are the agent lens flywheel",
            "you are executing agent lens flywheel",
        )
    )
    is_auto = system or automated or not turn
    if cache_key is not None and malformed == 0:
        with _READ_MESSAGES_CACHE_LOCK:
            if len(_READ_MESSAGES_CACHE) >= _MAX_READ_MESSAGES_CACHE:
                _READ_MESSAGES_CACHE.pop(next(iter(_READ_MESSAGES_CACHE)), None)
            _READ_MESSAGES_CACHE[cache_key] = (tuple(result), is_auto, malformed)
    return result, is_auto, malformed


_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations(
 id TEXT PRIMARY KEY, app TEXT NOT NULL, title TEXT NOT NULL, updated INTEGER NOT NULL,
 system INTEGER NOT NULL, turns INTEGER NOT NULL, fingerprint TEXT NOT NULL, malformed INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS recent ON conversations(system,updated DESC);
CREATE TABLE IF NOT EXISTS messages(
 session TEXT NOT NULL REFERENCES conversations(id), pos INTEGER NOT NULL, turn INTEGER NOT NULL,
 role TEXT NOT NULL, body TEXT NOT NULL, stamp TEXT NOT NULL, PRIMARY KEY(session,pos)
);
"""


def _open_backup(path: Path, stack: ExitStack) -> sqlite3.Connection:
    """Commit only the records being replaced, before the archive transaction commits."""
    dest = path.with_suffix(f".{datetime.now():%Y%m%d-%H%M%S-%f}.bak")
    dest.touch(mode=0o600, exist_ok=False)
    _prune_backups(path)
    backup = stack.enter_context(closing(sqlite3.connect(dest)))
    stack.enter_context(backup)
    backup.executescript(_SCHEMA)
    return backup


def sync_archive(home: Path) -> dict:
    path = archive_path(home)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    inventory = {}
    failures = []
    for source in sources(home):
        if source.path.is_symlink() or not source.path.is_file():
            continue
        try:
            stat = source.path.stat()
            parts = []
            for part in source.parts:
                part_stat = part.stat()
                parts.append((part.parent.name, part_stat.st_mtime_ns, part_stat.st_size))
        except OSError:
            failures.append(source.id)
            continue
        metadata = (source.app, source.title, source.system, source.inline)
        if parts:
            metadata += (parts,)
        digest = hashlib.sha256(json.dumps(metadata, ensure_ascii=False).encode()).hexdigest()
        version = 6 if source.app == "Codex" else 4
        key = (
            f"{version}:{digest}:{stat.st_mtime_ns}:{stat.st_size}"
            if not source.inline
            else f"inline:{digest}"
        )
        if source.id not in inventory or stat.st_mtime_ns > inventory[source.id][2].st_mtime_ns:
            inventory[source.id] = source, key, stat
    with closing(sqlite3.connect(path, timeout=30)) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(_SCHEMA)
        with con, ExitStack() as backups:
            con.execute("BEGIN IMMEDIATE")
            known = dict(con.execute("SELECT id,fingerprint FROM conversations"))
            empty = {r[0] for r in con.execute("SELECT id FROM conversations WHERE turns=0")}
            retry = {r[0] for r in con.execute("SELECT id FROM conversations WHERE malformed>0")}
            changes = [
                v
                for sid, v in inventory.items()
                if known.get(sid, "").removeprefix("partial:") != v[1]
                or sid in retry
                or (sid in empty and v[0].first_question)
            ]
            backup = None
            updated_count = 0
            for source, key, stat in changes:
                try:
                    messages, system, bad = read_messages(source)
                except OSError:
                    failures.append(source.id)
                    continue
                if bad:
                    failures.append(source.id)
                    if source.id in known:
                        continue
                if not messages and source.first_question and not _is_noise_user_text(source.first_question):
                    messages = [(1, "user", scrub_sensitive_text(source.first_question), "")]
                    system = source.system
                    key = "partial:" + key
                first = next((m[2] for m in messages if m[1] in ("user", "intent")), "")
                title = " ".join(scrub_sensitive_text(source.title or first).split())[:160]
                if not title and system and messages:
                    title = (
                        source.app + " · " + datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
                    )
                updated = int(
                    next((ts for m in reversed(messages) if (ts := parse_iso_timestamp(m[3]))), 0)
                    or source.updated
                    or stat.st_mtime
                )
                if updated > 10**10:
                    updated //= 1000
                info = (
                    source.id,
                    source.app,
                    title,
                    updated,
                    int(system),
                    messages[-1][0] if messages else 0,
                )
                if source.id in known:
                    old = con.execute("SELECT * FROM conversations WHERE id=?", (source.id,)).fetchone()
                    rows = con.execute(
                        "SELECT turn,role,body,stamp FROM messages WHERE session=? ORDER BY pos", (source.id,)
                    ).fetchall()
                    # An application can touch the same transcript without new activity.
                    if old[:3] == info[:3] and old[4:6] == info[4:6] and rows == messages and old[7] == bad:
                        con.execute("UPDATE conversations SET fingerprint=? WHERE id=?", (key, source.id))
                        continue
                    if backup is None:
                        backup = _open_backup(path, backups)
                    backup.execute("INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?)", old)
                    backup.executemany(
                        "INSERT INTO messages VALUES(?,?,?,?,?,?)",
                        ((source.id, i, *m) for i, m in enumerate(rows)),
                    )
                    con.execute("DELETE FROM messages WHERE session=?", (source.id,))
                updated_count += 1
                con.execute("INSERT OR REPLACE INTO conversations VALUES(?,?,?,?,?,?,?,?)", (*info, key, bad))
                con.executemany(
                    "INSERT INTO messages VALUES(?,?,?,?,?,?)",
                    ((source.id, i, *m) for i, m in enumerate(messages)),
                )
        return dict(
            found=len(inventory),
            updated=updated_count,
            failures=failures,
            counts=con.execute(
                "SELECT app,count(*),sum(turns>0),sum(system=0),sum(malformed) FROM conversations GROUP BY app"
            ).fetchall(),
            messages=con.execute(
                "SELECT count(*) FROM messages WHERE role IN ('user','assistant')"
            ).fetchone()[0],
            summaries=con.execute(
                "SELECT coalesce(sum(turns),0) FROM conversations WHERE app='Trae CN'"
            ).fetchone()[0],
        )


def lookup(home: Path, ids: list[str]) -> dict:
    path = archive_path(home)
    if not path.exists() or not ids:
        return {}
    with closing(read_native(path)) as con:
        con.row_factory = sqlite3.Row
        return {
            row["id"].lower(): dict(row)
            for row in con.execute(
                "SELECT id,app,title,updated,turns FROM conversations WHERE id IN ("
                + ",".join("?" for _ in ids)
                + ")",
                ids,
            )
        }


def linked_matters(home: Path, sid: str) -> list:
    from .matter_ledger.http_api import _open_store_and_policy, _reviewed

    store, _, path = _open_store_and_policy(home)
    if not os.path.isfile(path):
        return []
    links = []
    with closing(read_native(Path(path))) as con:
        refs = con.execute(
            """
            SELECT DISTINCT id,code,seed_text,ref FROM (
                SELECT m.id,m.code,m.seed_text,t.raw_ref AS ref FROM traces t JOIN matters m ON m.id=t.matter_id
                UNION SELECT id,code,seed_text,resume_point FROM matters
            ) WHERE ref IN (:session, :conversation)
                OR instr(ref, :session || '#turn=')=1
                OR instr(ref, :conversation || '#turn=')=1
        """,
            {"session": "session://" + sid, "conversation": "conversation://" + sid},
        )
        for mid, code, title, ref in refs:
            index = ref.partition("#turn=")[2]
            links.append(
                _reviewed(
                    {"code": code, "displayTitle": title, "turn": int(index) if index.isdigit() else None},
                    store.read_copy(mid),
                    {"displayTitle": "title"},
                )
            )
    return links


def browse(
    home: Path,
    *,
    query: str = "",
    system: bool = False,
    app: str = "",
    offset: int = 0,
    sid: str = "",
    turn: int = 1,
) -> dict:
    path = archive_path(home)
    if not path.exists():
        return {"ready": False, "items": [], "total": 0, "apps": []}
    with closing(read_native(path)) as con:
        con.row_factory = sqlite3.Row
        if sid:
            item = con.execute(
                "SELECT id,app,title,updated,turns,system,(app!='T3 Code' AND (fingerprint LIKE 'inline:%' OR fingerprint LIKE 'partial:%')) AS partial, (app='Trae CN') AS summaries FROM conversations WHERE id=?",
                (sid,),
            ).fetchone()
            if not item:
                return {"ready": True, "item": None}
            first = max(1, min(turn, item["turns"]))
            rows = con.execute(
                "SELECT turn,role,body,stamp FROM messages WHERE session=? AND turn>=? AND turn<? ORDER BY pos",
                (sid, first, first + 20),
            )
            return {
                "ready": True,
                "item": dict(item),
                "first": first,
                "messages": [dict(r) for r in rows],
                "links": linked_matters(home, sid),
            }
        params = {"system": int(system), "app": app, "q": query.strip().lower(), "offset": max(0, offset)}
        match = "NULL"
        where = "system=:system AND (:app='' OR app=:app) AND turns>0"
        if params["q"]:
            match = "(SELECT min(turn) FROM messages WHERE session=c.id AND instr(lower(body),:q)>0)"
            where += " AND (instr(lower(title),:q)>0 OR hit IS NOT NULL)"
        rows = con.execute(
            f"""SELECT id,app,title,updated,turns,(app='Trae CN') AS summaries,{match} AS hit,count(*) OVER() AS total
                              FROM conversations c WHERE {where} ORDER BY updated DESC,id LIMIT 60 OFFSET :offset""",
            params,
        ).fetchall()
        apps = [
            r[0]
            for r in con.execute(
                "SELECT DISTINCT app FROM conversations WHERE system=? AND turns>0 ORDER BY app",
                (int(system),),
            )
        ]
        return {
            "ready": True,
            "items": [dict(r) for r in rows],
            "total": rows[0]["total"] if rows else 0,
            "apps": apps,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="backread sync-sessions", description="Import local conversation text into a private archive")
    parser.add_argument("--dry-run", action="store_true", help="Count available sources without writing")
    if parser.parse_args().dry_run:
        from collections import Counter

        print(json.dumps(Counter({s.id: s.app for s in sources(Path.home())}.values())))
    else:
        report = sync_archive(Path.home())
        print(json.dumps(report, ensure_ascii=False))
        raise SystemExit(int(bool(report["failures"])))
