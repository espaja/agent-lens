"""Short-lived, process-private continuation for one growing Codex review."""

from __future__ import annotations

import hashlib
import os
import sys
import threading
import time
from typing import NamedTuple

_MIN_BYTES = 4 * 1024 * 1024
_MAX_STATE = 32 * 1024 * 1024
_LIFETIME = 45
_LOCK = threading.Lock()
_latest = None
_release = None


class _Checkpoint(NamedTuple):
    key: tuple
    identity: tuple
    length: int
    lines: int
    digest: bytes
    run: object
    model: str
    cwd: str


def _within_budget(root) -> bool:
    """Count each object once, including containers with shared call/turn references."""
    stack, seen, remaining = [root], set(), _MAX_STATE
    while stack:
        value = stack.pop()
        address = id(value)
        if address in seen:
            continue
        seen.add(address)
        remaining -= sys.getsizeof(value)
        if remaining < 0:
            return False
        if isinstance(value, dict):
            stack.extend(value)
            stack.extend(value.values())
        elif isinstance(value, (tuple, list, set)):
            stack.extend(value)
        elif hasattr(value, "__dict__"):
            stack.append(vars(value))
    return True


def _eligible(run):
    # A pending mirror contains raw input. A poll prefix contains unfinished
    # output digest state. Neither may survive beyond this request.
    if (run.mirror or run.trace.command or run.polls.prefixes or run.has_user_command
            or run.journal.limited or not run.turns):
        return False
    for keys in (run.ids, run.receipts, run.trace.pending, run.polls.chunks):
        if any(len(key) > 256 or not key.isascii() or not key.isprintable() for key in keys):
            return False
    if run.trace.step is not None and type(run.trace.step) is not int:
        return False
    if any(v and v[2] is not None and type(v[2]) is not int for v in run.polls.completed.values()):
        return False
    for call in run.direct_mcp:
        plugin = call.get("plugin")
        if plugin is not None and (not isinstance(plugin, str) or len(plugin) > 256):
            return False
    return _within_budget(run)


def _expire():
    global _latest, _release
    with _LOCK:
        if _release is threading.current_thread():
            _latest = _release = None


class ReviewCursor:
    """Verify all preceding bytes on the same open stream before skipping a single event."""

    def __init__(self, key, signature):
        self.key = key
        self.signature = signature
        self.identity = signature[:3]
        self.active = (signature[0].endswith(".jsonl") and signature[3] >= _MIN_BYTES
                       and abs(time.time() - signature[4] / 1e9) < 300)
        self.digest = hashlib.sha256()
        self.length = 0
        self.lines = 0
        self.boundary = False
        self.resumed = None
        self.staged = None

    def start(self, stream):
        global _latest
        if not self.active:
            return 0
        with _LOCK:
            previous = _latest
            if not previous or previous.key != self.key:
                return 0
            _latest = None  # Only one reader may own and extend this state.
        if previous.identity != self.identity or previous.length >= self.signature[3]:
            return 0
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) != self.identity[1:]:
            return 0
        length = 0
        while length < previous.length:
            block = stream.read(min(previous.length - length, 1024 * 1024))
            if not block:
                break
            self.digest.update(block)
            length += len(block)
        if length != previous.length or self.digest.digest() != previous.digest:
            stream.seek(0)
            self.digest = hashlib.sha256()
            return 0
        self.resumed = previous
        self.length = previous.length
        self.lines = previous.lines
        return self.length

    def observe(self, raw):
        self.digest.update(raw)
        self.lines += 1
        self.length += len(raw)
        self.boundary = raw.endswith(b"\n")

    def stage(self, run, model, cwd):
        if self.active and self.boundary and _eligible(run):
            # Preserve call/turn references on the original, not a closed report.
            self.staged = _Checkpoint(self.key, self.identity, self.length, self.lines,
                                       self.digest.digest(), run, model, cwd)
            return run.for_report()
        return run

    def matches_growth(self, path, finished):
        """Only share a moving file if the completed projection matches every byte."""
        if (not finished or finished[:3] != self.identity
                or not self.signature[3] < finished[3] == self.length):
            return False
        check = hashlib.sha256()
        try:
            with path.open("rb") as stream:
                remaining = self.length
                while remaining:
                    chunk = stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        return False
                    remaining -= len(chunk)
                    check.update(chunk)
        except OSError:
            return False
        return check.digest() == self.digest.digest()

    def publish(self):
        global _latest, _release
        if self.staged is None:
            return
        with _LOCK:
            if _release:
                _release.cancel()
            _latest = self.staged
            _release = threading.Timer(_LIFETIME, _expire)
            _release.daemon = True
            _release.start()
