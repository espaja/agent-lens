"""Chronological replay from native sessions. No ledger or evaluation inputs."""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
from pathlib import Path

from ..schema import parse_iso_timestamp, scrub_sensitive_text

META = re.compile(
    r"agent[-_ ]?lens|matter[-_ ]?(?:sync|ledger)|人工回放|事项卡片|\bm-[a-f0-9]{4}\b|<system_reminder>|\bwrite-card\b",
    re.IGNORECASE,
)


def redact(text):
    text = scrub_sensitive_text(text)
    text = re.sub(
        r"(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)",
        "[private]",
        text,
    )
    text = re.sub(
        r"(?i)\b(?:https?|file|ssh|sidecar)://[^\s)）]+|[\w.+-]+@[\w.-]+|(?:/Users|/home)/[^\s/]+",
        "[private]",
        text,
    )
    text = re.sub(
        r"(?i)(?:\b(?:token|secret|password|passwd|api[_-]?key|authorization|cookie)\b|密码|密钥)\s*[:=：]\s*[^\n]+",
        "[private]",
        text,
    )
    text = re.sub(
        r"\b(?:sk-|ghp_|gho_|glpat-)[\w-]+|\b[\w-]{45,}\b|\b1\d{10}\b",
        "[private]",
        text,
    )
    return text.strip()


def collect(home, project, until, inventory=None):
    """Admit text from the first project mention forward. Never match on future titles."""
    from ..session_archive import read_messages, sources

    rows, stats, seen = [], collections.Counter(), set()
    for source in sources(home) if inventory is None else inventory:
        if (
            source.system
            or source.inline
            or source.app == "Trae CN"
            or source.id in seen
        ):
            continue
        try:
            messages, automated, malformed = read_messages(source)
        except (OSError, ValueError, UnicodeError):
            stats["unreadable"] += 1
            continue
        stats["malformed"] += malformed
        if automated:
            continue
        seen.add(source.id)
        active = False
        for pos, (turn, role, text, stamp) in enumerate(messages):
            ts = parse_iso_timestamp(stamp)
            if not ts or ts > until or role not in ("user", "assistant"):
                continue
            if META.search(text):
                stats["excludedThreads"] += 1
                break
            if project.casefold() in text.casefold():
                active = True
            if not active:
                continue
            clean = redact(text)
            if clean:
                rows.append((ts, source.id, pos, source.app, turn, role, clean))
    rows.sort()
    stats["sessions"] = len({row[1] for row in rows})
    stats["messages"] = len(rows)
    return rows, dict(stats)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def capture(path, project, until):
    if not project.strip() or not until:
        raise ValueError("A project name and an ISO cutoff are required")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    rows, stats = collect(Path.home(), project, until)
    if not rows:
        raise ValueError("No matching source messages")
    path.touch(exist_ok=False, mode=0o600)
    db = sqlite3.connect(path)
    with db:
        db.execute(
            "CREATE TABLE events(id INTEGER PRIMARY KEY, ts REAL, sid TEXT, pos INTEGER, app TEXT, turn INTEGER, role TEXT, body TEXT)"
        )
        db.executemany(
            "INSERT INTO events(ts,sid,pos,app,turn,role,body) VALUES(?,?,?,?,?,?,?)",
            rows,
        )
        db.execute(
            "CREATE TABLE metadata(project TEXT, until REAL, stats TEXT, fingerprint TEXT)"
        )
        db.execute(
            "INSERT INTO metadata VALUES(?,?,?,?)",
            (project, until, encode(stats), digest(rows)),
        )
    db.close()
    print(stats, digest(rows), flush=True)


def excerpt(body, budget):
    """Choose complete sentences across long replies, including decisions and measurements."""
    text = re.sub(r"\s+", " ", body)
    if len(text) <= budget:
        return text
    lines = re.split(r"(?<=[。！？])|\n", body)
    ranked = []
    for i, line in enumerate(lines):
        line = re.sub(r"\s+", " ", line).strip(" *#\t")
        if not line or line.startswith(("$ ", "import ", "from ")):
            continue
        score = sum(
            bool(re.search(p, line, re.IGNORECASE))
            for p in (
                r"确认|决定|选择|选项|采用|方案|目标|原因|建议|同意|拒绝",
                r"修复|完成|验证|已|未|仍|无法|限制|风险|失败|通过|豁免|阻塞",
                r"\d+\.\d+\s*(?:[%μµ]|小时)|[!#]\d+|\b[\da-f]{7,12}\b",
                r"对比|之前|后续|改为|仅|不再|不能|而是|根因|结论",
            )
        )
        ranked.append((-score - int(not ranked), i, line[: min(200, budget)]))
    chosen = []
    for _, i, line in sorted(ranked):
        if len(line) <= budget:
            chosen.append((i, line))
            budget -= len(line) + 1
    return " ".join(line for _, line in sorted(chosen)) or text[:budget]


def packets(rows, project):
    """Only publish a turn at its last timestamp. Drop incidental mentions in unrelated work."""
    groups = collections.defaultdict(list)
    for event in rows:
        groups[event["sid"], event["turn"]].append(event)
    out, context = [], {}
    term = re.compile(re.escape(project), re.IGNORECASE)
    for group in sorted(groups.values(), key=lambda g: g[-1]["id"]):
        end = group[-1]
        sid = end["sid"]
        user = next((m["body"] for m in group if m["role"] == "user"), "")
        replies = [m["body"] for m in group if m["role"] == "assistant"]
        last = replies[-1] if replies else ""
        explicit = bool(term.search(user))
        hits = len(term.findall(last))
        previous = context.get(sid, 0)
        weight = 4 if explicit else (2 if hits >= 3 else previous - 1)
        context[sid] = weight
        if not explicit and not hits and previous <= 0:
            continue
        if not explicit and not previous > 0 and hits < 2:
            continue
        if not explicit and previous <= 0 and hits < 4 and len(last) > 1800:
            continue
        budget = 640 if explicit or hits >= 4 else 300
        text = "U " + excerpt(user, 200) + "\nA " + excerpt(last, budget)
        if not explicit and hits and not term.search(text) and previous <= 0:
            continue
        out.append(
            dict(
                id=end["id"],
                ts=end["ts"],
                sid=sid,
                app=end["app"],
                turn=end["turn"],
                text=text,
            )
        )
    return out


def batches(items, budget=36000):
    batch, size = [], 0
    for item in items:
        cost = len(item["text"]) + 50
        if batch and (size + cost > budget or item["ts"] - batch[0]["ts"] > 86400 * 28):
            yield batch
            batch, size = [], 0
        batch.append(item)
        size += cost
    if batch:
        yield batch


def load_capture(path):
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        meta = dict(db.execute("SELECT * FROM metadata").fetchone())
        rows = db.execute("SELECT * FROM events ORDER BY id").fetchall()
        if digest([tuple(r)[1:] for r in rows]) != meta["fingerprint"]:
            raise ValueError("Capture changed")
        return meta, packets(rows, meta["project"])


def features(text, project):
    """Online lexical features. No domain labels, training set, or future document statistics."""
    tokens = collections.Counter()
    for term in re.findall(r"[a-z][a-z0-9_+-]{2,}|[一-鿿]{2,}", text.lower()):
        if term in {
            project.lower(),
            "private",
            "the",
            "and",
            "for",
            "from",
            "with",
            "this",
            "that",
            "users",
            "work",
            "code",
            "main",
            "origin",
            "develop",
        }:
            continue
        if term.isascii():
            tokens[term] += 2
        else:
            for i in range(len(term) - 1):
                token = term[i : i + 2]
                if token not in {
                    "这个",
                    "什么",
                    "我们",
                    "现在",
                    "目前",
                    "一下",
                    "可以",
                    "已经",
                    "怎么",
                    "需要",
                    "如果",
                    "是否",
                    "问题",
                    "进行",
                    "继续",
                    "当前",
                    "一个",
                    "分析",
                    "完成",
                    "确认",
                    "没有",
                    "相关",
                    "通过",
                    "然后",
                    "之前",
                    "结果",
                    "根据",
                    "检查",
                    "验证",
                    "还有",
                    "帮我",
                    "这里",
                    "代码",
                    "建议",
                    "方案",
                    "修改",
                    "本次",
                    "直接",
                    "使用",
                    "项目",
                }:
                    tokens[token] += 1
    return collections.Counter({k: min(v, 4) for k, v in tokens.items()})


def similarity(a, b):
    product = sum(v * b.get(k, 0) for k, v in a.items())
    denom = (sum(x * x for x in a.values()) * sum(x * x for x in b.values())) ** 0.5
    return product / denom if denom else 0.0


def phrases(text):
    for line in re.split(r"[。！？!?\n]|\s+[-•]\s+", text):
        line = re.sub(r"[*#>|\[\]{}]", "", line).strip(" :-")
        if (
            len(line) >= 10
            and "[private]" not in line
            and "private" not in line.lower()
        ):
            yield line


def evidence_points(item):
    user, answer = item["text"][2:].split("\nA ", 1)
    candidates = []
    for i, line in enumerate(phrases(answer)):
        score = sum(
            bool(re.search(rule, line, re.IGNORECASE))
            for rule in (
                r"决定|选择|同意|拒绝|采用|改为|取消|保留|放弃",
                r"根因|因为|导致|限制|风险|不再|无法|不能",
                r"完成|合入|提交|已修复|通过|失败|解决|复现|验证|实测|阻塞",
                r"待确认|尚未|未能|仍然|还需|未解决|下一步|豁免",
                r"\d+\.\d+|[a-f0-9]{7,12}|\d+\s*[%μµ]",
            )
        )
        if score and not re.match(r"^(我会|接下来我|我先|正在|我将|我现在|先看)", line):
            candidates.append((score, -i, line[:190]))
    if re.search(r"我想|我希望|选择|选项|决定|不要|不接受|同意|我觉得", user):
        candidates.append((2, 1, user[:170]))
    return [(score, line) for score, _, line in sorted(candidates, reverse=True)[:3]]


def local_changes(items, project):
    """Online clustering and extractive summaries for offline use."""
    profiles, last, state = {}, {}, {}
    term = re.compile(re.escape(project), re.IGNORECASE)
    for item in items:
        sid = item["sid"]
        user, answer = item["text"][2:].split("\nA ", 1)
        prior = last.get(sid)
        explicit = term.search(user)
        direct = explicit or len(term.findall(answer)) >= 3
        if not prior and not direct:
            continue
        vector = features(user + " " + user + " " + answer[:340], project)
        if not vector:
            continue
        best, target = max(
            ((similarity(vector, v), key) for key, v in profiles.items()),
            default=(0, ""),
        )
        parent = ""
        if prior:
            same = similarity(vector, profiles[prior])
            if (
                not direct
                and same < 0.055
                and len(user) > 38
                and not term.search(answer)
            ):
                continue
            if best < 0.32 or best < same + 0.12:
                target = prior
                if (
                    same < 0.095
                    and direct
                    and len(user) > 30
                    and item["ts"] - state[prior]["ts"] > 3600
                ):
                    parent, target = prior, ""
        elif best < 0.22:
            target = ""
        if not target and not explicit and len(term.findall(answer)) < 4:
            continue
        candidates = evidence_points(item)
        if target and not candidates:
            continue
        if not target:
            target = "r" + str(item["id"])
            title = next(phrases(user), None) or next(phrases(answer), project)
            title = re.sub(
                r"^(请|帮我|麻烦|我想|我现在|请你|目前|先|\d+[.、])+", "", title
            )
            state[target] = dict(title=title[:46] or project, points=[], ts=item["ts"])
            profiles[target] = collections.Counter()
        old = state[target]
        points = old["points"].copy()
        if not points and user:
            points.append(dict(text=user[:180], ref=item["id"], score=4))
        for score, line in candidates:
            if any(
                similarity(features(line, project), features(p["text"], project)) > 0.76
                or line == p["text"]
                for p in points
            ):
                continue
            points.append(dict(text=line, ref=item["id"], score=score))
        if not points or points == old["points"]:
            continue
        points = sorted(
            sorted(points, key=lambda p: (p["score"], p["ref"]), reverse=True)[:6],
            key=lambda p: p["ref"],
        )
        if points == old["points"]:
            continue
        last[sid] = target
        profiles[target] = collections.Counter(
            dict((profiles[target] + vector).most_common(64))
        )
        old.update(points=points, ts=item["ts"])
        yield dict(
            id=target,
            title=old["title"],
            parent=parent,
            at=item["id"],
            points=[dict(text=p["text"], ref=p["ref"]) for p in points],
        )


def validate(changes, items):
    index = {item["id"]: item for item in items}
    known = set()
    last = 0
    for change in changes:
        key, event = change["id"], change["at"]
        if (
            event not in index
            or event < last
            or not isinstance(key, str)
            or not key
            or not change["title"].strip()
        ):
            raise ValueError("Missing or out-of-order change")
        if change["parent"] and (key in known or change["parent"] not in known):
            raise ValueError("A split must start from an existing topic")
        if not change["points"] or any(
            p["ref"] not in index or p["ref"] > event or not p["text"].strip()
            for p in change["points"]
        ):
            raise ValueError("Invalid or future evidence")
        if not any(p["ref"] == event for p in change["points"]):
            raise ValueError("Change has no current evidence")
        change["op"] = (
            "update" if key in known else "split" if change["parent"] else "create"
        )
        last = event
        known.add(key)


def freeze(path, meta, items, changes, engine, *, gaps=None, windows=None, extra=None):
    validate(changes, items)
    if not changes:
        raise ValueError("Empty replay")
    info = dict(
        project=meta["project"],
        until=meta["until"],
        stats=json.loads(meta["stats"]),
        inputHash=meta["fingerprint"],
        engine=engine,
        turns=len(items),
        sessions=len({p["sid"] for p in items}),
    )
    if gaps is not None:
        info["gaps"] = gaps
        info["windows"] = windows or [
            batch[-1]["ts"] for batch in batches(items, 71000)
        ]
    if extra:
        info.update(extra)
    fingerprint = digest([info, items, changes])
    path.touch(exist_ok=False, mode=0o600)
    db = sqlite3.connect(path)
    with db:
        db.execute("CREATE TABLE run(info TEXT, fingerprint TEXT)")
        db.execute("INSERT INTO run VALUES (?,?)", (encode(info), fingerprint))
        for name, data in (("packets", items), ("changes", changes)):
            db.execute(f"CREATE TABLE {name}(seq INTEGER PRIMARY KEY, payload TEXT)")
            db.executemany(
                f"INSERT INTO {name}(payload) VALUES(?)",
                [(encode(row),) for row in data],
            )
    db.close()
    print(
        fingerprint, len(changes), "changes", len({c["id"] for c in changes}), "topics"
    )


_REPLAY_CACHE_LOCK = threading.Lock()
_REPLAY_RUN_CACHE = {}
_REPLAY_LINKS_CACHE = {}
_REPLAY_PUBLISHED_CACHE = {}
_MAX_REPLAY_CACHE_ENTRIES = 16
_CANONICAL_ID_SID_RE = re.compile(rb'"id":(\d+),"sid":"([^"\\]+)"')


def _parse_cache_module(home_path):
    raw = os.environ.get("AGENT_LENS_NO_PARSE_CACHE", "").strip().lower()
    if raw and raw not in ("0", "false", "no"):
        return None
    try:
        cache_dir = home_path / ".agent-lens"
        if cache_dir.is_symlink() or not cache_dir.is_dir():
            return None
    except OSError:
        return None
    from .. import parse_cache as _pc

    return _pc


def invalidate_replay_cache():
    with _REPLAY_CACHE_LOCK:
        _REPLAY_RUN_CACHE.clear()
        _REPLAY_LINKS_CACHE.clear()
        _REPLAY_PUBLISHED_CACHE.clear()


def _single_file_stat_sig(path):
    try:
        st = os.stat(str(path))
        return (int(st.st_mtime_ns), int(st.st_size), int(st.st_mode))
    except OSError:
        return None


def _db_stat_sig(path, *, include_shm=True):
    main = _single_file_stat_sig(path)
    if main is None:
        return None
    p_str = str(path)
    if include_shm:
        return (
            main,
            _single_file_stat_sig(p_str + "-wal"),
            _single_file_stat_sig(p_str + "-shm"),
        )
    return (main, _single_file_stat_sig(p_str + "-wal"))


def _archive_db_path(home):
    from .policy import resolve_xdg_paths

    return Path(resolve_xdg_paths(dict(os.environ, HOME=str(home))).data_dir) / "conversations.db"


def _read_run_verified_raw(path):
    """Strictly read-only load & SHA-256 fingerprint verification of a frozen replay DB."""
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.text_factory = bytes
    try:
        row = db.execute("SELECT * FROM run").fetchone()
        if row is None:
            raise ValueError("Empty replay run table")
        info_b, fp_b = row
        pkt_bs = [r[0] for r in db.execute("SELECT payload FROM packets ORDER BY seq").fetchall()]
        chg_bs = [r[0] for r in db.execute("SELECT payload FROM changes ORDER BY seq").fetchall()]
    finally:
        db.close()

    fp_str = fp_b.decode("utf-8") if isinstance(fp_b, (bytes, bytearray)) else str(fp_b)
    assembled = b"[" + info_b + b",[" + b",".join(pkt_bs) + b"],[" + b",".join(chg_bs) + b"]]"
    fast_verified = hashlib.sha256(assembled).hexdigest() == fp_str
    return info_b, fp_str, pkt_bs, chg_bs, assembled, fast_verified


def _read_run_cached(path):
    resolved = path.resolve()
    sig = _db_stat_sig(resolved)
    cache_key = str(resolved)
    if sig is not None:
        with _REPLAY_CACHE_LOCK:
            hit = _REPLAY_RUN_CACHE.get(cache_key)
        if hit is not None and hit[0] == sig:
            return hit[1]

    info_b, fp_str, pkt_bs, chg_bs, assembled, fast_verified = _read_run_verified_raw(resolved)
    if fast_verified:
        parsed = json.loads(assembled)
        if not isinstance(parsed, list) or len(parsed) != 3:
            raise ValueError("Replay fingerprint mismatch")
        info, packets_, changes = parsed
    else:
        info = json.loads(info_b)
        packets_ = [json.loads(r) for r in pkt_bs]
        changes = [json.loads(r) for r in chg_bs]
        if digest([info, packets_, changes]) != fp_str:
            raise ValueError("Replay fingerprint mismatch")

    run_obj = dict(info=info, hash=fp_str, packets=packets_, changes=changes)
    if sig is not None:
        # Store only verified, error-free runs with pre-serialized bytes for fast fresh cloning.
        clone_bytes = json.dumps(run_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with _REPLAY_CACHE_LOCK:
            if len(_REPLAY_RUN_CACHE) >= _MAX_REPLAY_CACHE_ENTRIES:
                _REPLAY_RUN_CACHE.clear()
            _REPLAY_RUN_CACHE[cache_key] = (sig, run_obj, clone_bytes)
    return run_obj


def read_run(path):
    resolved = path.resolve()
    sig = _db_stat_sig(resolved)
    cache_key = str(resolved)
    if sig is not None:
        with _REPLAY_CACHE_LOCK:
            hit = _REPLAY_RUN_CACHE.get(cache_key)
        if hit is not None and hit[0] == sig:
            return json.loads(hit[2])
    _read_run_cached(resolved)
    with _REPLAY_CACHE_LOCK:
        hit = _REPLAY_RUN_CACHE.get(cache_key)
    if hit is not None and (sig is None or hit[0] == sig):
        return json.loads(hit[2])
    # Unlikely fallback if stat vanished right after read
    info_b, fp_str, pkt_bs, chg_bs, assembled, fast_verified = _read_run_verified_raw(resolved)
    if fast_verified:
        info, packets_, changes = json.loads(assembled)
    else:
        info = json.loads(info_b)
        packets_ = [json.loads(r) for r in pkt_bs]
        changes = [json.loads(r) for r in chg_bs]
        if digest([info, packets_, changes]) != fp_str:
            raise ValueError("Replay fingerprint mismatch")
    return dict(info=info, hash=fp_str, packets=packets_, changes=changes)


def directory(home):
    from .policy import resolve_xdg_paths

    env = {"HOME": str(home)}
    if Path(home).resolve() == Path.home().resolve() and "XDG_DATA_HOME" in os.environ:
        env["XDG_DATA_HOME"] = os.environ["XDG_DATA_HOME"]
    return Path(resolve_xdg_paths(env).data_dir) / "blind"


def cited_source(home, fingerprint, ref):
    """Retrieve one cited, eligible turn locally. Never return a full session."""
    from .goal_replay import extract

    root = directory(home)
    run = _read_run_cached(root / "goals" / "result.sqlite")
    if run["hash"] != fingerprint or not any(
        point["ref"] == ref for c in run["changes"] for point in c["points"]
    ):
        raise ValueError("Not a citation from this run")
    info = run["info"]
    evidence = {}
    meta = {"project": info["project"], "fingerprint": info["inputHash"]}
    extract(root / "input.sqlite", meta, info.get("excluded", []), evidence=evidence, target=ref)
    return evidence[ref]


def _extract_id_sid_fast(raw_bytes, needed_refs):
    """Fast extraction of (id, sid) from canonical packet JSON bytes, with exact json.loads fallback."""
    m = _CANONICAL_ID_SID_RE.search(raw_bytes, 0, 256)
    if m is not None:
        pid = int(m.group(1))
        if pid not in needed_refs:
            return None
        return pid, m.group(2).decode("utf-8")
    obj = json.loads(raw_bytes)
    pid = obj["id"]
    if pid not in needed_refs:
        return None
    return pid, obj["sid"]


def _session_links_cached(home):
    path = directory(home) / "goals" / "result.sqlite"
    if not path.is_file():
        return {}, b'{"links":{}}'
    resolved = path.resolve()
    sig = _db_stat_sig(resolved)
    if sig is None:
        return {}, b'{"links":{}}'
    cache_key = str(resolved)
    with _REPLAY_CACHE_LOCK:
        hit = _REPLAY_LINKS_CACHE.get(cache_key)
    if hit is not None and hit[0] == sig:
        return hit[1], hit[2]

    # Check persistent parse_cache (strictly opt-in via <home>/.agent-lens, off in --mock-only)
    home_path = Path(home)
    _pc = _parse_cache_module(home_path)
    if _pc is not None:
        pc_hit = _pc.cache_get(home_path, "replay_links_v1", "1", cache_key, sig)
        if isinstance(pc_hit, dict):
            resp_bytes = json.dumps({"links": pc_hit}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            with _REPLAY_CACHE_LOCK:
                if len(_REPLAY_LINKS_CACHE) >= _MAX_REPLAY_CACHE_ENTRIES:
                    _REPLAY_LINKS_CACHE.clear()
                _REPLAY_LINKS_CACHE[cache_key] = (sig, pc_hit, resp_bytes)
            return pc_hit, resp_bytes

    # If the full run is already verified in memory, derive links directly without re-reading SQLite
    with _REPLAY_CACHE_LOCK:
        run_hit = _REPLAY_RUN_CACHE.get(cache_key)
    if run_hit is not None and run_hit[0] == sig:
        run = run_hit[1]
        sources_map = {p["id"]: p["sid"] for p in run["packets"]}
        latest = {c["id"]: c for c in run["changes"]}
        groups = run["info"]["groups"]
        members = {k for g in groups for k in g["members"]}
        cards = [("g" + g["id"], g) for g in groups]
        cards.extend((k, latest[k]) for k in run["info"]["active"] if k not in members)
    else:
        info_b, fp_str, pkt_bs, chg_bs, assembled, fast_verified = _read_run_verified_raw(resolved)
        if fast_verified:
            info = json.loads(info_b)
            chgs = json.loads(b"[" + b",".join(chg_bs) + b"]")
            latest = {c["id"]: c for c in chgs}
            groups = info["groups"]
            members = {k for g in groups for k in g["members"]}
            cards = [("g" + g["id"], g) for g in groups]
            cards.extend((k, latest[k]) for k in info["active"] if k not in members)
            needed_refs = {pt["ref"] for _, card in cards for pt in card["points"]}
            sources_map = {}
            for raw_pkt in pkt_bs:
                extracted = _extract_id_sid_fast(raw_pkt, needed_refs)
                if extracted is not None:
                    sources_map[extracted[0]] = extracted[1]
        else:
            info = json.loads(info_b)
            packets_ = [json.loads(r) for r in pkt_bs]
            chgs = [json.loads(r) for r in chg_bs]
            if digest([info, packets_, chgs]) != fp_str:
                raise ValueError("Replay fingerprint mismatch")
            sources_map = {p["id"]: p["sid"] for p in packets_}
            latest = {c["id"]: c for c in chgs}
            groups = info["groups"]
            members = {k for g in groups for k in g["members"]}
            cards = [("g" + g["id"], g) for g in groups]
            cards.extend((k, latest[k]) for k in info["active"] if k not in members)

    links = {}
    for key, card in cards:
        for sid in {sources_map[p["ref"]] for p in card["points"]}:
            links.setdefault(sid, []).append(dict(id=key, title=card["title"]))

    resp_bytes = json.dumps({"links": links}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with _REPLAY_CACHE_LOCK:
        if len(_REPLAY_LINKS_CACHE) >= _MAX_REPLAY_CACHE_ENTRIES:
            _REPLAY_LINKS_CACHE.clear()
        _REPLAY_LINKS_CACHE[cache_key] = (sig, links, resp_bytes)
    if _pc is not None:
        _pc.cache_put(home_path, "replay_links_v1", "1", cache_key, sig, links)
    return links, resp_bytes


def session_links(home):
    """Only current displayed citations, never inferred ownership or retired facts."""
    links, _ = _session_links_cached(home)
    return {sid: [dict(item) for item in items] for sid, items in links.items()}


def session_links_json_bytes(home):
    """Return pre-encoded UTF-8 JSON bytes for `{"links": ...}` (stat-validated)."""
    _, resp_bytes = _session_links_cached(home)
    return resp_bytes


def _read_run_header_verified(path):
    """Verify full SHA-256 fingerprint of a replay DB, parsing only `info` when canonical."""
    resolved = path.resolve()
    sig = _db_stat_sig(resolved)
    cache_key = str(resolved)
    if sig is not None:
        with _REPLAY_CACHE_LOCK:
            hit = _REPLAY_RUN_CACHE.get(cache_key)
        if hit is not None and hit[0] == sig:
            return hit[1]["info"], hit[1]["hash"]

    info_b, fp_str, pkt_bs, chg_bs, assembled, fast_verified = _read_run_verified_raw(resolved)
    if fast_verified:
        return json.loads(info_b), fp_str
    info = json.loads(info_b)
    packets_ = [json.loads(r) for r in pkt_bs]
    changes = [json.loads(r) for r in chg_bs]
    if digest([info, packets_, changes]) != fp_str:
        raise ValueError("Replay fingerprint mismatch")
    return info, fp_str


def _published_cached(home, engine=""):
    root = directory(home)
    mode_specs = (
        ("goals", root / "goals"),
        ("strong", root / "strong"),
        ("initial", root / "initial"),
        ("local-goals", root / "local-goals"),
        ("offline", root),
    )
    mode_sigs = []
    modes = []
    for key, mdir in mode_specs:
        msig = _db_stat_sig(mdir / "result.sqlite")
        mode_sigs.append((key, msig))
        if msig is not None:
            modes.append(key)
    if not modes:
        return None, None
    chosen = engine or modes[0]
    if chosen not in modes:
        return None, None
    folder = root if chosen == "offline" else root / chosen
    path = folder / "result.sqlite"
    if not path.is_file():
        return None, None

    review = folder / "comparison.json"
    prior_review = (root / "strong" / "comparison.json") if (chosen in ("goals", "local-goals") and "strong" in modes) else None
    sa_mod = sys.modules.get("lens_data.session_archive")
    lookup_fn = getattr(sa_mod, "lookup", None) if sa_mod is not None else None
    lookup_id = id(lookup_fn) if lookup_fn is not None else 0
    # Exclude -shm from conversations.db sig: SQLite updates -shm mtime on read-only opens.
    archive_sig = _db_stat_sig(_archive_db_path(home), include_shm=False)

    disk_sig = (
        tuple(mode_sigs),
        _single_file_stat_sig(review),
        _single_file_stat_sig(prior_review) if prior_review is not None else None,
        archive_sig,
    )
    pub_sig = (disk_sig, lookup_id)
    cache_key = (str(root), chosen)
    with _REPLAY_CACHE_LOCK:
        hit = _REPLAY_PUBLISHED_CACHE.get(cache_key)
    if hit is not None and hit[0] == pub_sig:
        return hit[1], hit[2]

    # Check persistent parse_cache (only if session_archive.lookup is not monkeypatched)
    home_path = Path(home)
    _pc = _parse_cache_module(home_path)
    lookup_is_default = (lookup_fn is None) or (
        getattr(lookup_fn, "__module__", "") == "lens_data.session_archive"
        and getattr(lookup_fn, "__name__", "") == "lookup"
    )
    pc_key = f"{root}|{chosen}"
    if _pc is not None and lookup_is_default:
        pc_hit = _pc.cache_get(home_path, "replay_pub_v1", "1", pc_key, disk_sig)
        if isinstance(pc_hit, str):
            res_bytes = pc_hit.encode("utf-8")
            resp_bytes = b'{"replay":' + res_bytes + b"}"
            with _REPLAY_CACHE_LOCK:
                if len(_REPLAY_PUBLISHED_CACHE) >= _MAX_REPLAY_CACHE_ENTRIES:
                    _REPLAY_PUBLISHED_CACHE.clear()
                _REPLAY_PUBLISHED_CACHE[cache_key] = (pub_sig, res_bytes, resp_bytes)
            return res_bytes, resp_bytes

    raw_run = _read_run_cached(path)
    # Shallow/selective copy so _REPLAY_RUN_CACHE is never mutated
    used = {p["ref"] for c in raw_run["changes"] for p in c["points"]}
    changes_copy = [dict(c) for c in raw_run["changes"]]
    packets_copy = [dict(p) for p in raw_run["packets"] if p["id"] in used]
    result = {
        "info": raw_run["info"],
        "hash": raw_run["hash"],
        "packets": packets_copy,
        "changes": changes_copy,
        "modes": list(modes),
        "mode": chosen,
    }
    # Evidence time and inference time differ. A model can see its whole batch.
    if chosen in ("strong", "goals", "initial"):
        from bisect import bisect_left

        windows = result["info"]["windows"]
        result["windows"] = windows
        stamps = {p["id"]: p["ts"] for p in raw_run["packets"]}
        for change in result["changes"]:
            change["through"] = windows[bisect_left(windows, stamps[change["at"]])]
    # Keep unused source text off the UI endpoint.
    from ..session_archive import lookup

    lookup_errored = False
    try:
        sessions = lookup(home, list({p["sid"] for p in result["packets"]}))
    except (sqlite3.Error, OSError):
        sessions = {}
        lookup_errored = True
    for packet in result["packets"]:
        archived = sessions.get(packet["sid"].lower())
        packet["archived"] = bool(archived and 0 < packet["turn"] <= archived["turns"])
    if review.is_file():
        comparison = json.loads(review.read_text())
        if comparison["hash"] == result["hash"]:
            result["comparison"] = comparison["topics"]
            if chosen in ("goals", "local-goals") and "strong" in modes:
                prior = root / "strong"
                old_info, old_hash = _read_run_header_verified(prior / "result.sqlite")
                if (
                    old_info["inputHash"] == result["info"]["inputHash"]
                    and (prior / "comparison.json").is_file()
                ):
                    previous = json.loads((prior / "comparison.json").read_text())
                    if previous["hash"] == old_hash:
                        by_text = {
                            row["base"]: row
                            for topic in previous["topics"]
                            for row in topic["rows"]
                        }
                        for topic in result["comparison"]:
                            for row in topic["rows"]:
                                row["previous"] = by_text.get(row["base"])

    res_str = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    res_bytes = res_str.encode("utf-8")
    resp_bytes = b'{"replay":' + res_bytes + b"}"
    if not lookup_errored:
        final_lookup_id = id(lookup)
        final_sig = (disk_sig, final_lookup_id)
        with _REPLAY_CACHE_LOCK:
            if len(_REPLAY_PUBLISHED_CACHE) >= _MAX_REPLAY_CACHE_ENTRIES:
                _REPLAY_PUBLISHED_CACHE.clear()
            _REPLAY_PUBLISHED_CACHE[cache_key] = (final_sig, res_bytes, resp_bytes)
        if _pc is not None and getattr(lookup, "__module__", "") == "lens_data.session_archive" and getattr(lookup, "__name__", "") == "lookup":
            _pc.cache_put(home_path, "replay_pub_v1", "1", pc_key, disk_sig, res_str)
    return res_bytes, resp_bytes


def published(home, engine=""):
    res_bytes, _ = _published_cached(home, engine)
    if res_bytes is None:
        return None
    return json.loads(res_bytes)


def published_json_bytes(home, engine=""):
    """Return pre-encoded UTF-8 JSON bytes for `{"replay": ...}` or `None` if unavailable."""
    _, resp_bytes = _published_cached(home, engine)
    return resp_bytes


def main():
    parser = argparse.ArgumentParser(prog="backread replay", description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument(
        "--until", required=True, help="Inclusive timestamp with timezone"
    )
    parser.add_argument("--directory", type=Path, default=directory(Path.home()))
    parser.add_argument(
        "--resume", action="store_true", help="Reuse a matching frozen capture"
    )
    parser.add_argument(
        "--codex-model", help="Opt in to sending redacted excerpts to Codex"
    )
    parser.add_argument(
        "--goals", action="store_true", help="Group work by shared acceptance criteria"
    )
    args = parser.parse_args()
    path = args.directory / "input.sqlite"
    cutoff = parse_iso_timestamp(args.until)
    if not args.project.strip() or not cutoff or not re.search(r"(?:Z|[+-]\d{2}:?\d{2})$", args.until):
        parser.error("Use a project name and a timestamp with a time zone, e.g. 2026-01-31T23:59:59Z")
    if args.resume and not path.is_file():
        parser.error("No input capture in this directory. Omit --resume for a new capture.")
    if not args.resume and path.exists():
        parser.error("Input already exists. Use --resume or choose another --directory.")
    if args.codex_model and not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9._-]*", args.codex_model
    ):
        parser.error("Invalid model name")
    if not args.resume:
        capture(path, args.project, cutoff)
    meta, items = load_capture(path)
    if meta["until"] != cutoff or meta["project"] != args.project:
        parser.error("Project or cutoff differs from the captured input")
    if args.goals:
        from .goal_replay import replay_goals

        replay_goals(args.directory, meta, args.codex_model)
        return
    if args.codex_model:
        from .replay_model import generate, model_packets

        folder = args.directory / "strong"
        if (folder / "result.sqlite").exists():
            parser.error("Existing model run is frozen. Use a new directory.")
        items = model_packets(path, meta)
        gaps = []
        changes = generate(items, meta["project"], folder, args.codex_model, gaps=gaps)
        freeze(
            folder / "result.sqlite", meta, items, changes, args.codex_model, gaps=gaps
        )
        return
    changes = list(local_changes(items, meta["project"]))
    freeze(args.directory / "result.sqlite", meta, items, changes, "offline")


if __name__ == "__main__":
    main()
