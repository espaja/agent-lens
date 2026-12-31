"""Read-only evidence about prompt delivery. This never creates or resolves alerts."""
from __future__ import annotations

import math
from pathlib import Path
import sqlite3
import time
from typing import Optional

from .attention_ignores import RequestChoices, request_choices
from .clearance_history import Anchor, load_anchors, read_with_anchors
from .intervention import (
    NativeSignal, SETTLE_SECONDS, can_read_db, event_prefix, intervention_for_item, prompt_marker,
)
from .live_inbox import STALE_LIVE_TTL_SEC, inbox_root
from .observer_config import observer_coverage
from .session_archive import _find_codex_state_db

# A long wait alone never counts as an observer gap. Allow time for asynchronous
# delivery after a positive native outcome, independently of the request's age.
END_GRACE_SECONDS = 60
MAX_CHECKS_PER_AGENT = 20
_PATTERN_WINDOW = 24 * 60 * 60
_SOURCES = {"codex_hook": "codex", "claude_hook": "claude", "pi_extension": "pi"}
_STARTS = {
    "codex": {"permission_request"},
    "claude": {"permission_request", "permission_notification"},
    "pi": {"ui_prompt_start"},
}


def _timestamp(value: object, now: float) -> bool:
    return (type(value) in (int, float) and math.isfinite(value) and 0 < value <= now)


def _provider(prompt: dict) -> Optional[str]:
    provider = _SOURCES.get(prompt["source"])
    if (not provider or prompt["eventType"] not in _STARTS[provider]
            or not prompt["sessionKey"].startswith(provider + ":")
            or prompt.get("sourceInstance") not in (None, "", prompt["source"])):
        return None
    return provider


def _inspect(
    home: Path, agent: str, prompt: dict, choices: RequestChoices, now: float, *, incomplete: bool,
    anchor: Optional[Anchor] = None,
) -> Optional[dict]:
    at = prompt["occurredTs"]
    prefix = event_prefix(prompt["observationId"])
    # Only the exact visible request can be linked. Never disclose a title,
    # command, session path or native ID from a diagnostic.
    unknown = {"status": "unverified", "reason": "insufficient", "at": at}
    signals: list[NativeSignal] = []
    item = {
        "kind": "live_observation", "sessionId": prompt["sessionKey"], "agent": agent,
        "signalSource": prompt["source"], "workspaceLabel": "", "attention": "review_required",
    }
    request = intervention_for_item(home, item, prompt, now, signals=signals, recovered=choices.recovered)
    signal = signals[0] if signals else None
    key = request["id"] if request else signal.key if signal else None
    if anchor and (key != anchor.key or (not anchor.restored(choices) and not (signal and signal.closed))):
        if anchor.key in choices.ignored:
            return None
        # Saved evidence cannot diagnose a current observer failure or
        # establish that an agent is still waiting. Do not link a replacement.
        return {**unknown, "turn": anchor.turn, "reason": "missingTurn",
                "clearedByLog": not anchor.restored(choices)}
    if key in choices.ignored or (not key and any(k.startswith(prefix) for k in choices.ignored)):
        return None
    if signal and signal.closed and signal.at - at < SETTLE_SECONDS:
        return None
    visible = {"at": at}
    if request:
        visible.update(turn=request["turn"], linkId=key)
    elif signal and signal.closed:
        # The reminder is settled even if observer delivery is still unknown.
        visible.update(turn=signal.turn, clearedByLog=True)
    unknown.update(visible)
    if request and request.get("recovered"):
        return {**unknown, "reason": "recovered"}
    if prompt.get("restartedBy"):
        return {**unknown, "reason": "restarted"}
    if prompt.get("uncertainEnd"):
        return {**unknown, "reason": "ambiguous"}
    if signal:
        if signal.reason == "indirect":
            return unknown
        native = {**visible, "resultAt": signal.at, "reason": signal.reason}
        if signal.reason in ("started", "claude_result", "aborted"):
            return {**native, "status": "progress"}
        if incomplete:
            return {**native, "status": "progress", "reason": "incomplete"}
        if now - signal.at < END_GRACE_SECONDS:
            return {**native, "status": "progress", "reason": "settling"}
        return {**native, "status": "logOnly"}
    if not request:
        return unknown
    if now - at >= STALE_LIVE_TTL_SEC:
        return {**visible, "status": "unverified", "reason": "aged"}
    # Configuration, an alive PID, or a preflight alone never certifies a
    # visible dialog. Even a matching recent signal is only a candidate.
    if (request["status"] != "waiting" or incomplete
            or (agent == "claude" and prompt["eventType"] != "permission_notification" and not prompt.get("notified"))
            or (agent == "pi" and not prompt.get("requestId"))):
        return {**visible, "status": "unverified", "reason": "insufficient"}
    return {**visible, "status": "possible", "reason": "recent", "expiresAt": request["expiresAt"]}


def observer_health(
    home: Path, *, agent_lens_home: Optional[Path] = None, now_ts: Optional[float] = None,
) -> dict:
    """Summarize retained pairs and a bounded sample of unpaired prompts per provider."""
    now = time.time() if now_ts is None else now_ts
    agents = {
        agent: {"agent": agent, "configuration": observer_coverage(home, agent, agent_lens_home),
                "lastRequestAt": None, "lastPairedEndAt": None, "records": [], "limited": False,
                "repeated": False}
        for agent in _SOURCES.values()
    }
    result = {"ok": True, "checkedAt": now, "limit": MAX_CHECKS_PER_AGENT, "graceSeconds": END_GRACE_SECONDS,
              "agents": list(agents.values()), "incomplete": False}

    def note_start(agent: str, at: float) -> None:
        agents[agent]["lastRequestAt"] = max(agents[agent]["lastRequestAt"] or 0, at)

    def observe_end(start: dict, end: dict) -> None:
        agent = _provider(start)
        if not agent:
            return
        at, until = start["occurredTs"], end["occurredTs"]
        if not _timestamp(at, now) or not _timestamp(until, now) or until < at:
            result["incomplete"] = True
            return
        note_start(agent, at)
        agents[agent]["lastPairedEndAt"] = max(agents[agent]["lastPairedEndAt"] or 0, until)

    try:
        if not can_read_db(inbox_root(agent_lens_home) / "events.db"):
            raise OSError("unavailable_inbox")
        choices = request_choices(agent_lens_home)
        anchors = {k: a for k, a in load_anchors(agent_lens_home).items() if a.current(choices, now)}
        live = read_with_anchors(home, agent_lens_home, anchors, now, on_end=observe_end, metadata_only_ends=True)
        if not live["ok"]:
            raise OSError("unavailable_inbox")
    except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError, OverflowError):
        # Don't present a partial scan as zero requests, or discard independent configuration evidence.
        return {"ok": False, "error": "unavailable", "checkedAt": now,
                "agents": [{"agent": a["agent"], "configuration": a["configuration"]} for a in agents.values()]}

    result["incomplete"] |= bool(live["status"].get("quarantineCount"))
    candidates: dict[str, list[dict]] = {agent: [] for agent in agents}
    for session in live["sessions"]:
        for prompt in session["openPrompts"]:
            agent = _provider(prompt)
            if not agent:
                continue
            at = prompt["occurredTs"]
            if not _timestamp(at, now):
                result["incomplete"] = True
                continue
            note_start(agent, at)
            if now - at < SETTLE_SECONDS:
                continue
            if choices.removed and prompt_marker(prompt) in choices.removed:
                continue
            if (agent == "claude" and prompt["eventType"] == "permission_request"
                    and not (prompt.get("notified") or prompt.get("requestId") or prompt.get("toolCallId"))):
                continue
            candidates[agent].append(prompt)

    for agent, prompts in candidates.items():
        row = agents[agent]
        prompts.sort(key=lambda p: p["occurredTs"], reverse=True)
        row["limited"] = len(prompts) > MAX_CHECKS_PER_AGENT
        gaps = set()
        if prompts and agent == "codex" and not can_read_db(_find_codex_state_db(home / ".codex")):
            row["unavailable"] = True
            continue
        for prompt in prompts[:MAX_CHECKS_PER_AGENT]:
            record = _inspect(home, agent, prompt, choices, now, incomplete=result["incomplete"],
                              anchor=anchors.get(prompt_marker(prompt)))
            if record is None:
                continue
            row["records"].append(record)
            # Multiple requests can close on one Stop. Count distinct sessions,
            # and never recommend a hook check from a bare function output.
            if (record["status"] == "logOnly" and record["reason"] in ("execution_end", "turn_end")
                    and now - record["resultAt"] <= _PATTERN_WINDOW):
                gaps.add(prompt["sessionKey"])
        row["repeated"] = len(gaps) >= 2 and row["configuration"]["state"] == "complete"
    return result
