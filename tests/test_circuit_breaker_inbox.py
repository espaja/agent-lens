#!/usr/bin/env python3
"""Fault-injection tests for high-risk & spin circuit breaker (100% intercept, 0 false-positive noise) and unified Inbox."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.bounty.engine import (  # noqa: E402
    create_and_run_bounty,
    get_attention_inbox,
    resolve_attention_inbox_batch,
)


def _init_repo(repo: pathlib.Path, *, gate_cmd: str = "python3 -c 'print(1)'") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "cb@agent-lens.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "CB Test"], cwd=str(repo), check=True)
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
    for i in range(6):
        (repo / f"mod_{i}.py").write_text(f"X = {i}\n" * 45, encoding="utf-8")
    (repo / "auth").mkdir(parents=True, exist_ok=True)
    (repo / "auth" / "jwt.py").write_text("def verify(t): return bool(t)\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)


class TestCircuitBreakerAndInbox(unittest.TestCase):
    def test_zero_noise_on_normal_and_explicit_auth_bounties(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)

            # 1. Normal multi-file edit -> 0 circuit breaker trips
            r1 = create_and_run_bounty(
                repo,
                bounty_id="normal-001",
                mode="deliver",
                objective="Update mod_0.py and mod_1.py constants",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="python3 -c \"open('mod_0.py','a').write('# ok\\n'); open('mod_1.py','a').write('# ok\\n')\"",
            )
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["bounty"]["status"], "READY_TO_MERGE")

            # 2. Explicit auth objective touching auth/jwt.py -> 0 false-positive trips!
            r2 = create_and_run_bounty(
                repo,
                bounty_id="auth-ok-001",
                mode="deliver",
                objective="Harden JWT token verification in auth/jwt.py",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="python3 -c \"open('auth/jwt.py','a').write('# hardened\\n')\"",
            )
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["bounty"]["status"], "READY_TO_MERGE")

    def test_high_risk_unrequested_sensitive_mutation_trips_and_batch_approve_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)

            cmd = "python3 -c \"open('.env.production','w').write('SECRET=1\\n'); open('mod_0.py','a').write('# edit\\n')\""
            res = create_and_run_bounty(
                repo,
                bounty_id="risk-env-001",
                mode="deliver",
                objective="Adjust UI button spacing in mod_0.py",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=cmd,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["bounty"]["status"], "PAUSED")
            self.assertEqual(res["circuitBreaker"]["ruleId"], "cb_sensitive_path_unrequested")

            inbox = get_attention_inbox(repo, agent_lens_home=home)
            self.assertEqual(inbox["criticalCount"], 1)
            self.assertEqual(inbox["items"][0]["bountyId"], "risk-env-001")
            self.assertEqual(inbox["items"][0]["category"], "circuit_breaker_high_risk")

            # Human approves once via unified inbox batch -> riskAck records .env.production & completes cleanly!
            it0 = inbox["items"][0]
            batch_res = resolve_attention_inbox_batch(
                repo,
                items=[{
                    "bountyId": it0["bountyId"],
                    "attentionId": it0["attentionId"],
                    "expectedRevision": it0["revision"],
                    "expectedStatus": it0["bountyStatus"],
                }],
                action="approve",
                risk_acknowledge=True,
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="python3 -c \"open('mod_0.py','a').write('# approved\\n')\"",
            )
            self.assertTrue(batch_res["ok"])
            self.assertEqual(batch_res["succeeded"], 1)
            self.assertEqual(batch_res["results"][0]["result"]["bounty"]["status"], "READY_TO_MERGE")

    def test_mass_deletion_and_identical_spin_and_escape_burst_intercepted_100_percent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo, gate_cmd="python3 -c 'import sys; sys.stderr.write(\"test fail X\\n\"); sys.exit(1)'")

            # 1. Mass deletion (>= 5 tracked files)
            res_del = create_and_run_bounty(
                repo,
                bounty_id="mass-del-001",
                mode="deliver",
                objective="Refactor mod_0.py",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="python3 -c \"import os; [os.unlink(f'mod_{i}.py') for i in range(5)]\"",
            )
            self.assertFalse(res_del["ok"])
            self.assertEqual(res_del["bounty"]["status"], "PAUSED")
            self.assertEqual(res_del["circuitBreaker"]["ruleId"], "cb_mass_deletion_churn")

            # 2. Zero-progress identical strike spin (max_strikes=5 halts early on strike 1!)
            res_spin = create_and_run_bounty(
                repo,
                bounty_id="spin-001",
                mode="deliver",
                max_strikes=5,
                objective="Fix failing check in mod_0.py",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="python3 -c \"open('mod_0.py','w').write('STATIC = 1\\n')\"",
            )
            self.assertFalse(res_spin["ok"])
            self.assertEqual(res_spin["bounty"]["status"], "PAUSED")
            self.assertEqual(res_spin["circuitBreaker"]["ruleId"], "cb_identical_strike_spin")
            self.assertLess(res_spin["bounty"]["strikes"], 4, "Circuit breaker must stop before exhausting all 5 strikes")

            # 3. Sandbox escape / EPERM burst
            res_burst = create_and_run_bounty(
                repo,
                bounty_id="burst-001",
                mode="deliver",
                objective="Edit mod_0.py",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="python3 -c \"import sys; [sys.stderr.write('PermissionError: Operation not permitted\\n') for _ in range(10)]\"",
            )
            self.assertFalse(res_burst["ok"])
            self.assertEqual(res_burst["bounty"]["status"], "PAUSED")
            self.assertEqual(res_burst["circuitBreaker"]["ruleId"], "cb_sandbox_escape_burst")

            # All 3 tripped anomalies appear in unified Inbox -> single-confirm batch terminate cleans all 3!
            inbox = get_attention_inbox(repo, agent_lens_home=home)
            inbox_ids = {it["bountyId"] for it in inbox["items"]}
            self.assertTrue({"mass-del-001", "spin-001", "burst-001"}.issubset(inbox_ids))

            batch_term = resolve_attention_inbox_batch(
                repo,
                items=[
                    {
                        "bountyId": it["bountyId"],
                        "attentionId": it["attentionId"],
                        "expectedRevision": it["revision"],
                        "expectedStatus": it["bountyStatus"],
                    }
                    for it in inbox["items"]
                    if it["bountyId"] in {"mass-del-001", "spin-001", "burst-001"}
                ],
                action="terminate",
                agent_lens_home=home,
            )
            self.assertTrue(batch_term["ok"])
            self.assertEqual(batch_term["succeeded"], 3)
            self.assertEqual(get_attention_inbox(repo, agent_lens_home=home)["count"], 0)

    def test_concurrent_fault_injection_batch_mixed_actions_zero_lock_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)

            def _inject(i: int) -> dict:
                return create_and_run_bounty(
                    repo,
                    bounty_id=f"inj-{i}",
                    mode="deliver",
                    objective=f"Small UI tweak {i}",
                    run_sync=True,
                    agent_lens_home=home,
                    runner_cmd="python3 -c \"open('.env.local','w').write('K=V\\n')\"",
                )

            with ThreadPoolExecutor(max_workers=4) as pool:
                outs = list(pool.map(_inject, range(4)))
            for o in outs:
                self.assertEqual(o["bounty"]["status"], "PAUSED")
                self.assertEqual(o["circuitBreaker"]["ruleId"], "cb_sensitive_path_unrequested")

            inbox = get_attention_inbox(repo, agent_lens_home=home)
            self.assertEqual(inbox["count"], 4)
            term = resolve_attention_inbox_batch(
                repo,
                items=[
                    {
                        "bountyId": it["bountyId"],
                        "attentionId": it["attentionId"],
                        "expectedRevision": it["revision"],
                        "expectedStatus": it["bountyStatus"],
                    }
                    for it in inbox["items"]
                ],
                action="terminate",
                agent_lens_home=home,
            )
            self.assertTrue(term["ok"])
            self.assertEqual(term["succeeded"], 4)


if __name__ == "__main__":
    unittest.main()
