"""Explain a selected Activity sample without exposing commands, arguments or output."""

from __future__ import annotations

from bisect import bisect_right
from collections import deque
from dataclasses import dataclass
import json
import re
import sqlite3

from .activity import _parse_tail_file_checked, _recent_source
from .schema import parse_iso_timestamp, ts_to_iso
from .session_answers import _program, _REVIEW_BYTES
from .session_archive import read_messages
from .session_store import unquote_arg

# A feed can have hundreds of events. Keep the on-demand read bounded too.
_MAX_FAILURES = 128
_TASK = r"[\w.-]{1,96}/task-\d{1,12}"
_STARTED = re.compile(r"^(?:Created At: [^\n]{1,80}\n)?Tool is running as a background task with task id: (" + _TASK + r")\s*$", re.M)
_FINISHED = re.compile(
    r'\[Message\] timestamp=\S{1,48} sender=(' + _TASK +
    r') priority=\w{1,64} content=Task id "\1" finished with result:\r?\n'
    r'Duration: [^\n]{1,64}\nCommand exited with code (-?\d{1,9})\.(?:\r?\n|$)'
)
_PATH_CALL = re.compile(
    r"""\bPath\((['"])([^\n'"\\]{1,1024})\1\)\.(read|read_text|read_bytes)\("""
)
_PATH_ERROR = re.compile(r"AttributeError: '(?:PosixPath|WindowsPath|Path)' object has no attribute 'read'")
_CAUSES = (
    ("path_read", _PATH_ERROR),
    ("invalid_json", re.compile(r"\bJSONDecodeError:|\bUnexpected token .{0,60} in JSON")),
    ("syntax", re.compile(r"\b(?:SyntaxError|IndentationError):|syntax error near unexpected token")),
    ("missing_module", re.compile(r"\bModuleNotFoundError:|Cannot find module ")),
    ("missing_program", re.compile(r"command not found|not recognized as an internal or external command", re.I)),
    ("missing_path", re.compile(r"No such file or directory|\bFileNotFoundError:", re.I)),
    ("attribute", re.compile(r"\bAttributeError:")),
    ("type", re.compile(r"\bTypeError:")),
    ("address_used", re.compile(r"address already in use|\bEADDRINUSE\b", re.I)),
    ("rate_limit", re.compile(r"\b(?:429 Too Many Requests|rate limit exceeded)\b", re.I)),
)


def _cause(reason, text, code):
    if reason in ("timeout", "permission", "request_failed"):
        return reason
    for name, pattern in _CAUSES:
        if pattern.search(text):
            return name
    return "missing_program" if code == 127 else "error"


def _command(block):
    name = block.get("name")
    if name not in ("run_command", "exec_command", "Bash", "bash", "shell", "local_shell_call"):
        return "", ""
    args = block.get("args") or block.get("input") or block.get("arguments") or block.get("action")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            return "", ""
    if not isinstance(args, dict):
        return "", ""
    cmd = args.get("CommandLine") or args.get("cmd") or args.get("command")
    if name == "run_command":
        cmd = unquote_arg(cmd)
    cwd = args.get("Cwd") or args.get("cwd") or args.get("workdir") or ""
    return (cmd.strip(), cwd) if isinstance(cmd, str) and isinstance(cwd, str) else ("", "")


def _when(raw):
    ts = parse_iso_timestamp(raw.get("created_at") or raw.get("timestamp"))
    return ts if ts and 0 < ts < 10**10 else 0


@dataclass
class _Attempt:
    offset: int
    at: float
    program: str = ""
    identity: tuple = ()
    method: str = ""
    receipt: dict | None = None


class FailureReview:
    """Observe the existing trace matcher on a single, uncached reread of its window."""

    def __init__(self):
        self.calls = {}
        self.latest = {}
        self.background = {}
        self.failures = deque(maxlen=_MAX_FAILURES)
        self.segment = 0
        self.direct = None
        self.single_command = False

    def gap(self):
        # A missing entry could have been a new request or a different command.
        self.segment += 1
        self.direct = None
        self.background.clear()
        self.calls.clear()

    def begin(self, raw, offset):
        self.offset = offset
        self.time = _when(raw)
        kind = raw.get("type")
        msg = raw.get("message") or raw.get("payload") or {}
        if not isinstance(msg, dict):
            msg = {}
        if (kind == "USER_INPUT" or msg.get("type") in ("user_message", "task_started")
                or msg.get("role") == "user" and not (
                    isinstance(msg.get("content"), list) and
                    any(isinstance(b, dict) and b.get("type") == "tool_result" for b in msg["content"])
                )):
            self.gap()
        if kind == "PLANNER_RESPONSE":
            self.direct = None
            calls = raw.get("tool_calls")
            self.single_command = isinstance(calls, list) and sum(
                isinstance(c, dict) and c.get("name") == "run_command" for c in calls
            ) == 1
        fields = raw.get("truncated_fields")
        self.truncated = isinstance(fields, list) and "tool_calls" in fields
        if kind == "SYSTEM_MESSAGE" and raw.get("status") == "DONE" and self.background:
            text = str(raw.get("content") or "")[:1600]
            # A success string printed by a tool is not a completion notice.
            header = text.partition("<SYSTEM_MESSAGE>\n")[2]
            match = _FINISHED.match(header)
            if match and (attempt := self.background.pop(match[1], None)):
                self._finish(attempt, raw, int(match[2]))

    def call(self, item, block):
        attempt = _Attempt(self.offset, self.time)
        self.calls[item["key"]] = attempt
        if self.single_command and block.get("name") == "run_command":
            self.direct = attempt
        cmd, cwd = _command(block)
        if not cmd:
            return
        attempt.program = _program(cmd) or ""
        if not self.truncated and "<truncated " not in cmd:
            attempt.identity = (self.segment, item["tool"], cwd, cmd)
        # A Python read can be retried with a corrected method. Require the
        # same explicit resource, not just another successful Python command.
        if attempt.program in ("python", "python3"):
            paths = list(_PATH_CALL.finditer(cmd))
            if len(paths) == 1:
                match = paths[0]
                attempt.method = match[3]
                expression = cmd[:match.start()].rsplit("\n", 1)[-1].strip()
                if expression.startswith("#"):
                    return
                resource = (self.segment, item["tool"], cwd, attempt.program, expression, match[2])
                if attempt.method == "read":
                    attempt.identity = resource
                else:
                    self.latest[resource] = attempt
        if attempt.identity:
            self.latest[attempt.identity] = attempt

    def _finish(self, attempt, raw, code):
        if type(code) is not int or raw.get("status") in ("FAILED", "ERROR") and code == 0:
            return
        receipt = {"code": code, "at": ts_to_iso(self.time)}
        if type(raw.get("step_index")) is int:
            receipt["step"] = raw["step_index"]
        attempt.receipt = receipt

    def result(self, item, raw, text, code, reason):
        attempt = self.calls.get(item["key"]) if item else None
        if raw.get("type") in ("GENERIC", "COMMAND_RESULT"):
            # Antigravity can mix one command with several non-command tools.
            # Do not pair ambiguous batches or a result carrying a different ID.
            if not raw.get("call_id") and (type(code) is int or raw.get("status") == "RUNNING"):
                attempt = attempt or self.direct
                self.direct = None
            if attempt and raw.get("status") == "RUNNING" and (task := _STARTED.match(text)):
                self.background[task[1]] = attempt
        if attempt and not (reason and code == 0):
            self._finish(attempt, raw, code)
        if reason and item:
            cause = _cause(reason, text, code)
            data = {"key": item["key"], "tool": item["tool"], "cause": cause,
                    "at": ts_to_iso(self.time) or item["at"]}
            if type(code) is int:
                data["code"] = code
            if type(raw.get("step_index")) is int:
                data["step"] = raw["step_index"]
            if attempt and attempt.program:
                data["program"] = attempt.program
            self.failures.append((data, attempt, self.offset, self.time))

    def rows(self, starts, replies):
        times = [t for t, _ in starts]
        for data, attempt, offset, ts in self.failures:
            at = (attempt.at if attempt else 0) or ts
            index = bisect_right(times, at)
            if index:
                turn = starts[index - 1][1]
                data["turn"] = turn
                if ts and replies.get(turn, 0) > ts:
                    data["replyAt"] = ts_to_iso(replies[turn])
            later = self.latest.get(attempt.identity) if attempt and attempt.identity else None
            if later and later.offset > offset and later.receipt:
                if attempt.method != "read":
                    data["retry"] = later.receipt
                elif data["cause"] == "path_read" and later.method in ("read_text", "read_bytes"):
                    data.update(method=later.method, retry=later.receipt)
            yield data


def _turn_times(source, size):
    # This runs only for the selected session. Use the same budget as its
    # review, and never pass any of the message bodies to the activity view.
    if size > _REVIEW_BYTES:
        return [], {}
    messages, automated, malformed = read_messages(source, verify_source=True)
    if automated or malformed:
        return [], {}
    starts, replies = [], {}
    for turn, role, _, stamp in messages:
        ts = parse_iso_timestamp(stamp)
        if role == "assistant":
            if ts and 0 < ts < 10**10:
                replies[turn] = max(replies.get(turn, 0), ts)
        elif not ts or not 0 < ts < 10**10 or (starts and starts[-1][0] >= ts):
            return [], {}
        else:
            starts.append((ts, turn))
    return starts, replies


def review_failures(store, sid):
    """Match a freshly sampled trace to visible turn numbers, without persisting the analysis."""
    try:
        source = _recent_source(store, sid)
        if not source or source.path.is_symlink() or not source.path.is_file():
            return None
        before = source.path.stat()
        review = FailureReview()
        sample, malformed = _parse_tail_file_checked(source.path, before.st_size, review=review)
        times = _turn_times(source, before.st_size) if review.failures and not malformed else ([], {})
        after = source.path.stat()
        if (before.st_dev != after.st_dev or before.st_ino != after.st_ino or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
            return None
        return {"id": sid, "partial": sample["partial"], "total": sample["failures"],
                "failures": list(review.rows(*times))}
    except (OSError, ValueError, TypeError, RuntimeError, OverflowError, sqlite3.Error):
        return None
