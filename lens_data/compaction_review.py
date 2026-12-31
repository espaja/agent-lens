"""Inspect a turn's native checkpoints, without exporting checkpoint text or identifiers."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess

from .compactions import Compactions
from .external_sessions import _RolloutLimit, _rollout_lines
from .schema import parse_iso_timestamp, scrub_sensitive_text
from .session_answers import _REVIEW_BYTES
from .session_archive import _find_native_source, codex_input, message_text, read_messages
from .session_review import review_turns

# Keep the comparison bounded even for many copies of a long prompt history.
_MAX_CELLS = 250_000
_SEARCH_CHARS = 1024 * 1024
_APPS = ("Codex", "Antigravity", "Antigravity CLI", "Claude", "Pi")


def _obj(value):
    return value if isinstance(value, dict) else {}


def _number(n):
    return n if type(n) is int and 0 < n < 10**12 else None


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).digest()


def _id(value):
    return _hash(value) if isinstance(value, str) and value else None


def _user(content):
    role, body = codex_input(message_text(content))
    return body.strip() if role == "user" else ""


def _different_span(original, copy):
    """A conservative middle range in the original, in Unicode code points."""
    left = 0
    length = min(len(original), len(copy))
    while left < length and original[left] == copy[left]:
        left += 1
    right = 0
    while right < length - left and original[-1 - right] == copy[-1 - right]:
        right += 1
    if left + right < len(original):
        return [left, len(original) - right]
    return None


def _ag_input(event):
    # Antigravity reports uncached input and cache reads separately.
    fresh, cached = event.get("input_tokens"), event.get("cache_read_tokens", 0)
    if all(type(n) is int and 0 <= n < 10**12 for n in (fresh, cached)):
        return _number(fresh + cached)


def _quoted_requests(content):
    # Match complete numbered entries in the native User Requests section.
    # A word occurring elsewhere in a summary is not evidence of a user request.
    section = content.partition("\n# User Requests\n")[2].partition("\n#")[0]
    current = []
    for line in section.splitlines():
        if current and not line.strip():
            break
        prefix, dot, body = line.partition(". ")
        if dot and prefix.isascii() and prefix.isdigit():
            if current:
                yield _hash("\n".join(current).strip())
            current = [body]
        elif current:
            current.append(line)
    if current:
        yield _hash("\n".join(current).strip())


@dataclass
class _Checkpoint:
    facts: dict = field(default_factory=dict)
    history: dict = field(default_factory=dict)
    copies: Counter = field(default_factory=Counter)
    retained: dict = field(default_factory=dict)
    quoted: Counter = field(default_factory=Counter)
    stored: set = field(default_factory=set)
    differences: dict = field(default_factory=dict)
    turn_id: bytes | None = None
    response_id: bytes | None = None
    next_response: bytes | None = None

    def codex(self, payload, texts):
        record = _obj(payload.get("latest_token_usage_record"))
        self.response_id = _id(payload.get("compaction_response_id"))
        if self.response_id and self.response_id == _id(record.get("response_id")):
            self.turn_id = _id(record.get("turn_id"))
            self.facts["before"] = _number(_obj(record.get("usage")).get("input_tokens"))

        retained = _obj(payload.get("retained_context"))
        answers = retained.get("assistant_messages")
        if isinstance(answers, list):
            self.facts["storedReplies"] = len(answers)
            self.facts["repliesIncomplete"] = retained.get("assistant_messages_incomplete") is True
            for answer in answers:
                item = _obj(answer)
                text = item.get("text")
                if (item.get("complete") is True and isinstance(text, str) and text.strip()
                        and item.get("phase") in (None, "commentary", "final_answer")):
                    self.stored.add(_hash(text.strip()))
        users = retained.get("user_messages")
        for entry in users if isinstance(users, list) else ():
            item = _obj(entry)
            key = _id(item.get("message_id"))
            text = _user(item.get("text"))
            if key and text:
                self.retained[key] = (_hash(text), item.get("complete"))
                if key in texts and item.get("complete") is False:
                    self.differences[key] = _different_span(texts[key], text)

        items = payload.get("replacement_history")
        if not isinstance(items, list):
            return
        self.facts.update(history=True, replies=0, results=0, encrypted=False)
        for item in items:
            row = _obj(item)
            kind = row.get("type")
            if kind == "message" and row.get("role") == "user":
                text = _user(row.get("content"))
                if text:
                    key, digest = _id(row.get("id")), _hash(text)
                    if key:
                        self.history[key] = digest if key not in self.history else None
                        if key in texts and texts[key] != text:
                            self.differences[key] = _different_span(texts[key], text)
                    self.copies[digest] += 1
            elif kind == "message" and row.get("role") == "assistant":
                self.facts["replies"] += 1
            elif kind in ("function_call_output", "custom_tool_call_output", "tool_result"):
                self.facts["results"] += 1
            elif kind == "compaction" and row.get("encrypted_content"):
                self.facts["encrypted"] = True

    def check(self, key, digest, repeat):
        if key and key in self.history:
            if self.history[key] is None:
                return "unknown"
            return "direct" if self.history[key] == digest else "changed"
        # Old logs can lack message IDs. Never let a single "OK" satisfy
        # multiple requests, or a new message with a different known ID.
        if (not key or not self.history) and self.copies[digest] == repeat:
            return "direct"
        if self.quoted[digest] == repeat:
            return "quoted"
        if key and key in self.retained:
            saved, complete = self.retained[key]
            if complete is False:
                return "partial"
            if complete is True and saved == digest:
                return "recorded"
        if self.facts.get("history") or self.quoted:
            return "unmatched"
        return "unknown"


class _Reader:
    """Observe the native stream once, alongside the standard visible-turn parser."""

    def __init__(self, app):
        self.app = app
        self.markers = Compactions()
        self.points = {}
        self.originals = {}
        self.texts = {}
        self.last_checkpoint = None
        self.pending = None
        self.cells = 0

    def _point(self, index):
        point = _Checkpoint()
        self.points[index] = point
        self.pending = point
        return point

    def _usage(self, kind, payload):
        point = self.pending
        if kind == "token_usage_record":
            # This must be a different response from the checkpoint, in its
            # own turn. Do not pair across a missing request or a new turn.
            self.pending = None
            if (point.turn_id and point.turn_id != _id(payload.get("turn_id"))) or (
                point.response_id and point.response_id == _id(payload.get("response_id"))
            ):
                return
            point.next_response = _id(payload.get("response_id"))
            point.facts["next"] = _number(_obj(payload.get("usage")).get("input_tokens"))
        elif kind == "event_msg" and payload.get("type") == "token_count":
            usage = _obj(_obj(payload.get("info")).get("last_token_usage"))
            # A total-only reading immediately after compaction is a context
            # estimate. Never use cumulative thread usage or report zero input.
            if (type(usage.get("input_tokens")) is int and type(usage.get("output_tokens")) is int
                    and usage["input_tokens"] == usage["output_tokens"] == 0):
                if "after" not in point.facts:
                    point.facts["after"] = _number(usage.get("total_tokens"))
            else:
                self.pending = None

    def _codex(self, event, kind, stamp):
        data = _obj(event.get("payload"))
        sub = data.get("type")
        if kind == "message" or (kind == "response_item" and sub == "message"):
            item = event if kind == "message" else data
            if item.get("role") == "user":
                self.pending = None
                body = _user(item.get("content"))
                if body:
                    visible = scrub_sensitive_text(body)
                    key = (stamp, _hash(visible))
                    native = (_id(item.get("id")), _hash(body))
                    self.originals[key] = native if key not in self.originals else (None, None)
                    if native[0] and visible == body:
                        self.texts[native[0]] = visible
            return
        if kind == "event_msg" and sub in ("task_started", "task_complete", "turn_aborted", "user_message"):
            self.pending = None
        elif kind == "compacted" or (kind == "event_msg" and sub in ("context_compacted", "item_completed")):
            idx = self.markers.codex(kind, data, parse_iso_timestamp(stamp))
            if kind == "compacted":
                self.pending = None
                if idx is not None:
                    point = self._point(idx)
                    point.codex(data, self.texts)
                    previous = self.last_checkpoint
                    if previous and point.response_id and point.response_id == previous.next_response:
                        # Two checkpoints with no ordinary model call in between.
                        previous.facts.pop("next", None)
                    self.last_checkpoint = point
                    self.cells += len(point.history) + len(point.copies) + len(point.retained) + len(point.stored)
        elif self.pending:
            self._usage(kind, data)

    def _other(self, event, kind, stamp):
        ts = parse_iso_timestamp(stamp)
        if self.app == "Claude" and kind == "system" and event.get("subtype") == "compact_boundary":
            idx = self.markers.add("boundary", ts, event.get("uuid"))
            if idx is not None:
                meta = _obj(event.get("compactMetadata"))
                self._point(idx).facts.update(before=_number(meta.get("preTokens")), after=_number(meta.get("postTokens")))
        elif self.app == "Pi" and kind == "compaction":
            idx = self.markers.add("checkpoint", ts, event.get("id"))
            if idx is not None:
                self._point(idx).facts.update(before=_number(event.get("tokensBefore")), after=_number(event.get("tokensAfter")))
        elif self.app.startswith("Antigravity"):
            if kind == "CHECKPOINT":
                idx = self.markers.native(event, ts)
                if idx is not None:
                    point = self._point(idx)
                    point.facts["before"] = _ag_input(event)
                    point.quoted.update(_quoted_requests(event["content"]))
                    self.cells += len(point.quoted)
            elif kind == "USER_INPUT":
                self.pending = None
            elif kind == "PLANNER_RESPONSE" and self.pending:
                self.pending.facts["next"] = _ag_input(event)
                self.pending = None

    def records(self, stream):
        for i, line in enumerate(stream):
            if i >= 350_000 or self.cells > _MAX_CELLS:
                raise _RolloutLimit("comparison")
            yield line
            if self.app == "Codex":
                head = line[:320]
                # Tool results and reasoning can account for hundreds of MB.
                # Ignore their bodies, even if they quote a checkpoint.
                if b'"response_item"' in head and b'"message"' not in head:
                    continue
                if not self.pending and (b'"token_usage_record"' in head or b'"token_count"' in head):
                    continue
                if b'"item_completed"' in head and b'Compaction' not in head and b'context_compaction' not in head:
                    continue
            try:
                event = _obj(json.loads(line))
            except (ValueError, RecursionError):
                if line.strip():
                    self.markers.partial = True
                    self.pending = None
                continue
            kind = event.get("type")
            if self.app == "Codex":
                self._codex(event, kind, str(event.get("timestamp") or ""))
            else:
                self._other(event, kind, str(event.get("timestamp") or event.get("created_at") or ""))

    def report(self, messages, turn, malformed):
        rows = [row for row in review_turns(messages) if row["role"] != "assistant"]
        if (len(rows) > 20_000 or not all(r.get("at") for r in rows)
                or any(a["at"] >= b["at"] for a, b in zip(rows, rows[1:]))):
            return None
        bounds = {row["turn"]: row for row in rows}
        if turn not in bounds:
            return None
        start, end = bounds[turn]["at"], bounds.get(turn + 1, {}).get("at", 10**13)
        selected = sorted((at, i) for i, at in enumerate(self.markers.times) if at and start <= at < end)
        if not selected or len(selected) * turn > _MAX_CELLS:
            return None
        points = [self.points.get(i) or _Checkpoint() for _, i in selected]
        originals = []
        inputs = {}
        replies = defaultdict(list)
        by_text = {}
        for n, role, body, stamp in messages:
            if role == "assistant" and n <= turn and n in bounds:
                # A stored reply is only a local copy. Match a whole, unique
                # public message and never return text from retained_context.
                digest = _hash(body.strip())
                index = len(replies[n])
                replies[n].append((stamp, body))
                if index < len(bounds[n]["replies"]):
                    ref = (n, index, bounds[n]["replies"][index])
                    by_text[digest] = ref if digest not in by_text else None
            if role != "user" or n > turn:
                continue
            inputs[n] = body.strip()
            digest = _hash(body.strip())
            key, raw = self.originals.get((stamp, digest), (None, digest))
            originals.append((n, key, raw))
        matched_turns = set()
        for (at, _), point in zip(selected, points):
            if "storedReplies" not in point.facts:
                continue
            matches = defaultdict(list)
            for digest in point.stored:
                source = by_text.get(digest)
                if source and source[2] and source[2] <= at:
                    n, index, _ = source
                    matches[n].append(index)
                    matched_turns.add(n)
            point.facts["replyRefs"] = {str(n): sorted(indices) for n, indices in matches.items()}
        repeats = Counter(raw for _, _, raw in originals)
        checks = []
        remaining = _SEARCH_CHARS
        for n, key, raw in originals:
            states = [point.check(key, raw, repeats[raw]) if raw else "unknown" for point in points]
            check = {"turn": n, "revision": bounds[n]["revision"], "states": states}
            # The review already includes the start of every visible prompt.
            # Complete long ones from the *scrubbed transcript*, never from a
            # checkpoint. Do not fetch an entire turn of replies for each search.
            prefix = len(bounds[n]["prompt"])
            length = len(inputs[n]) - prefix
            if length > remaining:
                check["unindexed"] = _hash(inputs[n]).hex()
            elif length > 0:
                check["promptTail"] = inputs[n][prefix:]
                remaining -= length
            if n in matched_turns:
                check["replyRevision"] = _hash(json.dumps(replies[n], ensure_ascii=False, separators=(",", ":"))).hex()
            differences = {str(i): p.differences[key] for i, p in enumerate(points)
                           if states[i] in ("changed", "partial") and p.differences.get(key)}
            if differences and key in self.texts and _hash(self.texts[key]) == raw:
                check["differences"] = differences
            checks.append(check)
        return {
            "turn": turn, "app": self.app, "start": start, "checks": checks,
            "events": [{"at": at, **point.facts} for (at, _), point in zip(selected, points)],
            "partial": bool(malformed or self.markers.partial or None in self.markers.times),
        }


def inspect_compactions(home: Path, sid: str, turn: int):
    """Only compare the same stable, native, human transcript as the review."""
    try:
        source = _find_native_source(home, sid)
        if not source or source.app not in _APPS or source.system or source.inline or source.parts:
            return None
        path = source.path
        if path.is_symlink() or not path.is_file() or path.suffix not in (".jsonl", ".zst"):
            return None
        before = path.stat()
        reader = _Reader(source.app)
        stream = _rollout_lines(path, home, _REVIEW_BYTES)
        messages, automated, malformed = read_messages(source, records=reader.records(stream))
        after = path.stat()
        if automated or (before.st_dev, before.st_ino, before.st_ctime_ns, before.st_size) != (
            after.st_dev, after.st_ino, after.st_ctime_ns, after.st_size
        ):
            return None
        return reader.report(messages, turn, malformed)
    except (_RolloutLimit, sqlite3.Error, OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return None
