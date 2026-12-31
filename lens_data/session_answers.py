"""Read-only session answer data. Never return native command arguments or tool output."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import os
from pathlib import PurePosixPath
import stat
import threading
import time

from .schema import scrub_sensitive_text

_MAX_EVENTS = 6000
# Only a foreground, single-session review reads past the lightweight diagnostic
# window. Stream the log and retain only compact, scrubbed receipts.
_REVIEW_BYTES = 512 * 1024 * 1024
_REVIEW_EVENTS = 30_000
_INLINE_RECORDS = 512
_REVIEW_LOCK = threading.Lock()
_REVIEW_CACHE: OrderedDict = OrderedDict()
_REVIEW_FLIGHTS: dict[tuple, _ReviewRead] = {}
_REVIEW_ENTRY_BYTES = 6 * 1024 * 1024
_MAX_LABELS = 8
# A command is identified by a known program only. A freeform first word may be private.
_PROGRAMS = frozenset((
    "git", "ls", "cat", "rg", "sed", "grep", "find", "head", "tail", "wc", "diff",
    "npm", "npx", "node", "pnpm", "yarn", "cargo", "go", "swift", "python", "python3",
    "pytest", "make", "bash", "sh", "zsh", "curl", "cd", "pwd", "backread",
))


def _program(command):
    first = command.lstrip()[:256].split(None, 1)
    if not first:
        return None
    name = first[0].rsplit("/", 1)[-1]
    return name if name in _PROGRAMS else None


def _excerpt(text):
    # Avoid retaining long answers or rendering arbitrary Markdown in the answer UI.
    clean = scrub_sensitive_text(text[:4096])
    return " ".join(clean.split())[:720]


def _rollout_signature(path, root):
    """Match the reader's plain-file precedence, including restoration over .zst."""
    try:
        source = path if path.suffix == ".zst" or path.is_file() else path.with_name(path.name + ".zst")
        if source.is_symlink() or not source.resolve(strict=True).is_relative_to(root.resolve(strict=True)):
            return None
        info = source.stat()
        if not stat.S_ISREG(info.st_mode) or not os.access(source, os.R_OK):
            return None
        return (str(source.resolve()), info.st_dev, info.st_ino, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns, info.st_mode)
    except (OSError, RuntimeError, ValueError):
        return None


class ReviewBusy(Exception):
    """A second reader timed out waiting for the same large log."""


class _ReviewRead:
    def __init__(self):
        self.ready = threading.Event()
        self.result: bytes | None = None
        self.finished = None


class SessionJournal:
    """Add a bounded, chronological drill-down to the same counters as diagnostics."""

    def __init__(self, *, max_events=_MAX_EVENTS):
        self.max_events = max_events
        self.events = []
        self.limited = False
        self.tokens = None

    def review(self, path, root, options, parse):
        """Coalesce reads of a single log. Retain only bounded, finished projections in memory."""
        key = (str(root), str(path), options, self.max_events, time.tzname, os.environ.get("TZ"))
        deadline = time.monotonic() + 30
        # A concurrent replacement can cause one retry. Do not chain waits
        # indefinitely on a rapidly changing or malformed log.
        for _ in range(2):
            signature = _rollout_signature(path, root)
            if signature is None:
                return parse()[0]
            job = (key, signature)
            owner = False
            with _REVIEW_LOCK:
                hit = _REVIEW_CACHE.get(key)
                if hit and hit[0] == signature:
                    _REVIEW_CACHE.move_to_end(key)
                else:
                    hit = None
                    _REVIEW_CACHE.pop(key, None)
                    flight = _REVIEW_FLIGHTS.get(job)
                    if flight is None:
                        owner = True
                        flight = _REVIEW_FLIGHTS[job] = _ReviewRead()
            if owner:
                return self._read_review(path, root, job, flight, parse)
            if not hit:
                if not flight.ready.wait(timeout=max(0, deadline - time.monotonic())):
                    raise ReviewBusy
                if flight.result is None:
                    continue
                hit = (flight.finished, flight.result)
            # Each caller owns its response. Recheck after waiting and decoding.
            data = json.loads(hit[1])
            if _rollout_signature(path, root) == hit[0]:
                return data
        raise ReviewBusy

    def _read_review(self, path, root, job, flight, parse):
        from .review_cursor import ReviewCursor

        key, signature = job
        try:
            cursor = ReviewCursor(key, signature) if signature[0].endswith(".jsonl") else None
            data, complete = parse(cursor=cursor)
            if not complete or not data["turns"]:
                return data
            finished = _rollout_signature(path, root)
            stable = finished == signature or (
                cursor and cursor.matches_growth(path, finished) and _rollout_signature(path, root) == finished
            )
            frozen = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
            if cursor and cursor.staged and finished and finished[:3] == signature[:3] and finished[3] >= cursor.length:
                # Detach this response before another reader can update the
                # parser. A checkpoint always needs a full prefix check first.
                data = json.loads(frozen)
                cursor.publish()
            if not stable:
                return data
            flight.finished = finished
            flight.result = frozen
            if len(frozen) <= _REVIEW_ENTRY_BYTES:
                with _REVIEW_LOCK:
                    _REVIEW_CACHE[key] = (finished, frozen)
                    if len(_REVIEW_CACHE) > 4:
                        _REVIEW_CACHE.popitem(last=False)
            return data
        finally:
            with _REVIEW_LOCK:
                _REVIEW_FLIGHTS.pop(job).ready.set()

    def measured(self, payload):
        # Use the latest cumulative reading. Summing snapshots or repeated
        # last-request counters double counts work after context compaction.
        info = payload.get("info")
        totals = info.get("total_token_usage") if isinstance(info, dict) else None
        if not isinstance(totals, dict):
            return
        keys = ("input_tokens", "cached_input_tokens", "output_tokens", "total_tokens")
        values = {k: totals[k] for k in keys if type(totals.get(k)) is int and 0 <= totals[k] <= 2**53 - 1}
        if "total_tokens" in values:
            self.tokens = values

    def note(self, turn, phase, text):
        if turn and text and phase in ("final_answer", "commentary", None):
            key = "reported" if phase == "final_answer" else "progress"
            turn[key] = _excerpt(text)

    def record(self, call, name, *, receipt=None, command="", proof=None):
        if len(self.events) >= self.max_events:
            self.limited = True
            return
        index = len(self.events) + 1
        turn = call.get("turn")
        event = {"id": index, "turn": turn["turnIndex"] if turn else None, "name": name}
        if receipt is None and proof is None:
            call["entry"] = event
        else:
            event["parent"] = call["entry"]["id"]
        if receipt is not None:
            item = receipt["item"]
            start, end = receipt.get("started_at_ms"), receipt.get("completed_at_ms")
            if type(start) is int and 0 < start < 10**13:
                event["at"] = start
                if type(end) is int and start <= end < 10**13:
                    event["ms"] = end - start
            event["result"] = "observed"
            if item.get("status") in ("completed", "failed", "cancelled", "declined"):
                event["result"] = item["status"]
            if item["type"] == "CommandExecution":
                if type(item.get("exit_code")) is int:
                    event["code"] = item["exit_code"]
                if label := _program(command):
                    event["program"] = label
            if item["type"] == "FileChange" and isinstance(item.get("changes"), dict):
                # Log basenames from recorded edits, never the patch, stdin or cwd.
                paths = list(item["changes"])[:_MAX_LABELS]
                event["files"] = [scrub_sensitive_text(PurePosixPath(p).name[:128])
                                  for p in paths if isinstance(p, str) and not PurePosixPath(p).name.startswith(".")]
                event["fileCount"] = len(item["changes"])
        elif proof:
            event.update(result="observed", proof=proof)
        if "at" not in event and call["start"] is not None:
            event["at"] = call["start"]
        self.events.append(event)
        return event

    def complete(self, call):
        entry = call.get("entry")
        if not entry:
            return
        result = call.get("trace", {}).get("result")
        entry["result"] = result if result and result != "unknown" else "returned"
        start, end = call.get("start"), call.get("end")
        if start is not None and end is not None and end >= start:
            entry["ms"] = end - start

    def data(self):
        records = sorted(self.events, key=lambda e: e.get("at") or 0)
        result = {"measuredTokens": self.tokens, "records": records, "recordsLimited": self.limited}
        if self.max_events == _REVIEW_EVENTS and len(records) > _INLINE_RECORDS:
            # Bind a later drill-down to the exact receipts for that turn. An
            # append to a different turn must not invalidate earlier rows.
            groups = {}
            for row in records:
                if row["turn"] is not None:
                    groups.setdefault(str(row["turn"]), []).append(row)
            result["recordRevisions"] = {
                key: hashlib.sha256(json.dumps(rows, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
                for key, rows in groups.items()
            }
        return result


def session_projection(store, sid, repo_path, data_home, mock_state=None, *, review=False, records=""):
    if mock_state is not None:
        from .mock_fixtures import get_mock_session_detail_payload
        detail = get_mock_session_detail_payload(sid)
    elif sid.startswith("codex:"):
        from .external_sessions import _load_codex_detail
        # Resolve the requested rollout. Neither a global settings scan nor
        # inferred plugin ownership from today's catalog is needed for an answer.
        detail = _load_codex_detail(
            sid[6:], store.home_dir, (), (),
            journal=SessionJournal(max_events=_REVIEW_EVENTS if review else _MAX_EVENTS),
            review_bytes=_REVIEW_BYTES if review else None,
        )
    else:
        detail = store.get_session_detail(sid, repo_path=repo_path, agent_lens_home=data_home, _no_copy=True)
    if not detail or detail.get("id") != sid:
        return None
    keys = ("id", "title", "sourceApp", "lastModifiedIso", "durationSec", "runWindow", "turns", "runUsage", "commandExits", "toolUsage",
            "nestedToolUsage", "pollEvidence", "unverifiedWrappers", "unverifiedPolls", "conditionalScripts",
            "evidencePartial", "evidenceLimitMiB", "records", "recordsLimited", "measuredTokens")
    result = {key: detail[key] for key in keys if key in detail}
    if review and mock_state is None:
        from .session_review import skill_descriptions

        if "compactions" in detail:
            result["compactions"] = detail["compactions"]
        if records and records != "summary":
            turn = int(records)
            selected = [row for row in detail["turns"] if row["turnIndex"] == turn]
            if not selected:
                return None
            return {
                "id": sid, "turns": selected, "sourceApp": detail.get("sourceApp"),
                "records": [row for row in detail.get("records", ()) if row["turn"] == turn],
                "recordsLimited": bool(detail.get("recordsLimited")),
                "recordRevisions": {records: detail.get("recordRevisions", {}).get(records)},
            }
        if records == "summary" and "recordRevisions" in detail:
            result["recordRevisions"] = detail["recordRevisions"]
            result["editRecords"] = [
                {key: row[key] for key in ("turn", "files", "fileCount", "result") if key in row}
                for row in result.pop("records")
                if row.get("fileCount") and row.get("result") == "completed"
            ]
        workspace = str(detail.get("workspaceLabel") or "")
        if workspace and workspace not in ("Unbound workspace", "unassigned"):
            result["workspaceLabel"] = scrub_sensitive_text(PurePosixPath(workspace).name[:96])
        result["skillDescriptions"] = skill_descriptions(store.home_dir, detail)
    return result
