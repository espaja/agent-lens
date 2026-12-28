"""Private, short-lived proof of a native-log clearance. No conversation snapshots."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import Callable, Mapping, Optional, TYPE_CHECKING

from .intervention import (
    ClearedRequest, RECENT_CLEAR_SECONDS, SETTLE_SECONDS, _new_invocation, clearing_revision, intervention_for_item,
    event_prefix, occurrence_marker, prompt_marker, read_prompt_observations,
)
from .live_inbox import STALE_LIVE_TTL_SEC, _is_safe_private_dir, inbox_root

if TYPE_CHECKING:
    from .attention_ignores import RequestChoices

_NAME = "request-anchors.json"
_KEY = re.compile(r"[0-9a-f]{40}")
_SESSION = re.compile(r"(codex|claude|pi):[A-Za-z0-9_.:-]{1,160}")
_REASONS = {
    "codex": {"execution_end", "tool_result", "turn_end", "aborted"},
    "claude": {"claude_result", "turn_end"},
    "pi": {"prompt_end"},
}
_SOURCES = {"codex": "codex_hook", "claude": "claude_hook", "pi": "pi_extension"}


def valid_request_key(value: object) -> bool:
    return isinstance(value, str) and _KEY.fullmatch(value) is not None


def read_private_json(root: Path, name: str) -> object:
    if not _is_safe_private_dir(root):
        raise OSError("unsafe_inbox")
    fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1
                or st.st_mode & (0o077 if name == _NAME else 0o022)):
            raise OSError("unsafe_request_file")
        return json.load(stream)


def write_private_json(root: Path, name: str, data: object) -> None:
    """Only called with the live inbox writer lock held, after validating the old file."""
    fd, tmp = tempfile.mkstemp(dir=root, prefix=".requests-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            json.dump(data, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, root / name)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _timestamp(value: object) -> bool:
    return type(value) in (int, float) and 0 < value < 253402300800 and math.isfinite(value)


@dataclass(frozen=True)
class Anchor:
    # The request ID already binds the user turn, timestamp and opening event.
    # Do not add display strings here: even the session title can be user text.
    key: str
    sid: str
    turn: int
    observed: float
    at: float = 0
    reason: str = ""
    markers: frozenset[str] = frozenset()
    successor: str = ""

    @property
    def occurrence(self) -> str:
        return occurrence_marker(self.sid, self.key[:16], self.observed)

    @property
    def agent(self) -> str:
        return self.sid.partition(":")[0]

    @property
    def source(self) -> str:
        return _SOURCES[self.agent]

    def matches(self, request: Optional[dict]) -> bool:
        return bool(request and self.key == request["id"] and self.sid == request["sessionId"]
                    and self.turn == request["turn"] and self.observed == request["observedAt"])

    def restored(self, choices: RequestChoices) -> bool:
        return self.key in choices.recovered and self.markers <= choices.recovered[self.key]

    def current(self, choices: RequestChoices, now: float) -> bool:
        return (self.occurrence not in choices.removed and self.observed <= now and
                (self.restored(choices) or bool(self.at and self.at <= now < self.at + RECENT_CLEAR_SECONDS)))

    def identity_only(self) -> Anchor:
        return replace(self, at=0, reason="", markers=frozenset())

    def record(self) -> dict:
        row = {"id": self.key, "sessionId": self.sid, "turn": self.turn, "observedAt": self.observed}
        if self.markers:
            row.update(at=self.at, reason=self.reason, markers=sorted(self.markers))
        if self.successor:
            row["successor"] = self.successor
        return row

    def display(self, original: Optional[dict] = None) -> dict:
        # Labels are borrowed only from a newly verified original. A matching
        # session ID or a matching ordinal alone never licenses a link.
        data = {"id": self.key, "sessionId": self.sid, "turn": self.turn, "observedAt": self.observed,
                "agent": self.agent, "kind": "input" if self.agent == "pi" else "permission",
                "title": "", "workspaceLabel": "", "tool": ""}
        if self.matches(original):
            data.update({name: original[name] for name in ("title", "workspaceLabel", "tool")})
        else:
            data["turnUnavailable"] = True
        return data

    def clearance(self, original: Optional[dict]) -> ClearedRequest:
        row = self.display(original)
        row["clearing"] = {"id": clearing_revision(self.key, self.markers), "at": self.at,
                           "expiresAt": self.at + RECENT_CLEAR_SECONDS, "reason": self.reason}
        return ClearedRequest(row, self.markers, self.successor)

    def reminder(self) -> dict:
        return {**self.display(), "status": "unverified", "recovered": True,
                "expiresAt": self.observed + STALE_LIVE_TTL_SEC}

    @classmethod
    def from_clearance(cls, row: ClearedRequest) -> Anchor:
        r = row.request
        return cls(r["id"], r["sessionId"], r["turn"], r["observedAt"], r["clearing"]["at"],
                   r["clearing"]["reason"], row.markers, row.successor)

    def merge(self, other: Anchor, choices: RequestChoices) -> Anchor:
        # Pin the first verified identity and deadline, even if the first end
        # later disappears. Only a new, undisputed end after Restore starts a new window.
        if self.key != other.key or self.turn != other.turn or self.occurrence != other.occurrence:
            return self
        basis = other if self.restored(choices) or other.at < self.at else self
        return replace(basis, markers=self.markers | other.markers, successor=self.successor or other.successor)


def _decode(row: dict) -> Anchor:
    if not isinstance(row, dict):
        raise ValueError("invalid_anchor")
    key, sid, turn, observed = (row.get(k) for k in ("id", "sessionId", "turn", "observedAt"))
    at, reason = row.get("at", 0), row.get("reason", "")
    markers, successor = row.get("markers", []), row.get("successor", "")
    if (not valid_request_key(key) or not isinstance(sid, str) or not _SESSION.fullmatch(sid)
            or ".." in sid or type(turn) is not int or not 0 < turn <= 2**31 - 1 or not _timestamp(observed)
            or not isinstance(markers, list) or not all(valid_request_key(v) for v in markers)
            or (successor != "" and not valid_request_key(successor))
            or (markers and (not _timestamp(at) or at - observed < SETTLE_SECONDS
                             or not isinstance(reason, str) or reason not in _REASONS[sid.partition(":")[0]]))):
        raise ValueError("invalid_anchor")
    anchor = Anchor(key, sid, turn, observed, at, reason, frozenset(markers), successor)
    if anchor.record() != row:
        raise ValueError("unexpected_anchor_fields")
    return anchor


def load_anchors(agent_lens_home: Optional[Path]) -> dict[str, Anchor]:
    root = inbox_root(agent_lens_home)
    if not root.exists() and not root.is_symlink():
        return {}
    try:
        data = read_private_json(root, _NAME)
    except FileNotFoundError:
        return {}
    if (not isinstance(data, dict) or set(data) != {"version", "requests"}
            or type(data["version"]) is not int or data["version"] != 1
            or not isinstance(data["requests"], list)):
        raise ValueError("invalid_anchors")
    anchors = {}
    for row in data["requests"]:
        anchor = _decode(row)
        if anchor.occurrence in anchors:
            raise ValueError("duplicate_anchor")
        anchors[anchor.occurrence] = anchor
    return anchors


def save_anchors(agent_lens_home: Optional[Path], anchors: Mapping[str, Anchor]) -> None:
    rows = [anchor.record() for anchor in anchors.values()]
    for row in rows:
        _decode(row)
    write_private_json(inbox_root(agent_lens_home), _NAME, {"version": 1, "requests": rows})


def maintenance_delay(agent_lens_home: Optional[Path]) -> float:
    """A running server need not wait for a polling interval to discard an expired end."""
    now = time.time()
    try:
        ends = (a.at + RECENT_CLEAR_SECONDS for a in load_anchors(agent_lens_home).values() if a.at)
        return min(15.0, min((end - now for end in ends if end > now), default=15.0))
    except (OSError, ValueError, RecursionError):
        return 15.0


def read_with_anchors(
    home: Path, agent_lens_home: Optional[Path], anchors: Mapping[str, Anchor], now: float, **kwargs,
) -> dict:
    def known_retry(old: dict, new: dict) -> bool:
        anchor = anchors.get(prompt_marker(old))
        if not anchor:
            return False
        if anchor.successor == prompt_marker(new):
            return True
        return bool(anchor.at and _new_invocation(home, old, new, now, saved_end=anchor.at))

    return read_prompt_observations(home, agent_lens_home=agent_lens_home, now_ts=now,
                                    known_retry=known_retry if anchors else None, **kwargs)


def scan_clearances(
    home: Path, agent_lens_home: Optional[Path], choices: RequestChoices, saved: Mapping[str, Anchor], now: float,
    *, workspace: Optional[Callable[[dict], str]] = None, target: Optional[tuple[str, str, int, str]] = None,
) -> tuple[dict[str, Anchor], dict[str, dict], list[dict], dict]:
    """Read-only. Maintenance and the web view use the same evidence and identity rules."""
    closed: list[dict] = []
    live = read_with_anchors(home, agent_lens_home, saved, now, closed_prompts=closed)
    if not live["ok"]:
        raise OSError("incomplete_observations")
    anchors = {k: a for k, a in saved.items() if a.current(choices, now)}
    for p in closed:
        anchors.pop(prompt_marker(p), None)
    originals = {}
    for session in live["sessions"]:
        sid = session["sessionKey"]
        if target and sid != target[1]:
            continue
        for prompt in session["openPrompts"]:
            if target and not target[0].startswith(event_prefix(prompt["observationId"])):
                continue
            marker = prompt_marker(prompt)
            if marker in choices.removed:
                continue
            agent = sid.partition(":")[0]
            if _SOURCES.get(agent) != prompt["source"] or not _SESSION.fullmatch(sid) or ".." in sid:
                continue
            item = {"kind": "live_observation", "sessionId": sid, "agent": agent, "signalSource": prompt["source"],
                    "workspaceLabel": workspace(prompt) if workspace else "", "attention": "review_required"}
            found: list[ClearedRequest] = []
            current = intervention_for_item(home, item, prompt, now, recovered=choices.recovered, recent=found)
            old = anchors.get(marker)
            if found:
                current = found[0].request
                candidate = Anchor.from_clearance(found[0])
                if old and not old.matches(current):
                    continue
                anchors[marker] = old.merge(candidate, choices) if old else candidate
            elif old and prompt.get("successor") and not old.successor:
                anchors[marker] = replace(old, successor=prompt["successor"])
            if current and marker in anchors and anchors[marker].matches(current):
                originals[marker] = current
    return anchors, originals, closed, live
