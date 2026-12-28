"""Per-request display choices. No edits to observations or agent sessions."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import threading
import time
from typing import Callable, Iterator, NamedTuple, Optional

from .clearance_history import (
    Anchor, load_anchors, read_private_json, save_anchors, scan_clearances, valid_request_key, write_private_json,
)
from .intervention import (
    RECENT_CLEAR_SECONDS, ClearedRequest, confirmed_closure, event_prefix, occurrence_marker, prompt_marker,
)
from .live_inbox import _consumer_lock, _is_safe_private_dir, inbox_root

_WRITE_LOCK = threading.Lock()
_NAME = "ignored-requests.json"


class RequestChoices(NamedTuple):
    ignored: set[str]
    removed: set[str]
    recovered: dict[str, frozenset[str]]


def _keys(data: object) -> set[str]:
    if not isinstance(data, list) or not all(valid_request_key(key) for key in data):
        raise ValueError("invalid_ignore_file")
    return set(data)


def _load(root: Path) -> RequestChoices:
    try:
        data = read_private_json(root, _NAME)
    except FileNotFoundError:
        return RequestChoices(set(), set(), {})
    if isinstance(data, list):
        return RequestChoices(_keys(data), set(), {})
    if not isinstance(data, dict):
        raise ValueError("invalid_ignore_file")
    recovered = {}
    if data.get("version") == 3 and set(data) == {"version", "ignored", "removed", "recovered"}:
        if not isinstance(data["recovered"], dict):
            raise ValueError("invalid_ignore_file")
        for key, markers in data["recovered"].items():
            if not valid_request_key(key) or not markers:
                raise ValueError("invalid_ignore_file")
            recovered[key] = frozenset(_keys(markers))
    elif data.get("version") != 2 or set(data) != {"version", "ignored", "removed"}:
        raise ValueError("invalid_ignore_file")
    return RequestChoices(_keys(data["ignored"]), _keys(data["removed"]), recovered)


def request_choices(agent_lens_home: Optional[Path]) -> RequestChoices:
    root = inbox_root(agent_lens_home)
    if not root.exists() and not root.is_symlink():
        return RequestChoices(set(), set(), {})
    return _load(root)


def ignored_request_ids(agent_lens_home: Optional[Path], *, strict: bool = False) -> set[str]:
    try:
        return request_choices(agent_lens_home).ignored
    except (OSError, ValueError, RecursionError):
        # Never let unreadable preferences suppress a newly arrived request.
        if strict:
            raise
        return set()


def _save(root: Path, choices: RequestChoices) -> None:
    # Keep older formats until needed. This file only records display choices
    # and the digests of disputed outcomes, separate from short-lived history.
    ignored = sorted(choices.ignored)
    if choices.recovered:
        payload = {"version": 3, "ignored": ignored, "removed": sorted(choices.removed),
                   "recovered": {key: sorted(value) for key, value in sorted(choices.recovered.items())}}
    else:
        payload = {"version": 2, "ignored": ignored, "removed": sorted(choices.removed)} if choices.removed else ignored
    write_private_json(root, _NAME, payload)


@contextmanager
def _edit(agent_lens_home: Optional[Path]) -> Iterator[RequestChoices]:
    """Merge with the latest preferences, including concurrent actions in other windows."""
    root = inbox_root(agent_lens_home)
    if not _is_safe_private_dir(root):
        raise OSError("unsafe_inbox")
    with _WRITE_LOCK, _consumer_lock(root) as locked:
        if not locked:
            raise OSError("ignore_lock_unavailable")
        current = _load(root)  # Do not overwrite a damaged or untrusted file.
        updated = RequestChoices(current.ignored.copy(), current.removed.copy(), current.recovered.copy())
        yield updated
        if updated != current:
            _save(root, updated)


def change_request_choice(agent_lens_home: Optional[Path], request: dict, action: str) -> bool:
    """Only an ignored occurrence can be removed. A stale undo cannot revive it."""
    key = request["id"]
    if not valid_request_key(key) or action not in ("ignore", "restore", "remove"):
        raise ValueError("invalid_ignore_target")
    marker = occurrence_marker(request["sessionId"], key[:16], request["observedAt"])
    with _edit(agent_lens_home) as choices:
        if marker in choices.removed:
            return False
        if action == "remove":
            if key not in choices.ignored:
                return False
            choices.removed.add(marker)
            choices.recovered.pop(key, None)
        if action == "ignore":
            choices.ignored.add(key)
        else:
            choices.ignored.discard(key)
    return True


def change_selected_choices(
    agent_lens_home: Optional[Path], ignored: bool, lookup: Callable[[], Optional[list[dict]]],
) -> Optional[list[str]]:
    """Recheck once under the writer lock and commit only actual visibility changes."""
    with _edit(agent_lens_home) as choices:
        rows = lookup()
        if rows is None:
            return None
        changed = []
        for row in rows:
            key = row["id"]
            marker = occurrence_marker(row["sessionId"], key[:16], row["observedAt"])
            # Undo must not restore an earlier ignore from another window.
            if marker not in choices.removed and (key in choices.ignored) != ignored:
                changed.append(key)
        if ignored:
            choices.ignored.update(changed)
        else:
            choices.ignored.difference_update(changed)
    return changed


def recover_cleared_request(
    agent_lens_home: Optional[Path], lookup: Callable[[RequestChoices], Optional[ClearedRequest]],
) -> bool:
    """Validate the occurrence, evidence and deadline under the same lock as Ignore/Remove."""
    with _edit(agent_lens_home) as choices:
        match = lookup(choices)
        if not match or match.request["clearing"]["expiresAt"] <= time.time():
            return False
        key = match.request["id"]
        # Save before changing the preference. If either write fails, no
        # restored reminder can become detached from its original identity.
        saved = load_anchors(agent_lens_home)
        anchor = Anchor.from_clearance(match)
        if saved.get(anchor.occurrence) != anchor:
            saved[anchor.occurrence] = anchor
            save_anchors(agent_lens_home, saved)
        choices.ignored.discard(key)
        choices.recovered[key] = choices.recovered.get(key, frozenset()) | match.markers
        return True


def retire_closed_ignores(home: Path, agent_lens_home: Optional[Path]) -> int:
    """Service maintenance. Read first, then commit only against the same snapshot."""
    now = time.time()
    try:
        before = request_choices(agent_lens_home)
        saved = load_anchors(agent_lens_home)
    except (OSError, ValueError, RecursionError):
        return 0
    try:
        anchors, _, closed, live = scan_clearances(home, agent_lens_home, before, saved, now)
    except (OSError, ValueError, RecursionError):
        # An incomplete inbox proves no end. Expiry still applies.
        anchors = {k: a for k, a in saved.items() if a.current(before, now)}
        closed, live = [], {"sessions": []}
    keys = before.ignored | before.recovered.keys()
    prefixes = {key[:16] for key in keys}
    retire: dict[str, Optional[float]] = {}

    def check(prompt: dict, *, hook_closed: bool) -> None:
        if event_prefix(prompt["observationId"]) not in prefixes:
            return
        marker = prompt_marker(prompt)
        pinned = saved.get(marker)
        if hook_closed and pinned:
            # The observer matched the exact opener. Its transcript may
            # already be gone, or a different turn may occupy that number.
            retire[pinned.key] = None
            return
        anchor = anchors.get(marker)
        if anchor and not anchor.restored(before):
            retire[anchor.key] = anchor.at
            return
        match = confirmed_closure(home, prompt, hook_closed=hook_closed, recovered=before.recovered)
        if match and match[0] in keys and (not pinned or pinned.key == match[0]):
            retire[match[0]] = match[1]

    if keys:
        for prompt in closed:
            check(prompt, hook_closed=True)
        for session in live["sessions"]:
            for prompt in session["openPrompts"]:
                check(prompt, hook_closed=False)
    for marker, anchor in saved.items():
        if not anchor.at or now < anchor.at + RECENT_CLEAR_SECONDS:
            continue
        if anchor.restored(before):
            # A manual reminder outlives the 24-hour history, never its reason or end time.
            if marker in anchors and anchors[marker].restored(before):
                anchors[marker] = anchor.identity_only()
        elif anchor.key in keys and marker not in anchors:
            retire.setdefault(anchor.key, anchor.at)
    if not retire and saved == anchors:
        return 0
    with _edit(agent_lens_home) as choices:
        # A concurrent action in another window supersedes only its own
        # occurrence. Never replace unrelated choices with the scan snapshot.
        latest = load_anchors(agent_lens_home)
        updated = latest.copy()
        changed = set()
        for marker in saved.keys() | anchors.keys():
            row = anchors.get(marker) or saved[marker]
            if (latest.get(marker) != saved.get(marker)
                    or choices.recovered.get(row.key) != before.recovered.get(row.key)
                    or (marker in choices.removed) != (marker in before.removed)):
                changed.add(row.key)
            elif marker in anchors:
                updated[marker] = row
            else:
                updated.pop(marker, None)
        count = len(choices.ignored)
        for key, ended_at in retire.items():
            if key in changed or choices.recovered.get(key) != before.recovered.get(key):
                continue
            choices.ignored.discard(key)
            if ended_at is None or now - ended_at >= RECENT_CLEAR_SECONDS:
                choices.recovered.pop(key, None)
        if latest != updated:
            save_anchors(agent_lens_home, updated)
        return count - len(choices.ignored)
