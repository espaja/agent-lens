"""Run boundaries use events in the transcript. File times and page load times are not events."""

from __future__ import annotations

from typing import Any, Optional


class RunWindow:
    """Keep the observed span separate from summed turn time and active time."""

    def __init__(self) -> None:
        self.first: Optional[float] = None
        self.last: Optional[float] = None

    def observe(self, timestamp: Optional[float]) -> None:
        if type(timestamp) not in (float, int) or not 0 < timestamp < 10**10:
            return
        if self.first is None or timestamp < self.first:
            self.first = timestamp
        if self.last is None or timestamp > self.last:
            self.last = timestamp

    def export(self) -> Optional[dict[str, int]]:
        if self.first is None or self.last is None or self.last <= self.first:
            return None
        return {"startMs": round(self.first * 1000), "endMs": round(self.last * 1000)}


def native_window(sources) -> Optional[dict[str, int]]:
    # A worker can finish later than the main task. Do not add overlapping worker durations.
    window = RunWindow()
    for source in sources:
        for turn in source.get("rawTurns") or ():
            window.observe(turn.get("startTs"))
            window.observe(turn.get("endTs"))
        for event in source.get("stepSamples") or ():
            window.observe(event.get("ts"))
    return window.export()


class MessageTiming(RunWindow):
    """Claude and Pi have timestamped replies but no reliable turn-completed event."""

    def __init__(self) -> None:
        super().__init__()
        self.start: Optional[float] = None

    def begin(self, timestamp: Optional[float]) -> None:
        self.start = timestamp
        self.observe(timestamp)

    def reply(self, turn: Optional[dict[str, Any]], timestamp: Optional[float]) -> None:
        if turn is None or self.start is None or timestamp is None or timestamp < self.start:
            return
        self.observe(timestamp)
        # Ignore idle time until the next human input. Missing replies remain untimed.
        turn["durationSec"] = max(turn["durationSec"], round(timestamp - self.start, 3))
