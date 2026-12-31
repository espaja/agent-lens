"""Count explicit context compactions without storing checkpoint contents."""

from __future__ import annotations

import hashlib

_LIMIT = 4096


class Compactions:
    def __init__(self):
        self.times: list[int | None] = []
        self.seen = set()
        self.sources = set()
        self.partial = False

    def add(self, source, seconds, identifier=None):
        """Return the event index so an on-demand inspection can attach evidence."""
        if len(self.times) >= _LIMIT:
            self.partial = True
            return
        if isinstance(identifier, (str, int)) and not isinstance(identifier, bool) and identifier != "":
            key = source, hashlib.sha256(str(identifier).encode("utf-8", "replace")).digest()
            if key in self.seen:
                return
            self.seen.add(key)
        at = round(seconds * 1000) if seconds and 0 < seconds < 10**10 else None
        # Codex can write both a checkpoint and a completion receipt with
        # different IDs. Pair at most one of each, never two checkpoints.
        if self.times and source not in self.sources:
            last = self.times[-1]
            if at is None or last is None or abs(at - last) <= 2000:
                self.sources.add(source)
                if last is None or source == "checkpoint" and at is not None:
                    self.times[-1] = at
                return len(self.times) - 1
        self.sources = {source}
        self.times.append(at)
        return len(self.times) - 1

    def codex(self, kind, payload, ts):
        sub = payload.get("type")
        if kind == "compacted":
            return self.add("checkpoint", ts, payload.get("window_id") or payload.get("compaction_response_id"))
        elif kind == "event_msg" and sub == "context_compacted":
            return self.add("notice", ts)
        elif kind == "event_msg" and sub == "item_completed":
            item = payload.get("item")
            if isinstance(item, dict) and item.get("type") in ("ContextCompaction", "context_compaction"):
                ms = payload.get("completed_at_ms")
                return self.add("receipt", ts or (ms / 1000 if type(ms) is int and 0 < ms < 10**13 else None), item.get("id"))

    def native(self, ev, ts):
        if ev.get("type") != "CHECKPOINT" or ev.get("status") != "DONE":
            return
        text = ev.get("content")
        if isinstance(text, str) and text.lstrip().partition("\n")[0].strip().lstrip("# ").lower() == "resuming from a compaction":
            return self.add("checkpoint", ts, ev.get("step_index"))

    def report(self, *, partial=False):
        return {
            "count": len(self.times),
            "times": sorted(at for at in self.times if at is not None),
            "partial": self.partial or partial,
        }
