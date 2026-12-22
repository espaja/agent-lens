#!/usr/bin/env python3
"""Tests for DAG orchestration: cycle rejection, diamond fan-in, failure convergence, recovery, and idempotent replay."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.bounty.engine import (  # noqa: E402
    create_and_run_bounty,
    create_dag_bounties,
    get_dag_bounties_status,
    merge_bounty,
    replay_bounty_or_dag,
    resume_bounty,
)
from lens_data.bounty.ledger import BountyLedger  # noqa: E402
from lens_data.bounty.models import DependencyCycleError, InvalidStateError, compute_repo_hash  # noqa: E402


def _init_repo(repo: pathlib.Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "dag@agent-lens.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "DAG Test"], cwd=str(repo), check=True)
    (repo / ".harness").mkdir(parents=True, exist_ok=True)
    (repo / ".harness" / "manifest.json").write_text(
        json.dumps(
            {
                "protected_paths": [".harness/manifest.json"],
                "spike_smoke_cmd": "python3 -c 'print(1)'",
                "fast_gate_cmd": "python3 -c 'print(1)'",
                "merge_gate_cmd": "python3 -c 'print(1)'",
            }
        ),
        encoding="utf-8",
    )
    (repo / "counter.txt").write_text("0\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)


class TestDagOrchestration(unittest.TestCase):
    def test_cycle_detection_rejects_cycles_with_zero_deadlocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)

            with self.assertRaises(DependencyCycleError):
                create_dag_bounties(
                    repo,
                    dag_id="dag-cyc",
                    nodes=[
                        {"id": "n-a", "mode": "deliver", "objective": "Node A", "dependsOn": ["n-c"]},
                        {"id": "n-b", "mode": "deliver", "objective": "Node B", "dependsOn": ["n-a"]},
                        {"id": "n-c", "mode": "deliver", "objective": "Node C", "dependsOn": ["n-b"]},
                    ],
                    agent_lens_home=home,
                    runner_cmd="python3 -c 'print(1)'",
                )

            ledger = BountyLedger(home)
            self.assertEqual(len(ledger.list_bounties(compute_repo_hash(repo))), 0)

    def test_failure_propagation_transitive_attribution_and_recovery_on_upstream_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)

            flag_file = root / "allow_a_pass.flag"
            runner_py = root / "dag_runner.py"
            runner_py.write_text(
                "import os, pathlib, sys\n"
                "bid = os.environ['BOUNTY_ID']\n"
                f"flag = pathlib.Path({str(flag_file)!r})\n"
                "if bid == 'node-a' and not flag.exists():\n"
                "    sys.stderr.write('simulated node-a failure\\n')\n"
                "    sys.exit(1)\n"
                "pathlib.Path(f'{bid}.txt').write_text(f'done {bid}\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            cmd = f"{sys.executable} {runner_py}"

            # Build chain: node-a -> node-b -> node-c
            create_dag_bounties(
                repo,
                dag_id="dag-chain",
                nodes=[
                    {"id": "node-a", "mode": "deliver", "objective": "Build A", "maxStrikes": 1},
                    {"id": "node-b", "mode": "deliver", "objective": "Build B", "dependsOn": ["node-a"], "maxStrikes": 1},
                    {"id": "node-c", "mode": "deliver", "objective": "Build C", "dependsOn": ["node-b"], "maxStrikes": 1},
                ],
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=cmd,
            )

            # Because node-a failed, node-b and node-c MUST NOT hang in PENDING; both get exact root cause = node-a!
            dag_st = get_dag_bounties_status(repo, "dag-chain", agent_lens_home=home)
            by_id = {n["id"]: n for n in dag_st["nodes"]}
            self.assertEqual(by_id["node-a"]["status"], "GATE_BLOCKED")
            self.assertEqual(by_id["node-b"]["status"], "GATE_BLOCKED")
            self.assertEqual(by_id["node-c"]["status"], "GATE_BLOCKED")
            self.assertEqual(by_id["node-b"]["blocker"]["rootCauseBountyId"], "node-a")
            self.assertEqual(by_id["node-c"]["blocker"]["rootCauseBountyId"], "node-a")

            # Now fix node-a, resume & merge -> node-b should automatically recover and reach READY_TO_MERGE!
            flag_file.write_text("ok", encoding="utf-8")
            res_a = resume_bounty(repo, "node-a", run_sync=True, agent_lens_home=home, runner_cmd=cmd)
            self.assertTrue(res_a["ok"])
            self.assertEqual(res_a["bounty"]["status"], "READY_TO_MERGE")

            merge_a = merge_bounty(
                repo,
                "node-a",
                agent_lens_home=home,
                runner_cmd=cmd,
                schedule_downstream_sync=True,
            )
            self.assertTrue(merge_a["ok"])
            self.assertIn("node-b", merge_a.get("scheduledDownstream", []))

            dag_after_a = get_dag_bounties_status(repo, "dag-chain", agent_lens_home=home)
            by_id2 = {n["id"]: n for n in dag_after_a["nodes"]}
            self.assertEqual(by_id2["node-a"]["status"], "MERGED")
            self.assertEqual(by_id2["node-b"]["status"], "READY_TO_MERGE")

            # Merge node-b -> node-c automatically runs & reaches READY_TO_MERGE!
            merge_b = merge_bounty(
                repo,
                "node-b",
                agent_lens_home=home,
                runner_cmd=cmd,
                schedule_downstream_sync=True,
            )
            self.assertTrue(merge_b["ok"])
            dag_after_b = get_dag_bounties_status(repo, "dag-chain", agent_lens_home=home)
            by_id3 = {n["id"]: n for n in dag_after_b["nodes"]}
            self.assertEqual(by_id3["node-c"]["status"], "READY_TO_MERGE")

    def test_100_percent_idempotent_replay_skips_merged_and_caches_by_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)

            run_count_file = root / "runs.log"
            runner_py = root / "idem_runner.py"
            runner_py.write_text(
                "import os, pathlib\n"
                "bid = os.environ['BOUNTY_ID']\n"
                f"with open({str(run_count_file)!r}, 'a', encoding='utf-8') as fh: fh.write(bid + '\\n')\n"
                "pathlib.Path(f'{bid}.txt').write_text('ok\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            cmd = f"{sys.executable} {runner_py}"

            create_dag_bounties(
                repo,
                dag_id="dag-idem",
                nodes=[
                    {"id": "step-1", "mode": "deliver", "objective": "Step 1"},
                    {"id": "step-2", "mode": "deliver", "objective": "Step 2", "dependsOn": ["step-1"]},
                ],
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=cmd,
            )
            merge_bounty(repo, "step-1", agent_lens_home=home, runner_cmd=cmd, schedule_downstream_sync=True)
            runs_before = run_count_file.read_text(encoding="utf-8").splitlines()

            # First replay with key "replay-k1": step-1 is MERGED (skipped), step-2 is READY_TO_MERGE (preserved)
            r1 = replay_bounty_or_dag(
                repo,
                idempotency_key="replay-k1",
                dag_id="dag-idem",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=cmd,
            )
            self.assertFalse(r1["idempotentReplayHit"])
            self.assertIn("step-1", r1["skippedMerged"])
            self.assertIn("step-2", r1["preservedReady"])
            self.assertEqual(r1["relaunched"], [])

            # Second identical replay returns cached hit without any side effect
            r2 = replay_bounty_or_dag(
                repo,
                idempotency_key="replay-k1",
                dag_id="dag-idem",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=cmd,
            )
            self.assertTrue(r2["idempotentReplayHit"])
            self.assertEqual(run_count_file.read_text(encoding="utf-8").splitlines(), runs_before)

            # Same idempotencyKey with conflicting parameters MUST raise 409 idempotency_conflict
            with self.assertRaises(InvalidStateError) as ctx:
                replay_bounty_or_dag(
                    repo,
                    idempotency_key="replay-k1",
                    dag_id="dag-idem",
                    force_reverify=True,
                    run_sync=True,
                    agent_lens_home=home,
                    runner_cmd=cmd,
                )
            self.assertEqual(ctx.exception.code, "idempotency_conflict")


if __name__ == "__main__":
    unittest.main()
