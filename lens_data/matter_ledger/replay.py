"""Chronological replay from native sessions. No ledger or evaluation inputs."""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path

from ..schema import parse_iso_timestamp, scrub_sensitive_text
from ..session_archive import read_messages, sources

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


def read_run(path):
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        info, fingerprint = db.execute("SELECT * FROM run").fetchone()
        info = json.loads(info)
        packets_, changes = [
            [
                json.loads(row[0])
                for row in db.execute(f"SELECT payload FROM {table} ORDER BY seq")
            ]
            for table in ("packets", "changes")
        ]
    if digest([info, packets_, changes]) != fingerprint:
        raise ValueError("Replay fingerprint mismatch")
    return dict(info=info, hash=fingerprint, packets=packets_, changes=changes)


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
    run = read_run(root / "goals" / "result.sqlite")
    if run["hash"] != fingerprint or not any(
        point["ref"] == ref for c in run["changes"] for point in c["points"]
    ):
        raise ValueError("Not a citation from this run")
    info = run["info"]
    evidence = {}
    meta = {"project": info["project"], "fingerprint": info["inputHash"]}
    extract(root / "input.sqlite", meta, info.get("excluded", []), evidence=evidence, target=ref)
    return evidence[ref]


def session_links(home):
    """Only current displayed citations, never inferred ownership or retired facts."""
    path = directory(home) / "goals" / "result.sqlite"
    if not path.is_file():
        return {}
    run = read_run(path)
    sources = {p["id"]: p["sid"] for p in run["packets"]}
    latest = {c["id"]: c for c in run["changes"]}
    groups = run["info"]["groups"]
    members = {k for g in groups for k in g["members"]}
    cards = [("g" + g["id"], g) for g in groups]
    cards.extend((k, latest[k]) for k in run["info"]["active"] if k not in members)
    links = {}
    for key, card in cards:
        for sid in {sources[p["ref"]] for p in card["points"]}:
            links.setdefault(sid, []).append(dict(id=key, title=card["title"]))
    return links


def published(home, engine=""):
    root = directory(home)
    modes = [
        key
        for key, path in (
            ("goals", root / "goals"),
            ("strong", root / "strong"),
            ("initial", root / "initial"),
            ("local-goals", root / "local-goals"),
            ("offline", root),
        )
        if (path / "result.sqlite").is_file()
    ]
    if not modes:
        return None
    chosen = engine or modes[0]
    if chosen not in modes:
        return None
    folder = root if chosen == "offline" else root / chosen
    path = folder / "result.sqlite"
    if not path.is_file():
        return None
    result = read_run(path)
    result["modes"] = modes
    result["mode"] = chosen
    # Evidence time and inference time differ. A model can see its whole batch.
    if chosen in ("strong", "goals", "initial"):
        from bisect import bisect_left

        windows = result["info"]["windows"]
        result["windows"] = windows
        stamps = {p["id"]: p["ts"] for p in result["packets"]}
        for change in result["changes"]:
            change["through"] = windows[bisect_left(windows, stamps[change["at"]])]
    # Keep unused source text off the UI endpoint.
    used = {p["ref"] for c in result["changes"] for p in c["points"]}
    result["packets"] = [p for p in result["packets"] if p["id"] in used]
    from ..session_archive import lookup

    try:
        sessions = lookup(home, list({p["sid"] for p in result["packets"]}))
    except (sqlite3.Error, OSError):
        sessions = {}
    for packet in result["packets"]:
        archived = sessions.get(packet["sid"].lower())
        packet["archived"] = bool(archived and 0 < packet["turn"] <= archived["turns"])
    review = folder / "comparison.json"
    if review.is_file():
        comparison = json.loads(review.read_text())
        if comparison["hash"] == result["hash"]:
            result["comparison"] = comparison["topics"]
            if chosen in ("goals", "local-goals") and "strong" in modes:
                prior = root / "strong"
                old = read_run(prior / "result.sqlite")
                if (
                    old["info"]["inputHash"] == result["info"]["inputHash"]
                    and (prior / "comparison.json").is_file()
                ):
                    previous = json.loads((prior / "comparison.json").read_text())
                    if previous["hash"] == old["hash"]:
                        by_text = {
                            row["base"]: row
                            for topic in previous["topics"]
                            for row in topic["rows"]
                        }
                        for topic in result["comparison"]:
                            for row in topic["rows"]:
                                row["previous"] = by_text.get(row["base"])
    return result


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
