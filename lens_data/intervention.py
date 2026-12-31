"""Narrow, read-only menu projection of actionable Attention evidence."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable, Iterator, Mapping, NamedTuple, Optional

from .activity import WINDOW
from .live_inbox import STALE_LIVE_TTL_SEC, prompt_process_status, read_live_observations
from .schema import parse_iso_timestamp, scrub_sensitive_text
from .session_archive import (
    Source, _find_codex_state_db, _find_native_source, _read_native_thread, _source_file_sigs, archive_path,
    native_thread_title, read_messages,
)

# An approval hook may run before an automatic decision. Ignore short races.
SETTLE_SECONDS = 6
RECENT_CLEAR_SECONDS = 24 * 60 * 60
_QUESTIONS = {
    "codex": {"request_user_input"},
    "claude": {"AskUserQuestion"},
    "antigravity": {"ask_user", "ask_question"},
}
_PROMPTS = {
    "codex_hook": {"permission_request"},
    "claude_hook": {"permission_request", "permission_notification"},
    "pi_extension": {"ui_prompt_start"},
}


def _time(raw: Any) -> float:
    value = None if isinstance(raw, bool) else parse_iso_timestamp(raw)
    if value is None or not math.isfinite(value) or value <= 0:
        raise ValueError("missing event time")
    return value


class _Evidence(NamedTuple):
    when: float
    key: str
    question: str = ""
    unverified: bool = False
    signal: str = ""
    signal_at: float = 0
    invoked_at: float = 0

    @property
    def closed(self) -> bool:
        return self.signal in ("tool_result", "execution_end", "claude_result", "turn_end", "aborted", "prompt_end")


class NativeSignal(NamedTuple):
    key: str
    turn: int
    reason: str
    at: float
    closed: bool


class _End(NamedTuple):
    at: float
    reason: str
    marker: str


class ClearedRequest(NamedTuple):
    request: dict
    markers: frozenset[str]
    successor: str = ""


def clearing_revision(key: str, markers: frozenset[str]) -> str:
    return hashlib.sha256(json.dumps([key, sorted(markers)]).encode()).hexdigest()[:40]


def _question_text(block: dict) -> str:
    """Extract only a designated user-facing question. Options and inputs stay private."""
    args = block.get("arguments") or block.get("input") or block.get("args")
    if isinstance(args, str) and len(args) <= 32768:
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            return ""
    if not isinstance(args, dict):
        return ""
    questions = args.get("questions")
    first = questions[0] if isinstance(questions, list) and questions else args
    text = first.get("question") if isinstance(first, dict) else ""
    return " ".join(scrub_sensitive_text(text).split())[:240] if isinstance(text, str) else ""


def _prior_codex_turn(path: Path, end: int, question_at: float) -> str:
    """Long tool output can push the active Codex boundary out of Activity's tail."""
    suffix = b""
    with path.open("rb") as stream:
        while end:
            size = min(end, WINDOW)
            end -= size
            stream.seek(end)
            rows = (stream.read(size) + suffix).split(b"\n")
            # Carry only the start of a split record. Large image/tool rows
            # should never turn this boundary lookup into a whole-file buffer.
            suffix = rows.pop(0)[:WINDOW] if end else b""
            for line in reversed(rows):
                if b'"turn_context"' not in line and not (
                    b'"event_msg"' in line and any(mark in line for mark in (
                        b'"task_started"', b'"task_complete"', b'"turn_aborted"', b'"task_aborted"',
                    ))
                ):
                    continue
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
                    continue
                payload = row["payload"]
                if row.get("type") == "turn_context":
                    return str(payload.get("turn_id") or "")
                if row.get("type") == "event_msg":
                    if payload.get("type") in ("task_complete", "task_aborted", "turn_aborted"):
                        return ""
                    if payload.get("type") == "task_started":
                        if _time(row.get("timestamp")) > question_at:
                            return ""
                        return str(payload.get("turn_id") or "")
    return ""


def _records(path: Path, question_at: float) -> Iterator[tuple[int, dict]]:
    """Expand the Activity tail when the original turn or its tool calls fell out."""
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - WINDOW))
        if size > WINDOW:
            stream.readline(WINDOW)
            pos = stream.tell()
            first = stream.readline(WINDOW)
            head = json.loads(first) if first.strip() else None
            stamp = head.get("timestamp") if isinstance(head, dict) else None
            stream.seek(pos if stamp and _time(stamp) < question_at else 0)
        pos = stream.tell()
        for line in stream:
            if not line.endswith(b"\n"):
                raise ValueError("incomplete transcript")
            if line.strip():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("invalid transcript")
                yield pos, row
            pos += len(line)


def _matches_tool(expected: str, name: str) -> bool:
    if not expected or expected == name:
        return True
    # Codex reports shell aliases as Bash and can wrap tools in code mode.
    return expected == "Bash" and name in ("exec", "exec_command", "shell", "shell_command", "local_shell_call")


def _is_user_message(kind: str, sub: str, payload: dict, msg: Any, content: Any) -> bool:
    if kind == "USER_INPUT" or (kind == "event_msg" and sub == "user_message"):
        return True
    if kind == "response_item" and sub == "message":
        return payload.get("role") == "user"
    # Claude wraps tool results in a user message. Only actual user text starts a new turn.
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    return isinstance(content, str) or (isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "text" for b in content
    ))


class _NativeRow(NamedTuple):
    pos: int
    at: float
    kind: str
    sub: str
    payload: dict
    message: dict
    blocks: list[dict]
    outputs: list[str]
    session: str
    user: bool
    turn: str
    request: str


def _native_rows(path: Path, question_at: float, sid: str) -> Iterator[_NativeRow]:
    """Decode structured calls and boundaries. Never search output or prose for a decision."""
    native_id = sid.partition(":")[2]
    for pos, row in _records(path, question_at):
        kind = row.get("type")
        payload = row.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        sub = payload.get("type")
        if (kind == "session_meta" and payload.get("id") not in (None, native_id)
                or kind == "session" and row.get("id") not in (None, native_id)):
            raise ValueError("foreign session")
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        content = msg.get("content")
        blocks = []
        outputs = []
        if kind == "response_item" and sub in ("function_call", "custom_tool_call", "local_shell_call"):
            blocks = [payload]
        elif kind == "PLANNER_RESPONSE":
            blocks = row.get("tool_calls") or []
        elif isinstance(content, list):
            blocks = [b for b in content if isinstance(b, dict) and b.get("type") in ("tool_use", "toolCall")]
        if kind == "response_item" and sub in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
            outputs.append(payload.get("call_id"))
        elif kind == "event_msg" and sub in (
            "exec_command_begin", "exec_command_end", "patch_apply_begin", "patch_apply_end", "mcp_tool_call_end",
        ):
            outputs.append(payload.get("call_id"))
        elif msg.get("role") == "toolResult":
            outputs.append(msg.get("toolCallId"))
        elif kind == "user" and isinstance(content, list) and msg.get("role") == "user":
            outputs.extend(b.get("tool_use_id") for b in content if isinstance(b, dict) and b.get("type") == "tool_result")
        elif kind in ("TOOL_RESULT", "COMMAND_RESULT", "GENERIC", "ERROR_MESSAGE"):
            outputs.append(row.get("call_id"))
        stamp = row.get("timestamp") or row.get("created_at")
        if not stamp and not blocks and kind not in ("response_item", "event_msg", "assistant", "message", "user"):
            continue
        at = _time(stamp)
        if not isinstance(blocks, list) or not all(isinstance(b, dict) for b in blocks):
            raise ValueError("invalid calls")
        session = row.get("sessionId") or row.get("session_id") or ""
        if at >= question_at and session and session != native_id:
            raise ValueError("foreign session")
        yield _NativeRow(
            pos, at, kind, sub, payload, msg, blocks, [v for v in outputs if isinstance(v, str) and v],
            session, _is_user_message(kind, sub, payload, msg, content),
            payload.get("turn_id") or payload.get("turnId") or row.get("turn_id") or row.get("turnId") or "",
            payload.get("request_id") or payload.get("requestId") or row.get("request_id") or row.get("requestId") or "",
        )


def _turn_finished(row: _NativeRow) -> bool:
    return (
        row.kind == "event_msg" and row.sub in ("task_complete", "task_aborted", "turn_aborted")
        or row.kind == "response_item" and row.sub == "message" and row.payload.get("phase") == "final_answer"
        or row.message.get("stop_reason") == "end_turn" or row.message.get("stopReason") == "stop"
    )


def _check_question(
    path: Path, prompt: dict, local_key: str, when: float, question_at: float, sid: str,
) -> Optional[_Evidence]:
    """Activity-only questions are short-lived hints, never observed permissions."""
    call_id = ""
    evidence = None
    for row in _native_rows(path, question_at, sid):
        if row.at < question_at:
            continue
        if _turn_finished(row) or (evidence and (row.user or call_id in row.outputs)):
            return None
        for index, block in enumerate(row.blocks):
            if f"{row.pos}.{index}" == local_key:
                cid = block.get("call_id") or block.get("id")
                if not cid or block.get("name") != prompt["tool"] or int(row.at) != int(when):
                    return None
                call_id = str(cid)
                evidence = _Evidence(row.at, f"{local_key}|{call_id}", _question_text(block))
            elif evidence:
                return None
    return evidence


def _call_outcome(agent: str, row: _NativeRow, tool: str = "") -> str:
    if agent == "codex":
        named = row.payload.get("name") or row.payload.get("tool_name")
        if named and not _matches_tool(tool, named):
            return ""
        if tool and row.kind == "event_msg":
            if row.sub in ("exec_command_begin", "exec_command_end") and not _matches_tool("Bash", tool):
                return ""
            if row.sub in ("patch_apply_begin", "patch_apply_end") and tool != "apply_patch":
                return ""
            if row.sub == "mcp_tool_call_end" and (_matches_tool("Bash", tool) or tool == "apply_patch"):
                return ""
        if row.kind == "event_msg" and row.sub in ("exec_command_begin", "patch_apply_begin"):
            return "started"
        if row.kind == "event_msg" and row.sub in ("exec_command_end", "patch_apply_end", "mcp_tool_call_end"):
            code = row.payload.get("exit_code")
            success = (type(code) is int and code == 0) or row.payload.get("success") is True
            return "execution_end" if success else "tool_result"
        if row.kind == "response_item" and row.sub in (
            "function_call_output", "custom_tool_call_output", "local_shell_call_output",
        ):
            return "tool_result"
    if (agent == "claude" and row.kind == "user" and row.session and row.message.get("role") == "user"
            and not row.user):
        return "claude_result"
    return ""


def _check_prompt(
    path: Path, prompt: dict, when: float, question_at: float, sid: str, now: float,
    *, endings: Optional[list[_End]] = None,
) -> Optional[_Evidence]:
    """One decision for the queue, menu, diagnostics and retirement of ignored requests."""
    agent, _, native_id = sid.partition(":")
    call_id = prompt.get("toolCallId") or ""
    turn_id = prompt.get("turnId") or ""
    request_id = prompt.get("requestId") or ""
    tool = prompt.get("tool") or ""
    evidence = _Evidence(when, prompt["observationId"])
    native_turn = ""
    first_stamp = tail_start = None
    pending: dict[str, str] = {}
    identified: dict[str, float] = {}
    moved_on = ambiguous = False
    matched = False
    origin_verified = False
    result: Optional[_Evidence] = None
    first_result: Optional[_Evidence] = None

    def ending(reason: str, record: _NativeRow) -> _Evidence:
        nonlocal first_result
        # A single call may have both an output and a tagged turn completion.
        # Record only structured identities, never the command or its output.
        if endings is not None:
            identity = [reason, record.at, record.kind, record.sub, record.turn, record.request,
                        call_id, evidence.invoked_at]
            marker = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:40]
            endings.append(_End(record.at, reason, marker))
        confirmed = evidence._replace(signal=reason, signal_at=record.at)
        first_result = first_result or confirmed
        return confirmed

    def matches_turn() -> bool:
        if agent != "codex":
            return True
        boundary = native_turn
        if not boundary and tail_start:
            boundary = _prior_codex_turn(path, tail_start, question_at)
        return bool(turn_id and turn_id == boundary)

    for row in _native_rows(path, question_at, sid):
        if tail_start is None:
            tail_start = row.pos
            first_stamp = row.at
        at = row.at
        if at > now or any(row.payload.get(field) not in (None, "", native_id)
                           for field in ("session_id", "sessionId")):
            evidence = evidence._replace(unverified=True)
            continue
        if row.kind == "turn_context" or (row.kind == "event_msg" and row.sub == "task_started"):
            if at <= when:
                if row.sub == "task_started" and at > question_at:
                    return None
                native_turn = row.turn
            elif row.sub == "task_started" or row.turn != turn_id:
                moved_on = True
        # Old turns can use the same call ID. Their invocations and results
        # cannot vouch for, or invalidate, the current request.
        if at < question_at:
            continue
        if at > when and row.user:
            moved_on = True
        foreign = bool(turn_id and row.turn and turn_id != row.turn)
        if at >= when and not origin_verified:
            if not matches_turn():
                if agent != "codex" or turn_id or not call_id:
                    return None
                evidence = evidence._replace(unverified=True)
            origin_verified = True
        if at >= when and (row.sub == "error" or row.kind == "ERROR_MESSAGE"):
            evidence = evidence._replace(unverified=True)

        if _turn_finished(row):
            if foreign:
                continue
            if at < when:
                if agent == "codex" and row.kind == "event_msg" and turn_id and row.turn == turn_id:
                    return None
                continue
            if (agent == "codex" and row.kind == "event_msg" and row.sub in ("task_complete", "turn_aborted", "task_aborted")
                    and turn_id and row.turn == turn_id
                    and (not call_id or matched) and not ambiguous):
                reason = "turn_end" if row.sub == "task_complete" else "aborted"
                confirmed = ending(reason, row)
                if endings is None:
                    return confirmed
                continue
            if (result and agent == "claude" and row.kind == "assistant" and row.session == native_id
                    and row.message.get("stop_reason") == "end_turn" and at >= result.signal_at and not moved_on):
                confirmed = ending("turn_end", row)
                if endings is None:
                    return confirmed
                continue
            # A final answer or Pi stop is not an ID-bound end. A later
            # explicit completion can still arrive for the original turn.
            evidence = evidence._replace(unverified=True)
        if result:
            # Claude's result settles the call. Only a later end of the same
            # turn can add evidence about delivery of the observer's Stop.
            if moved_on:
                return result
            if endings is None:
                continue
        if agent == "pi":
            if (row.kind == "ui_prompt_end" and row.session == native_id
                    and request_id and row.request == request_id and not foreign and at >= when
                    and (not moved_on or (turn_id and row.turn == turn_id))):
                confirmed = ending("prompt_end", row)
                if endings is None:
                    return confirmed
            continue

        for block in row.blocks:
            cid = block.get("call_id") or block.get("id")
            if not isinstance(cid, str) or not cid:
                continue
            name = block.get("name") or block.get("type") or ""
            if at <= when and not foreign:
                valid = (
                    (agent == "codex" and row.kind == "response_item"
                     and row.sub in ("function_call", "custom_tool_call", "local_shell_call"))
                    or (agent == "claude" and row.kind == "assistant" and row.session == native_id
                        and row.message.get("role") == "assistant" and block.get("type") == "tool_use")
                )
                block_request = block.get("request_id") or block.get("requestId") or row.request
                if request_id and block_request and request_id != block_request:
                    valid = False
                if valid and cid not in pending:
                    identified[cid] = at
                else:
                    identified.pop(cid, None)
                if cid == call_id:
                    if matched or not valid or not _matches_tool(tool, name):
                        ambiguous = True
                    matched = True
                    evidence = evidence._replace(invoked_at=at)
                pending[cid] = name
            elif not foreign and not moved_on:
                # A new invocation may reuse an ID before the first one reports.
                identified.pop(cid, None)
                if cid == call_id:
                    ambiguous = True

        if not row.outputs:
            if agent == "codex" and at >= when and not foreign and _call_outcome(agent, row, tool):
                evidence = evidence._replace(unverified=True)
            continue
        if at < when:
            if not foreign:
                for cid in row.outputs:
                    if row.kind == "event_msg" and row.sub in ("exec_command_begin", "patch_apply_begin"):
                        continue
                    # An earlier result removes a candidate for an anonymous
                    # notification. It does not prove the later hook ended.
                    pending.pop(cid, None)
                    identified.pop(cid, None)
                    if cid == call_id:
                        matched = False
                        ambiguous = False
            continue
        if foreign or (request_id and row.request and request_id != row.request):
            continue
        if not call_id:
            candidates = [cid for cid in row.outputs if cid in pending and _matches_tool(tool, pending[cid])]
            # Some hooks carry only a request ID. The result must explicitly
            # join that ID to one actual invocation from the original turn.
            if request_id and request_id == row.request and len(candidates) == 1 and candidates[0] in identified:
                call_id = candidates[0]
                matched = True
                evidence = evidence._replace(invoked_at=identified[call_id])
            else:
                if candidates:
                    evidence = evidence._replace(unverified=True, signal="indirect", signal_at=at)
                continue
        if call_id not in row.outputs:
            continue
        if (ambiguous or not matched or (agent == "codex" and not turn_id)
                or (moved_on and not (turn_id and row.turn == turn_id))
                or _shared_call(prompt, evidence.invoked_at, row)):
            evidence = evidence._replace(unverified=True)
            continue
        outcome = _call_outcome(agent, row, tool or pending.get(call_id, ""))
        if not outcome:
            evidence = evidence._replace(unverified=True)
        elif outcome == "started":
            evidence = evidence._replace(unverified=True, signal=outcome, signal_at=at)
        elif outcome == "claude_result":
            result = ending(outcome, row)
        else:
            matched_end = ending(outcome, row)
            if endings is None:
                return matched_end

    if first_result:
        return first_result
    if not origin_verified and not matches_turn():
        if agent != "codex" or turn_id or not call_id:
            return None
        evidence = evidence._replace(unverified=True)
    if first_stamp is None or first_stamp > when:
        return None
    if agent != "pi" and call_id and not matched:
        if not evidence.invoked_at:
            return None
        # A result timestamped before the hook cannot close this occurrence.
        ambiguous = True
    if agent != "pi" and not call_id:
        count = sum(_matches_tool(tool, name) for name in pending.values())
        if agent == "claude" and not count:
            return None
        if count != 1:
            ambiguous = True
    if agent == "pi" and not request_id:
        ambiguous = True
    return evidence._replace(unverified=evidence.unverified or moved_on or ambiguous)


def _shared_call(prompt: dict, invoked_at: float, row: _NativeRow) -> bool:
    """One bare call result cannot settle two distinct permission prompts."""
    for at, key, turn, request in prompt.get("callPeers", ()):
        if key == prompt["observationId"] or at > row.at:
            continue
        if row.request and request and row.request != request:
            continue
        if row.turn and turn and row.turn != turn:
            continue
        if at >= invoked_at or turn != prompt.get("turnId"):
            return True
    return False


def can_read_db(path: Optional[Path]) -> bool:
    # SQLite mode=ro can create a missing shared-memory file next to a WAL.
    if path is None:
        return True
    wal, shm = Path(str(path) + "-wal"), Path(str(path) + "-shm")
    return not any(p.is_symlink() for p in (path, wal, shm)) and (not wal.exists() or shm.is_file())


def _request_source(home: Path, sid: str) -> Optional[Source]:
    if sid.startswith("codex:") and not can_read_db(_find_codex_state_db(home / ".codex")):
        return None
    source = _find_native_source(home, sid)
    if (not source or source.system or source.inline or source.parts or source.path.suffix != ".jsonl"
            or source.path.is_relative_to(home / ".codex" / "archived_sessions")
            or source.path.is_symlink() or not source.path.resolve().is_relative_to(home.resolve())):
        return None
    return source


def _original_turn(home: Path, sid: str, when: float, local_key: str = "") -> Optional[tuple]:
    source = _request_source(home, sid)
    if not source:
        return None
    sig = _source_file_sigs(source)
    if not sig:
        return None
    messages, automated, malformed = read_messages(source, verify_source=True)
    if automated or malformed or not messages:
        return None
    # Use the same filtered and deduplicated messages as the web reader.
    # A later visible user turn is never a substitute for the original.
    question = next((m for m in reversed(messages) if m[1] != "assistant"
                     and (local_key or _time(m[3]) <= when)), None)
    if not question or question[1] != "user":
        return None
    return source, sig, messages, question


def event_prefix(event_key: str) -> str:
    return hashlib.sha256(event_key.encode()).hexdigest()[:16]


def occurrence_marker(session_id: str, event: str, when: float) -> str:
    """Identify an observed request without depending on mutable conversation text."""
    identity = json.dumps([session_id, event, when], ensure_ascii=False)
    return hashlib.sha256(identity.encode()).hexdigest()[:40]


def prompt_marker(prompt: dict) -> str:
    return occurrence_marker(prompt["sessionKey"], event_prefix(prompt["observationId"]), prompt["occurredTs"])


def _request_id(sid: str, event_key: str, when: float, question: tuple) -> str:
    event = event_prefix(event_key)
    identity = json.dumps([sid, event, when, question], ensure_ascii=False)
    return event + hashlib.sha256(identity.encode()).hexdigest()[:24]


def _new_invocation(
    home: Path, previous: dict, current: dict, now: float, *, saved_end: float = 0,
) -> bool:
    """Identical hook IDs are duplicates unless the log proves a separate call."""
    sid = previous["sessionKey"]
    if not sid.startswith(("codex:", "claude:")):
        return False
    try:
        start = _time(previous["occurredTs"])
        until = _time(current["occurredTs"])
        if not start < until <= now:
            return False
        if saved_end and not start < saved_end < until:
            return False
        # After rotation the previous turn can be absent. An already verified
        # end bounds the old call, but an actual later invocation is still required.
        origin = _original_turn(home, sid, until if saved_end else start)
        if not origin:
            return False
        source, sig, messages, question = origin
        if not saved_end:
            old = _check_prompt(source.path, previous, start, _time(question[3]), sid, until)
            if not old or not old.closed or old.signal_at >= until:
                return False
            saved_end = old.signal_at
        follow = next((m for m in reversed(messages) if m[1] != "assistant" and _time(m[3]) <= until), None)
        if not follow or follow[1] != "user":
            return False
        new = _check_prompt(source.path, current, until, _time(follow[3]), sid, until)
        return bool(new and saved_end < new.invoked_at <= until and _source_file_sigs(source) == sig)
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError, RuntimeError):
        return False


def read_prompt_observations(
    home: Path, *, agent_lens_home: Optional[Path], now_ts: Optional[float] = None,
    closed_prompts: Optional[list[dict]] = None, on_end: Optional[Callable[[dict, dict], None]] = None,
    known_retry: Optional[Callable[[dict, dict], bool]] = None,
    metadata_only_ends: bool = False,
) -> dict:
    """Correlate observer events before applying any user's display choices."""
    now = time.time() if now_ts is None else now_ts
    unmatched: dict[str, list[dict]] = {}

    def observe(start: Optional[dict], end: dict) -> None:
        if start is None:
            unmatched.setdefault(end["sessionKey"], []).append(end)
        elif on_end:
            on_end(start, end)

    successors: dict[str, str] = {}

    def separate(old: dict, new: dict) -> bool:
        if (known_retry and known_retry(old, new)) or _new_invocation(home, old, new, now):
            successors[old["observationId"]] = prompt_marker(new)
            return True
        return False

    live = read_live_observations(
        agent_lens_home=agent_lens_home, include_pending=True, now_ts=now, closed_prompts=closed_prompts,
        on_end=observe, new_invocation=separate, metadata_only_ends=on_end is None or metadata_only_ends,
    )
    for session in live["sessions"]:
        prompts = session["openPrompts"]
        # Group only overlapping uses of a call ID. A missing observer end
        # for a proven earlier invocation must not taint later results.
        previous: dict[str, int] = {}
        for i in reversed(range(len(prompts))):
            p = prompts[i]
            if p.get("nativeUntil") and p["observationId"] in successors:
                prompts[i] = p = {**p, "successor": successors[p["observationId"]]}
            if any(_ambiguous_end(p, end) for end in unmatched.get(session["sessionKey"], ())):
                prompts[i] = p = {**p, "uncertainEnd": True}
            call = p.get("toolCallId")
            if not call or not p.get("occurredTs"):
                continue
            prior = previous.get(call)
            previous[call] = i
            if prior is None or separate(prompts[prior], p):
                continue
            first = prompts[prior]
            group = first.get("callPeers")
            if not group:
                group = [(first["occurredTs"], first["observationId"], first.get("turnId"), first.get("requestId"))]
                prompts[prior] = {**first, "callPeers": group}
            group.append((p["occurredTs"], p["observationId"], p.get("turnId"), p.get("requestId")))
            prompts[i] = {**p, "callPeers": group}
        session["openPrompt"] = prompts[0] if prompts else None
    return live


def _ambiguous_end(prompt: dict, end: dict) -> bool:
    """An otherwise compatible but unassigned end reduces confidence only."""
    if end["source"] != prompt["source"]:
        return False
    if end.get("occurredTs") and prompt.get("occurredTs") and end["occurredTs"] < prompt["occurredTs"]:
        return False
    return all(not prompt.get(k) or not end.get(k) or prompt[k] == end[k]
               for k in ("turnId", "requestId", "toolCallId", "tool"))


def _resolve_prompt(
    path: Path, prompt: dict, when: float, question_at: float, sid: str, now: float,
    reviewed: frozenset[str], *, collect: bool = False,
) -> tuple[Optional[_Evidence], frozenset[str]]:
    """A recovery disputes only the matching end records seen at that time."""
    ends: Optional[list[_End]] = [] if reviewed or collect else None
    until = min(now, prompt.get("nativeUntil", now))
    evidence = _check_prompt(path, prompt, when, question_at, sid, until, endings=ends)
    if not evidence or ends is None:
        return evidence, frozenset()
    markers = frozenset(end.marker for end in ends)
    pending = [end for end in ends if end.marker not in reviewed]
    if pending:
        first = min(pending, key=lambda end: end.at)
        evidence = evidence._replace(signal=first.reason, signal_at=first.at)
    elif reviewed:
        evidence = evidence._replace(unverified=True, signal="", signal_at=0)
    return evidence, markers


def confirmed_closure(
    home: Path, prompt: dict, *, hook_closed: bool, recovered: Optional[Mapping[str, frozenset[str]]] = None,
) -> Optional[tuple[str, Optional[float]]]:
    """Return the original key and the time of a log-only end, if applicable."""
    try:
        sid = prompt["sessionKey"]
        when = _time(prompt["occurredTs"])
        origin = _original_turn(home, sid, when)
        if not origin:
            return None
        source, sig, _, question = origin
        key = _request_id(sid, prompt["observationId"], when, question)
        if not hook_closed:
            evidence, _ = _resolve_prompt(source.path, prompt, when, _time(question[3]), sid, time.time(),
                                          (recovered or {}).get(key, frozenset()))
            if not evidence or not evidence.closed:
                return None
        if _source_file_sigs(source) != sig:
            return None
        return key, None if hook_closed else evidence.signal_at
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError, RuntimeError):
        return None


def _anchor(
    home: Path, item: dict, prompt: dict, local_key: str, now: float, closed: Optional[set[str]],
    signals: Optional[list[NativeSignal]] = None,
    recovered: Optional[Mapping[str, frozenset[str]]] = None, recent: Optional[list[ClearedRequest]] = None,
) -> Optional[dict]:
    sid = item["sessionId"]
    when = _time(prompt["occurredTs"])
    # Local Activity times are rounded down to whole seconds.
    if when > now or (local_key and not SETTLE_SECONDS <= now - when < STALE_LIVE_TTL_SEC + 1):
        return None
    origin = _original_turn(home, sid, when, local_key)
    if not origin:
        return None
    source, sig, messages, question = origin
    key = _request_id(sid, prompt["observationId"], when, question)
    reviewed = (recovered or {}).get(key, frozenset())
    markers: frozenset[str] = frozenset()
    if local_key:
        evidence = _check_question(source.path, prompt, local_key, when, _time(question[3]), sid)
    else:
        evidence, markers = _resolve_prompt(source.path, prompt, when, _time(question[3]), sid, now, reviewed,
                                            collect=recent is not None)
    if not evidence or _source_file_sigs(source) != sig:
        return None
    if signals is not None and evidence.signal:
        signals.append(NativeSignal(key, question[0], evidence.signal, evidence.signal_at, evidence.closed))
    if evidence.closed:
        if closed is not None and not local_key:
            closed.add(prompt["observationId"])
        if (recent is None or not markers or evidence.signal_at - when < SETTLE_SECONDS
                or not 0 <= now - evidence.signal_at < RECENT_CLEAR_SECONDS):
            return None
    when = evidence.when
    age = now - when
    if age < SETTLE_SECONDS or _time(question[3]) > when:
        return None
    later = any(_time(m[3]) > when for m in messages if m[0] >= question[0])
    if local_key and (later or age >= STALE_LIVE_TTL_SEC):
        return None
    unverified = bool(local_key or age >= STALE_LIVE_TTL_SEC or later or evidence.unverified or prompt.get("uncertainEnd")
                      or prompt.get("restartedBy") or (prompt.get("pid") and prompt_process_status(prompt) != "verified"))
    turn = question[0]
    kind = "question" if local_key else "input" if prompt["eventType"] == "ui_prompt_start" else "permission"
    tool = str(prompt.get("tool") or "")
    if not tool.replace("_", "").replace("-", "").replace(".", "").isalnum() or len(tool) > 48:
        tool = ""
    request = {
        "id": _request_id(sid, evidence.key, when, question) if local_key else key,
        "sessionId": sid,
        "turn": turn,
        "kind": kind,
        "agent": item["agent"],
        "tool": scrub_sensitive_text(tool),
        "title": native_thread_title(source, messages)[:80],
        "workspaceLabel": scrub_sensitive_text(item["workspaceLabel"])[:70],
        "observedAt": when,
    }
    if evidence.closed and recent is not None:
        version = clearing_revision(key, markers)
        request["clearing"] = {"id": version, "reason": evidence.signal, "at": evidence.signal_at,
                               "expiresAt": evidence.signal_at + RECENT_CLEAR_SECONDS}
        recent.append(ClearedRequest(request, markers, prompt.get("successor", "")))
        return None
    request.update(status="unverified" if unverified else "waiting", expiresAt=when + STALE_LIVE_TTL_SEC)
    if reviewed:
        request["recovered"] = True
    # Keep the observer's description on the evidence page only. Never use
    # command text or raw tool input as a fallback for an absent description.
    summary = prompt.get("summary")
    if evidence.question:
        request["description"] = evidence.question
    elif (summary and prompt.get("eventType") in ("ui_prompt_start", "permission_request")
            and summary not in (prompt["eventType"], f"{prompt['eventType']}: {tool}", "Pi UI prompt open")):
        request["description"] = summary
    return request


def intervention_for_item(
    home: Path, item: dict, prompt: Optional[dict], now: float, *, closed: Optional[set[str]] = None,
    signals: Optional[list[NativeSignal]] = None,
    recovered: Optional[Mapping[str, frozenset[str]]] = None, recent: Optional[list[ClearedRequest]] = None,
) -> Optional[dict]:
    """Only an observed, source-qualified prompt may raise an alert. A matched log end can clear it."""
    local_key = ""
    if item["kind"] == "live_observation" and prompt:
        if (item["attention"] not in ("needs_input", "review_required")
                or prompt["eventType"] not in _PROMPTS.get(item["signalSource"], ())
                or not item["sessionId"].startswith(item["agent"] + ":")):
            return None
        # A Claude preflight hook alone is not proof of a visible dialog.
        if (item["signalSource"] == "claude_hook" and prompt["eventType"] == "permission_request"
                and not prompt.get("notified") and not prompt.get("requestId") and not prompt.get("toolCallId")):
            return None
    elif item["kind"] in ("session", "live_observation"):
        activity = item.get("activity") or {}
        latest = activity.get("latest") or {}
        if (activity.get("state") != "call" or latest.get("result") != "unknown"
                or latest.get("tool") not in _QUESTIONS.get(item["agent"], ())
                or not latest.get("key")):
            return None
        if item["kind"] == "live_observation":
            # An earlier session-start or tool-end hook should not hide a later
            # structured question. A later live update takes precedence.
            live_at = parse_iso_timestamp(item.get("updatedAt"))
            if live_at is None or (parse_iso_timestamp(latest.get("at")) or 0) <= live_at:
                return None
        local_key = latest["key"]
        prompt = {"observationId": local_key, "tool": latest["tool"], "occurredTs": latest.get("at")}
    else:
        return None
    try:
        return _anchor(home, item, prompt, local_key, now, closed, signals, recovered, recent)
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError, RuntimeError):
        return None


def menu_projection(projection: dict, *, for_thread: bool = False, include_risk: bool = False) -> dict:
    status = projection["sourceStatus"]
    ok = not (status["liveInbox"].get("error") or status["activity"].get("error"))
    requests = []
    if ok:
        for item in projection["items"]:
            if item.get("intervention"):
                row = item["intervention"]
                # Only the primary live request owns this command. Keep the menu
                # summary independent of the command text and parsed segments.
                risk = item.get("commandRisk")
                if (include_risk and not for_thread and item["kind"] == "live_observation"
                        and row["kind"] != "question" and not row.get("turnUnavailable") and risk
                        and (risk["highestRisk"] in ("danger", "write", "unknown")
                             or risk["parseStatus"] != "complete" or risk["truncated"])):
                    row = {**row, "commandRisk": {key: risk[key] for key in ("highestRisk", "parseStatus", "truncated")}}
                requests.append(row)
            requests.extend(item.get("otherInterventions", []))
    if not for_thread:
        requests = [{k: v for k, v in row.items() if k != "description"} for row in requests]
    requests.sort(key=lambda r: (r["status"] != "waiting", r["kind"] == "question", -r["observedAt"], r["id"]))
    return {"ok": ok, "requests": requests, "hasLiveEvents": bool(status["liveInbox"].get("available"))}


def intervention_thread(home: Path, menu: dict, sid: str, turn: int, key: str) -> dict:
    """Revalidate a deep link against current evidence, never clamp to another turn."""
    missing = {"ready": menu["ok"], "item": None}
    match = next((r for r in menu["requests"] if r["id"] == key and r["sessionId"] == sid and r["turn"] == turn), None)
    if not match or (match["kind"] == "question" and time.time() >= match["expiresAt"]):
        return missing
    if match.get("turnUnavailable"):
        # A verified receipt can still be restored from a bookmark, but is
        # never a conversation. Return no title, messages or substitute item.
        if match.get("clearing") and time.time() < match["clearing"]["expiresAt"]:
            return {**missing, "turnUnavailable": True, "savedClearance": match}
        return {**missing, "turnUnavailable": True}
    try:
        return _read_intervention_thread(home, match, sid, turn, key) or {**missing, "turnUnavailable": True}
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError, RuntimeError):
        return {**missing, "turnUnavailable": True}


def _read_intervention_thread(home: Path, match: dict, sid: str, turn: int, key: str) -> Optional[dict]:
    source = _request_source(home, sid)
    if not source:
        return None
    sig = _source_file_sigs(source)
    thread = _read_native_thread(home, source, turn, ready=archive_path(home).exists(), verify_source=True)
    if (not sig or _source_file_sigs(source) != sig or not thread or not thread.get("item")
            or thread.get("first") != turn or thread["item"]["id"] != sid
            or thread["item"]["turns"] < turn or thread.get("malformed") or thread["item"].get("system")):
        return None
    user = next((m for m in thread["messages"] if m["turn"] == turn and m["role"] == "user"), None)
    if not user:
        return None
    identity = json.dumps([sid, key[:16], match["observedAt"], [turn, "user", user["body"], user["stamp"]]], ensure_ascii=False)
    if hashlib.sha256(identity.encode()).hexdigest()[:24] != key[16:]:
        return None
    if match.get("clearing") and time.time() >= match["clearing"]["expiresAt"]:
        return None
    return {**thread, "anchor": turn, "intervention": match}
