"""Reconcile Antigravity's per-client summaries without treating a poll as activity."""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence, Tuple


def running_flag(status: str) -> bool:
    return str(status or "").strip().upper() in ("RUNNING", "CASCADE_RUN_STATUS_RUNNING")


def report_rank(modified: float, killed: bool, active: bool) -> Tuple[float, bool, bool]:
    # Desktop and CLI can retain different copies. A strictly newer report
    # wins. Equal timestamps cannot justify overriding a stop with a start.
    return max(0, modified), bool(killed), not active


def recorded_status(row: Mapping[str, Any]) -> str:
    """Last reported state for history. Missing timestamps cannot prove activity or completion."""
    if row.get("killed") or (row.get("from_db") and not row.get("mtime")):
        return "unknown"
    if running_flag(row.get("status", "")):
        return "running" if (row.get("mtime") or 0) > 0 else "unknown"
    return "idle"


def group_status(row: Mapping[str, Any], children: Sequence[Mapping[str, Any]], standing: bool) -> str:
    if any(recorded_status(child) == "running" for child in children):
        return "running"
    if standing and not row.get("killed"):
        return "running"
    return recorded_status(row)


def live_activity(
    info: Optional[Mapping[str, Any]],
    now_ms: int,
    *,
    recent_ms: int,
    running_ms: int,
    event_ms: int = 0,
    phase: str = "",
    running_hint: bool = False,
) -> Optional[Tuple[int, bool, str]]:
    """Return the last observed time, activity and phase for the live strip."""
    meta = info or {}
    reported = int(meta.get("lastModifiedMs") or 0)
    if not 0 < reported <= now_ms:
        reported = 0
    if not 0 < event_ms <= now_ms:
        event_ms = 0
    last = max(reported, event_ms)
    if not last or now_ms - last > recent_ms:
        return None
    if meta.get("killed"):
        return last, False, "idle"

    # A later transcript can supersede the summary. A final reply is not
    # itself a running hint. A separate background task can outlive a reply.
    if reported and now_ms - reported <= recent_ms:
        if meta.get("isTurnRunning") and not (event_ms >= reported and phase == "idle"):
            return last, True, phase if phase in ("tool_use", "reasoning") else "responding"
        if meta.get("isNotFullyIdle") and not meta.get("isTurnRunning"):
            return last, True, "bg_task"
    if event_ms > reported and running_hint and phase != "idle" and now_ms - event_ms <= running_ms:
        return last, True, phase or "responding"
    return last, False, "idle"
