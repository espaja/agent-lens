"""Sanctioned Antigravity Desktop Native execution backend via ConversationService Connect HTTP+JSON."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .models import BountySpec
from .runner import CommandResult, open_safe_log_fd, read_log_file_tail

_LOGGER = logging.getLogger(__name__)
DEFAULT_DESKTOP_MODEL = "pro"
_DESKTOP_APP_SUBDIRS = ("antigravity", "antigravity-ide", "antigravity-cli")
_LOOPBACK_ADDR_RE = re.compile(r"^(127\.0\.0\.1|localhost|\[::1\]):(\d{1,5})$", re.IGNORECASE)


class ConversationServiceError(Exception):
    def __init__(self, code: str, message: str, *, status_code: Optional[int] = None, transient: bool = False) -> None:
        super().__init__(message)
        self.code, self.message, self.status_code, self.transient = code, message, status_code, bool(transient)


@dataclass(frozen=True)
class DesktopTurnResult:
    command_result: CommandResult
    conversation_id: Optional[str]
    conversation_title: str
    stop_reason: str = ""
    turn_started: bool = False


def validate_ls_address(raw_addr: str) -> str:
    if not isinstance(raw_addr, str) or not (cleaned := raw_addr.strip()):
        raise ConversationServiceError("invalid_ls_address", "ANTIGRAVITY_LS_ADDRESS must be a non-empty string.")
    if any(ch in cleaned for ch in ("://", "/", "?", "#", "@")):
        raise ConversationServiceError("invalid_ls_address", "ANTIGRAVITY_LS_ADDRESS must be loopback host:port without scheme or path.")
    m = _LOOPBACK_ADDR_RE.match(cleaned)
    if not m:
        raise ConversationServiceError("invalid_ls_address", "ANTIGRAVITY_LS_ADDRESS must target loopback (127.0.0.1, localhost, or [::1]).")
    port = int(m.group(2))
    if port < 1 or port > 65535:
        raise ConversationServiceError("invalid_ls_address", f"ANTIGRAVITY_LS_ADDRESS port out of range: {port}.")
    return f"{m.group(1)}:{port}"


def resolve_desktop_model(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    return str((os.environ if env is None else env).get("AGENT_LENS_DESKTOP_MODEL", DEFAULT_DESKTOP_MODEL) or "").strip() or None


def _scrub_token(text: str, token: str) -> str:
    return text.replace(token, "[REDACTED]") if (text and token) else text


class ConversationServiceClient:
    def __init__(self, ls_address: str, csrf_token: str, *, project_id: Optional[str] = None) -> None:
        self.ls_address = validate_ls_address(ls_address)
        if not (token_clean := str(csrf_token or "").strip()):
            raise ConversationServiceError("missing_csrf_token", "ANTIGRAVITY_CSRF_TOKEN is required.")
        self._csrf_token = token_clean
        self.project_id: Optional[str] = str(project_id or "").strip() or None
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def __repr__(self) -> str:
        return f"ConversationServiceClient(ls_address={self.ls_address!r}, project_id={self.project_id!r})"

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> Optional["ConversationServiceClient"]:
        src = os.environ if env is None else env
        addr, token = str(src.get("ANTIGRAVITY_LS_ADDRESS") or "").strip(), str(src.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
        if not addr or not token:
            return None
        try:
            return cls(addr, token, project_id=str(src.get("ANTIGRAVITY_PROJECT_ID") or "").strip() or None)
        except ConversationServiceError as exc:
            _LOGGER.debug("Rejected ConversationService env config: %s", exc.message)
            return None

    def _post_rpc(self, method: str, payload: Mapping[str, Any], *, timeout_sec: float = 5.0) -> Dict[str, Any]:
        req = urllib.request.Request(
            f"http://{self.ls_address}/product.v1.ConversationService/{method}",
            data=json.dumps(dict(payload), ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1", "x-antigravity-csrf-token": self._csrf_token},
        )
        try:
            with self._opener.open(req, timeout=max(0.1, float(timeout_sec))) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 0) or 0)
            try:
                err_body = exc.read().decode("utf-8", errors="replace").strip()
            except OSError as read_exc:
                err_body = str(read_exc)
            err_code, detail = (f"http_{status}" if status else "http_error"), err_body
            if err_body:
                try:
                    parsed = json.loads(err_body)
                    if isinstance(parsed, dict):
                        if parsed.get("code"):
                            err_code = str(parsed["code"])
                        detail = str(parsed.get("message") or parsed.get("error") or err_body)
                except (json.JSONDecodeError, ValueError):
                    detail = err_body
            raise ConversationServiceError(
                err_code, _scrub_token((detail or f"ConversationService/{method} returned HTTP {status}")[:300], self._csrf_token),
                status_code=status, transient=status in (408, 429, 500, 502, 503, 504),
            ) from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            raise ConversationServiceError("connection_error", _scrub_token(f"ConversationService/{method} transport error: {exc}"[:300], self._csrf_token), transient=True) from exc

        text = raw_bytes.decode("utf-8", errors="replace").strip()
        if not text:
            return {}
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ConversationServiceError("invalid_json", f"ConversationService/{method} returned invalid JSON.", transient=True) from exc
        if not isinstance(data, dict):
            raise ConversationServiceError("invalid_response", f"ConversationService/{method} returned non-object JSON payload.")
        return data

    def list_conversations(self, *, page_size: int = 1, include_archived: bool = False, project_id: Optional[str] = None, tags: Optional[Sequence[str]] = None, timeout_sec: float = 1.5) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"pageSize": max(1, int(page_size)), "includeArchived": bool(include_archived)}
        if project_id:
            payload["projectId"] = str(project_id)
        if tags:
            payload["tags"] = [str(t) for t in tags if str(t).strip()]
        return self._post_rpc("ListConversations", payload, timeout_sec=timeout_sec)

    def create_conversation(self, *, prompt_text: str, title: str, project_id: Optional[str] = None, tags: Optional[Sequence[str]] = None, model: Optional[str] = None, timeout_sec: float = 15.0) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        if (eff_proj := str(project_id).strip() if project_id is not None else (self.project_id or "")):
            payload["projectId"] = eff_proj
        if (clean_title := str(title or "").strip()[:100]):
            payload["title"] = clean_title
        if tags and (clean_tags := [str(t).strip() for t in tags if str(t).strip()]):
            payload["tags"] = clean_tags
        if model and str(model).strip():
            payload["model"] = str(model).strip()
        if prompt_text:
            payload["prompt"] = [{"text": str(prompt_text)}]
        resp = self._post_rpc("CreateConversation", payload, timeout_sec=timeout_sec)
        conv = resp.get("conversation") if isinstance(resp.get("conversation"), dict) else resp
        if not isinstance(conv, dict) or not str(conv.get("id") or "").strip():
            raise ConversationServiceError("invalid_response", "CreateConversation response did not include a non-empty conversation id.")
        return dict(conv)

    def get_conversation(self, conversation_id: str, *, timeout_sec: float = 5.0) -> Dict[str, Any]:
        if not (cid := str(conversation_id or "").strip()):
            raise ConversationServiceError("invalid_conversation_id", "conversation_id must be non-empty.")
        resp = self._post_rpc("GetConversation", {"conversationId": cid}, timeout_sec=timeout_sec)
        conv = resp.get("conversation") if isinstance(resp.get("conversation"), dict) else resp
        return dict(conv) if isinstance(conv, dict) else {}

    def update_conversation(self, conversation_id: str, annotations: Mapping[str, Any], *, timeout_sec: float = 3.0) -> Dict[str, Any]:
        if not (cid := str(conversation_id or "").strip()):
            raise ConversationServiceError("invalid_conversation_id", "conversation_id must be non-empty.")
        resp = self._post_rpc("UpdateConversation", {"conversationId": cid, "annotations": dict(annotations)}, timeout_sec=timeout_sec)
        conv = resp.get("conversation") if isinstance(resp.get("conversation"), dict) else resp
        return dict(conv) if isinstance(conv, dict) else {}


def is_desktop_native_available(env: Optional[Mapping[str, str]] = None, *, timeout_sec: float = 1.5) -> Tuple[bool, str, Optional[str]]:
    src = os.environ if env is None else env
    addr, token = str(src.get("ANTIGRAVITY_LS_ADDRESS") or "").strip(), str(src.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    proj = str(src.get("ANTIGRAVITY_PROJECT_ID") or "").strip() or None
    if not addr or not token:
        return False, "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not set in environment.", proj
    try:
        client = ConversationServiceClient(addr, token, project_id=proj)
        client.list_conversations(page_size=1, include_archived=False, timeout_sec=timeout_sec)
    except ConversationServiceError as exc:
        msg = exc.message if exc.code in ("invalid_ls_address", "missing_csrf_token") else f"Desktop ConversationService unreachable: {exc.message}"
        return False, msg, proj
    return True, f"Antigravity Desktop ConversationService reachable at {client.ls_address}.", proj


def build_desktop_bounty_prompt(*, spec: BountySpec, worktree_path: pathlib.Path, repo_root: pathlib.Path, effective_protected: Sequence[str], verify_cmd: str, resume_context: Optional[str] = None) -> str:
    wt, repo = str(worktree_path), str(repo_root)
    lines = [
        f"BOUNTY_ID={spec.id}", f"Mode: {spec.mode}", f"Title: {spec.title}", "",
        "## Isolated Worktree Boundary (MANDATORY)",
        f"- Work STRICTLY inside the isolated git worktree: `{wt}`",
        f"- Pass absolute paths under `{wt}/...` to ALL file read, edit, and write tools.",
        f'- Prefix EVERY terminal command with `cd "{wt}" && ...`.',
        f"- NEVER modify, create, or delete files inside the main repository checkout `{repo}`.",
        "- Do NOT commit or merge to main; Backread runs the outer zero-trust gate and commits automatically.",
        "", "## Objective", spec.objective.strip(), "",
    ]
    if (clean_resume := str(resume_context or "").strip()):
        lines.extend(["## Resuming From Previous Blocked Attempt", "This bounty is resuming in-place inside its existing worktree. Inspect existing edits first (`git status` / `git diff`), preserve valid progress, and fix the remaining failure below:", "", clean_resume, ""])
    lines.append("## Hard Invariants")
    lines.extend([f"- {inv.strip()}" for inv in spec.hard_invariants] or ["- Preserve all existing tests and contracts."])
    lines.extend(["", "## Protected Paths (Read-Only — Do NOT Modify)"])
    lines.extend([f"- `{pp}`" for pp in effective_protected] or ["- (none)"])
    lines.extend(["", "## Completion & Verification", f'1. Run `cd "{wt}" && {verify_cmd}` and confirm it exits `0`.', "2. Summarize your changes concisely and stop so Backread can run the outer gate."])
    return "\n".join(lines).strip() + "\n"


def _resolve_gemini_dir(gemini_dir: Optional[pathlib.Path] = None) -> pathlib.Path:
    if gemini_dir is not None:
        return gemini_dir.expanduser()
    env_dir = os.environ.get("AGENT_LENS_GEMINI_DIR", "").strip()
    return pathlib.Path(env_dir).expanduser() if env_dir else (pathlib.Path.home() / ".gemini")


def _append_log(path: pathlib.Path, text: str) -> None:
    if not text:
        return
    fd = open_safe_log_fd(path, truncate=False, append=True)
    with os.fdopen(fd, "ab", buffering=0) as fh:
        fh.write(text.encode("utf-8", errors="replace"))


class _DesktopTranscriptStreamer:
    def __init__(self, conversation_id: str, *, gemini_dir: Optional[pathlib.Path] = None) -> None:
        self.conversation_id = str(conversation_id).strip()
        self.gemini_dir = _resolve_gemini_dir(gemini_dir)
        self._offsets: Dict[str, int] = {}
        self.has_meaningful_step = False

    def _discover_transcript_files(self) -> List[Tuple[str, pathlib.Path]]:
        found: List[Tuple[str, pathlib.Path]] = []
        seen: set[str] = set()
        def _add(lbl: str, p: pathlib.Path) -> None:
            if str(p) not in seen and p.is_file():
                seen.add(str(p))
                found.append((lbl, p))
        for sub in _DESKTOP_APP_SUBDIRS:
            _add("desktop", self.gemini_dir / sub / "brain" / self.conversation_id / ".system_generated" / "logs" / "transcript.jsonl")
            db_path = self.gemini_dir / sub / "conversation_summaries.db"
            if not db_path.is_file():
                continue
            con: Optional[sqlite3.Connection] = None
            try:
                con = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
                cols = {str(r[1]) for r in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
                if "conversation_id" not in cols or "parent_conversation_id" not in cols:
                    continue
                has_agent = "agent_name" in cols
                sql = f"SELECT conversation_id{', agent_name' if has_agent else ''} FROM conversation_summaries WHERE parent_conversation_id = ?"
                for row in con.execute(sql, (self.conversation_id,)).fetchall():
                    if not (cid := str(row[0] or "").strip()):
                        continue
                    agent_name = str(row[1] or "").strip() if has_agent and len(row) > 1 else ""
                    _add(f"desktop:{agent_name or cid[:8]}", self.gemini_dir / sub / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl")
            except sqlite3.Error as exc:
                _LOGGER.debug("Transcript child discovery skipped for %s: %s", db_path, exc)
            finally:
                if con is not None:
                    con.close()
        return found

    def poll_and_stream(self, stdout_path: pathlib.Path, *, flush_partial: bool = False) -> Tuple[int, bool]:
        total_new, saw_step = 0, False
        out_lines: List[str] = []
        for label, tp in self._discover_transcript_files():
            key, prev = str(tp), self._offsets.get(str(tp), 0)
            try:
                if int(tp.stat().st_size) <= prev:
                    continue
                with tp.open("rb") as fh:
                    fh.seek(prev)
                    chunk = fh.read()
            except OSError:
                continue
            if not chunk:
                continue
            if not flush_partial:
                if (last_nl := chunk.rfind(b"\n")) == -1:
                    continue
                chunk = chunk[: last_nl + 1]
            self._offsets[key] = prev + len(chunk)
            total_new += len(chunk)
            for raw_ln in chunk.decode("utf-8", errors="replace").splitlines():
                if not (s := raw_ln.strip()).startswith("{"):
                    continue
                try:
                    obj = json.loads(s)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(obj, dict):
                    continue
                tcs = obj.get("tool_calls") or []
                if isinstance(tcs, list) and (names := [str(tc.get("name") or "") for tc in tcs if isinstance(tc, dict) and tc.get("name")]):
                    saw_step = self.has_meaningful_step = True
                    out_lines.append(f"[{label}] Tools: {', '.join(names[:6])}")
                if str(obj.get("type") or "").upper() in ("PLANNER_RESPONSE", "ASSISTANT", "MODEL_RESPONSE") or str(obj.get("role") or "").lower() == "assistant":
                    content = str(obj.get("content") or obj.get("response") or obj.get("text") or "").strip()
                    if content:
                        saw_step = self.has_meaningful_step = True
                        if (first_ln := next((x.strip() for x in content.splitlines() if x.strip()), "")):
                            out_lines.append(f"[{label}] {first_ln[:240]}")
        if out_lines:
            _append_log(stdout_path, "\n".join(out_lines) + "\n")
        return total_new, saw_step


def run_desktop_native_turn(
    *, client: ConversationServiceClient, spec: BountySpec, worktree_path: pathlib.Path,
    repo_root: pathlib.Path, effective_protected: Sequence[str], verify_cmd: str,
    stdout_path: pathlib.Path, stderr_path: pathlib.Path, idle_timeout_sec: float, max_timeout_sec: float,
    cancel_event: Optional[threading.Event] = None, is_cancelled_fn: Optional[Callable[[], bool]] = None,
    on_session_created: Optional[Callable[[str, str], None]] = None,
    on_heartbeat: Optional[Callable[[Dict[str, Any]], None]] = None,
    worktree_fs_probe_fn: Optional[Callable[[], Any]] = None, gemini_dir: Optional[pathlib.Path] = None,
    model: Optional[str] = None, poll_interval_sec: float = 1.0, startup_grace_sec: Optional[float] = None,
    settle_delay_sec: float = 0.3, heartbeat_interval_sec: float = 2.5, max_transient_errors: int = 5,
    resume_context: Optional[str] = None,
) -> DesktopTurnResult:
    argv_label, cwd_str, conv_title = ("desktop_native", client.ls_address), str(worktree_path), f"[{spec.id}] {spec.title}"[:100]
    start_mono = time.monotonic()

    def _is_cancelled() -> bool:
        return bool((cancel_event is not None and cancel_event.is_set()) or (is_cancelled_fn is not None and is_cancelled_fn()))

    def _wait_or_cancel(delay: float) -> bool:
        clamped = max(0.0, float(delay))
        if clamped <= 0.0:
            return _is_cancelled()
        if cancel_event is not None:
            return cancel_event.wait(clamped) or _is_cancelled()
        time.sleep(clamped)
        return _is_cancelled()

    turn_started = False

    def _finish(rc: int, *, conv_id: Optional[str], stop_reason: str = "", timed_out: bool = False, timeout_kind: str = "") -> DesktopTurnResult:
        out_txt, out_b = read_log_file_tail(stdout_path)
        err_txt, err_b = read_log_file_tail(stderr_path)
        return DesktopTurnResult(
            CommandResult(argv_label, cwd_str, rc, out_txt, err_txt, timed_out, False, max(0, int((time.monotonic() - start_mono) * 1000)), timeout_kind, out_b, err_b),
            conv_id, conv_title, stop_reason, turn_started=turn_started,
        )

    os.close(open_safe_log_fd(stdout_path, truncate=True))
    os.close(open_safe_log_fd(stderr_path, truncate=True))
    if _is_cancelled():
        _append_log(stderr_path, "Cancelled before execution.\n")
        return _finish(-15, conv_id=None, stop_reason="runner_aborted")

    eff_max = max(0.05, float(max_timeout_sec))
    eff_idle = max(0.05, min(float(idle_timeout_sec), eff_max))
    eff_poll, eff_settle, eff_hb = max(0.01, float(poll_interval_sec)), max(0.01, float(settle_delay_sec)), max(0.2, float(heartbeat_interval_sec))
    eff_grace = min(15.0, eff_idle, eff_max) if startup_grace_sec is None else max(0.02, min(float(startup_grace_sec), eff_idle, eff_max))

    try:
        conv = client.create_conversation(
            prompt_text=build_desktop_bounty_prompt(spec=spec, worktree_path=worktree_path, repo_root=repo_root, effective_protected=effective_protected, verify_cmd=verify_cmd, resume_context=resume_context),
            title=conv_title, project_id=client.project_id,
            tags=["agent-lens", "bounty", f"bounty:{spec.id}", f"mode:{spec.mode}"],
            model=model if model is not None else resolve_desktop_model(),
            timeout_sec=min(15.0, max(2.0, eff_max)),
        )
    except ConversationServiceError as exc:
        _append_log(stderr_path, f"[desktop_native] CreateConversation failed: {exc.message}\n")
        return _finish(1, conv_id=None, stop_reason="desktop_launch_failed")

    conv_id = str(conv["id"]).strip()
    if on_session_created is not None:
        on_session_created(conv_id, conv_title)
    _append_log(stdout_path, f"[desktop_native] Created Antigravity Desktop conversation: {conv_id}\n[desktop_native] Title: {conv_title}\n[desktop_native] Worktree: {worktree_path}\n")

    streamer = _DesktopTranscriptStreamer(conv_id, gemini_dir=gemini_dir)
    last_fs_sig = worktree_fs_probe_fn() if worktree_fs_probe_fn is not None else None
    last_ut = str((conv.get("state") if isinstance(conv.get("state"), dict) else {}).get("updateTime") or "").strip()
    last_act_mono, last_act_src, last_hb_mono = start_mono, "spawn", 0.0
    consec_errs, saw_fast, phase_state = 0, False, "AWAITING_TURN_START"

    def _fsize(p: pathlib.Path) -> int:
        try:
            return int(p.stat().st_size)
        except OSError:
            return 0

    def _emit_hb(now_val: float, *, force: bool = False) -> None:
        nonlocal last_hb_mono
        if on_heartbeat is None or (not force and (now_val - last_hb_mono) < eff_hb):
            return
        last_hb_mono = now_val
        on_heartbeat({"source": last_act_src, "elapsed_sec": max(0.0, now_val - start_mono), "idle_sec": max(0.0, now_val - last_act_mono), "stdout_bytes": _fsize(stdout_path), "stderr_bytes": _fsize(stderr_path)})

    def _check_signals(now_val: float, update_time: str) -> bool:
        nonlocal last_act_mono, last_act_src, last_fs_sig, last_ut, saw_fast, turn_started
        act = False
        nb, step = streamer.poll_and_stream(stdout_path, flush_partial=False)
        if nb > 0:
            last_act_mono, last_act_src, act = now_val, "transcript", True
        if step or streamer.has_meaningful_step:
            saw_fast = True
            turn_started = True
        if worktree_fs_probe_fn is not None and (fs := worktree_fs_probe_fn()) != last_fs_sig:
            last_fs_sig, last_act_mono, last_act_src, act, saw_fast, turn_started = fs, now_val, "worktree_fs", True, True, True
        if update_time and update_time != last_ut:
            last_ut, last_act_mono, last_act_src, act = update_time, now_val, "desktop_state", True
        return act

    def _confirm_settle(fallback_state: str) -> Optional[DesktopTurnResult]:
        nonlocal phase_state, last_act_mono, last_act_src, turn_started
        if _wait_or_cancel(eff_settle):
            _append_log(stderr_path, "[desktop_native] Cancelled during settle.\n")
            return _finish(-15, conv_id=conv_id, stop_reason="runner_aborted")
        streamer.poll_and_stream(stdout_path, flush_partial=True)
        try:
            sc = client.get_conversation(conv_id, timeout_sec=3.0)
            so = sc.get("state") if isinstance(sc.get("state"), dict) else {}
            st = str(so.get("runState") or "").strip()
            if (sut := str(so.get("updateTime") or "").strip()):
                _check_signals(time.monotonic(), sut)
        except ConversationServiceError:
            st = fallback_state
        if st == "RUN_STATE_RUNNING":
            phase_state, last_act_mono, last_act_src, turn_started = "RUNNING_TURN", time.monotonic(), "desktop_state", True
            _emit_hb(last_act_mono, force=True)
            return None
        if st == "RUN_STATE_CANCELLING":
            _append_log(stderr_path, "Desktop conversation cancelled\n")
            return _finish(-15, conv_id=conv_id, stop_reason="runner_aborted")
        streamer.poll_and_stream(stdout_path, flush_partial=True)
        _append_log(stdout_path, "[desktop_native] Turn completed (RUN_STATE_IDLE).\n")
        return _finish(0, conv_id=conv_id)

    _emit_hb(start_mono, force=True)
    while True:
        if _is_cancelled():
            _append_log(stderr_path, "[desktop_native] Cancelled while waiting for Desktop turn.\n")
            return _finish(-15, conv_id=conv_id, stop_reason="runner_aborted")
        try:
            conv_data = client.get_conversation(conv_id, timeout_sec=min(5.0, max(1.0, eff_poll * 4.0)))
            consec_errs = 0
        except ConversationServiceError as exc:
            consec_errs += 1
            if not exc.transient or consec_errs >= max(1, int(max_transient_errors)):
                _append_log(stderr_path, f"[desktop_native] Lost connection to ConversationService: {exc.message}\n")
                return _finish(1, conv_id=conv_id, stop_reason="desktop_connection_lost")
            if (now_err := time.monotonic()) - start_mono >= eff_max:
                _append_log(stderr_path, "Desktop conversation timed out after hitting max ceiling.\n")
                return _finish(-15, conv_id=conv_id, stop_reason="runner_timeout", timed_out=True, timeout_kind="ceiling")
            if _wait_or_cancel(min(eff_poll, max(0.01, eff_max - (now_err - start_mono)))):
                _append_log(stderr_path, "[desktop_native] Cancelled while polling Desktop turn.\n")
                return _finish(-15, conv_id=conv_id, stop_reason="runner_aborted")
            continue

        now = time.monotonic()
        so = conv_data.get("state") if isinstance(conv_data.get("state"), dict) else {}
        run_state, update_time = str(so.get("runState") or "").strip(), str(so.get("updateTime") or "").strip()
        _emit_hb(now, force=_check_signals(now, update_time) and (now - last_hb_mono) >= 0.5)

        if run_state == "RUN_STATE_CANCELLING":
            _append_log(stderr_path, "Desktop conversation cancelled\n")
            return _finish(-15, conv_id=conv_id, stop_reason="runner_aborted")
        if phase_state == "AWAITING_TURN_START":
            if run_state == "RUN_STATE_RUNNING":
                phase_state, last_act_mono, last_act_src, turn_started = "RUNNING_TURN", now, "desktop_state", True
            elif run_state in ("RUN_STATE_IDLE", ""):
                if saw_fast:
                    if (res := _confirm_settle(run_state)) is not None:
                        return res
                elif (now - start_mono) >= eff_grace:
                    _append_log(stderr_path, "Desktop conversation stayed IDLE without starting turn\n")
                    return _finish(1, conv_id=conv_id, stop_reason="desktop_turn_never_started")
        elif run_state == "RUN_STATE_IDLE":
            if (res := _confirm_settle("RUN_STATE_IDLE")) is not None:
                return res

        now_post = time.monotonic()
        elapsed, idle_elapsed = now_post - start_mono, now_post - last_act_mono
        if elapsed >= eff_max:
            _append_log(stderr_path, f"Desktop conversation timed out after {eff_max:.0f}s ceiling.\n")
            return _finish(-15, conv_id=conv_id, stop_reason="runner_timeout", timed_out=True, timeout_kind="ceiling")
        if idle_elapsed >= eff_idle:
            if _check_signals(now_post, ""):
                continue
            _append_log(stderr_path, f"Desktop conversation idle timeout after {eff_idle:.0f}s with no transcript, file, or state activity.\n")
            return _finish(-15, conv_id=conv_id, stop_reason="runner_idle_timeout", timed_out=True, timeout_kind="idle")
        sleep_sec = min(eff_poll, max(0.01, eff_max - elapsed), max(0.01, eff_idle - idle_elapsed))
        if phase_state == "AWAITING_TURN_START":
            sleep_sec = min(sleep_sec, max(0.01, eff_grace - elapsed))
        if _wait_or_cancel(sleep_sec):
            _append_log(stderr_path, "[desktop_native] Cancelled while polling Desktop turn.\n")
            return _finish(-15, conv_id=conv_id, stop_reason="runner_aborted")
