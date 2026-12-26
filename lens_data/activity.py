"""Small read-only projections of recent local tool events. Never return arguments or logs."""

from __future__ import annotations

import json
import pathlib
import re
import sqlite3
import threading
import time
from collections import Counter
from functools import lru_cache

from .parse_cache import cache_get, cache_put, file_stat_sig, is_path_under_home
from .schema import parse_iso_timestamp, scrub_sensitive_text, ts_to_iso

_RECENT_SESSIONS_TTL = 1.5
_RECENT_SESSIONS_LOCK = threading.Lock()
_RECENT_SESSIONS_INFLIGHT: dict[tuple[int, int], threading.Event] = {}
_RECENT_SESSIONS_CACHE: dict[tuple[int, int], tuple[float, dict]] = {}

WINDOW = 512 * 1024
_EXIT = re.compile(
    r"^(?:Process exited with code |Exit code:\s*|Command exited with (?:status |code )?)(-?\d+)\b",
    re.MULTILINE,
)
_WRAPPED_EXIT = re.compile(r'^\s*\{[^\n]{0,200}?"exit_code"\s*:\s*(-?\d+)\b')
_NAME = re.compile(r"^[\w.:-]{1,100}$")


def _name(value):
    text = str(value or "")
    return scrub_sensitive_text(text) if _NAME.fullmatch(text) else "tool"


def _tool(block):
    name = _name(block.get("name") or block.get("type"))
    # Codex often wraps calls in a JS executor. Keep only the tool identifier.
    if name == "exec" and isinstance(block.get("input"), str):
        nested = re.findall(r"\bawait\s+tools\.(\w+)\s*\(", block["input"][:2048])
        if len(set(nested)) == 1:
            return _name(nested[0])
    return name


def _output(value):
    if isinstance(value, list):
        return "\n".join(str(x.get("text") or "")[:1200] for x in value[:4] if isinstance(x, dict))
    return str(value or "")[:1800]


def _reason(text, code, failed):
    if not failed and code in (0, None):
        return ""
    if re.search(r"permission denied|not permitted|access denied|approval required", text, re.IGNORECASE):
        return "permission"
    if code == 124 or re.search(r"timed? ?out|deadline exceeded", text, re.IGNORECASE):
        return "timeout"
    if re.search(
        r"API error|connection (?:refused|reset)|network is unreachable|unable to connect",
        text,
        re.IGNORECASE,
    ):
        return "request_failed"
    return "error"


class Trace:
    """Match results by native call ID. Without an ID, keep ambiguous failures separate."""

    def __init__(self):
        self.events = []
        self.pending = {}
        self.last = ""
        self.step = None
        self.last_event = None
        self.start = 0
        self.command = None

    def feed(self, raw, turn=None):
        if not isinstance(raw, dict):
            return
        stamp = parse_iso_timestamp(raw.get("timestamp") or raw.get("created_at"))
        stamp = ts_to_iso(stamp) if stamp and 0 < stamp < 10000000000 else ""
        self.step = raw.get("step_index")
        before = len(self.events)
        kind = raw.get("type")
        data = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}
        sub = data.get("type")

        def call(block):
            item = {"tool": _tool(block), "at": stamp, "result": "unknown"}
            if isinstance(self.step, int):
                item["step"] = self.step
            item["key"] = f"{self.start}.{len(self.events) - before}"
            self.events.append(item)
            key = block.get("call_id") or block.get("id")
            if key:
                self.pending[str(key)] = (item, turn)
            self.last_event = item
            self.last = "call"

        def result(key, text, code=None, failed=False, fallback="tool", direct=None):
            item, owner = self.pending.pop(str(key), (None, turn)) if key else (None, turn)
            if direct and not key:
                item, command = direct
                if code == 1 and command:
                    from .session_store import _classify_command_diagnostic

                    if _classify_command_diagnostic(command, text, code) == "benign":
                        item.update(result="probe", code=code, end=stamp)
                        self.last_event, self.last = item, "result"
                        return
            reason = _reason(text, code, failed)
            if item is None:
                if not reason:
                    return
                item = {"tool": _name(fallback), "at": stamp}
                if isinstance(self.step, int):
                    item["step"] = self.step
                item["key"] = f"{self.start}.{len(self.events) - before}"
                self.events.append(item)
            item.update(result=reason or "returned", code=code, end=stamp)
            self.last_event = item
            self.last = "failure" if reason else "result"
            if reason and owner is not None:
                owner["errorCount"] += 1
                owner["hasAnomaly"] = True
                owner["severity"] = "warn"
                owner["errorSummaries"].append(
                    f"{item['tool']} · {reason}" + (f" ({code})" if code is not None else "")
                )

        if kind == "response_item":
            if sub in ("function_call", "custom_tool_call", "local_shell_call"):
                call(data)
            elif sub in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                text = _output(data.get("output"))
                match = _EXIT.search(text[:350])
                if text.startswith("Script completed") and "Output:\n" in text:
                    match = _WRAPPED_EXIT.match(text.split("Output:\n", 1)[1])
                result(
                    data.get("call_id"),
                    text,
                    int(match[1]) if match else None,
                    text.startswith(("Error:", "Script failed", "failed to parse", "tool call error"))
                    or data.get("status") == "failed",
                )
            elif sub == "message" and data.get("role") == "assistant" and data.get("phase") == "final_answer":
                self.last = "reply"
        elif kind == "event_msg":
            if sub in ("turn_aborted", "task_aborted"):
                self.last = "interrupted"
            elif sub == "task_complete":
                self.last = "reply"
            elif sub in ("task_started", "user_message"):
                self.last = "request"
            elif sub == "error":
                result(None, _output(data.get("message")), failed=True, fallback="agent")
        elif kind == "PLANNER_RESPONSE":
            self.command = None
            calls = raw.get("tool_calls")
            if isinstance(calls, list) and calls:
                for entry in calls:
                    if isinstance(entry, dict):
                        call(entry)
                        if len(calls) == 1 and entry.get("name") == "run_command":
                            args = entry.get("args")
                            cmd = args.get("CommandLine") if isinstance(args, dict) else None
                            self.command = (self.events[-1], cmd if isinstance(cmd, str) else "")
            elif raw.get("content"):
                self.last = "reply"
        elif kind == "USER_INPUT":
            self.command = None
            self.last = "request"
        elif kind in ("GENERIC", "ERROR_MESSAGE", "TOOL_RESULT", "COMMAND_RESULT"):
            code = raw.get("exit_code")
            direct = self.command if isinstance(code, int) and kind in ("GENERIC", "COMMAND_RESULT") else None
            self.command = None
            result(
                raw.get("call_id"),
                _output(raw.get("error") or raw.get("content")),
                code if isinstance(code, int) else None,
                kind == "ERROR_MESSAGE" or raw.get("status") in ("ERROR", "FAILED"),
                "agent" if kind == "ERROR_MESSAGE" else "command",
                direct,
            )
        elif kind in ("message", "user", "assistant"):
            msg = raw.get("message")
            if not isinstance(msg, dict):
                return
            role = msg.get("role") or kind
            if role == "toolResult":
                result(
                    msg.get("toolCallId"),
                    _output(msg.get("content")),
                    failed=msg.get("isError") is True,
                    fallback=msg.get("toolName"),
                )
                return
            if msg.get("stop_reason") == "end_turn" or msg.get("stopReason") == "stop":
                self.last = "reply"
            blocks = msg.get("content")
            if isinstance(blocks, list):
                for block in blocks:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") in ("tool_use", "toolCall"):
                        call(block)
                    elif block.get("type") == "tool_result":
                        result(
                            block.get("tool_use_id"),
                            _output(block.get("content")),
                            failed=block.get("is_error") is True,
                        )

    def project(self, partial):
        failures = [
            e for e in self.events if e["result"] in ("error", "timeout", "permission", "request_failed")
        ]
        last = self.last_event or {}
        streak = 0
        for event in reversed(self.events):
            if event["result"] != last["result"] or event["tool"] != last["tool"]:
                break
            streak += 1
        counts = Counter(e["result"] for e in failures)
        counts["error"] += counts.pop("request_failed", 0)
        return {
            "state": self.last or "unknown",
            "streak": streak,
            "counts": dict(counts),
            "partial": partial,
            "total": len(self.events),
            "latest": self.last_event,
            "failures": len(failures),
            "latestFailure": failures[-1] if failures else None,
            "events": self.events[-32:],
        }


@lru_cache(maxsize=256)
def _tail(path, size, mtime_ns):
    sig = file_stat_sig(path)
    use_disk = bool(
        sig is not None
        and sig[4] == size
        and sig[3] == mtime_ns
        and is_path_under_home(path)
    )
    if use_disk and sig is not None:
        cached = cache_get(pathlib.Path.home(), "act_trace", "v1", sig[0], sig)
        if isinstance(cached, dict) and "state" in cached and "events" in cached:
            return cached
    trace = Trace()
    with path.open("rb") as stream:
        if size > WINDOW:
            stream.seek(size - WINDOW)
            # Ignore a partial leading record without scanning any earlier bytes.
            stream.readline(WINDOW)
        trace.start = stream.tell()
        raw = stream.read(max(0, size - trace.start))
    partial = size > WINDOW
    for line in raw.splitlines(keepends=True):
        try:
            trace.feed(json.loads(line))
        except (ValueError, TypeError, OverflowError, RecursionError):
            partial = True
        finally:
            trace.start += len(line)
    proj = trace.project(partial)
    if use_disk and sig is not None:
        cache_put(pathlib.Path.home(), "act_trace", "v1", sig[0], sig, proj)
    return proj


def recent_trace(path):
    if path and path.suffix == ".jsonl":
        try:
            stat = path.stat()
            if path.is_file():
                return _tail(path, stat.st_size, stat.st_mtime_ns)
        except OSError:
            return None
    return None


def signals(activity):
    if not activity:
        return {}
    counts = Counter(activity["counts"])
    category = (activity["latestFailure"] or {}).get("result", "none")
    return {
        "activity": activity,
        "anomalyCount": activity["failures"],
        "anomalySeverity": "warn" if activity["failures"] else "none",
        "issueCategory": "error" if category == "request_failed" else category,
        "issueCounts": {key: counts[key] for key in ("error", "timeout", "permission", "benign")},
    }


def recent_sessions(store, limit=60):
    from .external_sessions import scan_external_session_summaries
    from .session_archive import lookup

    cache_key = (id(store), int(limit))
    now = time.monotonic()
    with _RECENT_SESSIONS_LOCK:
        hit = _RECENT_SESSIONS_CACHE.get(cache_key)
        if hit is not None and (now - hit[0]) < _RECENT_SESSIONS_TTL:
            return {"scannedAt": hit[1]["scannedAt"], "sessions": list(hit[1]["sessions"])}
        ev = _RECENT_SESSIONS_INFLIGHT.get(cache_key)
        if ev is None:
            ev = threading.Event()
            _RECENT_SESSIONS_INFLIGHT[cache_key] = ev
            is_owner = True
        else:
            is_owner = False

    if not is_owner:
        ev.wait(timeout=5.0)
        with _RECENT_SESSIONS_LOCK:
            hit = _RECENT_SESSIONS_CACHE.get(cache_key)
            if hit is not None and (time.monotonic() - hit[0]) < _RECENT_SESSIONS_TTL:
                return {"scannedAt": hit[1]["scannedAt"], "sessions": list(hit[1]["sessions"])}

    try:
        native = store._build_session_index([])[2]
        external = scan_external_session_summaries(store.home_dir, [], limit=limit, activity=True)
        rows = sorted([*native, *external], key=lambda s: s["lastModifiedIso"], reverse=True)
        try:
            archive = lookup(store.home_dir, [s["id"] for s in rows[:limit]])
        except (sqlite3.Error, OSError):
            archive = {}
        items = []
        for row in rows[:limit]:
            activity = row.get("activity")
            if row["sourceApp"] not in ("codex", "claude", "pi"):
                root = store._find_brain_dir(row["id"], row["sourceApp"])
                if root:
                    activity = recent_trace(root / ".system_generated/logs/transcript.jsonl")
            last = (activity or {}).get("latest") or {}
            updated = max(row["lastModifiedIso"], last.get("end") or last.get("at") or "")
            archived = archive.get(row["id"].lower())
            items.append(
                {
                    "id": row["id"],
                    "archivedAt": archived["updated"] if archived else None,
                    "sourceApp": row["sourceApp"],
                    "lastModifiedIso": updated,
                    "title": scrub_sensitive_text(row["title"]),
                    "workspaceLabel": scrub_sensitive_text(row["workspaceLabel"].removeprefix("External · ")),
                    "activity": activity,
                }
            )
        items.sort(key=lambda item: item["lastModifiedIso"], reverse=True)
        payload = {"scannedAt": ts_to_iso(time.time()), "sessions": items}
        with _RECENT_SESSIONS_LOCK:
            if len(_RECENT_SESSIONS_CACHE) > 32:
                _RECENT_SESSIONS_CACHE.clear()
            _RECENT_SESSIONS_CACHE[cache_key] = (time.monotonic(), payload)
        return {"scannedAt": payload["scannedAt"], "sessions": list(payload["sessions"])}
    finally:
        if is_owner:
            with _RECENT_SESSIONS_LOCK:
                done_ev = _RECENT_SESSIONS_INFLIGHT.pop(cache_key, None)
            if done_ev is not None:
                done_ev.set()


def recent_exchange(store, sid: str):
    """Read one recent session by discovery ID, never by a client-supplied path."""
    from .session_archive import read_messages, sources

    if not sid or not any(row["id"] == sid for row in recent_sessions(store)["sessions"]):
        return None
    try:
        source = next((s for s in sources(store.home_dir) if s.id == sid and not s.system), None)
        if (
            not source
            or source.inline
            or source.path.suffix != ".jsonl"
            or not source.path.resolve().is_relative_to(store.home_dir.resolve())
        ):
            return None
        messages, automated, malformed = read_messages(source)
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        return None
    if automated:
        return None
    question = next((m for m in reversed(messages) if m[1] == "user"), None)
    if not question:
        return None
    answer = next((m for m in reversed(messages) if m[0] == question[0] and m[1] == "assistant"), None)

    def excerpt(message):
        if not message:
            return None
        body = message[2].strip()
        if message[1] == "user" and body.startswith(("# Files mentioned", "## Referenced chats")):
            body = body.partition("## My request:")[2].strip() or body
        return body[:360] + ("…" if len(body) > 360 else "")

    return {
        "turn": question[0],
        "question": excerpt(question),
        "answer": excerpt(answer),
        "partial": bool(malformed),
    }
