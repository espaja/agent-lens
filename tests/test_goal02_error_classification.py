#!/usr/bin/env python3
"""Unit tests for Goal 01 per-run status preservation and Goal 02 4-category diagnostics, trace, and attribution."""

from __future__ import annotations

import json
import pathlib
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Dict, List

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.bounty.ledger import BountyLedger  # noqa: E402
from lens_data.bounty.models import compute_repo_hash  # noqa: E402
from lens_data.session_store import (  # noqa: E402
    SessionStore,
    _annotate_worktree_diff_attribution,
    _build_bounty_outcome,
    _build_human_outcome,
    _classify_command_diagnostic,
    clear_transcript_signal_cache,
)
from lens_data.settings import clear_settings_cache  # noqa: E402

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _write_jsonl(path: pathlib.Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _create_summaries_db(db_path: pathlib.Path, rows: List[Dict[str, Any]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id text PRIMARY KEY,
            title text NOT NULL DEFAULT "",
            preview text NOT NULL DEFAULT "",
            step_count integer NOT NULL DEFAULT 0,
            last_modified_time datetime NOT NULL,
            workspace_uris text NOT NULL,
            status text NOT NULL DEFAULT "",
            source text NOT NULL DEFAULT "",
            project_id text NOT NULL DEFAULT "",
            agent_name text NOT NULL DEFAULT "",
            parent_conversation_id text NOT NULL DEFAULT "",
            nesting_depth integer NOT NULL DEFAULT 0,
            killed numeric NOT NULL DEFAULT false,
            app_data_dir text NOT NULL DEFAULT "",
            raw_summary blob
        )
        """
    )
    for r in rows:
        con.execute(
            """
            INSERT INTO conversation_summaries (
                conversation_id, title, preview, step_count, last_modified_time,
                workspace_uris, status, source, project_id, agent_name,
                parent_conversation_id, nesting_depth, killed, app_data_dir, raw_summary
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                r["conversation_id"],
                r.get("title", ""),
                r.get("preview", ""),
                r.get("step_count", 0),
                r["last_modified_time"],
                r.get("workspace_uris", "[]"),
                r.get("status", "CASCADE_RUN_STATUS_IDLE"),
                r.get("source", ""),
                r.get("project_id", ""),
                r.get("agent_name", ""),
                r.get("parent_conversation_id", ""),
                r.get("nesting_depth", 0),
                r.get("killed", 0),
                r.get("app_data_dir", "antigravity"),
                r.get("raw_summary", b""),
            ),
        )
    con.commit()
    con.close()


def _init_git_repo(repo: pathlib.Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "config", "user.name", "Example"], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "config", "user.email", "example@localhost"], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    return out.stdout.strip()


class TestGoal01PerRunOutcomePreservation(unittest.TestCase):
    def test_per_run_outcomes_preserved_under_merged_parent_bounty(self) -> None:
        brow_merged = {
            "id": "dlv-merge-01",
            "status": "MERGED",
            "strikes": 3,
            "max_strikes": 5,
            "stop_reason": "",
        }

        # Strike 0 timed out -> must remain timed_out, NOT overwritten by MERGED
        out_timeout = _build_bounty_outcome(
            brow_merged,
            [{"strike": 0, "stage": "runner_idle_timeout", "timeout_kind": "idle", "passed": 0, "created_at": "2026-12-06T01:00:00Z"}],
        )
        self.assertEqual(out_timeout["kind"], "timed_out")
        self.assertEqual(out_timeout["label"], "Timed out")
        self.assertEqual(out_timeout["stage"], "runner_idle_timeout")
        self.assertEqual(out_timeout["strike"], 0)
        self.assertEqual(out_timeout["parentStatus"], "MERGED")
        self.assertEqual(out_timeout["parentLabel"], "Merged")

        # Strike 1 failed unit_tests -> must remain blocked/Failed: unit_tests with parentStatus=MERGED
        out_failed = _build_bounty_outcome(
            brow_merged,
            [{"strike": 1, "stage": "unit_tests", "timeout_kind": "", "passed": 0, "created_at": "2026-12-06T01:05:00Z"}],
        )
        self.assertEqual(out_failed["kind"], "blocked")
        self.assertEqual(out_failed["label"], "Failed: unit_tests")
        self.assertEqual(out_failed["stage"], "unit_tests")
        self.assertEqual(out_failed["strike"], 1)
        self.assertEqual(out_failed["parentStatus"], "MERGED")
        self.assertEqual(out_failed["parentLabel"], "Merged")

        # Strike 2 passed -> must report kind=passed, label=Passed with parentStatus=MERGED
        out_passed = _build_bounty_outcome(
            brow_merged,
            [{"strike": 2, "stage": "merge_gate", "timeout_kind": "", "passed": 1, "created_at": "2026-12-06T01:10:00Z"}],
        )
        self.assertEqual(out_passed["kind"], "passed")
        self.assertEqual(out_passed["label"], "Passed")
        self.assertEqual(out_passed["strike"], 2)
        self.assertEqual(out_passed["parentStatus"], "MERGED")
        self.assertEqual(out_passed["parentLabel"], "Merged")

        # Empty matched_runs falls back to parent MERGED
        out_fallback = _build_bounty_outcome(brow_merged, [])
        self.assertEqual(out_fallback["kind"], "merged")
        self.assertEqual(out_fallback["label"], "Merged")
        self.assertEqual(out_fallback["parentStatus"], "MERGED")

    def test_running_parent_preserves_completed_prior_strike_but_shows_running_for_active(self) -> None:
        brow_running = {
            "id": "dlv-run-01",
            "status": "RUNNING",
            "strikes": 1,
            "max_strikes": 3,
            "stop_reason": "",
        }
        prior_gr = {"strike": 0, "stage": "unit_tests", "passed": 0, "created_at": "2026-12-06T01:00:00Z"}

        # Completed prior strike session (status="idle") keeps its failed outcome
        out_prior = _build_bounty_outcome(brow_running, [prior_gr], session_status="idle")
        self.assertEqual(out_prior["kind"], "blocked")
        self.assertEqual(out_prior["parentStatus"], "RUNNING")
        self.assertEqual(out_prior["parentLabel"], "Running")

        # Live running session (status="running") shows running
        out_live = _build_bounty_outcome(brow_running, [prior_gr], session_status="running")
        self.assertEqual(out_live["kind"], "running")
        self.assertEqual(out_live["label"], "Running")


class TestGoal02ErrorClassificationAndTrace(unittest.TestCase):
    def setUp(self) -> None:
        clear_settings_cache()
        clear_transcript_signal_cache()

    def _make_env(self, root: pathlib.Path) -> Dict[str, pathlib.Path]:
        home = root / "home"
        code = home / "code"
        gemini = home / ".gemini"
        agents = home / ".agents"
        ws = code / "person" / "demo-repo"
        for d in (ws, gemini / "config", gemini / "antigravity" / "brain", agents / "skills"):
            d.mkdir(parents=True, exist_ok=True)
        (ws / "AGENTS.md").write_text("# Demo Repo\n", encoding="utf-8")
        (gemini / "GEMINI.md").write_text("# Global Rules\n", encoding="utf-8")
        return {"home": home, "code": code, "gemini": gemini, "agents": agents, "ws": ws}

    def test_classifier_unit_rules(self) -> None:
        # Permission / rule blocks
        self.assertEqual(_classify_command_diagnostic("cat /etc/shadow", "Permission denied", 1), "permission")
        self.assertEqual(_classify_command_diagnostic("python3 script.py", "sandbox-exec: Operation not permitted", 1), "permission")
        self.assertEqual(_classify_command_diagnostic("edit_file", 'Blocked by hook: {"decision": "deny"}', None), "permission")
        self.assertEqual(_classify_command_diagnostic("rm /foo", "EACCES: read-only file system", 1), "permission")

        # Timeout
        self.assertEqual(_classify_command_diagnostic("pytest", "Command timed out after 300s", 124), "timeout")
        self.assertEqual(_classify_command_diagnostic("npm test", "runner_idle_timeout reached", 1), "timeout")
        self.assertEqual(_classify_command_diagnostic("long_job", "Terminated by SIGTERM", -15), "timeout")

        # Benign non-zero probes (exit 1, no traceback)
        for cmd in (
            "grep -rn 'needle' src/",
            "rg TODO web/src/",
            "git log | grep foo",
            "git diff --quiet",
            "git diff --cached --quiet",
            "git show-ref refs/heads/missing",
            "git rev-parse --verify non-existent",
            "test -f missing.txt",
            "[ -d nope ]",
            "which nonexistent_bin",
            "command -v nonexistent_bin",
            "lsof -i :9999",
            "pgrep nonexistent_proc",
            "diff -u a.txt b.txt",
            "false || true",
        ):
            self.assertEqual(_classify_command_diagnostic(cmd, "", 1), "benign", f"Expected benign for {cmd!r}")

        # Real error
        self.assertEqual(_classify_command_diagnostic("pytest tests/", "AssertionError: 1 != 2", 1), "error")
        self.assertEqual(_classify_command_diagnostic("npm run build", "TS2322: Type error", 2), "error")

    def test_benign_grep_and_recovered_test_never_flag_session_as_errored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = self._make_env(pathlib.Path(td))
            ws = env["ws"]
            sid_grep = "sess-benign-grep"
            sid_rec = "sess-recovered-gate"

            # Session 1: grep exit 1 + git diff --quiet exit 1 -> must NOT be errored
            _write_jsonl(
                env["gemini"] / "antigravity" / "brain" / sid_grep / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T10:00:00Z", "content": "<USER_REQUEST>Search for legacy token</USER_REQUEST>", "workspacePaths": [str(ws)]},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T10:00:02Z", "model": "gemini-3-pro", "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"grep -rn LEGACY_TOKEN src/"'}}]},
                    {"step_index": 2, "type": "GENERIC", "created_at": "2026-12-06T10:00:04Z", "content": "Command exited with code 1."},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T10:00:06Z", "model": "gemini-3-pro", "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"git diff --quiet"'}}]},
                    {"step_index": 4, "type": "GENERIC", "created_at": "2026-12-06T10:00:08Z", "content": "Command exited with code 1."},
                ],
            )

            # Session 2: pytest fails once, then ./.harness/merge_gate.sh passes (exit 0) -> recovered/benign
            _write_jsonl(
                env["gemini"] / "antigravity" / "brain" / sid_rec / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T10:10:00Z", "content": "<USER_REQUEST>Fix parser test</USER_REQUEST>", "workspacePaths": [str(ws)]},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T10:10:02Z", "model": "gemini-3-pro", "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"pytest tests/test_parser.py"'}}]},
                    {"step_index": 2, "type": "GENERIC", "status": "ERROR", "created_at": "2026-12-06T10:10:05Z", "content": "Command exited with code 1\nAssertionError: expected True"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T10:10:10Z", "model": "gemini-3-pro", "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"./.harness/merge_gate.sh"'}}]},
                    {"step_index": 4, "type": "GENERIC", "status": "DONE", "created_at": "2026-12-06T10:10:15Z", "content": "Command exited with code 0\nALL GATES PASSED"},
                ],
            )

            _create_summaries_db(
                env["gemini"] / "antigravity" / "conversation_summaries.db",
                [
                    {"conversation_id": sid_grep, "title": "Search legacy token", "step_count": 5, "last_modified_time": "2026-12-06T10:00:08Z", "workspace_uris": json.dumps([ws.as_uri()])},
                    {"conversation_id": sid_rec, "title": "Fix parser test", "step_count": 5, "last_modified_time": "2026-12-06T10:10:15Z", "workspace_uris": json.dumps([ws.as_uri()])},
                ],
            )

            store = SessionStore(home_dir=env["home"], code_root=env["code"], global_agents_dir=env["agents"], gemini_dir=env["gemini"])
            snap = store.get_snapshot()
            by_id = {s["id"]: s for s in snap["sessions"]}

            for sid in (sid_grep, sid_rec):
                s_sum = by_id[sid]
                self.assertEqual(s_sum["outcome"]["kind"], "idle")
                self.assertEqual(s_sum["outcome"]["label"], "Completed")
                self.assertEqual(s_sum["issueCategory"], "benign")
                self.assertEqual(s_sum["issueCounts"]["error"], 0)
                self.assertGreaterEqual(s_sum["issueCounts"]["benign"], 1)

                det = store.get_session_detail(sid)
                self.assertIsNotNone(det)
                assert det is not None
                self.assertEqual(det["outcome"]["kind"], "idle")
                self.assertEqual(det["outcome"]["label"], "Completed")
                self.assertEqual(det["issueCategory"], "benign")
                self.assertFalse(any(a["kind"] == "unresolved_error" for a in det["anomalies"]))
                self.assertEqual(det["cardiogram"]["spikes"], [])
                self.assertEqual(len(det["cardiogram"]["slices"]), 64)
                self.assertTrue(any(sl["category"] == "benign" for sl in det["cardiogram"]["slices"]))
                self.assertIsNone(_CJK_RE.search(json.dumps(det, ensure_ascii=False)))

    def test_true_error_timeout_and_permission_categories_and_real_command_across_system_user_input(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = self._make_env(pathlib.Path(td))
            ws = env["ws"]

            # 1. Async <SYSTEM_MESSAGE> inside USER_INPUT (no <USER_REQUEST>) must preserve pending_cmds & stderrExcerpt
            sid_err = "sess-async-real-cmd"
            _write_jsonl(
                env["gemini"] / "antigravity" / "brain" / sid_err / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T11:00:00Z", "content": "<USER_REQUEST>Run unit tests</USER_REQUEST>", "workspacePaths": [str(ws)]},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T11:00:02Z", "model": "gemini-3-pro", "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"python3 -m unittest tests/test_alpha.py"'}}]},
                    {
                        "step_index": 2,
                        "type": "USER_INPUT",
                        "created_at": "2026-12-06T11:00:06Z",
                        "content": "<SYSTEM_MESSAGE>\nCommand exited with code 1.\nTraceback (most recent call last):\nAssertionError: expected 42 got 0\n</SYSTEM_MESSAGE>",
                    },
                ],
            )

            # 2. Timeout failure
            sid_to = "sess-timeout-cat"
            _write_jsonl(
                env["gemini"] / "antigravity" / "brain" / sid_to / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T11:10:00Z", "content": "<USER_REQUEST>Run slow suite</USER_REQUEST>", "workspacePaths": [str(ws)]},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T11:10:01Z", "model": "gemini-3-pro", "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"npm run e2e"'}}]},
                    {"step_index": 2, "type": "GENERIC", "status": "ERROR", "created_at": "2026-12-06T11:15:01Z", "content": "Command exited with code 124\nCommand timed out after 300s"},
                ],
            )

            # 3. Permission / rule block
            sid_perm = "sess-perm-cat"
            _write_jsonl(
                env["gemini"] / "antigravity" / "brain" / sid_perm / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T11:20:00Z", "content": "<USER_REQUEST>Touch protected file</USER_REQUEST>", "workspacePaths": [str(ws)]},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T11:20:01Z", "model": "gemini-3-pro", "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"rm -f .harness/merge_gate.sh"'}}]},
                    {"step_index": 2, "type": "GENERIC", "status": "ERROR", "created_at": "2026-12-06T11:20:02Z", "content": 'Command exited with code 1\nBlocked by hook: {"decision": "deny", "reason": "protected path"}'},
                ],
            )

            # 4. Honest fallback when command details truly absent + tool_results extraction
            sid_missing = "sess-missing-cmd"
            _write_jsonl(
                env["gemini"] / "antigravity" / "brain" / sid_missing / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T11:30:00Z", "content": "<USER_REQUEST>Watch background job</USER_REQUEST>", "workspacePaths": [str(ws)]},
                    {"step_index": 1, "type": "SYSTEM_MESSAGE", "created_at": "2026-12-06T11:30:05Z", "content": "Command exited with code 1\nFatal: worker crashed"},
                    {
                        "step_index": 8,
                        "type": "GENERIC",
                        "status": "ERROR",
                        "created_at": "2026-12-06T11:30:20Z",
                        "tool_results": [{"CommandLine": "cargo test --all"}],
                        "output": {"stderr": "error[E0425]: cannot find value `foo`"},
                        "content": "Command exited with code 101",
                    },
                ],
            )

            _create_summaries_db(
                env["gemini"] / "antigravity" / "conversation_summaries.db",
                [
                    {"conversation_id": sid_err, "title": "Run unit tests", "step_count": 3, "last_modified_time": "2026-12-06T11:00:06Z", "workspace_uris": json.dumps([ws.as_uri()])},
                    {"conversation_id": sid_to, "title": "Run slow suite", "step_count": 3, "last_modified_time": "2026-12-06T11:15:01Z", "workspace_uris": json.dumps([ws.as_uri()])},
                    {"conversation_id": sid_perm, "title": "Touch protected file", "step_count": 3, "last_modified_time": "2026-12-06T11:20:02Z", "workspace_uris": json.dumps([ws.as_uri()])},
                    {"conversation_id": sid_missing, "title": "Watch background job", "step_count": 9, "last_modified_time": "2026-12-06T11:30:20Z", "workspace_uris": json.dumps([ws.as_uri()])},
                ],
            )

            store = SessionStore(home_dir=env["home"], code_root=env["code"], global_agents_dir=env["agents"], gemini_dir=env["gemini"])

            # Verify async real command preserved
            det_err = store.get_session_detail(sid_err)
            assert det_err is not None
            self.assertEqual(det_err["issueCategory"], "error")
            self.assertEqual(det_err["outcome"]["kind"], "error")
            self.assertEqual(len(det_err["turns"]), 1)  # SYSTEM_MESSAGE did NOT split into fake turn 2
            err_spikes = det_err["cardiogram"]["spikes"]
            self.assertEqual(len(err_spikes), 1)
            self.assertEqual(err_spikes[0]["cmd"], "python3 -m unittest tests/test_alpha.py")
            self.assertTrue(err_spikes[0]["cmdRecorded"])
            self.assertEqual(err_spikes[0]["category"], "error")
            self.assertIn("AssertionError", err_spikes[0]["stderrExcerpt"])
            # [P1-V7] summary surfaces the real error/stderr line directly without repeating cmd=... | exit=1
            self.assertEqual(err_spikes[0]["summary"], "AssertionError: expected 42 got 0")
            self.assertNotIn("cmd=", err_spikes[0]["summary"])

            # Verify timeout category
            det_to = store.get_session_detail(sid_to)
            assert det_to is not None
            self.assertEqual(det_to["issueCategory"], "timeout")
            self.assertEqual(det_to["outcome"]["kind"], "timed_out")
            self.assertGreaterEqual(det_to["issueCounts"]["timeout"], 1)
            self.assertEqual(det_to["cardiogram"]["spikes"][0]["category"], "timeout")

            # Verify permission category
            det_perm = store.get_session_detail(sid_perm)
            assert det_perm is not None
            self.assertEqual(det_perm["issueCategory"], "permission")
            self.assertEqual(det_perm["outcome"]["kind"], "blocked")
            self.assertEqual(det_perm["issueCounts"]["permission"], 1)
            self.assertEqual(det_perm["cardiogram"]["spikes"][0]["category"], "permission")
            self.assertTrue(any(a.get("category") == "permission" for a in det_perm["anomalies"]))

            # Verify honest missing-cmd fallback & tool_results CommandLine extraction
            det_missing = store.get_session_detail(sid_missing)
            assert det_missing is not None
            spikes_by_cmd = {sp["cmd"]: sp for sp in det_missing["cardiogram"]["spikes"]}
            self.assertIn("background task", spikes_by_cmd)
            self.assertFalse(spikes_by_cmd["background task"]["cmdRecorded"])
            self.assertIn("Fatal: worker crashed", spikes_by_cmd["background task"]["stderrExcerpt"])
            self.assertIn("cargo test --all", spikes_by_cmd)
            self.assertTrue(spikes_by_cmd["cargo test --all"]["cmdRecorded"])
            self.assertIn("error[E0425]", spikes_by_cmd["cargo test --all"]["stderrExcerpt"])

    def test_worktree_vs_session_and_subagent_attribution(self) -> None:
        # Direct helper checks
        base_diff = {"bountyId": "dlv-attr-1", "filesChanged": 2, "totalAdditions": 40, "totalDeletions": 5, "truncated": False}
        self.assertEqual(_annotate_worktree_diff_attribution(base_diff, session_direct_edits=1, subagent_edits=0)["attributionKind"], "current_session")  # type: ignore[index]
        self.assertEqual(_annotate_worktree_diff_attribution(base_diff, session_direct_edits=0, subagent_edits=2)["attributionKind"], "subagents")  # type: ignore[index]
        self.assertEqual(_annotate_worktree_diff_attribution(base_diff, session_direct_edits=0, subagent_edits=0)["attributionKind"], "other_attempt_or_shell")  # type: ignore[index]
        empty_diff = {"bountyId": "dlv-attr-1", "filesChanged": 0, "totalAdditions": 0, "totalDeletions": 0, "truncated": False}
        self.assertEqual(_annotate_worktree_diff_attribution(empty_diff, session_direct_edits=0, subagent_edits=0)["attributionKind"], "none")  # type: ignore[index]

        # End-to-end subagent actor attribution on DeliverableWafer + worktreeDiffSummary
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            env = self._make_env(root)
            lens_home = root / "lens-home"
            repo = env["ws"]
            base_sha = _init_git_repo(repo)
            rhash = compute_repo_hash(repo)
            wt = lens_home / "worktrees" / rhash / "dlv-sub-01"
            subprocess.run(["git", "worktree", "add", "-b", "bounty/dlv-sub-01", str(wt), base_sha], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            (wt / "app.py").write_text("VALUE = 2\nEXTRA = 3\n", encoding="utf-8")

            ledger = BountyLedger(lens_home)
            ledger.create_bounty(
                repo_hash=rhash,
                repo_path=str(repo),
                bounty_id="dlv-sub-01",
                bounty_file=str(repo / ".bounties" / "dlv-sub-01.bounty.md"),
                title="Subagent attribution",
                mode="deliver",
                status="READY_TO_MERGE",
                strikes=0,
                max_strikes=3,
                worktree_path=str(wt),
                base_commit=base_sha,
                objective="Test subagent edit attribution",
                hard_invariants=(),
            )
            ledger.update_bounty(rhash, "dlv-sub-01", session_id="sess-root-sub")

            # Root session made no direct edits; child worker-1 edited app.py
            _write_jsonl(
                env["gemini"] / "antigravity" / "brain" / "sess-root-sub" / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T12:00:00Z", "content": "<USER_REQUEST>Delegate edit</USER_REQUEST>", "workspacePaths": [str(wt)]},
                ],
            )
            _write_jsonl(
                env["gemini"] / "antigravity" / "brain" / "sess-child-w1" / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-06T12:00:05Z",
                        "model": "gemini-3-pro",
                        "tool_calls": [
                            {"name": "edit_file", "args": {"Path": json.dumps(str(wt / "app.py")), "Target": '"VALUE = 1"', "Replacement": '"VALUE = 2\\nEXTRA = 3"'}}
                        ],
                    }
                ],
            )
            _create_summaries_db(
                env["gemini"] / "antigravity" / "conversation_summaries.db",
                [
                    {"conversation_id": "sess-root-sub", "title": "[dlv-sub-01] Delegate edit", "step_count": 2, "last_modified_time": "2026-12-06T12:00:10Z", "workspace_uris": json.dumps([wt.as_uri()])},
                    {"conversation_id": "sess-child-w1", "title": "worker-1", "agent_name": "worker-1", "parent_conversation_id": "sess-root-sub", "nesting_depth": 1, "step_count": 2, "last_modified_time": "2026-12-06T12:00:08Z", "workspace_uris": json.dumps([wt.as_uri()])},
                ],
            )

            store = SessionStore(home_dir=env["home"], code_root=env["code"], global_agents_dir=env["agents"], gemini_dir=env["gemini"])
            det = store.get_session_detail("sess-root-sub", repo_path=repo, agent_lens_home=lens_home)
            assert det is not None
            wt_diff = det.get("worktreeDiffSummary")
            self.assertIsNotNone(wt_diff)
            assert wt_diff is not None
            self.assertEqual(wt_diff["filesChanged"], 1)
            self.assertEqual(wt_diff["sessionDirectEdits"], 0)
            self.assertEqual(wt_diff["subagentEdits"], 1)
            self.assertEqual(wt_diff["attributionKind"], "subagents")

            app_wafers = [w for w in det["deliverables"] if w["basename"] == "app.py"]
            self.assertEqual(len(app_wafers), 1)
            self.assertEqual(app_wafers[0].get("actor"), "@worker-1")

            # Human outcome helper unit check
            self.assertEqual(_build_human_outcome("idle", "none", issue_category="benign"), {"kind": "idle", "label": "Completed"})
            self.assertEqual(_build_human_outcome("idle", "warn", issue_category="permission"), {"kind": "blocked", "label": "Blocked by rule"})
            self.assertEqual(_build_human_outcome("idle", "warn", issue_category="timeout"), {"kind": "timed_out", "label": "Timed out"})
            self.assertEqual(_build_human_outcome("idle", "danger", issue_category="error"), {"kind": "error", "label": "Ended with error"})


if __name__ == "__main__":
    unittest.main()
