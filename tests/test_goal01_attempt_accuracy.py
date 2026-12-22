#!/usr/bin/env python3
"""Unit tests for Goal 01: 1-based attempt display, manual_verify tagging, duration single-source, and transcript dedup."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.bounty.engine import (  # noqa: E402
    _build_strike_transcript_entry,
    _resolve_attempt_duration_ms,
    create_and_run_bounty,
    inspect_bounty,
    verify_bounty,
)
from lens_data.bounty.ledger import BountyLedger  # noqa: E402
from lens_data.bounty.models import GateReport, compute_repo_hash  # noqa: E402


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
    (repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)


class TestGoal01AttemptAccuracy(unittest.TestCase):
    def test_manual_verify_clamps_report_strike_and_tags_verify_index(self) -> None:
        with tempfile.TemporaryDirectory(prefix="goal01-verify-") as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            gate_script = root / "gate.py"
            gate_script.write_text(
                "import pathlib, sys\n"
                "txt = pathlib.Path('app.py').read_text(encoding='utf-8')\n"
                "if 'VALUE = 42' in txt:\n"
                "    sys.exit(0)\n"
                "sys.stderr.write('expected VALUE = 42\\n')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            _init_git_repo(repo, gate_cmd=f"{sys.executable} {gate_script}")

            broken_runner = root / "broken_runner.py"
            broken_runner.write_text(
                "import pathlib\n"
                "pathlib.Path('app.py').write_text('VALUE = 1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )

            created = create_and_run_bounty(
                repo,
                bounty_id="dlv-verify-clamp",
                mode="deliver",
                objective="Verify manual verify never overflows max_strikes",
                max_strikes=2,
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=f"{sys.executable} {broken_runner}",
            )
            self.assertFalse(created["ok"])
            self.assertEqual(created["bounty"]["status"], "GATE_BLOCKED")
            self.assertEqual(created["bounty"]["strikes"], 2)

            # First manual verify (still broken) -> fails, does NOT increment bounties.strikes, clamps report.strike to 1
            v1 = verify_bounty(repo, "dlv-verify-clamp", agent_lens_home=home)
            self.assertFalse(v1["ok"])
            self.assertEqual(v1["bounty"]["strikes"], 2)

            # Fix worktree and run second manual verify -> passes
            repo_hash = compute_repo_hash(repo)
            wt_path = home / "worktrees" / repo_hash / "dlv-verify-clamp"
            (wt_path / "app.py").write_text("VALUE = 42\n", encoding="utf-8")

            v2 = verify_bounty(repo, "dlv-verify-clamp", agent_lens_home=home)
            self.assertTrue(v2["ok"], v2)
            self.assertEqual(v2["bounty"]["status"], "READY_TO_MERGE")
            self.assertEqual(v2["bounty"]["strikes"], 2)

            insp = inspect_bounty(repo, "dlv-verify-clamp", agent_lens_home=home)
            last_report = insp["lastGateReport"]
            self.assertIsNotNone(last_report)
            self.assertEqual(last_report["strike"], 1)  # clamped to max_strikes - 1 (never 2 -> 3/2!)
            canonical_keys = set(
                GateReport("id", 0, "s", True, 0, "r", "c", 1, "d", "t").to_dict().keys()
            )
            self.assertEqual(set(last_report.keys()), canonical_keys)
            self.assertIn("[manual_verify]", insp["transcript"])

            log_attempts = insp["logAttempts"]
            self.assertEqual(len(log_attempts), 4)
            self.assertEqual(log_attempts[0]["label"], "Attempt 1/2")
            self.assertEqual(log_attempts[0]["kind"], "strike")
            self.assertIsNone(log_attempts[0]["verifyIndex"])
            self.assertEqual(log_attempts[1]["label"], "Attempt 2/2")
            self.assertEqual(log_attempts[2]["label"], "Verify #1")
            self.assertEqual(log_attempts[2]["kind"], "manual_verify")
            self.assertEqual(log_attempts[2]["verifyIndex"], 1)
            self.assertEqual(log_attempts[3]["label"], "Verify #2")
            self.assertEqual(log_attempts[3]["kind"], "manual_verify")
            self.assertEqual(log_attempts[3]["verifyIndex"], 2)

            te_list = insp["transcriptEntries"]
            self.assertEqual(len(te_list), 4)
            for idx, verify_num in ((2, 1), (3, 2)):
                te = te_list[idx]
                self.assertEqual(te["kind"], "manual_verify")
                self.assertEqual(te["verifyIndex"], verify_num)
                self.assertEqual(te["strike"], 1)
                prompt_steps = [s for s in te["steps"] if s["kind"] == "prompt"]
                self.assertEqual(prompt_steps, [], f"manual_verify should never emit prompt step: {te['steps']}")

    def test_resolve_attempt_duration_and_timeout_transcript_deduplication(self) -> None:
        # Priority 1: explicit runner_duration_ms
        self.assertEqual(
            _resolve_attempt_duration_ms(45000, "2026-12-05T10:00:00Z", "2026-12-05T10:05:00Z", "after 300s", True),
            45000,
        )
        # Priority 2: completed_at - started_at ISO timestamps
        self.assertEqual(
            _resolve_attempt_duration_ms(0, "2026-12-05T10:00:00Z", "2026-12-05T10:02:30Z", "after 300s", True),
            150000,
        )
        # Priority 3: verdict_reason "after Ns" fallback when timed out
        self.assertEqual(
            _resolve_attempt_duration_ms(0, "2026-12-05T10:00:00Z", "2026-12-05T10:00:00Z", "Runner idle timeout after 300s", True),
            300000,
        )

        # Builder emits single timeout step with resolved duration and omits synthetic gate step
        entry = _build_strike_transcript_entry(
            attempt_id="strike-0",
            strike=0,
            max_strikes=3,
            kind="strike",
            status="timed_out",
            retryable=True,
            timeout_kind="idle",
            resume_strategy="fresh",
            prompt_summary="[strike 0/3] gate_stage=runner_idle_timeout",
            runner_exit_code=-15,
            runner_duration_ms=0,
            gate_stage="runner_idle_timeout",
            gate_passed=False,
            gate_exit_code=-15,
            gate_duration_ms=0,
            verdict_reason="Runner idle timeout after 300s",
            started_at="2026-12-05T10:00:00Z",
            completed_at="2026-12-05T10:00:00Z",
            timed_out=True,
        )
        self.assertEqual(entry["runnerDurationMs"], 300000)
        self.assertIsNone(entry["runnerExitCode"])
        kinds = [s["kind"] for s in entry["steps"]]
        self.assertNotIn("prompt", kinds, "Gate summary text must never be emitted as prompt step")
        self.assertEqual(kinds.count("timeout"), 1)
        self.assertNotIn("gate", kinds, "Runner timeout should not emit duplicate synthetic gate step")
        timeout_step = next(s for s in entry["steps"] if s["kind"] == "timeout")
        self.assertNotIn("duration unknown", timeout_step["summary"].lower())
        self.assertIn("5m", timeout_step["summary"])
        self.assertEqual(timeout_step["detail"], "")

        # Hydration of already-persisted legacy DB rows cleans up "duration unknown", duplicate gate, and prompt mislabeling
        with tempfile.TemporaryDirectory(prefix="goal01-hydrate-") as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_git_repo(repo, gate_cmd="true")
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)
            ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="dlv-legacy-hydrate",
                bounty_file=str(repo / ".bounties" / "dlv-legacy-hydrate.bounty.md"),
                title="Fix flaky worker",
                mode="deliver",
                status="GATE_BLOCKED",
                max_strikes=3,
                objective="Fix flaky worker cleanly",
                hard_invariants=(),
                strikes=1,
            )
            legacy_persisted_te = {
                "attemptId": "strike-0",
                "strike": 0,
                "maxStrikes": 3,
                "kind": "strike",
                "status": "timed_out",
                "retryable": True,
                "timedOut": True,
                "timeoutKind": "idle",
                "resumeStrategy": "fresh",
                "promptSummary": "[strike 0/3] runner_exit=-15",
                "runnerExitCode": -15,
                "runnerDurationMs": 0,
                "gateStage": "runner_idle_timeout",
                "gatePassed": False,
                "gateExitCode": -15,
                "gateDurationMs": 0,
                "verdictReason": "Runner idle timeout after 300s",
                "startedAt": "2026-12-05T10:00:00Z",
                "completedAt": "2026-12-05T10:00:00Z",
                "steps": [
                    {"timestamp": "2026-12-05T10:00:00Z", "actor": "runner", "kind": "prompt", "summary": "[strike 0/3] runner_exit=-15", "detail": "Strategy: fresh"},
                    {"timestamp": "2026-12-05T10:00:00Z", "actor": "runner", "kind": "timeout", "summary": "Timed out (duration unknown)", "detail": "Runner idle timeout after 300s"},
                    {"timestamp": "2026-12-05T10:00:00Z", "actor": "gate", "kind": "gate", "summary": "runner_idle_timeout: failed (exit -15)", "detail": "Runner idle timeout after 300s"},
                ],
            }
            ledger.record_gate_run(
                repo_hash=rh,
                bounty_id="dlv-legacy-hydrate",
                strike=0,
                stage="runner_idle_timeout",
                command="runner",
                exit_code=-15,
                passed=False,
                reason="Runner idle timeout after 300s",
                duration_ms=0,
                diagnostics="",
                raw_stdout="",
                raw_stderr="",
                stack_trace="",
                transcript="[strike 0/3] runner_idle_timeout",
                report_json="{}",
                created_at="2026-12-05T10:00:00Z",
                started_at="2026-12-05T10:00:00Z",
                runner_exit_code=-15,
                runner_duration_ms=0,
                timeout_kind="idle",
                transcript_entry_json=json.dumps(legacy_persisted_te),
            )
            # Also insert a legacy manual_verify row with empty transcript_entry_json
            ledger.record_gate_run(
                repo_hash=rh,
                bounty_id="dlv-legacy-hydrate",
                strike=0,
                stage="merge_gate",
                command="./.harness/merge_gate.sh",
                exit_code=1,
                passed=False,
                reason="unit_tests failed",
                duration_ms=250,
                diagnostics="",
                raw_stdout="",
                raw_stderr="",
                stack_trace="",
                transcript="[manual_verify] gate_stage=merge_gate gate_exit=1 passed=False",
                report_json="{}",
                created_at="2026-12-05T10:05:00Z",
                started_at="2026-12-05T10:04:59Z",
                transcript_entry_json="{}",
            )

            insp = inspect_bounty(repo, "dlv-legacy-hydrate", agent_lens_home=home)
            te0 = insp["transcriptEntries"][0]
            self.assertEqual(te0["runnerDurationMs"], 300000)
            self.assertIsNone(te0["runnerExitCode"])
            self.assertEqual([s["kind"] for s in te0["steps"]], ["timeout"])
            self.assertNotIn("duration unknown", te0["steps"][0]["summary"].lower())
            self.assertEqual(te0["steps"][0]["detail"], "")
            self.assertEqual(insp["logAttempts"][0]["runnerDurationMs"], 300000)

            te1 = insp["transcriptEntries"][1]
            self.assertEqual(te1["kind"], "manual_verify")
            self.assertEqual(te1["verifyIndex"], 1)
            self.assertEqual([s for s in te1["steps"] if s["kind"] == "prompt"], [])
            self.assertEqual(insp["logAttempts"][1]["label"], "Verify #1")

    def test_one_based_attempt_strings_and_zero_based_env_preserved(self) -> None:
        with tempfile.TemporaryDirectory(prefix="goal01-1based-") as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            env_log = root / "strikes_seen.txt"
            gate_script = root / "gate.py"
            gate_script.write_text(
                "import pathlib, sys\n"
                "sys.exit(0 if 'VALUE = 2' in pathlib.Path('app.py').read_text(encoding='utf-8') else 1)\n",
                encoding="utf-8",
            )
            _init_git_repo(repo, gate_cmd=f"{sys.executable} {gate_script}")

            runner_script = root / "runner.py"
            runner_script.write_text(
                "import os, pathlib\n"
                f"log_p = pathlib.Path({str(env_log)!r})\n"
                "strike = os.environ.get('BOUNTY_STRIKE', '')\n"
                "with log_p.open('a', encoding='utf-8') as fh:\n"
                "    fh.write(strike + '\\n')\n"
                "val = '2' if strike == '1' else '1'\n"
                "pathlib.Path('app.py').write_text(f'VALUE = {val}\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )

            res = create_and_run_bounty(
                repo,
                bounty_id="dlv-one-based",
                mode="deliver",
                objective="Verify 1-based attempt strings with 0-based BOUNTY_STRIKE env",
                max_strikes=2,
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=f"{sys.executable} {runner_script}",
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["bounty"]["status"], "READY_TO_MERGE")
            self.assertEqual(res["bounty"]["summaryLine"], "Gate passed on attempt 2")
            self.assertEqual(env_log.read_text(encoding="utf-8").splitlines(), ["0", "1"])

            insp = inspect_bounty(repo, "dlv-one-based", agent_lens_home=home)
            self.assertIn("[attempt 2/2]", insp["transcript"])
            self.assertNotIn("[strike ", insp["transcript"])
            self.assertEqual([a["attemptId"] for a in insp["logAttempts"]], ["strike-0", "strike-1"])
            self.assertEqual([a["label"] for a in insp["logAttempts"]], ["Attempt 1/2", "Attempt 2/2"])


if __name__ == "__main__":
    unittest.main()
