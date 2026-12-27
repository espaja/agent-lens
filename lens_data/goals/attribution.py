"""Shared incremental read-only four-dimension GoalEffectsProjection & persistent alerts.

Strictly passive: never executes verification commands, never mutates native agent
stores, and never writes to the reviewed Matter Ledger SQLite database.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import secrets
import sqlite3
import time
from contextlib import closing
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..activity import recent_trace
from ..command_risk import analyze_command_risk
from ..errors import LensApiError
from ..live_inbox import read_live_observations
from ..schema import parse_iso_timestamp, scrub_sensitive_text, ts_to_iso
from ..session_archive import archive_path, lines as archive_lines, message_text, read_native, sources as archive_sources
from ..usage_stats import (
    _open_cache_db as open_usage_cache_db,
    compute_cost_usd,
    load_pricing_config,
    resolve_model_pricing,
    sync_usage_index,
)
from ..workspace_artifacts import (
    ARTIFACT_DIR_NAME,
    TASK_TAG_RE,
    discover_workspace_artifacts,
)
from .contract import (
    _load_binding_row,
    _sync_revision_and_read,
    load_matter_readonly,
)
from .db import open_goals_db, open_goals_db_ro, utc_now_iso
from .worktrees import snapshot_and_diff_worktrees

_GOAL_TAG_RE = re.compile(r"\[goal:([A-Za-z0-9][A-Za-z0-9._-]{0,63})\]", re.IGNORECASE)
_TASK_TAG_RE = TASK_TAG_RE
_EXIT_CODE_RE = re.compile(r"(?:exit(?:ed)?(?:\s+with)?\s+code|exit_code|returncode)\s*[:=]?\s*(-?\d+)", re.IGNORECASE)
_VERIFY_CMD_RE = re.compile(
    r"\b(pytest|unittest|compileall|merge_gate|fast_gate|ast-grep|tsc\b|vitest|jest|"
    r"npm\s+(?:--\S+\s+\S+\s+)?(?:test|run\s+(?:test|build|lint|typecheck|check))|"
    r"cargo\s+(?:test|check|clippy)|go\s+test|ruff\s+check|mypy|flake8|eslint)\b",
    re.IGNORECASE,
)
_READ_TOOL_NAMES = frozenset({
    "read_file", "view_file", "view_file_outline", "view_code_item", "load_file", "read",
})
_WRITE_TOOL_NAMES = frozenset({
    "write_file", "edit_file", "write_to_file", "replace_file_content",
    "multi_replace_file_content", "edit", "write", "multiedit", "apply_patch",
})
_CMD_TOOL_NAMES = frozenset({
    "run_command", "bash", "exec_command", "shell", "shell_command", "terminal",
})
_APP_TO_PROVIDER = {
    "antigravity": "antigravity",
    "antigravity cli": "antigravity",
    "antigravity ide": "antigravity",
    "claude": "claude",
    "claude code": "claude",
    "codex": "codex",
    "pi": "pi",
    "codem": "codem",
}
_PROVIDER_LABELS = {
    "antigravity": "Antigravity",
    "claude": "Claude Code",
    "codex": "Codex",
    "pi": "Pi",
}
_STALL_THRESHOLD_SEC = 48 * 3600.0
_MAX_SCAN_BYTES_PER_FILE = 8 * 1024 * 1024


def _norm_provider(raw: str) -> str:
    low = str(raw or "").strip().lower()
    if low in _APP_TO_PROVIDER:
        return _APP_TO_PROVIDER[low]
    if low.startswith("antigravity"):
        return "antigravity"
    if low.startswith("claude"):
        return "claude"
    if low.startswith("codex"):
        return "codex"
    if low.startswith("pi"):
        return "pi"
    return low or "unknown"


def _canonical_sid(provider: str, raw_sid: str) -> str:
    p = _norm_provider(provider)
    s = str(raw_sid or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low.startswith(f"{p}:"):
        return s[len(p) + 1 :]
    if ":" in s:
        pref, rest = s.split(":", 1)
        if pref.lower() in ("claude", "codex", "pi", "antigravity", "codem") and rest.strip():
            return rest.strip()
    return s


def _display_sid(provider: str, raw_sid: str) -> str:
    p = _norm_provider(provider)
    core = _canonical_sid(p, raw_sid)
    if not core:
        return ""
    if p in ("claude", "codex", "pi"):
        return f"{p}:{core}"
    return core


def _norm_path(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    try:
        r = os.path.realpath(s) if os.path.exists(s) else os.path.normpath(s)
    except OSError:
        r = s
    return r.rstrip(os.sep)


def _is_within_any(target: str, roots: Sequence[str]) -> bool:
    if not target:
        return False
    nt = _norm_path(target)
    for root in roots:
        nr = _norm_path(root)
        if nr and (nt == nr or nt.startswith(nr + os.sep)):
            return True
    return False


def _extract_path_arg(args: Mapping[str, Any]) -> str:
    for key in (
        "Path", "path", "file_path", "FilePath", "TargetFile", "target_file",
        "AbsolutePath", "absolute_path", "filename", "file",
    ):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_cmd_arg(args: Mapping[str, Any]) -> str:
    for key in ("CommandLine", "command", "cmd", "script"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _parse_tool_args(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except (ValueError, TypeError):
            return {}
    return {}


def _parse_exit_code_from_output(output_obj: Any) -> Optional[int]:
    if isinstance(output_obj, Mapping):
        for key in ("exitCode", "exit_code", "returncode", "code"):
            val = output_obj.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                return val
        for key in ("output", "stdout", "stderr", "content", "text", "result"):
            if key in output_obj and output_obj[key] is not None:
                found = _parse_exit_code_from_output(output_obj[key])
                if found is not None:
                    return found
        return None
    if isinstance(output_obj, str):
        m = _EXIT_CODE_RE.search(output_obj[:2048])
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                return None
    return None


def _extract_file_observation(provider: str, session_id: str, path: pathlib.Path, title_hint: str = "") -> Dict[str, Any]:
    """Single-pass bounded read-only extraction of user turns, file contacts, edits, and commands."""
    user_turns: List[Dict[str, Any]] = []
    read_paths: Set[str] = set()
    edited_paths: Set[str] = set()
    pending_cmds: Dict[str, Dict[str, Any]] = {}
    commands: List[Dict[str, Any]] = []
    cwd = ""
    git_branch = ""
    head_sha = ""
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None
    turn_idx = 0
    bytes_read = 0

    def _note_ts(raw_ts: Any) -> Optional[float]:
        nonlocal first_ts, last_ts
        ts = parse_iso_timestamp(raw_ts)
        if ts is None:
            return None
        if first_ts is None or ts < first_ts:
            first_ts = ts
        if last_ts is None or ts > last_ts:
            last_ts = ts
        return ts

    def _record_user(text: str, ts_val: Optional[float]) -> None:
        nonlocal turn_idx
        clean = str(text or "").strip()
        if not clean:
            return
        turn_idx += 1
        user_turns.append({
            "turn": turn_idx,
            "ts": ts_val,
            "text": scrub_sensitive_text(clean)[:2000],
        })

    def _record_tool_call(tname: str, args: Mapping[str, Any], call_id: str, ts_val: Optional[float]) -> None:
        nonlocal cwd
        low = str(tname or "").strip().lower()
        if not cwd:
            for ck in ("Cwd", "cwd", "workdir", "working_directory"):
                cv = args.get(ck)
                if isinstance(cv, str) and cv.strip():
                    cwd = cv.strip()
                    break
        if low in _READ_TOOL_NAMES:
            p = _extract_path_arg(args)
            if p:
                read_paths.add(p)
        elif low in _WRITE_TOOL_NAMES:
            p = _extract_path_arg(args)
            if p:
                edited_paths.add(p)
        elif low in _CMD_TOOL_NAMES:
            cmd = _extract_cmd_arg(args)
            if cmd:
                rec = {
                    "callId": call_id,
                    "command": scrub_sensitive_text(cmd)[:1024],
                    "exitCode": None,
                    "passed": None,
                    "ts": ts_val,
                    "summary": "",
                }
                commands.append(rec)
                if call_id:
                    pending_cmds[call_id] = rec

    def _record_tool_result(call_id: str, output_obj: Any, is_error: bool = False) -> None:
        rec = pending_cmds.get(call_id) if call_id else None
        if rec is None and commands and commands[-1]["exitCode"] is None:
            rec = commands[-1]
        if rec is None:
            return
        ec = _parse_exit_code_from_output(output_obj)
        if ec is not None:
            rec["exitCode"] = ec
            rec["passed"] = (ec == 0)
        elif is_error:
            rec["exitCode"] = 1
            rec["passed"] = False
        if isinstance(output_obj, str) and output_obj.strip():
            rec["summary"] = scrub_sensitive_text(" ".join(output_obj.strip().splitlines()[:2]))[:180]

    try:
        for raw_line in archive_lines(path):
            bytes_read += len(raw_line)
            if bytes_read > _MAX_SCAN_BYTES_PER_FILE:
                break
            if not raw_line.strip():
                continue
            try:
                ev = json.loads(raw_line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(ev, dict):
                continue
            ts_val = _note_ts(ev.get("timestamp") or ev.get("created_at") or ev.get("time"))
            if not cwd and isinstance(ev.get("cwd"), str) and ev["cwd"].strip():
                cwd = ev["cwd"].strip()
            if not git_branch:
                for bk in ("gitBranch", "git_branch", "branch"):
                    bv = ev.get(bk)
                    if isinstance(bv, str) and bv.strip():
                        git_branch = bv.strip()
                        break
            if not head_sha:
                for sk in ("headSha", "commitSha", "commit_hash", "gitCommit"):
                    sv = ev.get(sk)
                    if isinstance(sv, str) and sv.strip():
                        head_sha = sv.strip()
                        break
            ev_type = str(ev.get("type") or "")

            if provider == "codex":
                payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                if ev_type == "session_meta":
                    if not cwd and isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                        cwd = payload["cwd"].strip()
                    git_meta = payload.get("git") if isinstance(payload.get("git"), dict) else {}
                    if not git_branch:
                        for bv in (git_meta.get("branch"), payload.get("git_branch"), payload.get("gitBranch")):
                            if isinstance(bv, str) and bv.strip():
                                git_branch = bv.strip()
                                break
                    if not head_sha:
                        for sv in (git_meta.get("commit_hash"), git_meta.get("commitHash"), payload.get("headSha")):
                            if isinstance(sv, str) and sv.strip():
                                head_sha = sv.strip()
                                break
                elif ev_type == "message" and ev.get("role") == "user":
                    _record_user(message_text(ev.get("content")), ts_val)
                elif ev_type == "event_msg" and payload.get("type") == "user_message":
                    _record_user(message_text(payload.get("message")), ts_val)
                elif ev_type == "response_item":
                    ptype = str(payload.get("type") or "")
                    if ptype == "message" and payload.get("role") == "user":
                        _record_user(message_text(payload.get("content")), ts_val)
                    elif ptype == "function_call":
                        _record_tool_call(
                            str(payload.get("name") or ""),
                            _parse_tool_args(payload.get("arguments")),
                            str(payload.get("call_id") or ""),
                            ts_val,
                        )
                    elif ptype == "function_call_output":
                        _record_tool_result(
                            str(payload.get("call_id") or ""),
                            payload.get("output"),
                        )
            elif provider in ("claude", "pi"):
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else None
                role = str((msg or ev).get("role") or ev_type).lower()
                content = (msg or ev).get("content")
                if role == "user":
                    if isinstance(content, list):
                        text_parts: List[str] = []
                        for blk in content:
                            if not isinstance(blk, dict):
                                continue
                            btype = str(blk.get("type") or "")
                            if btype == "tool_result":
                                _record_tool_result(
                                    str(blk.get("tool_use_id") or ""),
                                    blk.get("content"),
                                    is_error=bool(blk.get("is_error")),
                                )
                            elif btype in ("text", "input_text") and isinstance(blk.get("text"), str):
                                text_parts.append(blk["text"])
                        if text_parts:
                            _record_user("\n".join(text_parts), ts_val)
                    else:
                        _record_user(message_text(content), ts_val)
                elif role == "assistant" and isinstance(content, list):
                    for blk in content:
                        if not isinstance(blk, dict):
                            continue
                        btype = str(blk.get("type") or "")
                        if btype in ("tool_use", "toolCall"):
                            _record_tool_call(
                                str(blk.get("name") or ""),
                                _parse_tool_args(blk.get("input") or blk.get("arguments")),
                                str(blk.get("id") or ""),
                                ts_val,
                            )
                elif ev_type == "message" and isinstance(msg, dict) and str(msg.get("role") or "").lower() == "toolresult":
                    _record_tool_result(
                        str(msg.get("toolCallId") or ""),
                        message_text(msg.get("content")),
                        is_error=bool(msg.get("isError")),
                    )
            else:
                # Antigravity transcript.jsonl
                if ev_type == "USER_INPUT":
                    txt = str(ev.get("text") or ev.get("content") or ev.get("user_input") or "")
                    _record_user(txt, ts_val)
                elif ev_type in ("TOOL_CALL", "FUNCTION_CALL"):
                    _record_tool_call(
                        str(ev.get("tool") or ev.get("name") or ""),
                        _parse_tool_args(ev.get("args") or ev.get("arguments") or ev.get("input")),
                        str(ev.get("call_id") or ev.get("id") or ""),
                        ts_val,
                    )
                elif ev_type in ("TOOL_RESULT", "FUNCTION_RESULT"):
                    _record_tool_result(
                        str(ev.get("call_id") or ev.get("id") or ""),
                        ev.get("output") if "output" in ev else ev.get("result"),
                        is_error=bool(ev.get("is_error") or ev.get("error")),
                    )
                elif ev_type == "PLANNER_RESPONSE":
                    for tc in ev.get("tool_calls") or ():
                        if isinstance(tc, dict):
                            _record_tool_call(
                                str(tc.get("name") or tc.get("tool") or ""),
                                _parse_tool_args(tc.get("args") or tc.get("arguments")),
                                str(tc.get("id") or ""),
                                ts_val,
                            )
    except OSError:
        # Unreadable file produces partial/empty observation without crashing
        pass_state = "os_error"
        _ = pass_state

    # Enrich failure metrics via existing read-only activity trace helper
    act = recent_trace(path) if path.is_file() else None
    fail_count = int(act.get("failures") or 0) if isinstance(act, dict) else 0
    fail_streak = int(act.get("streak") or 0) if isinstance(act, dict) else 0
    act_state = str(act.get("state") or "unknown") if isinstance(act, dict) else "unknown"
    status = "failed" if act_state == "failure" else ("completed" if act_state == "reply" else "idle")

    try:
        st_mtime = float(path.stat().st_mtime)
    except OSError:
        st_mtime = 0.0
    if first_ts is None and st_mtime > 0:
        first_ts = st_mtime
    if last_ts is None and st_mtime > 0:
        last_ts = st_mtime

    title = title_hint.strip()
    if not title and user_turns:
        title = user_turns[0]["text"].splitlines()[0].strip()[:96]
    if not title:
        title = f"Session {session_id[:12]}"

    return {
        "provider": provider,
        "sessionId": _display_sid(provider, session_id),
        "rawSessionId": _canonical_sid(provider, session_id),
        "title": scrub_sensitive_text(title)[:120],
        "cwd": scrub_sensitive_text(cwd)[:512] if cwd else "",
        "gitBranch": scrub_sensitive_text(git_branch)[:160] if git_branch else "",
        "headSha": head_sha[:64] if head_sha else "",
        "firstTs": first_ts or 0.0,
        "lastTs": last_ts or 0.0,
        "totalTurns": max(1, len(user_turns)),
        "userTurns": user_turns[:64],
        "readPaths": sorted(read_paths)[:64],
        "editedPaths": sorted(edited_paths)[:64],
        "commands": commands[:64],
        "failureCount": fail_count,
        "failureStreak": fail_streak,
        "status": status,
    }


def _sync_native_observations_incremental(
    conn: sqlite3.Connection,
    home_dir: pathlib.Path,
) -> Tuple[List[Tuple[str, Dict[str, Any]]], Dict[str, str]]:
    """Incrementally scan native agent session files into `observations` using `source_cursors`."""
    source_errors: Dict[str, str] = {}
    cursors = {
        str(r["cursor_key"]): str(r["cursor_value"])
        for r in conn.execute("SELECT cursor_key, cursor_value FROM source_cursors").fetchall()
    }
    now_iso = utc_now_iso()
    seen_obs: Dict[str, Dict[str, Any]] = {}

    try:
        discovered = list(archive_sources(home_dir))
    except Exception as exc:
        source_errors["sessions"] = f"session_discovery_error:{type(exc).__name__}"
        discovered = []

    for src in discovered:
        if src.system:
            continue
        provider = _norm_provider(src.app)
        if provider not in ("antigravity", "claude", "codex", "pi"):
            continue
        disp_sid = _display_sid(provider, src.id)
        if not disp_sid:
            continue
        obs_id = "obs_" + hashlib.sha256(f"{provider}|{disp_sid}".encode("utf-8")).hexdigest()[:16]

        if src.inline:
            # Inline Codex thread without rollout file on disk
            user_turns = [
                {"turn": idx + 1, "ts": float(src.updated or 0), "text": scrub_sensitive_text(str(body))[:2000]}
                for idx, (role, body, _st) in enumerate(src.inline)
                if role == "user" and body
            ]
            payload = {
                "provider": provider,
                "sessionId": disp_sid,
                "rawSessionId": _canonical_sid(provider, src.id),
                "title": scrub_sensitive_text(src.title or (user_turns[0]["text"][:96] if user_turns else disp_sid))[:120],
                "cwd": "",
                "firstTs": float(src.updated or 0),
                "lastTs": float(src.updated or 0),
                "totalTurns": max(1, len(user_turns)),
                "userTurns": user_turns[:16],
                "readPaths": [],
                "editedPaths": [],
                "commands": [],
                "failureCount": 0,
                "failureStreak": 0,
                "status": "idle",
            }
            conn.execute(
                """
                INSERT OR REPLACE INTO observations(
                    obs_id, provider, session_id, turn_start, turn_end, kind, payload_json, observed_at
                ) VALUES (?, ?, ?, 1, ?, 'session_summary', ?, ?)
                """,
                (obs_id, provider, disp_sid, payload["totalTurns"], json.dumps(payload, ensure_ascii=False, separators=(",", ":")), now_iso),
            )
            seen_obs[obs_id] = payload
            continue

        try:
            st = src.path.stat()
            file_sig = f"{st.st_mtime_ns}:{st.st_size}"
            cursor_key = f"file:{os.path.realpath(str(src.path))}"
        except OSError:
            continue

        cached_row = None
        if cursors.get(cursor_key) == file_sig:
            cached_row = conn.execute(
                "SELECT payload_json FROM observations WHERE obs_id = ?",
                (obs_id,),
            ).fetchone()

        if cached_row is not None:
            try:
                payload = json.loads(str(cached_row["payload_json"]))
                if isinstance(payload, dict):
                    seen_obs[obs_id] = payload
                    continue
            except (ValueError, TypeError):
                cached_row = None

        payload = _extract_file_observation(provider, src.id, src.path, title_hint=src.title)
        conn.execute(
            """
            INSERT OR REPLACE INTO observations(
                obs_id, provider, session_id, turn_start, turn_end, kind, payload_json, observed_at
            ) VALUES (?, ?, ?, 1, ?, 'session_summary', ?, ?)
            """,
            (obs_id, provider, disp_sid, payload["totalTurns"], json.dumps(payload, ensure_ascii=False, separators=(",", ":")), now_iso),
        )
        conn.execute(
            "INSERT OR REPLACE INTO source_cursors(cursor_key, cursor_value, updated_at) VALUES (?, ?, ?)",
            (cursor_key, file_sig, now_iso),
        )
        seen_obs[obs_id] = payload

    # Also read archived conversations.db strictly read-only if present (catches archived entries not on disk)
    conv_db = archive_path(home_dir)
    if conv_db.is_file() and not conv_db.is_symlink():
        try:
            with closing(read_native(conv_db)) as ccon:
                rows = ccon.execute(
                    "SELECT id, app, title, updated, turns, system FROM conversations WHERE system = 0 ORDER BY updated DESC LIMIT 200"
                ).fetchall()
                for cid, app, title, updated, turns, _sys in rows:
                    provider = _norm_provider(str(app or ""))
                    if provider not in ("antigravity", "claude", "codex", "pi"):
                        continue
                    disp_sid = _display_sid(provider, str(cid or ""))
                    if not disp_sid:
                        continue
                    obs_id = "obs_" + hashlib.sha256(f"{provider}|{disp_sid}".encode("utf-8")).hexdigest()[:16]
                    if obs_id in seen_obs:
                        continue
                    msg_rows = ccon.execute(
                        "SELECT turn, role, body, stamp FROM messages WHERE cid = ? AND role = 'user' ORDER BY seq ASC LIMIT 32",
                        (cid,),
                    ).fetchall()
                    u_turns = [
                        {
                            "turn": int(t_no or 1),
                            "ts": parse_iso_timestamp(stamp) or float(updated or 0),
                            "text": scrub_sensitive_text(str(body or ""))[:2000],
                        }
                        for t_no, _r, body, stamp in msg_rows
                        if body
                    ]
                    payload = {
                        "provider": provider,
                        "sessionId": disp_sid,
                        "rawSessionId": _canonical_sid(provider, str(cid or "")),
                        "title": scrub_sensitive_text(str(title or disp_sid))[:120],
                        "cwd": "",
                        "firstTs": float(updated or 0),
                        "lastTs": float(updated or 0),
                        "totalTurns": max(1, int(turns or len(u_turns) or 1)),
                        "userTurns": u_turns,
                        "readPaths": [],
                        "editedPaths": [],
                        "commands": [],
                        "failureCount": 0,
                        "failureStreak": 0,
                        "status": "idle",
                    }
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO observations(
                            obs_id, provider, session_id, turn_start, turn_end, kind, payload_json, observed_at
                        ) VALUES (?, ?, ?, 1, ?, 'session_summary', ?, ?)
                        """,
                        (obs_id, provider, disp_sid, payload["totalTurns"], json.dumps(payload, ensure_ascii=False, separators=(",", ":")), now_iso),
                    )
                    seen_obs[obs_id] = payload
        except (sqlite3.Error, OSError) as exc:
            source_errors["sessionArchive"] = f"archive_read_error:{type(exc).__name__}"

    conn.commit()
    return list(seen_obs.items()), source_errors


def _evaluate_session_match(
    payload: Mapping[str, Any],
    *,
    matter_code: str,
    md_path: str,
    allowed_repos: Sequence[str],
    worktree_paths: Sequence[str],
    linked_session_ids: Sequence[str],
    binding_started_ts: float,
    resolved_cutoff_ts: Optional[float],
    active_task_ids: Sequence[str] = (),
    artifact_roots: Sequence[str] = (),
    artifact_handoff_sids: Sequence[str] = (),
) -> Optional[Tuple[str, str, int, int, Optional[float], Optional[float]]]:
    """Classify a session observation into (auto_level, reason, turn_start, turn_end, start_ts, end_ts) or None."""
    target_code = matter_code.strip().lower()
    target_tasks = {str(t).strip().lower() for t in active_task_ids if str(t).strip()}
    raw_sid = str(payload.get("rawSessionId") or "")
    disp_sid = str(payload.get("sessionId") or "")
    first_ts = float(payload.get("firstTs") or 0.0)
    last_ts = float(payload.get("lastTs") or first_ts)
    total_turns = max(1, int(payload.get("totalTurns") or 1))
    user_turns = payload.get("userTurns") or []
    read_paths = payload.get("readPaths") or []
    edited_paths = payload.get("editedPaths") or []
    cwd = str(payload.get("cwd") or "")
    md_real = _norm_path(md_path)

    # Stop expanding auto-attribution window once Matter is resolved
    if resolved_cutoff_ts is not None and first_ts > resolved_cutoff_ts:
        return None

    # 1. Strongest automatic anchor: trusted `[goal:<matter_code>]` inside user-authored turns (turn-range scoped!)
    matching_turn_idx: Optional[int] = None
    end_turn_idx: int = total_turns
    start_ts: Optional[float] = None
    end_ts: Optional[float] = None
    has_other_goal_tag = False
    for ut in user_turns:
        txt = str(ut.get("text") or "")
        t_no = int(ut.get("turn") or 1)
        t_ts = ut.get("ts")
        tags = [m.lower() for m in _GOAL_TAG_RE.findall(txt)]
        if matching_turn_idx is None:
            if target_code in tags:
                matching_turn_idx = t_no
                start_ts = float(t_ts) if isinstance(t_ts, (int, float)) else None
            elif tags:
                has_other_goal_tag = True
        else:
            # If user explicitly switched to a different goal later in the same session, stop range before that turn
            other_tags = [tg for tg in tags if tg != target_code]
            if other_tags and target_code not in tags:
                end_turn_idx = max(matching_turn_idx, t_no - 1)
                end_ts = float(t_ts) if isinstance(t_ts, (int, float)) else None
                break

    if matching_turn_idx is not None:
        return (
            "linked",
            f"Trusted [goal:{matter_code}] anchor in turn {matching_turn_idx}",
            matching_turn_idx,
            end_turn_idx,
            start_ts,
            end_ts,
        )

    # 1b. Trusted `[task:<task_id>]` anchor matching workspace `.agent-artifacts/` tasks (turn-range scoped)
    if target_tasks and not has_other_goal_tag:
        task_match_turn: Optional[int] = None
        task_match_id = ""
        task_end_turn = total_turns
        task_start_ts: Optional[float] = None
        task_end_ts: Optional[float] = None
        for ut in user_turns:
            txt = str(ut.get("text") or "")
            t_no = int(ut.get("turn") or 1)
            t_ts = ut.get("ts")
            t_tags = [m.lower() for m in _TASK_TAG_RE.findall(txt)]
            if task_match_turn is None:
                hit_tid = next((tg for tg in t_tags if tg in target_tasks), "")
                if hit_tid:
                    task_match_turn = t_no
                    task_match_id = hit_tid
                    task_start_ts = float(t_ts) if isinstance(t_ts, (int, float)) else None
            else:
                other_t = [tg for tg in t_tags if tg != task_match_id]
                if other_t and task_match_id not in t_tags:
                    task_end_turn = max(task_match_turn, t_no - 1)
                    task_end_ts = float(t_ts) if isinstance(t_ts, (int, float)) else None
                    break
        if task_match_turn is not None:
            return (
                "linked",
                f"Trusted [task:{task_match_id}] anchor in turn {task_match_turn}",
                task_match_turn,
                task_end_turn,
                task_start_ts,
                task_end_ts,
            )

    # 2. Explicit session link already recorded in Matter traces/resumePoint or `.agent-artifacts/handoffs.jsonl`
    norm_linked = {_canonical_sid("", s).lower() for s in linked_session_ids if s}
    if (raw_sid.lower() in norm_linked) or (disp_sid.lower() in norm_linked):
        return ("linked", "Explicitly referenced by Matter trace/resume link", 1, total_turns, None, None)

    norm_ho_sids = {_canonical_sid("", s).lower() for s in artifact_handoff_sids if s}
    if not has_other_goal_tag and ((raw_sid.lower() in norm_ho_sids) or (disp_sid.lower() in norm_ho_sids)):
        return ("linked", "Explicitly recorded in .agent-artifacts/handoffs.jsonl", 1, total_turns, None, None)

    # 3. Observed contact with the exact bound Goal Markdown path
    norm_reads = {_norm_path(p) for p in read_paths if p}
    if md_real and md_real in norm_reads:
        return ("observed", f"Session read bound Goal file ({pathlib.Path(md_path).name})", 1, total_turns, None, None)
    for ut in user_turns:
        txt = str(ut.get("text") or "")
        if md_path and (md_path in txt or (md_real and md_real in txt)):
            t_no = int(ut.get("turn") or 1)
            t_ts = ut.get("ts")
            return (
                "observed",
                f"User turn {t_no} referenced Goal file path",
                t_no,
                total_turns,
                float(t_ts) if isinstance(t_ts, (int, float)) else None,
                None,
            )

    # 3b. Observed contact with workspace `.agent-artifacts/` files in bound repositories
    if artifact_roots and not has_other_goal_tag:
        norm_art_roots = [_norm_path(r) for r in artifact_roots if r]
        all_touched = [*read_paths, *edited_paths]
        for raw_tp in all_touched:
            tp_s = str(raw_tp or "").strip()
            if not tp_s:
                continue
            if os.path.isabs(tp_s):
                ntp = _norm_path(tp_s)
                for aroot in norm_art_roots:
                    if aroot and (ntp == aroot or ntp.startswith(aroot + os.sep)):
                        rel_hint = ntp[len(aroot) + 1 :].replace("\\", "/") if ntp.startswith(aroot + os.sep) else ARTIFACT_DIR_NAME
                        return (
                            "observed",
                            f"Session touched workspace artifact ({ARTIFACT_DIR_NAME}/{rel_hint})",
                            1,
                            total_turns,
                            None,
                            None,
                        )
            else:
                cleaned_rel = tp_s.replace("\\", "/").lstrip("./")
                if cleaned_rel.startswith(f"{ARTIFACT_DIR_NAME}/") and (
                    not cwd or _is_within_any(cwd, [*allowed_repos, *worktree_paths])
                ):
                    return (
                        "observed",
                        f"Session touched workspace artifact ({cleaned_rel})",
                        1,
                        total_turns,
                        None,
                        None,
                    )

    # 4. Weak signal (`candidate`): unanchored session inside allowed repo/worktree during active window
    in_window = (last_ts <= 0.0) or (last_ts >= (binding_started_ts - 60.0))
    if resolved_cutoff_ts is not None and last_ts > resolved_cutoff_ts:
        in_window = False
    if in_window:
        all_roots = [*allowed_repos, *worktree_paths]
        if cwd and _is_within_any(cwd, all_roots):
            return ("candidate", "Active in bound repository during Goal window (unanchored)", 1, total_turns, None, None)
        # Mention of bare matter code without [goal:...] tag is only a weak candidate
        for ut in user_turns:
            if target_code and target_code in str(ut.get("text") or "").lower():
                return ("candidate", f"Mentioned {matter_code} without [goal:{matter_code}] anchor", 1, total_turns, None, None)

    return None


def _compute_provider_coverage(home_dir: pathlib.Path) -> List[Dict[str, Any]]:
    checks = [
        ("antigravity", home_dir / ".gemini" / "antigravity" / "brain", "Reads local Antigravity brain transcripts and usage."),
        ("claude", home_dir / ".claude" / "projects", "Reads Claude Code JSONL transcripts and optional live hooks."),
        ("codex", home_dir / ".codex" / "sessions", "Reads Codex JSONL sessions; archived .jsonl.zst transcripts have partial usage coverage."),
        ("pi", home_dir / ".pi", "Reads Pi JSONL sessions and optional Pi observer extension."),
    ]
    out: List[Dict[str, Any]] = []
    for prov, root, note in checks:
        exists = root.is_dir()
        if prov == "codex" and exists:
            status = "partial" if (home_dir / ".codex" / "archived_sessions").is_dir() else "complete"
        else:
            status = "complete" if exists else "unavailable"
        out.append({
            "provider": prov,
            "label": _PROVIDER_LABELS[prov],
            "status": status,
            "note": note if exists else f"No local { _PROVIDER_LABELS[prov] } session store detected.",
        })
    return out


def _aggregate_usage_for_sessions(
    *,
    home_dir: pathlib.Path,
    agent_lens_home: Optional[pathlib.Path],
    attributed_sessions: Sequence[Dict[str, Any]],
    candidate_sessions: Sequence[Dict[str, Any]],
) -> Tuple[Dict[str, Any], Dict[str, int], Dict[str, str]]:
    """Join usage_stats by normalized (provider, session_id), deduplicating copies & separating unpriced tokens."""
    source_errors: Dict[str, str] = {}
    cand_tokens_by_sid: Dict[str, int] = {}
    empty_usage = {
        "attributedTokens": 0,
        "knownCostUsd": 0.0,
        "unpricedTokens": 0,
        "candidateSessionCount": len(candidate_sessions),
        "byAgent": [],
        "coverage": "unavailable",
    }
    if not attributed_sessions and not candidate_sessions:
        return empty_usage, cand_tokens_by_sid, source_errors

    try:
        sync_usage_index(home_dir, agent_lens_home=agent_lens_home, force=True)
        pricing_cfg = load_pricing_config(home_dir)
        custom_models = pricing_cfg.get("customModels") or {}
        conn = open_usage_cache_db(agent_lens_home)
    except Exception as exc:
        source_errors["usage"] = f"usage_sync_error:{type(exc).__name__}"
        return empty_usage, cand_tokens_by_sid, source_errors

    # Index target sessions by (provider, canonical_sid)
    attr_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for sess in attributed_sessions:
        prov = _norm_provider(str(sess.get("provider") or ""))
        core = _canonical_sid(prov, str(sess.get("sessionId") or ""))
        if prov and core:
            attr_map[(prov, core)] = sess

    cand_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for sess in candidate_sessions:
        prov = _norm_provider(str(sess.get("provider") or ""))
        core = _canonical_sid(prov, str(sess.get("sessionId") or ""))
        if prov and core and (prov, core) not in attr_map:
            cand_map[(prov, core)] = sess

    all_sids = sorted({sid for _, sid in (*attr_map.keys(), *cand_map.keys())})
    if not all_sids:
        conn.close()
        return empty_usage, cand_tokens_by_sid, source_errors

    # Query events matching any of these canonical session IDs (exact or provider-prefixed)
    query_sids = list(dict.fromkeys([
        *all_sids,
        *(f"{p}:{s}" for p, s in (*attr_map.keys(), *cand_map.keys())),
    ]))
    rows: List[Tuple[Any, ...]] = []
    try:
        with closing(conn):
            for i in range(0, len(query_sids), 200):
                chunk = query_sids[i : i + 200]
                ph = ",".join("?" for _ in chunk)
                rows.extend(
                    conn.execute(
                        f"""
                        SELECT agent, session_id, dedup_key, ts_ms, model,
                               input_tokens, output_tokens, cache_read_tokens,
                               cache_write_tokens, provider_cost_usd
                        FROM usage_events
                        WHERE session_id IN ({ph})
                        ORDER BY ts_ms ASC
                        """,
                        chunk,
                    ).fetchall()
                )
    except sqlite3.Error as exc:
        source_errors["usage"] = f"usage_query_error:{type(exc).__name__}"
        return empty_usage, cand_tokens_by_sid, source_errors

    # Deduplicate across copied files by (agent, canonical_sid, dedup_key)
    seen_events: Set[Tuple[str, str, str]] = set()
    pricing_memo: Dict[str, Tuple[Dict[str, float], str]] = {}

    attributed_tokens = 0
    known_cost_usd = 0.0
    unpriced_tokens = 0
    by_agent: Dict[str, Dict[str, Any]] = {}
    matched_attr_keys: Set[Tuple[str, str]] = set()

    for agent_raw, sid_raw, dedup_key, ts_ms, model_raw, in_t, out_t, cr_t, cw_t, prov_cost_raw in rows:
        prov = _norm_provider(str(agent_raw or ""))
        core = _canonical_sid(prov, str(sid_raw or ""))
        ev_key = (prov, core, str(dedup_key or ""))
        if ev_key in seen_events:
            continue
        seen_events.add(ev_key)

        tot_t = int(in_t or 0) + int(out_t or 0) + int(cr_t or 0) + int(cw_t or 0)
        if tot_t <= 0:
            continue

        # Candidate tokens are tracked ONLY for informational display; NEVER in confirmed spend!
        if (prov, core) in cand_map:
            disp_k = str(cand_map[(prov, core)].get("sessionId") or "")
            cand_tokens_by_sid[disp_k] = cand_tokens_by_sid.get(disp_k, 0) + tot_t
            continue

        sess_meta = attr_map.get((prov, core))
        if sess_meta is None:
            continue

        # Enforce turn-range time bounds when available
        start_ts_opt = sess_meta.get("_startTs")
        end_ts_opt = sess_meta.get("_endTs")
        ev_ts_ms = int(ts_ms or 0)
        if isinstance(start_ts_opt, (int, float)) and start_ts_opt > 0 and ev_ts_ms > 0:
            if ev_ts_ms < int((start_ts_opt - 2.0) * 1000):
                continue
        if isinstance(end_ts_opt, (int, float)) and end_ts_opt > 0 and ev_ts_ms > 0:
            if ev_ts_ms >= int((end_ts_opt - 1.0) * 1000):
                continue

        matched_attr_keys.add((prov, core))
        mdl = str(model_raw or "")
        if mdl not in pricing_memo:
            pricing_memo[mdl] = resolve_model_pricing(mdl, custom_models)
        rates, match_kind = pricing_memo[mdl]
        prov_cost = float(prov_cost_raw) if prov_cost_raw is not None else None
        has_known_price = (prov_cost is not None and prov_cost > 0.0) or (match_kind != "unknown")

        attributed_tokens += tot_t
        slot = by_agent.setdefault(prov, {"agent": prov, "tokens": 0, "knownCostUsd": 0.0, "unpricedTokens": 0})
        slot["tokens"] += tot_t
        if has_known_price:
            c_usd = compute_cost_usd(int(in_t or 0), int(out_t or 0), int(cr_t or 0), int(cw_t or 0), rates, prov_cost)
            known_cost_usd += c_usd
            slot["knownCostUsd"] = round(slot["knownCostUsd"] + c_usd, 6)
        else:
            unpriced_tokens += tot_t
            slot["unpricedTokens"] += tot_t

    if not attributed_sessions:
        coverage = "unavailable"
    elif len(matched_attr_keys) == len(attr_map) and unpriced_tokens == 0:
        coverage = "complete"
    elif matched_attr_keys:
        coverage = "partial"
    else:
        coverage = "unavailable"

    return (
        {
            "attributedTokens": attributed_tokens,
            "knownCostUsd": round(known_cost_usd, 6),
            "unpricedTokens": unpriced_tokens,
            "candidateSessionCount": len(candidate_sessions),
            "byAgent": sorted(by_agent.values(), key=lambda x: x["tokens"], reverse=True),
            "coverage": coverage,
        },
        cand_tokens_by_sid,
        source_errors,
    )


def _sync_persistent_alerts(
    conn: sqlite3.Connection,
    *,
    binding_id: str,
    matter_code: str,
    binding_status: str,
    matter_resolved: bool,
    revision_short: Optional[str],
    soft_budget_usd: Optional[float],
    usage: Mapping[str, Any],
    sessions: Sequence[Mapping[str, Any]],
    worktrees: Sequence[Mapping[str, Any]],
    source_errors: Mapping[str, str],
) -> List[Dict[str, Any]]:
    """Upsert/resolve deterministic persistent soft-threshold alerts in `alert_states`."""
    now_ts = time.time()
    now_iso = utc_now_iso()
    active_conditions: List[Tuple[str, str, str, str, str]] = []

    if binding_status == "active" and not matter_resolved:
        # 1. Soft budget alert (ONLY attributed knownCostUsd; candidates excluded!)
        if soft_budget_usd is not None and soft_budget_usd > 0.0:
            known_cost = float(usage.get("knownCostUsd") or 0.0)
            if known_cost >= soft_budget_usd:
                active_conditions.append((
                    "soft_budget",
                    f"rev:{revision_short or 'none'}:budget:{soft_budget_usd:.4f}",
                    "high",
                    f"{matter_code} exceeded soft budget (${known_cost:.2f} / ${soft_budget_usd:.2f})",
                    f"Confirmed known spend is ${known_cost:.2f} (threshold ${soft_budget_usd:.2f}). Candidates are excluded.",
                ))

        # 2. Error streak alert
        for sess in sessions:
            streak = int(sess.get("failureStreak") or 0)
            if streak >= 3:
                sid = str(sess.get("sessionId") or "")
                active_conditions.append((
                    "error_streak",
                    f"sess:{sid}:streak",
                    "high",
                    f"{matter_code} repeated failure streak (×{streak}) in {sid}",
                    f"Attributed session {sid} recorded {streak} consecutive failures.",
                ))

        # 3. Stalled alert (only when sources are healthy & at least one attributed session exists)
        if sessions and not source_errors:
            latest_ts = max(
                (parse_iso_timestamp(s.get("updatedAt")) or 0.0 for s in sessions),
                default=0.0,
            )
            if latest_ts > 0.0 and (now_ts - latest_ts) >= _STALL_THRESHOLD_SEC:
                active_conditions.append((
                    "stalled",
                    f"rev:{revision_short or 'none'}:stalled",
                    "normal",
                    f"{matter_code} has no attributed session activity for >48h",
                    "Active Goal binding has had no observed progress across healthy native sources for over 48 hours.",
                ))

    # 4. Unclean worktree alert when matter is resolved or binding closed/paused
    if matter_resolved or binding_status in ("paused", "closed"):
        for wt in worktrees:
            if wt.get("state") != "present":
                continue
            dirty_n = len(wt.get("stagedFiles") or ()) + len(wt.get("unstagedFiles") or ()) + int(wt.get("untrackedCount") or 0)
            if dirty_n > 0:
                wt_p = str(wt.get("worktreePath") or "")
                wt_hash = hashlib.sha256(wt_p.encode("utf-8")).hexdigest()[:10]
                active_conditions.append((
                    "worktree_unclean",
                    f"wt:{wt_hash}",
                    "normal",
                    f"{matter_code} worktree has {dirty_n} uncommitted change(s)",
                    f"Observed worktree {pathlib.Path(wt_p).name} still has {dirty_n} staged/unstaged/untracked file(s).",
                ))

    active_keys: Set[Tuple[str, str]] = set()
    for rule, wkey, sev, title, detail in active_conditions:
        active_keys.add((rule, wkey))
        existing = conn.execute(
            "SELECT alert_id, resolved_at FROM alert_states WHERE binding_id = ? AND rule = ? AND window_key = ?",
            (binding_id, rule, wkey),
        ).fetchone()
        if existing is None:
            aid = "ga_" + hashlib.sha256(f"{binding_id}|{rule}|{wkey}".encode("utf-8")).hexdigest()[:16]
            conn.execute(
                """
                INSERT INTO alert_states(
                    alert_id, binding_id, rule, window_key, severity, title, detail,
                    triggered_at, ack_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (aid, binding_id, rule, wkey, sev, title[:180], detail[:300], now_iso),
            )
        else:
            conn.execute(
                "UPDATE alert_states SET severity = ?, title = ?, detail = ?, resolved_at = NULL WHERE alert_id = ?",
                (sev, title[:180], detail[:300], str(existing["alert_id"])),
            )

    # Resolve alerts whose condition cleared
    existing_open = conn.execute(
        "SELECT alert_id, rule, window_key FROM alert_states WHERE binding_id = ? AND resolved_at IS NULL",
        (binding_id,),
    ).fetchall()
    for row in existing_open:
        if (str(row["rule"]), str(row["window_key"])) not in active_keys:
            conn.execute(
                "UPDATE alert_states SET resolved_at = ? WHERE alert_id = ?",
                (now_iso, str(row["alert_id"])),
            )
    conn.commit()

    rows = conn.execute(
        "SELECT * FROM alert_states WHERE binding_id = ? ORDER BY resolved_at IS NOT NULL ASC, triggered_at DESC",
        (binding_id,),
    ).fetchall()
    return [
        {
            "alertId": str(r["alert_id"]),
            "bindingId": str(r["binding_id"]),
            "matterCode": matter_code,
            "rule": str(r["rule"]),
            "windowKey": str(r["window_key"]),
            "severity": str(r["severity"]),
            "title": str(r["title"]),
            "detail": str(r["detail"]),
            "triggeredAt": str(r["triggered_at"]),
            "ackAt": r["ack_at"],
            "resolvedAt": r["resolved_at"],
            "active": r["resolved_at"] is None,
            "acknowledged": r["ack_at"] is not None,
        }
        for r in rows
    ]


def build_goal_effects_projection(
    code_or_id: str,
    *,
    home_dir: Optional[pathlib.Path] = None,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Compute the four-dimension passive GoalEffectsProjection for a Matter."""
    eff_home = (home_dir or pathlib.Path.home()).expanduser()
    matter = load_matter_readonly(code_or_id, home_dir=eff_home)
    provider_cov = _compute_provider_coverage(eff_home)

    ro = open_goals_db_ro(agent_lens_home)
    binding_ro: Optional[sqlite3.Row] = None
    if ro is not None:
        with closing(ro):
            binding_ro = _load_binding_row(ro, matter["ledgerId"], matter["matterId"])

    if binding_ro is None:
        return {
            "ok": True,
            "asOf": ts_to_iso(time.time()),
            "partial": False,
            "sourceErrors": {},
            "matterCode": matter["matterCode"],
            "binding": None,
            "revision": None,
            "git": {"worktrees": [], "totalFilesChanged": 0, "totalAdditions": 0, "totalDeletions": 0},
            "sessions": [],
            "usage": {
                "attributedTokens": 0,
                "knownCostUsd": 0.0,
                "unpricedTokens": 0,
                "candidateSessionCount": 0,
                "byAgent": [],
                "coverage": "unavailable",
            },
            "verification": {
                "suggestedVerifyCmd": None,
                "commandRisk": None,
                "observedRuns": [],
                "scriptEvidence": [],
                "flaggedEvidence": [],
            },
            "alerts": [],
            "candidates": [],
            "providerCoverage": provider_cov,
        }

    source_errors: Dict[str, str] = {}
    contract_content = ""
    parsed_contract: Dict[str, Any] = {
        "title": "",
        "goal": "",
        "doneWhen": [],
        "guardrails": [],
        "suggestedVerifyCmd": None,
    }
    rev_id: Optional[str] = None
    rev_short: Optional[str] = None
    rev_sha256: Optional[str] = None
    rev_observed_at: Optional[str] = None
    try:
        contract_content, parsed_contract, rev_id, rev_short = _sync_revision_and_read(
            binding_ro,
            matter,
            agent_lens_home=agent_lens_home,
            read_only_db=False,
        )
        rev_sha256 = hashlib.sha256(contract_content.encode("utf-8")).hexdigest()
    except LensApiError as exc:
        source_errors["contract"] = f"{exc.code}: {exc.message}"

    binding_id = str(binding_ro["binding_id"])
    md_path = str(binding_ro["md_path"])
    binding_status = str(binding_ro["status"])
    soft_budget = float(binding_ro["soft_budget_usd"]) if binding_ro["soft_budget_usd"] is not None else None
    try:
        allowed_repos = [str(r) for r in json.loads(str(binding_ro["allowed_repos_json"] or "[]")) if str(r).strip()]
    except (ValueError, TypeError):
        allowed_repos = []

    matter_resolved = str(matter.get("statusGate") or "") == "resolved"
    binding_started_ts = parse_iso_timestamp(str(binding_ro["created_at"])) or 0.0
    resolved_cutoff_ts: Optional[float] = float(matter["updatedAt"]) if matter_resolved else None

    with closing(open_goals_db(agent_lens_home)) as conn:
        # 1. Incremental native session scan
        obs_pairs, sess_errs = _sync_native_observations_incremental(conn, eff_home)
        source_errors.update(sess_errs)

        # Read live observations strictly read-only
        live_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        try:
            live_res = read_live_observations(agent_lens_home=agent_lens_home)
            if not live_res.get("ok") and live_res.get("error"):
                source_errors["liveInbox"] = str(live_res["error"])
            for lsess in live_res.get("sessions") or ():
                latest = lsess.get("latestEvent") or {}
                prov = _norm_provider(str(latest.get("source") or "").replace("_hook", "").replace("_extension", ""))
                core = _canonical_sid(prov, str(lsess.get("sessionKey") or ""))
                if prov and core:
                    live_by_key[(prov, core)] = lsess
        except Exception as exc:
            source_errors["liveInbox"] = f"live_read_error:{type(exc).__name__}"

        # Known worktree paths from observation_windows (before diffing)
        wt_rows = conn.execute(
            "SELECT worktree_path FROM observation_windows WHERE binding_id = ?",
            (binding_id,),
        ).fetchall()
        known_wt_paths = [str(r["worktree_path"]) for r in wt_rows if r["worktree_path"]]

        # Read-only discovery of `.agent-artifacts/` in allowed repos (tasks, handoffs, script evidence)
        artifact_roots: List[str] = []
        discovered_task_ids: Set[str] = set()
        artifact_handoff_sids: List[str] = []
        raw_script_evidence: List[Dict[str, Any]] = []
        md_bound_task_id = ""
        md_norm_posix = _norm_path(md_path).replace("\\", "/")
        art_tasks_marker = f"/{ARTIFACT_DIR_NAME}/tasks/"
        if art_tasks_marker in md_norm_posix:
            after_marker = md_norm_posix.split(art_tasks_marker, 1)[1]
            if after_marker:
                md_bound_task_id = after_marker.split("/", 1)[0].strip().lower()
        explicit_contract_tasks = {
            m.lower()
            for m in _TASK_TAG_RE.findall(
                f"{contract_content}\n{matter.get('displayTitle') or ''}\n{matter.get('currentBrief') or ''}"
            )
        }
        scoped_task_filter: Set[str] = set()
        if md_bound_task_id:
            scoped_task_filter.add(md_bound_task_id)
        elif explicit_contract_tasks:
            scoped_task_filter.update(explicit_contract_tasks)

        seen_art_dirs: Set[str] = set()
        for repo_cand in allowed_repos:
            try:
                disc = discover_workspace_artifacts(repo_cand, home_dir=eff_home)
            except Exception:
                continue
            if not disc.get("present"):
                continue
            adir = str(disc.get("artifactDir") or "")
            if adir and adir not in seen_art_dirs:
                seen_art_dirs.add(adir)
                artifact_roots.append(adir)
            manifest_d = disc.get("manifest") if isinstance(disc.get("manifest"), dict) else {}
            act_tid = str(manifest_d.get("activeTaskId") or "").strip().lower()
            if act_tid:
                discovered_task_ids.add(act_tid)
            for t_obj in disc.get("tasks") or ():
                tid_val = str(t_obj.get("taskId") or "").strip().lower()
                if tid_val:
                    discovered_task_ids.add(tid_val)
            for ho in disc.get("handoffs") or ():
                ho_tid = str(ho.get("taskId") or "").strip().lower()
                ho_sid = str(ho.get("sessionId") or "").strip()
                if ho_sid and (not scoped_task_filter or ho_tid in scoped_task_filter):
                    artifact_handoff_sids.append(ho_sid)
            for ev in disc.get("evidence") or ():
                ev_tid = str(ev.get("taskId") or "").strip().lower()
                if scoped_task_filter and ev_tid not in scoped_task_filter:
                    continue
                raw_script_evidence.append(ev)

        effective_task_ids = sorted(scoped_task_filter if scoped_task_filter else discovered_task_ids)

        # 2. Match observations & upsert attributions (preserving existing revision_id and user decisions!)
        now_iso = utc_now_iso()
        obs_by_id: Dict[str, Dict[str, Any]] = dict(obs_pairs)
        turn_bounds_by_obs: Dict[str, Tuple[int, int, Optional[float], Optional[float]]] = {}

        for obs_id, payload in obs_pairs:
            match = _evaluate_session_match(
                payload,
                matter_code=matter["matterCode"],
                md_path=md_path,
                allowed_repos=allowed_repos,
                worktree_paths=known_wt_paths,
                linked_session_ids=matter.get("linkedSessionIds") or (),
                binding_started_ts=binding_started_ts,
                resolved_cutoff_ts=resolved_cutoff_ts,
                active_task_ids=effective_task_ids,
                artifact_roots=artifact_roots,
                artifact_handoff_sids=artifact_handoff_sids,
            )
            if match is None:
                continue
            auto_level, reason, t_start, t_end, s_ts, e_ts = match
            turn_bounds_by_obs[obs_id] = (t_start, t_end, s_ts, e_ts)
            existing_attr = conn.execute(
                "SELECT attr_id, decision, level, revision_id FROM attributions WHERE obs_id = ? AND binding_id = ?",
                (obs_id, binding_id),
            ).fetchone()
            if existing_attr is None:
                attr_id = "attr_" + hashlib.sha256(f"{binding_id}|{obs_id}".encode("utf-8")).hexdigest()[:16]
                conn.execute(
                    """
                    INSERT INTO attributions(
                        attr_id, obs_id, binding_id, revision_id, level, auto_level,
                        reason, decision, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'auto', ?, ?)
                    """,
                    (attr_id, obs_id, binding_id, rev_id, auto_level, auto_level, reason, now_iso, now_iso),
                )
            else:
                dec = str(existing_attr["decision"])
                # Preserve user confirmed/dismissed decision and NEVER overwrite historical revision_id!
                if dec == "auto":
                    conn.execute(
                        "UPDATE attributions SET level = ?, auto_level = ?, reason = ?, updated_at = ? WHERE attr_id = ?",
                        (auto_level, auto_level, reason, now_iso, str(existing_attr["attr_id"])),
                    )
                else:
                    conn.execute(
                        "UPDATE attributions SET auto_level = ?, updated_at = ? WHERE attr_id = ?",
                        (auto_level, now_iso, str(existing_attr["attr_id"])),
                    )
            # Update observed turn bounds
            conn.execute(
                "UPDATE observations SET turn_start = ?, turn_end = ? WHERE obs_id = ?",
                (t_start, t_end, obs_id),
            )
        conn.commit()

        # Load all stored attributions for this binding (including historical ones when resolved!)
        attr_rows = conn.execute(
            """
            SELECT a.*, o.provider, o.session_id, o.turn_start, o.turn_end, o.payload_json
            FROM attributions a
            JOIN observations o ON o.obs_id = a.obs_id
            WHERE a.binding_id = ?
            ORDER BY a.updated_at DESC
            """,
            (binding_id,),
        ).fetchall()

        attributed_sessions: List[Dict[str, Any]] = []
        candidate_sessions: List[Dict[str, Any]] = []
        session_edited_paths: List[str] = []
        observed_verify_runs: List[Dict[str, Any]] = []
        suggested_cmd = parsed_contract.get("suggestedVerifyCmd")
        suggested_norm = " ".join(str(suggested_cmd or "").split()).lower()

        for arow in attr_rows:
            obs_id = str(arow["obs_id"])
            payload = obs_by_id.get(obs_id)
            if payload is None:
                try:
                    payload = json.loads(str(arow["payload_json"] or "{}"))
                except (ValueError, TypeError):
                    payload = {}
            prov = str(arow["provider"])
            disp_sid = str(arow["session_id"])
            core_sid = _canonical_sid(prov, disp_sid)
            decision = str(arow["decision"])
            level = "confirmed" if decision == "confirmed" else str(arow["level"])
            t_start, t_end, s_ts, e_ts = turn_bounds_by_obs.get(
                obs_id,
                (int(arow["turn_start"] or 1), int(arow["turn_end"] or 1), None, None),
            )

            live_match = live_by_key.get((prov, core_sid))
            fail_count = int(payload.get("failureCount") or 0)
            fail_streak = int(payload.get("failureStreak") or 0)
            sess_status = str(payload.get("status") or "idle")
            if live_match is not None:
                if str(live_match.get("execution") or "") == "working":
                    sess_status = "running"
                fail_streak = max(fail_streak, int(live_match.get("failStreak") or 0))

            last_ts = float(payload.get("lastTs") or 0.0)
            updated_iso = ts_to_iso(last_ts) if last_ts > 0 else str(arow["updated_at"])

            # Candidates & dismissed items NEVER enter confirmed sessions, git attribution, verification, or spend!
            cwd_str = str(payload.get("cwd") or "")
            ws_lbl = pathlib.Path(cwd_str).name if cwd_str else ""
            if decision == "dismissed" or (decision == "auto" and level == "candidate"):
                candidate_sessions.append({
                    "attributionId": str(arow["attr_id"]),
                    "obsId": obs_id,
                    "provider": prov,
                    "agent": prov,
                    "sessionId": disp_sid,
                    "title": str(payload.get("title") or disp_sid),
                    "workspaceLabel": ws_lbl,
                    "turnStart": t_start,
                    "turnEnd": t_end,
                    "level": "candidate",
                    "decision": decision,
                    "reason": str(arow["reason"] or ""),
                    "observedAt": str(arow["created_at"]),
                    "updatedAt": updated_iso,
                    "workspacePath": cwd_str,
                    "gitBranch": str(payload.get("gitBranch") or ""),
                    "tokens": 0,
                    "knownCostUsd": None,
                })
                continue

            # Attributed session (`confirmed`, `linked`, or `observed`)
            edited = [str(p) for p in (payload.get("editedPaths") or ()) if str(p).strip()]
            session_edited_paths.extend(edited)

            cmds = list(payload.get("commands") or ())
            if live_match is not None:
                l_cmd = str((live_match.get("latestEvent") or {}).get("command") or "").strip()
                if l_cmd:
                    cmds.append({
                        "command": l_cmd,
                        "exitCode": None,
                        "passed": None,
                        "ts": float(live_match.get("effectiveTs") or 0.0),
                        "summary": str((live_match.get("latestEvent") or {}).get("summary") or ""),
                    })

            best_risk: Optional[Dict[str, Any]] = None
            high_risk_cmds: List[str] = []
            risk_order = {"safe": 0, "write": 1, "unknown": 2, "danger": 3}

            for c_obj in cmds:
                c_str = str(c_obj.get("command") or "").strip()
                if not c_str:
                    continue
                cr = analyze_command_risk(c_str)
                if cr["highestRisk"] in ("danger", "unknown"):
                    high_risk_cmds.append(c_str[:160])
                if best_risk is None or risk_order.get(cr["highestRisk"], 0) > risk_order.get(best_risk["highestRisk"], 0):
                    best_risk = cr

                c_norm = " ".join(c_str.split()).lower()
                matches_suggested = bool(suggested_norm and (suggested_norm in c_norm or c_norm in suggested_norm))
                if matches_suggested or _VERIFY_CMD_RE.search(c_str):
                    c_ts = c_obj.get("ts")
                    observed_verify_runs.append({
                        "provenance": "session_observed_cmd",
                        "obsId": obs_id,
                        "provider": prov,
                        "sessionId": disp_sid,
                        "command": c_str[:300],
                        "exitCode": c_obj.get("exitCode"),
                        "passed": c_obj.get("passed"),
                        "observedAt": ts_to_iso(float(c_ts)) if isinstance(c_ts, (int, float)) and c_ts > 0 else updated_iso,
                        "matchesSuggested": matches_suggested,
                        "summary": str(c_obj.get("summary") or ""),
                        "commandRisk": cr,
                    })

            fail_summary: Optional[str] = None
            if fail_count > 0:
                fail_summary = f"{fail_count} failure(s)" + (f" (streak ×{fail_streak})" if fail_streak > 1 else "")

            attributed_sessions.append({
                "attributionId": str(arow["attr_id"]),
                "obsId": obs_id,
                "provider": prov,
                "agent": prov,
                "sessionId": disp_sid,
                "title": str(payload.get("title") or disp_sid),
                "workspaceLabel": ws_lbl,
                "turnStart": t_start,
                "turnEnd": t_end,
                "revisionId": arow["revision_id"],
                "level": level,
                "decision": decision,
                "reason": str(arow["reason"] or ""),
                "status": sess_status,
                "observedAt": str(arow["created_at"]),
                "updatedAt": updated_iso,
                "workspacePath": cwd_str,
                "gitBranch": str(payload.get("gitBranch") or ""),
                "editedFiles": edited,
                "filesEdited": edited,
                "failureCount": fail_count,
                "failureStreak": fail_streak,
                "anomalyCount": fail_count,
                "hasFailure": fail_count > 0,
                "failureSummary": fail_summary,
                "commandRisk": best_risk,
                "highRiskCommands": high_risk_cmds[:8],
                "_startTs": s_ts,
                "_endTs": e_ts,
            })

        # 3. Git & Native Worktree projection (cross-referencing session_edited_paths!)
        git_proj, git_errs = snapshot_and_diff_worktrees(
            conn,
            binding_id=binding_id,
            allowed_repos=allowed_repos,
            freeze_windows=matter_resolved or binding_status == "closed",
            session_edited_paths=session_edited_paths,
        )
        source_errors.update(git_errs)

        # 4. Usage & Cost projection (ONLY attributed sessions; candidates strictly separated!)
        usage_proj, cand_tok_map, usage_errs = _aggregate_usage_for_sessions(
            home_dir=eff_home,
            agent_lens_home=agent_lens_home,
            attributed_sessions=attributed_sessions,
            candidate_sessions=candidate_sessions,
        )
        source_errors.update(usage_errs)
        for cand in candidate_sessions:
            cand["tokens"] = cand_tok_map.get(cand["sessionId"], 0)

        # Strip private helper keys from session DTOs
        public_sessions = [
            {k: v for k, v in s.items() if not k.startswith("_")}
            for s in attributed_sessions
        ]

        # Read latest revision timestamp for response metadata
        if rev_id is not None:
            r_row = conn.execute(
                "SELECT observed_at, sha256 FROM contract_revisions WHERE revision_id = ?",
                (rev_id,),
            ).fetchone()
            if r_row is not None:
                rev_observed_at = str(r_row["observed_at"])
                rev_sha256 = str(r_row["sha256"])

        # 5. Persistent soft-threshold alerts
        alerts = _sync_persistent_alerts(
            conn,
            binding_id=binding_id,
            matter_code=matter["matterCode"],
            binding_status=binding_status,
            matter_resolved=matter_resolved,
            revision_short=rev_short,
            soft_budget_usd=soft_budget,
            usage=usage_proj,
            sessions=public_sessions,
            worktrees=git_proj["worktrees"],
            source_errors=source_errors,
        )

    verified_script_runs: List[Dict[str, Any]] = []
    flagged_script_runs: List[Dict[str, Any]] = []
    for ev in raw_script_evidence:
        ev_cmd = str(ev.get("commandStr") or "").strip()
        ev_norm = " ".join(ev_cmd.split()).lower()
        ev_matches_suggested = bool(suggested_norm and ev_norm and (suggested_norm in ev_norm or ev_norm in suggested_norm))
        ev_cr = analyze_command_risk(ev_cmd) if ev_cmd else None
        ev_tail = str(ev.get("stdoutTail") or ev.get("stderrTail") or "").strip()
        ev_summary = ev_tail.splitlines()[0][:180] if ev_tail else ""
        ev_prov = _norm_provider(str(ev.get("agent") or "")) if ev.get("agent") else "script"
        if ev.get("integrityValid") is True and ev.get("producerValid") is True:
            verified_script_runs.append({
                "provenance": "script_evidence",
                "runId": str(ev.get("runId") or ""),
                "taskId": str(ev.get("taskId") or ""),
                "provider": ev_prov,
                "agent": str(ev.get("agent") or "script"),
                "sessionId": str(ev.get("sessionId") or ""),
                "producer": str(ev.get("producer") or ""),
                "command": ev_cmd[:300],
                "exitCode": ev.get("exitCode"),
                "passed": bool(ev.get("passed") is True and ev.get("exitCode") == 0),
                "durationMs": ev.get("durationMs"),
                "observedAt": str(ev.get("ts") or ""),
                "branch": str(ev.get("branch") or ""),
                "headSha": str(ev.get("headSha") or ""),
                "outputSha256": str(ev.get("outputSha256") or ""),
                "integrityValid": True,
                "matchesSuggested": ev_matches_suggested,
                "summary": ev_summary,
                "commandRisk": ev_cr,
                "relPath": str(ev.get("relPath") or ""),
                "path": str(ev.get("path") or ""),
            })
        else:
            # Flag tampered or non-script-produced evidence distinctly; NEVER count as passed!
            flagged_script_runs.append({
                "provenance": "unverified_script_evidence",
                "runId": str(ev.get("runId") or ""),
                "taskId": str(ev.get("taskId") or ""),
                "provider": ev_prov,
                "agent": str(ev.get("agent") or ""),
                "sessionId": str(ev.get("sessionId") or ""),
                "producer": str(ev.get("producer") or ""),
                "producerValid": bool(ev.get("producerValid")),
                "command": ev_cmd[:300],
                "exitCode": ev.get("exitCode"),
                "passed": False,
                "integrityValid": False,
                "tampered": bool(ev.get("tampered")),
                "integrityIssues": list(ev.get("integrityIssues") or ()),
                "observedAt": str(ev.get("ts") or ""),
                "relPath": str(ev.get("relPath") or ""),
                "path": str(ev.get("path") or ""),
            })

    combined_observed_runs = [*verified_script_runs, *observed_verify_runs]

    suggested_risk = analyze_command_risk(str(suggested_cmd)) if suggested_cmd else None
    return {
        "ok": True,
        "asOf": ts_to_iso(time.time()),
        "partial": bool(source_errors),
        "sourceErrors": source_errors,
        "matterCode": matter["matterCode"],
        "binding": {
            "bindingId": binding_id,
            "matterId": matter["matterId"],
            "matterCode": matter["matterCode"],
            "mdPath": md_path,
            "mode": str(binding_ro["mode"]),
            "status": binding_status,
            "allowedRepos": allowed_repos,
            "softBudgetUsd": soft_budget,
            "revisionId": rev_id,
            "revisionShort": rev_short,
            "content": contract_content,
            "parsed": {
                "title": str(parsed_contract.get("title") or ""),
                "goal": str(parsed_contract.get("goal") or ""),
                "doneWhen": list(parsed_contract.get("doneWhen") or ()),
                "guardrails": list(parsed_contract.get("guardrails") or ()),
                "suggestedVerifyCmd": suggested_cmd,
            },
            "updatedAt": str(binding_ro["updated_at"]),
        },
        "revision": (
            {
                "revisionId": rev_id,
                "revisionShort": rev_short,
                "sha256": rev_sha256,
                "observedAt": rev_observed_at,
            }
            if rev_id is not None
            else None
        ),
        "git": git_proj,
        "sessions": public_sessions,
        "usage": usage_proj,
        "verification": {
            "suggestedVerifyCmd": suggested_cmd,
            "commandRisk": suggested_risk,
            "observedRuns": combined_observed_runs[:48],
            "scriptEvidence": verified_script_runs[:32],
            "flaggedEvidence": flagged_script_runs[:32],
        },
        "alerts": alerts,
        "candidates": candidate_sessions,
        "providerCoverage": provider_cov,
    }


def decide_side_effect(
    code_or_id: str,
    *,
    attribution_id: Optional[str] = None,
    obs_id: Optional[str] = None,
    decision: Optional[str] = None,
    alert_id: Optional[str] = None,
    alert_action: Optional[str] = None,
    home_dir: Optional[pathlib.Path] = None,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Update attribution decision or alert ack state strictly inside goals.db (NEVER touches matter_ledger)."""
    matter = load_matter_readonly(code_or_id, home_dir=home_dir)

    has_attr_op = bool(attribution_id or obs_id or decision)
    has_alert_op = bool(alert_id or alert_action)
    if not has_attr_op and not has_alert_op:
        raise LensApiError(
            "missing_decision_target",
            "Provide either (attributionId/obsId + decision) or (alertId + alertAction).",
            status_code=400,
        )

    eff_decision: Optional[str] = None
    if has_attr_op:
        eff_decision = str(decision or "").strip().lower()
        if eff_decision not in ("confirmed", "dismissed", "auto"):
            raise LensApiError(
                "invalid_decision",
                "decision must be one of 'confirmed', 'dismissed', or 'auto'.",
                status_code=400,
            )
        if not (attribution_id or obs_id):
            raise LensApiError("missing_attribution_id", "attributionId or obsId is required.", status_code=400)

    eff_alert_action: Optional[str] = None
    if has_alert_op:
        eff_alert_action = str(alert_action or "").strip().lower()
        if eff_alert_action not in ("ack", "unack"):
            raise LensApiError(
                "invalid_alert_action",
                "alertAction must be 'ack' or 'unack'.",
                status_code=400,
            )
        if not alert_id:
            raise LensApiError("missing_alert_id", "alertId is required.", status_code=400)

    with closing(open_goals_db(agent_lens_home)) as conn:
        binding = _load_binding_row(conn, matter["ledgerId"], matter["matterId"])
        if binding is None:
            raise LensApiError("goal_not_bound", f"Matter '{matter['matterCode']}' has no Goal binding.", status_code=404)
        binding_id = str(binding["binding_id"])
        now_iso = utc_now_iso()

        updated_attr: Optional[Dict[str, Any]] = None
        if has_attr_op and eff_decision is not None:
            if attribution_id:
                row = conn.execute(
                    "SELECT * FROM attributions WHERE attr_id = ? AND binding_id = ?",
                    (str(attribution_id).strip(), binding_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM attributions WHERE obs_id = ? AND binding_id = ?",
                    (str(obs_id).strip(), binding_id),
                ).fetchone()
            if row is None:
                raise LensApiError("attribution_not_found", "Matching attribution record not found.", status_code=404)
            new_level = (
                "confirmed"
                if eff_decision == "confirmed"
                else str(row["auto_level"] or "candidate")
            )
            conn.execute(
                "UPDATE attributions SET decision = ?, level = ?, updated_at = ? WHERE attr_id = ?",
                (eff_decision, new_level, now_iso, str(row["attr_id"])),
            )
            updated_attr = {
                "attributionId": str(row["attr_id"]),
                "obsId": str(row["obs_id"]),
                "decision": eff_decision,
                "level": new_level,
            }

        updated_alert: Optional[Dict[str, Any]] = None
        if has_alert_op and eff_alert_action is not None:
            arow = conn.execute(
                "SELECT * FROM alert_states WHERE alert_id = ? AND binding_id = ?",
                (str(alert_id).strip(), binding_id),
            ).fetchone()
            if arow is None:
                raise LensApiError("alert_not_found", "Matching alert not found.", status_code=404)
            new_ack = now_iso if eff_alert_action == "ack" else None
            conn.execute(
                "UPDATE alert_states SET ack_at = ? WHERE alert_id = ?",
                (new_ack, str(arow["alert_id"])),
            )
            updated_alert = {
                "alertId": str(arow["alert_id"]),
                "acknowledged": new_ack is not None,
                "ackAt": new_ack,
            }

        conn.commit()

    return {
        "ok": True,
        "matterCode": matter["matterCode"],
        "attribution": updated_attr,
        "alert": updated_alert,
    }


def read_open_goal_alerts(
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Strictly read-only query of open, unacknowledged goal alerts for `attention.py`.

    Creates ZERO files or directories when `goals.db` does not exist.
    """
    try:
        ro = open_goals_db_ro(agent_lens_home)
    except sqlite3.Error as exc:
        return {"ok": False, "available": False, "error": f"goals_db_error:{type(exc).__name__}", "items": []}
    if ro is None:
        return {"ok": True, "available": False, "error": "", "items": []}
    try:
        with closing(ro):
            rows = ro.execute(
                """
                SELECT a.alert_id, a.binding_id, a.rule, a.window_key, a.severity,
                       a.title, a.detail, a.triggered_at, b.matter_code, b.matter_id
                FROM alert_states a
                JOIN goal_bindings b ON b.binding_id = a.binding_id
                WHERE a.resolved_at IS NULL AND a.ack_at IS NULL
                ORDER BY a.triggered_at DESC
                """
            ).fetchall()
    except sqlite3.Error as exc:
        return {"ok": False, "available": False, "error": f"goals_query_error:{type(exc).__name__}", "items": []}

    return {
        "ok": True,
        "available": True,
        "error": "",
        "items": [
            {
                "alertId": str(r["alert_id"]),
                "bindingId": str(r["binding_id"]),
                "matterCode": str(r["matter_code"]),
                "matterId": str(r["matter_id"]),
                "rule": str(r["rule"]),
                "windowKey": str(r["window_key"]),
                "severity": str(r["severity"] or "high"),
                "title": str(r["title"] or ""),
                "detail": str(r["detail"] or ""),
                "triggeredAt": str(r["triggered_at"] or ""),
            }
            for r in rows
        ],
    }
