#!/usr/bin/env python3
"""Hermetic tests for Dual-Engine Antigravity Desktop Native execution backend."""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.bounty.desktop_runner import (  # noqa: E402
    ConversationServiceClient,
    ConversationServiceError,
    build_desktop_bounty_prompt,
    is_desktop_native_available,
    run_desktop_native_turn,
    validate_ls_address,
)
from lens_data.bounty.engine import (  # noqa: E402
    _discover_antigravity_session_info,
    create_and_run_bounty,
    doctor_preflight,
    inspect_bounty,
    merge_bounty,
    open_bounty_in_antigravity,
    purge_bounty,
    resolve_execution_backend,
    verify_bounty,
)
from lens_data.bounty.ledger import BountyLedger  # noqa: E402
from lens_data.bounty.models import (  # noqa: E402
    BountyParseError,
    BountySpec,
    compute_repo_hash,
    parse_bounty_markdown,
    render_bounty_markdown,
)
from lens_data.bounty.runner import CommandResult  # noqa: E402
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore, classify_session_row  # noqa: E402


def _init_git_repo(repo: pathlib.Path, *, gate_cmd: str) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@agent-lens.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Agent Lens Test"], cwd=str(repo), check=True)
    (repo / ".harness").mkdir(parents=True, exist_ok=True)
    (repo / ".harness" / "manifest.json").write_text(
        json.dumps(
            {
                "protected_paths": [".harness/manifest.json"],
                "spike_smoke_cmd": gate_cmd,
                "fast_gate_cmd": gate_cmd,
                "merge_gate_cmd": gate_cmd,
            }
        ),
        encoding="utf-8",
    )
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)


@contextlib.contextmanager
def _patched_env(updates: Dict[str, Optional[str]]) -> Iterator[None]:
    saved: Dict[str, Optional[str]] = {}
    for k, v in updates.items():
        saved[k] = os.environ.get(k)
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, prev in saved.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


class _MockConversationServer:
    """Hermetic local Connect HTTP+JSON ConversationService on 127.0.0.1:0."""

    def __init__(
        self,
        *,
        csrf_token: str = "secret-csrf-token-xyz",
        list_response: Optional[Dict[str, Any]] = None,
        on_create: Optional[Callable[[Dict[str, Any], str], None]] = None,
        poll_states: Optional[List[Tuple[str, str]]] = None,
        on_poll: Optional[Callable[[int, str], None]] = None,
        echo_token_on_403: bool = False,
    ) -> None:
        self.csrf_token = csrf_token
        self.list_response = {} if list_response is None else dict(list_response)
        self.on_create = on_create
        self.poll_states = list(poll_states or [("RUN_STATE_RUNNING", "2026-12-04T10:00:01Z"), ("RUN_STATE_IDLE", "2026-12-04T10:00:02Z")])
        self.on_poll = on_poll
        self.echo_token_on_403 = echo_token_on_403

        self.lock = threading.Lock()
        self.requests: List[Dict[str, Any]] = []
        self.create_count = 0
        self.poll_counts: Dict[str, int] = {}
        self.updates: List[Dict[str, Any]] = []
        self.deletes: List[Dict[str, Any]] = []
        self.conversations: Dict[str, Dict[str, Any]] = {}
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.address: str = ""

    def start(self) -> str:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                _unused = (format, args)
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    body = {}

                hdr_csrf = self.headers.get("x-antigravity-csrf-token", "")
                hdr_connect = self.headers.get("Connect-Protocol-Version", "")
                hdr_ctype = self.headers.get("Content-Type", "")
                method = self.path.rsplit("/", 1)[-1]

                with parent.lock:
                    parent.requests.append(
                        {
                            "path": self.path,
                            "method": method,
                            "headers": {
                                "content-type": hdr_ctype,
                                "connect-protocol-version": hdr_connect,
                                "x-antigravity-csrf-token": hdr_csrf,
                            },
                            "body": body,
                        }
                    )

                if hdr_connect != "1":
                    self._send_json(400, {"code": "invalid_argument", "message": "Missing Connect-Protocol-Version: 1"})
                    return
                if hdr_csrf != parent.csrf_token:
                    msg = (
                        f"Invalid CSRF token: {hdr_csrf}"
                        if parent.echo_token_on_403
                        else "Invalid CSRF token"
                    )
                    self._send_json(403, {"code": "permission_denied", "message": msg})
                    return

                if method == "ListConversations":
                    self._send_json(200, parent.list_response)
                    return

                if method == "CreateConversation":
                    with parent.lock:
                        parent.create_count += 1
                        conv_id = f"conv-desktop-{parent.create_count}"
                        conv = {
                            "id": conv_id,
                            "metadata": {
                                "projectId": body.get("projectId", ""),
                                "tags": body.get("tags", []),
                            },
                            "annotations": {
                                "title": body.get("title", ""),
                                "archived": False,
                            },
                            "state": {
                                "runState": "RUN_STATE_IDLE",
                                "summary": body.get("title", ""),
                                "updateTime": "2026-12-04T10:00:00Z",
                            },
                        }
                        parent.conversations[conv_id] = conv
                    if parent.on_create is not None:
                        parent.on_create(body, conv_id)
                    self._send_json(200, {"conversation": conv})
                    return

                if method == "GetConversation":
                    cid = str(body.get("conversationId") or "")
                    with parent.lock:
                        idx = parent.poll_counts.get(cid, 0)
                        parent.poll_counts[cid] = idx + 1
                        states = parent.poll_states
                        st_name, utime = states[min(idx, len(states) - 1)]
                        conv = dict(parent.conversations.get(cid) or {"id": cid})
                        conv["state"] = {
                            "runState": st_name,
                            "summary": conv.get("annotations", {}).get("title", ""),
                            "updateTime": utime,
                        }
                        parent.conversations[cid] = conv
                    if parent.on_poll is not None:
                        parent.on_poll(idx, cid)
                    self._send_json(200, conv)
                    return

                if method == "UpdateConversation":
                    cid = str(body.get("conversationId") or "")
                    ann = body.get("annotations") or {}
                    with parent.lock:
                        parent.updates.append(dict(body))
                        conv = dict(parent.conversations.get(cid) or {"id": cid})
                        cur_ann = dict(conv.get("annotations") or {})
                        cur_ann.update(ann)
                        conv["annotations"] = cur_ann
                        parent.conversations[cid] = conv
                    self._send_json(200, conv)
                    return

                if method == "DeleteConversation":
                    with parent.lock:
                        parent.deletes.append(dict(body))
                    self._send_json(200, {})
                    return

                self._send_json(404, {"code": "unimplemented", "message": f"Unknown method {method}"})

            def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        host, port = self._server.server_address
        self.address = f"{host}:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.address

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None


class TestDesktopNativeRunner(unittest.TestCase):
    def test_loopback_validation_headers_csrf_redaction_and_empty_protobuf_list(self) -> None:
        for valid in ("127.0.0.1:4321", "localhost:8080", "[::1]:9000"):
            self.assertEqual(validate_ls_address(valid), valid)

        for invalid in (
            "",
            "http://127.0.0.1:4321",
            "127.0.0.1:4321/path",
            "203.0.113.5:4321",
            "evil.example.com:4321",
            "127.0.0.1:0",
            "127.0.0.1:70000",
            "user@127.0.0.1:4321",
        ):
            with self.assertRaises(ConversationServiceError):
                validate_ls_address(invalid)
            self.assertIsNone(
                ConversationServiceClient.from_env(
                    {"ANTIGRAVITY_LS_ADDRESS": invalid, "ANTIGRAVITY_CSRF_TOKEN": "tok"}
                )
            )

        srv = _MockConversationServer(
            csrf_token="super-secret-csrf-999",
            list_response={},  # Protobuf3 omits empty repeated fields -> `{}` is valid
            echo_token_on_403=True,
        )
        addr = srv.start()
        try:
            env_ok = {
                "ANTIGRAVITY_LS_ADDRESS": addr,
                "ANTIGRAVITY_CSRF_TOKEN": "super-secret-csrf-999",
                "ANTIGRAVITY_PROJECT_ID": "proj-alpha",
            }
            avail, detail, proj = is_desktop_native_available(env=env_ok)
            self.assertTrue(avail, detail)
            self.assertEqual(proj, "proj-alpha")

            # Verify Connect headers sent on ListConversations
            self.assertEqual(len(srv.requests), 1)
            hdrs = srv.requests[0]["headers"]
            self.assertEqual(hdrs["content-type"], "application/json")
            self.assertEqual(hdrs["connect-protocol-version"], "1")
            self.assertEqual(hdrs["x-antigravity-csrf-token"], "super-secret-csrf-999")

            # Bad CSRF token -> error never echoes the token
            bad_token = "wrong-token-must-not-leak"
            bad_client = ConversationServiceClient(addr, bad_token)
            with self.assertRaises(ConversationServiceError) as err_ctx:
                bad_client.list_conversations()
            self.assertEqual(err_ctx.exception.status_code, 403)
            self.assertNotIn(bad_token, err_ctx.exception.message)
            self.assertNotIn(bad_token, repr(bad_client))
        finally:
            srv.stop()

    def test_idle_running_idle_race_guard_settle_continue_and_live_transcript_streaming(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            wt = root / "worktree"
            wt.mkdir()
            gemini = root / ".gemini"
            logs_dir = wt / ".gate_artifacts" / "logs"
            stdout_log = logs_dir / "strike-0.runner.stdout.log"
            stderr_log = logs_dir / "strike-0.runner.stderr.log"

            # Sequence:
            # poll 0, 1: initial IDLE (async dispatch lag before turn starts) -> must NOT prematurely finish
            # poll 2: RUNNING -> transition to RUNNING_TURN, write transcript lines + child transcript
            # poll 3: IDLE -> triggers settle re-poll (poll 4)
            # poll 4: RUNNING (Stop hook emitted decision: continue!) -> stay in RUNNING_TURN
            # poll 5: IDLE -> triggers settle re-poll (poll 6)
            # poll 6: IDLE -> settled completion!
            poll_states = [
                ("RUN_STATE_IDLE", "2026-12-04T10:00:00Z"),
                ("RUN_STATE_IDLE", "2026-12-04T10:00:00Z"),
                ("RUN_STATE_RUNNING", "2026-12-04T10:00:01Z"),
                ("RUN_STATE_IDLE", "2026-12-04T10:00:02Z"),
                ("RUN_STATE_RUNNING", "2026-12-04T10:00:03Z"),
                ("RUN_STATE_IDLE", "2026-12-04T10:00:04Z"),
                ("RUN_STATE_IDLE", "2026-12-04T10:00:04Z"),
            ]

            def _on_poll(idx: int, cid: str) -> None:
                if idx == 2:
                    tp = gemini / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
                    tp.parent.mkdir(parents=True, exist_ok=True)
                    tp.write_text(
                        json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file"}], "content": "Updating app.py in worktree"}) + "\n",
                        encoding="utf-8",
                    )
                    # Add child worker transcript linked via conversation_summaries.db
                    child_id = f"{cid}-worker-1"
                    child_tp = gemini / "antigravity" / "brain" / child_id / ".system_generated" / "logs" / "transcript.jsonl"
                    child_tp.parent.mkdir(parents=True, exist_ok=True)
                    child_tp.write_text(
                        json.dumps({"type": "PLANNER_RESPONSE", "content": "Worker verified unit checks"}) + "\n",
                        encoding="utf-8",
                    )
                    db_p = gemini / "antigravity" / "conversation_summaries.db"
                    con = sqlite3.connect(str(db_p))
                    try:
                        con.execute(
                            "CREATE TABLE conversation_summaries ("
                            "conversation_id TEXT, workspace_uris TEXT, last_modified_time TEXT, "
                            "parent_conversation_id TEXT, agent_name TEXT)"
                        )
                        con.execute(
                            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
                            (cid, json.dumps([str(root)]), "2026-12-04T10:00:01Z", "", ""),
                        )
                        con.execute(
                            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
                            (child_id, json.dumps([str(root)]), "2026-12-04T10:00:02Z", cid, "verifier"),
                        )
                        con.commit()
                    finally:
                        con.close()

            srv = _MockConversationServer(poll_states=poll_states, on_poll=_on_poll)
            addr = srv.start()
            try:
                client = ConversationServiceClient(addr, srv.csrf_token, project_id="proj-1")
                spec = BountySpec(
                    id="dlv-race-1",
                    mode="deliver",
                    max_strikes=2,
                    objective="Test race guard and live transcript streaming",
                    hard_invariants=("Keep worktree isolated",),
                )
                created_sessions: List[Tuple[str, str]] = []
                heartbeats: List[Dict[str, Any]] = []

                res = run_desktop_native_turn(
                    client=client,
                    spec=spec,
                    worktree_path=wt,
                    repo_root=root,
                    effective_protected=(".harness/",),
                    verify_cmd="./.harness/merge_gate.sh",
                    stdout_path=stdout_log,
                    stderr_path=stderr_log,
                    idle_timeout_sec=10.0,
                    max_timeout_sec=20.0,
                    on_session_created=lambda cid, title: created_sessions.append((cid, title)),
                    on_heartbeat=lambda hb: heartbeats.append(hb),
                    gemini_dir=gemini,
                    poll_interval_sec=0.02,
                    startup_grace_sec=3.0,
                    settle_delay_sec=0.03,
                )

                self.assertEqual(res.command_result.exit_code, 0, res.command_result.stderr)
                self.assertEqual(res.conversation_id, "conv-desktop-1")
                self.assertEqual(created_sessions[0][0], "conv-desktop-1")
                self.assertGreaterEqual(srv.poll_counts["conv-desktop-1"], 7)

                # Verify CreateConversation defaulted model to 'pro' and passed projectId & tags
                create_req = [r for r in srv.requests if r["method"] == "CreateConversation"][0]
                self.assertEqual(create_req["body"]["model"], "pro")
                self.assertEqual(create_req["body"]["projectId"], "proj-1")
                self.assertIn("bounty:dlv-race-1", create_req["body"]["tags"])

                # Verify live transcript.jsonl milestones streamed into strike-0.runner.stdout.log
                log_text = stdout_log.read_text(encoding="utf-8")
                self.assertIn("Tools: edit_file", log_text)
                self.assertIn("Updating app.py in worktree", log_text)
                self.assertIn("Worker verified unit checks", log_text)
                self.assertIn("Turn completed (RUN_STATE_IDLE)", log_text)

                # Verify _discover_antigravity_session_info resolves directly by session_id
                info = _discover_antigravity_session_info(wt, session_id="conv-desktop-1", gemini_dir=gemini)
                self.assertEqual(info["session_id"], "conv-desktop-1")
                self.assertEqual(len(info["transcript_paths"]), 2)
            finally:
                srv.stop()

    def test_desktop_turn_never_started_after_startup_grace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            wt = root / "wt"
            wt.mkdir()
            srv = _MockConversationServer(poll_states=[("RUN_STATE_IDLE", "2026-12-04T10:00:00Z")])
            addr = srv.start()
            try:
                client = ConversationServiceClient(addr, srv.csrf_token)
                spec = BountySpec(
                    id="dlv-stuck-idle",
                    mode="deliver",
                    max_strikes=1,
                    objective="Stays idle forever",
                    hard_invariants=(),
                )
                res = run_desktop_native_turn(
                    client=client,
                    spec=spec,
                    worktree_path=wt,
                    repo_root=root,
                    effective_protected=(),
                    verify_cmd="true",
                    stdout_path=wt / "out.log",
                    stderr_path=wt / "err.log",
                    idle_timeout_sec=5.0,
                    max_timeout_sec=5.0,
                    poll_interval_sec=0.02,
                    startup_grace_sec=0.12,
                    settle_delay_sec=0.02,
                )
                self.assertEqual(res.command_result.exit_code, 1)
                self.assertEqual(res.stop_reason, "desktop_turn_never_started")
                self.assertIn("stayed IDLE without starting turn", res.command_result.stderr)
            finally:
                srv.stop()

    def test_single_turn_warm_gate_blocked_gate_fix_prompt_and_verify_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            gemini = root / ".gemini"
            gate_cmd = f"{sys.executable} -c \"import pathlib, sys; sys.exit(0 if 'VALUE = 42' in pathlib.Path('app.py').read_text() else 1)\""
            _init_git_repo(repo, gate_cmd=gate_cmd)
            repo_hash = compute_repo_hash(repo)
            wt_expected = home / "worktrees" / repo_hash / "dlv-warm-1"

            def _on_create(_body: Dict[str, Any], _cid: str) -> None:
                # Simulate Desktop agent writing a buggy edit into the isolated worktree
                (wt_expected / "app.py").write_text("VALUE = 7\n", encoding="utf-8")

            srv = _MockConversationServer(on_create=_on_create)
            addr = srv.start()
            try:
                with _patched_env(
                    {
                        "ANTIGRAVITY_LS_ADDRESS": addr,
                        "ANTIGRAVITY_CSRF_TOKEN": srv.csrf_token,
                        "ANTIGRAVITY_PROJECT_ID": "proj-warm",
                        "AGENT_LENS_RUNNER_CMD": None,
                        "AGENT_LENS_EXECUTION_BACKEND": None,
                    }
                ):
                    res = create_and_run_bounty(
                        repo,
                        bounty_id="dlv-warm-1",
                        mode="deliver",
                        objective="Set VALUE = 42 in app.py",
                        max_strikes=2,
                        execution_backend="desktop_native",
                        run_sync=True,
                        agent_lens_home=home,
                        desktop_poll_interval_sec=0.02,
                        desktop_settle_delay_sec=0.02,
                        gemini_dir=gemini,
                    )

                    # Must stop warmly after 1 turn without creating a 2nd cold conversation!
                    self.assertFalse(res["ok"])
                    self.assertEqual(srv.create_count, 1)
                    self.assertEqual(res["bounty"]["status"], "GATE_BLOCKED")
                    self.assertEqual(res["bounty"]["strikes"], 1)
                    self.assertEqual(res["bounty"]["executionBackend"], "desktop_native")

                    # Verify inspect & handoff fields for Desktop Native
                    insp = inspect_bounty(repo, "dlv-warm-1", agent_lens_home=home)
                    self.assertEqual(insp["executionBackend"], "desktop_native")
                    handoff = insp["handoff"]
                    self.assertEqual(handoff["executionBackend"], "desktop_native")
                    self.assertEqual(handoff["sessionId"], "conv-desktop-1")
                    self.assertIsNone(handoff["cliResumeCommand"])
                    self.assertEqual(handoff["desktopConversationUrl"], "conversation://conv-desktop-1")
                    self.assertIn("[dlv-warm-1]", handoff["desktopConversationTitle"])
                    self.assertIsNotNone(handoff["gateFixPrompt"])
                    self.assertIn(str(wt_expected), handoff["gateFixPrompt"])
                    self.assertIn("Verify Gate", handoff["gateFixPrompt"])

                    # Verify open_bounty_in_antigravity returns executionBackend & gateFixPrompt
                    opened = open_bounty_in_antigravity(
                        repo,
                        "dlv-warm-1",
                        agent_lens_home=home,
                        opener_fn=lambda _p, _app: None,
                    )
                    self.assertEqual(opened["executionBackend"], "desktop_native")
                    self.assertIn(str(wt_expected), opened["gateFixPrompt"])
                    self.assertEqual(opened["cliResumeCommand"], "")

                    # Simulate user pasting gateFixPrompt into existing Desktop chat -> agent fixes app.py
                    (wt_expected / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
                    verified = verify_bounty(repo, "dlv-warm-1", agent_lens_home=home)
                    self.assertTrue(verified["ok"], verified)
                    self.assertEqual(verified["bounty"]["status"], "READY_TO_MERGE")

                    merged = merge_bounty(repo, "dlv-warm-1", agent_lens_home=home)
                    self.assertTrue(merged["ok"], merged)
                    self.assertEqual(merged["bounty"]["status"], "MERGED")
                    self.assertIn("VALUE = 42", (repo / "app.py").read_text(encoding="utf-8"))
            finally:
                srv.stop()

    def test_purge_bounty_cancels_active_desktop_turn_and_archives_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_git_repo(repo, gate_cmd="true")
            repo_hash = compute_repo_hash(repo)
            ledger = BountyLedger(home)

            # Server keeps conversation RUNNING forever until purged
            srv = _MockConversationServer(poll_states=[("RUN_STATE_RUNNING", "2026-12-04T10:00:01Z")])
            addr = srv.start()
            try:
                with _patched_env(
                    {
                        "ANTIGRAVITY_LS_ADDRESS": addr,
                        "ANTIGRAVITY_CSRF_TOKEN": srv.csrf_token,
                        "AGENT_LENS_RUNNER_CMD": None,
                        "AGENT_LENS_EXECUTION_BACKEND": None,
                    }
                ):
                    started = create_and_run_bounty(
                        repo,
                        bounty_id="dlv-purge-desk-1",
                        mode="deliver",
                        objective="Long running desktop turn to cancel",
                        execution_backend="desktop_native",
                        run_sync=False,
                        agent_lens_home=home,
                        desktop_poll_interval_sec=0.05,
                        desktop_settle_delay_sec=0.02,
                    )
                    self.assertTrue(started["ok"])
                    self.assertEqual(started["bounty"]["executionBackend"], "desktop_native")

                    # Wait until session_id is persisted on the RUNNING row
                    deadline = time.monotonic() + 5.0
                    row = None
                    while time.monotonic() < deadline:
                        row = ledger.get_bounty(repo_hash, "dlv-purge-desk-1")
                        if row and row.get("session_id"):
                            break
                        time.sleep(0.02)
                    self.assertIsNotNone(row)
                    assert row is not None
                    self.assertEqual(row["session_id"], "conv-desktop-1")

                    t0 = time.monotonic()
                    purged = purge_bounty(repo, "dlv-purge-desk-1", agent_lens_home=home)
                    elapsed = time.monotonic() - t0
                    self.assertTrue(purged["ok"])
                    self.assertEqual(purged["bounty"]["status"], "PURGED")
                    self.assertLess(elapsed, 2.0, f"purge_bounty took too long: {elapsed:.2f}s")

                    # Verify UpdateConversation archived=True was called and DeleteConversation was NEVER called
                    self.assertEqual(len(srv.deletes), 0)
                    self.assertTrue(
                        any(
                            u.get("conversationId") == "conv-desktop-1"
                            and u.get("annotations", {}).get("archived") is True
                            for u in srv.updates
                        ),
                        f"Expected archived=True UpdateConversation call, got {srv.updates}",
                    )
            finally:
                srv.stop()

    def test_worktree_boundary_violation_flags_block_without_mutating_main_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_git_repo(repo, gate_cmd="true")

            leaked_file = repo / "leaked_in_main.txt"

            def _on_create(_body: Dict[str, Any], _cid: str) -> None:
                # Agent mistakenly edits main checkout instead of isolated worktree
                leaked_file.write_text("oops wrong checkout\n", encoding="utf-8")

            srv = _MockConversationServer(on_create=_on_create)
            addr = srv.start()
            try:
                with _patched_env(
                    {
                        "ANTIGRAVITY_LS_ADDRESS": addr,
                        "ANTIGRAVITY_CSRF_TOKEN": srv.csrf_token,
                        "AGENT_LENS_RUNNER_CMD": None,
                        "AGENT_LENS_EXECUTION_BACKEND": None,
                    }
                ):
                    res = create_and_run_bounty(
                        repo,
                        bounty_id="dlv-boundary-1",
                        mode="deliver",
                        objective="Edit inside worktree only",
                        execution_backend="desktop_native",
                        run_sync=True,
                        agent_lens_home=home,
                        desktop_poll_interval_sec=0.02,
                        desktop_settle_delay_sec=0.02,
                    )
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["bounty"]["status"], "GATE_BLOCKED")
                    # Main repo file must NOT be mutated or deleted by Agent Lens
                    self.assertTrue(leaked_file.is_file())
                    self.assertEqual(leaked_file.read_text(encoding="utf-8"), "oops wrong checkout\n")

                    insp = inspect_bounty(repo, "dlv-boundary-1", agent_lens_home=home)
                    self.assertEqual(insp["stopReason"], "worktree_boundary_violation")
                    self.assertEqual(insp["lastGateReport"]["stage"], "worktree_boundary_violation")
                    self.assertIn("worktree_boundary_violation", insp["handoff"]["gateFixPrompt"])
            finally:
                srv.stop()

    def test_auto_resolution_hermetic_runner_isolation_fail_fast_503_and_yaml_roundtrip(self) -> None:
        # 1. YAML frontmatter round-trip for execution_backend
        spec_auto = BountySpec(id="b-auto", mode="deliver", max_strikes=2, objective="Auto mode", hard_invariants=())
        self.assertNotIn("execution_backend:", render_bounty_markdown(spec_auto))
        self.assertEqual(parse_bounty_markdown(render_bounty_markdown(spec_auto)).execution_backend, "auto")

        spec_desk = BountySpec(
            id="b-desk",
            mode="deliver",
            max_strikes=1,
            objective="Desktop mode",
            hard_invariants=(),
            execution_backend="desktop_native",
        )
        rendered_desk = render_bounty_markdown(spec_desk)
        self.assertIn("execution_backend: desktop_native", rendered_desk)
        self.assertEqual(parse_bounty_markdown(rendered_desk).execution_backend, "desktop_native")

        with self.assertRaises(BountyParseError):
            parse_bounty_markdown("---\nid: bad-be\nmode: deliver\nexecution_backend: invalid_engine\n---\n## Objective\nX\n")

        # 2. Resolution isolation guard when Desktop IS available
        srv = _MockConversationServer()
        addr = srv.start()
        try:
            default_runner = str(REPO_ROOT / "scripts" / "bounty_runner.sh")
            env_with_desktop = {
                "ANTIGRAVITY_LS_ADDRESS": addr,
                "ANTIGRAVITY_CSRF_TOKEN": srv.csrf_token,
                "ANTIGRAVITY_PROJECT_ID": "proj-iso",
                "AGENT_LENS_RUNNER_CMD": default_runner,
            }
            # Default runner + desktop available -> auto resolves desktop_native
            self.assertEqual(resolve_execution_backend("auto", env=env_with_desktop), "desktop_native")
            # Explicit runner_cmd_arg -> always headless_cli
            self.assertEqual(
                resolve_execution_backend("auto", runner_cmd_arg="python3 fake.py", env=env_with_desktop),
                "headless_cli",
            )
            # Explicit proc_runner_arg -> always headless_cli
            self.assertEqual(
                resolve_execution_backend("auto", proc_runner_arg=object(), env=env_with_desktop),
                "headless_cli",
            )
            # Custom AGENT_LENS_RUNNER_CMD -> always headless_cli
            env_custom_runner = dict(env_with_desktop, AGENT_LENS_RUNNER_CMD="/tmp/custom_runner.sh")
            self.assertEqual(resolve_execution_backend("auto", env=env_custom_runner), "headless_cli")

            # doctor_preflight reflects live Desktop Native availability
            with tempfile.TemporaryDirectory() as td:
                root = pathlib.Path(td)
                repo = root / "repo"
                home = root / "home"
                _init_git_repo(repo, gate_cmd="true")
                with _patched_env(
                    {
                        "ANTIGRAVITY_LS_ADDRESS": addr,
                        "ANTIGRAVITY_CSRF_TOKEN": srv.csrf_token,
                        "ANTIGRAVITY_PROJECT_ID": "proj-iso",
                        "AGENT_LENS_RUNNER_CMD": default_runner,
                        "AGENT_LENS_EXECUTION_BACKEND": None,
                    }
                ):
                    pf = doctor_preflight(repo, agent_lens_home=home)
                    self.assertTrue(pf["desktopNativeAvailable"])
                    self.assertEqual(pf["desktopProjectId"], "proj-iso")
                    self.assertEqual(pf["defaultBackend"], "desktop_native")
                    chk_map = {c["id"]: c for c in pf["checks"]}
                    self.assertEqual(chk_map["desktop_native"]["status"], "ok")
        finally:
            srv.stop()

        # 3. Fail-fast HTTP 503 via POST /api/bounties when desktop_native is unavailable (zero state created)
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_git_repo(repo, gate_cmd="true")
            store = SessionStore(
                home_dir=root,
                code_root=root,
                global_agents_dir=root / ".agents",
                gemini_dir=root / ".gemini",
            )
            with _patched_env({"ANTIGRAVITY_LS_ADDRESS": None, "ANTIGRAVITY_CSRF_TOKEN": None}):
                st, _hdrs, raw = dispatch_request(
                    "POST",
                    "/api/bounties",
                    store=store,
                    origin="http://127.0.0.1:4318",
                    host="127.0.0.1:4318",
                    body=json.dumps(
                        {
                            "id": "dlv-no-desk-503",
                            "mode": "deliver",
                            "executionBackend": "desktop_native",
                            "objective": "Should fail fast with 503",
                        }
                    ).encode("utf-8"),
                    repo_path=repo,
                    agent_lens_home=home,
                )
            self.assertEqual(st, 503, raw.decode("utf-8"))
            err_body = json.loads(raw.decode("utf-8"))
            self.assertEqual(err_body["error"], "desktop_native_unavailable")
            self.assertFalse((repo / ".bounties" / "dlv-no-desk-503.bounty.md").exists())
            ledger = BountyLedger(home)
            self.assertIsNone(ledger.get_bounty(compute_repo_hash(repo), "dlv-no-desk-503"))

    def test_session_store_matches_desktop_native_title_and_tag_to_linked_card_id(self) -> None:
        # Direct unit checks on classify_session_row
        self.assertEqual(
            classify_session_row({"title": "[dlv-desk-101] Fix auth token", "workspace_uris": ["file:///repo"]}),
            ("bounty_exec", "dlv-desk-101"),
        )
        self.assertEqual(
            classify_session_row(
                {"title": "Renamed chat", "tags": ["agent-lens", "bounty:exp-desk-202"], "workspace_uris": ["file:///repo"]}
            ),
            ("bounty_exec", "exp-desk-202"),
        )
        # Human bracket tags like [WIP] / [RFC] must remain human
        self.assertEqual(
            classify_session_row({"title": "[WIP] Refactor UI layout", "workspace_uris": ["file:///repo"]}),
            ("human", ""),
        )

        # End-to-end SessionStore DB lookup with projectId pointing to main repo (not worktree)
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            ws_dir = code / "demo-repo"
            for d in (ws_dir, gemini / "antigravity" / "brain", agents / "skills"):
                d.mkdir(parents=True, exist_ok=True)
            (ws_dir / "AGENTS.md").write_text("# Demo\n", encoding="utf-8")

            db_path = gemini / "antigravity" / "conversation_summaries.db"
            con = sqlite3.connect(str(db_path))
            try:
                con.execute(
                    "CREATE TABLE conversation_summaries ("
                    "conversation_id TEXT, title TEXT, preview TEXT, step_count INTEGER, "
                    "last_modified_time TEXT, workspace_uris TEXT, status TEXT, tags TEXT, raw_summary BLOB)"
                )
                con.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "conv-desk-title",
                        "[dlv-title-1] Desktop title match",
                        "Work in worktree",
                        5,
                        "2026-12-04T10:05:00Z",
                        json.dumps([ws_dir.as_uri()]),
                        "CASCADE_RUN_STATUS_IDLE",
                        "[]",
                        b"",
                    ),
                )
                con.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "conv-desk-tag",
                        "Custom renamed title",
                        "Work in worktree",
                        7,
                        "2026-12-04T10:06:00Z",
                        json.dumps([ws_dir.as_uri()]),
                        "CASCADE_RUN_STATUS_IDLE",
                        json.dumps(["agent-lens", "bounty:dlv-tag-2"]),
                        b"",
                    ),
                )
                con.commit()
            finally:
                con.close()

            store = SessionStore(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)
            snap = store.get_snapshot(include_system=True)
            by_id = {s["id"]: s for s in snap["sessions"]}
            self.assertEqual(by_id["conv-desk-title"]["sessionKind"], "bounty_exec")
            self.assertEqual(by_id["conv-desk-title"]["linkedCardId"], "dlv-title-1")
            self.assertEqual(by_id["conv-desk-tag"]["sessionKind"], "bounty_exec")
            self.assertEqual(by_id["conv-desk-tag"]["linkedCardId"], "dlv-tag-2")


if __name__ == "__main__":
    unittest.main()
