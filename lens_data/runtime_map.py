"""Fixed-size, process-local observations for the guide. Never keep URLs or request bodies."""

from __future__ import annotations

import os
import sys
import time
from collections import Counter, deque

# Categories describe the interface that received a request, not what a
# particular client did or which lower-level functions ran inside it.
_GROUPS = {
    "overview": ("recent-work", "activity", "attention", "usage"),
    "sessions": ("conversations", "sessions", "answers", "snapshot", "postmortem", "preview"),
    "matters": ("matters", "intake", "replay", "goals"),
    "config": ("checkup", "manage", "observer", "skills", "rules", "hooks", "audit", "bundle", "bridge"),
}
_CATEGORY = {name: group for group, names in _GROUPS.items() for name in names}


class RuntimeMap:
    """Access under LensHTTPServer's activity lock. One instance per listener."""

    def __init__(self):
        self.started = time.monotonic()
        self.recent = deque(maxlen=16)
        self.active = Counter()
        self.total = Counter()

    def begin(self, path):
        # Emit only fixed names. Parameters and unknown path segments can
        # contain session identifiers or user input and must stay out.
        area = path.split("/", 3)[2]
        group = _CATEGORY.get(area, "service")
        self.active[group] += 1
        return group, area if area in _CATEGORY else "other", time.monotonic()

    def end(self, ticket, status):
        group, area, start = ticket
        self.active[group] -= 1
        self.total[group] += 1
        self.recent.append({
            "group": group, "area": area, "status": int(status), "at": round(time.time() * 1000),
            "durationMs": round((time.monotonic() - start) * 1000, 1),
        })

    def snapshot(self, port, maintenance):
        return {
            "available": True, "pid": os.getpid(), "port": port,
            "uptimeSec": int(time.monotonic() - self.started), "sampledAt": round(time.time() * 1000),
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "maintenance": maintenance, "active": dict(self.active),
            "totals": dict(self.total), "recent": list(reversed(self.recent)),
        }
