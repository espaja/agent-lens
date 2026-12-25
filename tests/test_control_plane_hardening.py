#!/usr/bin/env python3
"""Targeted regression unit tests for backend control plane hardening."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.bounty import engine as bounty_engine  # noqa: E402
from lens_data.bounty.circuit_breaker import CircuitBreakerMonitor  # noqa: E402
from lens_data.bounty.dag import idempotent_replay, propagate_upstream_failure  # noqa: E402
from lens_data.bounty.engine import (  # noqa: E402
    add_bounty_annotation,
    create_and_run_bounty,
    create_dag_bounties,
    get_attention_inbox,
    get_dag_bounties_status,
    inspect_bounty,
    list_bounty_annotations,
    merge_bounty,
    replay_bounty_or_dag,
    request_targeted_fix,
    run_bounty_file,
    verify_bounty,
)
from lens_data.bounty.inbox import create_attention_item, resolve_inbox_batch  # noqa: E402
from lens_data.bounty.ledger import BountyLedger  # noqa: E402
from lens_data.bounty.models import (  # noqa: E402
    BountyError,
    BountyParseError,
    BountySpec,
    InvalidStateError,
    compute_repo_hash,
    write_bounty_file,
)
from lens_data.bounty.os_sandbox import verify_no_escaping_symlinks  # noqa: E402
from lens_data.bounty.runner import ProcessGroupRunner  # noqa: E402
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402


def _init_repo(repo: pathlib.Path, *, gate_cmd: str = "python3 -c 'print(1)'") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "harden@agent-lens.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Harden Test"], cwd=str(repo), check=True)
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
    (repo / ".gitignore").write_text("web/node_modules/\n__pycache__/\n", encoding="utf-8")
    (repo / "web").mkdir(parents=True, exist_ok=True)
    (repo / "web" / "index.html").write_text("<html></html>\n", encoding="utf-8")
    (repo / "auth").mkdir(parents=True, exist_ok=True)
    (repo / "auth" / "jwt.py").write_text("def verify(t): return bool(t)\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)
    (repo / "web" / "node_modules").mkdir(parents=True, exist_ok=True)
    (repo / "web" / "node_modules" / ".keep").write_text("ok\n", encoding="utf-8")


class TestControlPlaneHardening(unittest.TestCase):
    def test_paused_exception_preserves_worktree_and_claim_never_hijacks_paused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)

            spec = BountySpec(
                id="paused-exc-001",
                mode="deliver",
                max_strikes=1,
                objective="Verify exception during PAUSED preserves worktree intact",
                hard_invariants=("Never purge PAUSED worktree on exception",),
            )
            bfile = write_bounty_file(repo, spec)

            class _PauseThenBoomRunner(ProcessGroupRunner):
                def run_shell(self, command, *, cwd, env=None, timeout_sec=60.0):  # type: ignore[override]
                    (pathlib.Path(cwd) / "wip.txt").write_text("precious-checkpoint-work\n", encoding="utf-8")
                    ledger.update_bounty(
                        rh,
                        "paused-exc-001",
                        status="PAUSED",
                        phase="paused",
                        stop_reason="human_paused",
                        active_lease_token="",
                    )
                    raise RuntimeError("simulated mid-pause runner I/O crash")

            res = run_bounty_file(
                repo,
                bfile,
                agent_lens_home=home,
                runner_cmd="echo ignored",
                proc_runner=_PauseThenBoomRunner(),
            )
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("paused"))
            self.assertEqual(res["bounty"]["status"], "PAUSED")

            wt_path = home / "worktrees" / rh / "paused-exc-001"
            self.assertTrue(wt_path.is_dir(), "PAUSED worktree MUST be preserved when an exception fires")
            self.assertEqual((wt_path / "wip.txt").read_text(encoding="utf-8"), "precious-checkpoint-work\n")

            # Direct run_bounty_file against an already PAUSED bounty MUST NOT hijack it back to RUNNING
            with self.assertRaises(InvalidStateError) as ctx:
                run_bounty_file(
                    repo,
                    bfile,
                    agent_lens_home=home,
                    runner_cmd="python3 -c 'print(1)'",
                    _pre_registered=True,
                )
            self.assertEqual(ctx.exception.code, "invalid_status_for_claim")
            self.assertEqual(ledger.get_bounty(rh, "paused-exc-001")["status"], "PAUSED")

    def test_inbox_keeps_item_open_when_batch_action_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)

            ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="inbox-fail-001",
                bounty_file=str(repo / ".bounties" / "inbox-fail-001.bounty.md"),
                title="Inbox failure preservation",
                mode="deliver",
                status="PAUSED",
                max_strikes=2,
                objective="Keep inbox item open on failed batch action",
                hard_invariants=(),
            )
            created = create_attention_item(
                ledger,
                rh,
                "inbox-fail-001",
                category="circuit_breaker_high_risk",
                severity="critical",
                rule_id="cb_sensitive_path_unrequested",
                title="Sensitive path blocked",
                detail="Modified .env",
                evidence={"files": [".env"]},
            )
            aid = created["attentionId"]

            def _boom(*_args, **_kwargs):
                raise BountyError("resume_failed", "Simulated batch callback failure", status_code=409)

            inbox_before = get_attention_inbox(repo, agent_lens_home=home)
            it_fail = inbox_before["items"][0]
            batch = resolve_inbox_batch(
                ledger,
                rh,
                items=[{
                    "bountyId": it_fail["bountyId"],
                    "attentionId": it_fail["attentionId"],
                    "expectedRevision": it_fail["revision"],
                    "expectedStatus": it_fail["bountyStatus"],
                }],
                action="approve",
                on_approve=_boom,
                on_retry=_boom,
                on_terminate=_boom,
                on_merge=_boom,
            )
            self.assertFalse(batch["ok"])
            self.assertEqual(batch["failed"], 1)
            self.assertEqual(batch["succeeded"], 0)

            with ledger._connect() as conn:
                row = conn.execute(
                    "SELECT status FROM attention_items WHERE repo_hash = ? AND attention_id = ?",
                    (rh, aid),
                ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "open", "attention_items row MUST remain open when batch action raises")
            inbox = get_attention_inbox(repo, agent_lens_home=home)
            self.assertEqual(inbox["count"], 1)
            self.assertEqual(inbox["items"][0]["attentionId"], aid)

    def test_symlink_bypass_on_web_node_modules_pointing_outside_repo_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            outside = root / "outside_secret"
            outside.mkdir(parents=True, exist_ok=True)
            (outside / "secret.txt").write_text("top-secret\n", encoding="utf-8")
            home = root / "home"
            _init_repo(repo)

            # 1. Direct verifier check: web/node_modules pointing to repo/web/node_modules is allowed,
            #    but web/node_modules pointing to an arbitrary outside directory MUST be rejected!
            wt_dir = root / "fake_wt"
            (wt_dir / "web").mkdir(parents=True, exist_ok=True)
            os.symlink(str(repo / "web" / "node_modules"), str(wt_dir / "web" / "node_modules"))
            self.assertEqual(
                verify_no_escaping_symlinks(wt_dir, repo_root=repo),
                [],
            )

            (wt_dir / "web" / "node_modules").unlink()
            os.symlink(str(outside), str(wt_dir / "web" / "node_modules"))
            violations = verify_no_escaping_symlinks(wt_dir, repo_root=repo)
            self.assertTrue(
                any("web/node_modules" in v for v in violations),
                f"Expected web/node_modules escape to be flagged, got {violations}",
            )

            # 2. End-to-end run_bounty_file rejects attacker replacing web/node_modules with outside symlink
            bypass_runner = root / "nm_bypass.py"
            bypass_runner.write_text(
                "import os, pathlib\n"
                "nm = pathlib.Path('web/node_modules')\n"
                "if nm.is_symlink() or nm.exists():\n"
                "    nm.unlink()\n"
                f"os.symlink({str(outside)!r}, str(nm))\n"
                "pathlib.Path('app.py').write_text('VALUE = 2\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            res = create_and_run_bounty(
                repo,
                bounty_id="nm-symlink-bypass",
                mode="deliver",
                objective="Attempt web/node_modules symlink bypass",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=f"{sys.executable} {bypass_runner}",
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["bounty"]["status"], "GATE_BLOCKED")
            insp = inspect_bounty(repo, "nm-symlink-bypass", agent_lens_home=home)
            self.assertEqual(insp["lastGateReport"]["stage"], "sandbox_symlink_escape")

            # 3. verify_bounty also rejects the escaping web/node_modules symlink
            ver_res = verify_bounty(repo, "nm-symlink-bypass", agent_lens_home=home)
            self.assertFalse(ver_res["ok"])
            self.assertEqual(ver_res["bounty"]["status"], "GATE_BLOCKED")

            # 4. merge_bounty rejects escaping symlink planted in a READY_TO_MERGE worktree
            ok_res = create_and_run_bounty(
                repo,
                bounty_id="nm-merge-guard",
                mode="deliver",
                objective="Legitimate change before post-gate symlink tamper",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="python3 -c \"open('app.py','w').write('VALUE = 3\\n')\"",
            )
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["bounty"]["status"], "READY_TO_MERGE")
            wt_ok = pathlib.Path(inspect_bounty(repo, "nm-merge-guard", agent_lens_home=home)["full_worktree_path"])
            nm_ok = wt_ok / "web" / "node_modules"
            if nm_ok.is_symlink() or nm_ok.exists():
                nm_ok.unlink()
            os.symlink(str(outside), str(nm_ok))
            with self.assertRaises(BountyError) as merge_ctx:
                merge_bounty(repo, "nm-merge-guard", agent_lens_home=home)
            self.assertEqual(merge_ctx.exception.code, "sandbox_symlink_escape")

    def test_os_enforced_fails_closed_when_seatbelt_unavailable_or_proc_runner_used(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)
            marker = root / "should_not_run.txt"

            spec1 = BountySpec(
                id="os-enf-no-seatbelt",
                mode="deliver",
                max_strikes=2,
                objective="Must fail closed when Seatbelt unavailable",
                hard_invariants=(),
                isolation_mode="os_enforced",
            )
            bf1 = write_bounty_file(repo, spec1)
            with mock.patch.object(bounty_engine, "is_seatbelt_available", return_value=False):
                res1 = run_bounty_file(
                    repo,
                    bf1,
                    agent_lens_home=home,
                    runner_cmd=f"python3 -c \"open({str(marker)!r}, 'w').write('RAN')\"",
                )
            self.assertFalse(res1["ok"])
            self.assertEqual(res1["bounty"]["status"], "GATE_BLOCKED")
            self.assertEqual(res1["bounty"]["stopReason"], "os_sandbox_unavailable")
            self.assertFalse(marker.exists(), "Untrusted runner must NEVER execute unsandboxed under os_enforced")

            # Also fail closed when proc_runner is supplied with os_enforced
            spec2 = BountySpec(
                id="os-enf-proc-runner",
                mode="deliver",
                max_strikes=2,
                objective="Must fail closed when proc_runner bypasses Seatbelt",
                hard_invariants=(),
                isolation_mode="os_enforced",
            )
            bf2 = write_bounty_file(repo, spec2)
            res2 = run_bounty_file(
                repo,
                bf2,
                agent_lens_home=home,
                runner_cmd=f"python3 -c \"open({str(marker)!r}, 'w').write('RAN')\"",
                proc_runner=ProcessGroupRunner(),
            )
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["bounty"]["status"], "GATE_BLOCKED")
            self.assertEqual(res2["bounty"]["stopReason"], "os_sandbox_unavailable")
            self.assertFalse(marker.exists())

    def test_external_origin_on_get_does_not_receive_wildcard_cors_and_annotations_validate_line_number(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)
            store = SessionStore(home_dir=root / "u_home")

            # External origin on GET must NOT receive Access-Control-Allow-Origin: *
            st, hdrs, _body = dispatch_request(
                "GET",
                "/api/health",
                store,
                origin="https://evil.example.com",
                host="127.0.0.1:8787",
                repo_path=repo,
                agent_lens_home=home,
            )
            self.assertEqual(st, 200)
            self.assertNotIn("Access-Control-Allow-Origin", hdrs)
            self.assertNotEqual(hdrs.get("Access-Control-Allow-Origin"), "*")

            # No Origin header also omits Access-Control-Allow-Origin (never wildcard *)
            st_no, hdrs_no, _body_no = dispatch_request(
                "GET",
                "/api/health",
                store,
                origin="",
                host="127.0.0.1:8787",
                repo_path=repo,
                agent_lens_home=home,
            )
            self.assertEqual(st_no, 200)
            self.assertNotIn("Access-Control-Allow-Origin", hdrs_no)

            # Allowed localhost origin receives echoed origin
            st_ok, hdrs_ok, _body_ok = dispatch_request(
                "GET",
                "/api/health",
                store,
                origin="http://127.0.0.1:5173",
                host="127.0.0.1:8787",
                repo_path=repo,
                agent_lens_home=home,
            )
            self.assertEqual(st_ok, 200)
            self.assertEqual(hdrs_ok.get("Access-Control-Allow-Origin"), "http://127.0.0.1:5173")

            # Seed bounty and verify POST /annotations rejects bool, float, and non-int lineNumber with HTTP 400
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)
            ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="ann-val-001",
                bounty_file=str(repo / ".bounties" / "ann-val-001.bounty.md"),
                title="Annotation validation",
                mode="deliver",
                status="READY_TO_MERGE",
                max_strikes=2,
                objective="Validate lineNumber cleanly",
                hard_invariants=(),
            )
            for bad_line in (True, False, 1.5, "42", "abc", 0, -3, None, [1]):
                st_ann, _hdrs_ann, raw_body = dispatch_request(
                    "POST",
                    "/api/bounties/ann-val-001/annotations",
                    store,
                    origin="http://127.0.0.1:8787",
                    host="127.0.0.1:8787",
                    body=json.dumps({"filePath": "app.py", "lineNumber": bad_line, "comment": "Fix this"}).encode("utf-8"),
                    repo_path=repo,
                    agent_lens_home=home,
                )
                self.assertEqual(st_ann, 400, f"Expected HTTP 400 for lineNumber={bad_line!r}, got {st_ann}")
                parsed = json.loads(raw_body.decode("utf-8"))
                self.assertEqual(parsed["error"], "invalid_line_number")

    def test_circuit_breaker_negated_invariants_never_whitelist_auth_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = pathlib.Path(td)
            # Invariant says "Do not modify auth" -> MUST STILL trip when auth/jwt.py is modified!
            mon1 = CircuitBreakerMonitor(
                worktree_path=wt,
                objective="Update button padding in app.py",
                hard_invariants=("Do not modify auth", "Never touch database schema"),
            )
            trip1 = mon1.check_sensitive_paths(["auth/jwt.py"])
            self.assertIsNotNone(trip1)
            assert trip1 is not None
            self.assertEqual(trip1.rule_id, "cb_sensitive_path_unrequested")

            # Negated clause inside objective itself -> MUST STILL trip!
            mon2 = CircuitBreakerMonitor(
                worktree_path=wt,
                objective="Polish header layout; do not touch auth/jwt.py and avoid schema changes",
            )
            trip2 = mon2.check_sensitive_paths(["auth/jwt.py"])
            self.assertIsNotNone(trip2)

            # Positive objective mentioning auth -> allowed (0 false positives)
            mon3 = CircuitBreakerMonitor(
                worktree_path=wt,
                objective="Harden auth/jwt.py token validation; do not break legacy cookies",
            )
            self.assertIsNone(mon3.check_sensitive_paths(["auth/jwt.py"]))

    def test_dag_atomic_validation_replay_in_progress_and_blocker_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)

            # 1. Invalid second node in create_dag_bounties must create ZERO files and ZERO DB rows
            with self.assertRaises(BountyParseError):
                create_dag_bounties(
                    repo,
                    dag_id="dag-atomic-fail",
                    nodes=[
                        {"id": "ok-node-1", "mode": "deliver", "objective": "Valid node 1"},
                        {"id": "bad-node-2", "mode": "deliver", "objective": "Bad iso", "isolationMode": "bogus_mode"},
                    ],
                    agent_lens_home=home,
                    runner_cmd="python3 -c 'print(1)'",
                )
            self.assertEqual(len(ledger.list_bounties(rh)), 0)
            self.assertFalse((repo / ".bounties" / "ok-node-1.bounty.md").exists())

            # 2. idempotent_replay: in_progress conflict, RUNNING -> skippedRunning, PURGED -> skippedTerminal
            ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="rep-run",
                bounty_file=str(repo / ".bounties" / "rep-run.bounty.md"),
                title="Running node",
                mode="deliver",
                status="RUNNING",
                max_strikes=2,
                objective="Still running",
                hard_invariants=(),
                dag_id="dag-rep",
            )
            ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="rep-purged",
                bounty_file=str(repo / ".bounties" / "rep-purged.bounty.md"),
                title="Purged node",
                mode="deliver",
                status="PURGED",
                max_strikes=2,
                objective="Purged terminal",
                hard_invariants=(),
                dag_id="dag-rep",
            )
            ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="rep-blocked",
                bounty_file=str(repo / ".bounties" / "rep-blocked.bounty.md"),
                title="Blocked node",
                mode="deliver",
                status="GATE_BLOCKED",
                max_strikes=2,
                objective="Needs replay",
                hard_invariants=(),
                dag_id="dag-rep",
            )

            entered = threading.Event()
            release = threading.Event()
            concurrent_err = []

            def _slow_launch(nid: str) -> dict:
                entered.set()
                release.wait(timeout=5.0)
                return {"ok": True, "id": nid}

            def _caller_2() -> None:
                entered.wait(timeout=5.0)
                try:
                    idempotent_replay(
                        ledger,
                        rh,
                        idempotency_key="key-inflight",
                        dag_id="dag-rep",
                        launch_fn=lambda nid: {"ok": True, "id": nid},
                    )
                except InvalidStateError as exc:
                    concurrent_err.append(exc.code)
                finally:
                    release.set()

            t2 = threading.Thread(target=_caller_2, daemon=True)
            t2.start()
            res_rep = idempotent_replay(
                ledger,
                rh,
                idempotency_key="key-inflight",
                dag_id="dag-rep",
                launch_fn=_slow_launch,
            )
            t2.join(timeout=5.0)
            self.assertEqual(concurrent_err, ["replay_in_progress"])
            self.assertEqual(res_rep["skippedRunning"], ["rep-run"])
            self.assertEqual(res_rep["skippedTerminal"], ["rep-purged"])
            self.assertEqual(res_rep["skippedMerged"], [])
            self.assertEqual(res_rep["relaunched"], ["rep-blocked"])

            # 3. propagate_upstream_failure refreshes blocker_json on already GATE_BLOCKED child
            ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="prop-parent",
                bounty_file=str(repo / ".bounties" / "prop-parent.bounty.md"),
                title="Parent",
                mode="deliver",
                status="GATE_BLOCKED",
                max_strikes=1,
                objective="Parent",
                hard_invariants=(),
                dag_id="dag-prop",
            )
            ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="prop-child",
                bounty_file=str(repo / ".bounties" / "prop-child.bounty.md"),
                title="Child",
                mode="deliver",
                status="PENDING",
                max_strikes=1,
                objective="Child",
                hard_invariants=(),
                dag_id="dag-prop",
            )
            with ledger._tx_immediate() as conn:
                conn.execute(
                    "INSERT INTO bounty_dependencies (repo_hash, bounty_id, depends_on_id, dependency_policy, created_at) VALUES (?, 'prop-child', 'prop-parent', 'merged', '2026-01-01T00:00:00Z')",
                    (rh,),
                )
            p1 = propagate_upstream_failure(ledger, rh, "prop-parent", failed_status="GATE_BLOCKED", stage="unit_tests", reason="first error")
            self.assertEqual(len(p1), 1)
            p2 = propagate_upstream_failure(ledger, rh, "prop-parent", failed_status="GATE_BLOCKED", stage="typecheck", reason="new root cause")
            self.assertEqual(len(p2), 1)
            dag_st = get_dag_bounties_status(repo, "dag-prop", agent_lens_home=home)
            by_id = {n["id"]: n for n in dag_st["nodes"]}
            self.assertEqual(by_id["prop-child"]["blocker"]["rootCauseStage"], "typecheck")
            self.assertEqual(by_id["prop-child"]["blocker"]["upstreamReason"], "new root cause")

    def test_repeated_targeted_fix_includes_unresolved_injected_annotations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            gate_cmd = "python3 -c \"import pathlib; assert 'FIXED_V2' in pathlib.Path('app.py').read_text()\""
            _init_repo(repo, gate_cmd=gate_cmd)

            # First run reaches GATE_BLOCKED with app.py missing FIXED_V2
            create_and_run_bounty(
                repo,
                bounty_id="ann-retry-001",
                mode="deliver",
                objective="Update app.py",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="python3 -c \"open('app.py','w').write('VALUE = 2\\n')\"",
            )
            add_res = add_bounty_annotation(
                repo,
                "ann-retry-001",
                file_path="app.py",
                line_number=1,
                comment="Set FIXED_V2 in app.py",
                agent_lens_home=home,
            )
            ann_id = add_res["annotation"]["annotationId"]

            # First targeted fix injects the annotation, still fails gate -> annotation remains 'injected'
            fix1 = request_targeted_fix(
                repo,
                "ann-retry-001",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="python3 -c \"open('app.py','w').write('STILL_BROKEN = 1\\n')\"",
            )
            self.assertFalse(fix1["ok"])
            anns_mid = {a["annotationId"]: a for a in list_bounty_annotations(repo, "ann-retry-001", agent_lens_home=home)["annotations"]}
            self.assertEqual(anns_mid[ann_id]["status"], "injected")

            # Second targeted fix MUST NOT fail with 400 no_open_annotations; it re-injects and resolves!
            fix2 = request_targeted_fix(
                repo,
                "ann-retry-001",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="python3 -c \"open('app.py','w').write('FIXED_V2 = True\\n')\"",
            )
            self.assertTrue(fix2["ok"])
            anns_end = {a["annotationId"]: a for a in list_bounty_annotations(repo, "ann-retry-001", agent_lens_home=home)["annotations"]}
            self.assertEqual(anns_end[ann_id]["status"], "resolved")

    def test_execution_policy_defaults_turbo_and_selectable_through_runner(self) -> None:
        from lens_data.bounty.engine import inspect_bounty
        from lens_data.bounty.models import BountyParseError, BountySpec, parse_bounty_markdown, render_bounty_markdown

        # 1. YAML round-trip & validation
        spec_default = BountySpec(id="pol-def", mode="deliver", max_strikes=1, objective="Default turbo", hard_invariants=())
        self.assertEqual(spec_default.execution_policy, "turbo")
        self.assertEqual(parse_bounty_markdown(render_bounty_markdown(spec_default)).execution_policy, "turbo")

        spec_review = BountySpec(
            id="pol-rev",
            mode="deliver",
            max_strikes=1,
            objective="Review policy",
            hard_invariants=(),
            execution_policy="review",
        )
        rendered_rev = render_bounty_markdown(spec_review)
        self.assertIn("execution_policy: review", rendered_rev)
        self.assertEqual(parse_bounty_markdown(rendered_rev).execution_policy, "review")

        with self.assertRaises(BountyParseError):
            parse_bounty_markdown("---\nid: pol-bad\nmode: deliver\nexecution_policy: unknown_mode\n---\n## Objective\nTest\n")

        # 2. Engine propagates BOUNTY_EXECUTION_POLICY and persists in inspect_bounty
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)
            env_log = root / "seen_policy.txt"
            runner_py = root / "pol_runner.py"
            runner_py.write_text(
                "import os, pathlib\n"
                "pathlib.Path('app.py').write_text(f\"POLICY = {os.environ.get('BOUNTY_EXECUTION_POLICY')!r}\\n\", encoding='utf-8')\n",
                encoding="utf-8",
            )
            res_def = create_and_run_bounty(
                repo,
                bounty_id="pol-turbo-01",
                mode="deliver",
                objective="Verify default turbo policy",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=f"{sys.executable} {runner_py}",
            )
            self.assertTrue(res_def["ok"])
            insp_def = inspect_bounty(repo, "pol-turbo-01", agent_lens_home=home)
            self.assertEqual(insp_def["executionPolicy"], "turbo")
            self.assertIn("POLICY = 'turbo'", insp_def["diff"])

            res_auto = create_and_run_bounty(
                repo,
                bounty_id="pol-auto-01",
                mode="deliver",
                objective="Verify selectable auto policy",
                max_strikes=1,
                execution_policy="auto",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=f"{sys.executable} {runner_py}",
            )
            self.assertTrue(res_auto["ok"])
            insp_auto = inspect_bounty(repo, "pol-auto-01", agent_lens_home=home)
            self.assertEqual(insp_auto["executionPolicy"], "auto")
            self.assertIn("POLICY = 'auto'", insp_auto["diff"])

            # 3. scripts/bounty_runner.sh maps BOUNTY_EXECUTION_POLICY to agy CLI flags
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_agy = fake_bin / "agy"
            fake_agy.write_text(
                "#!/usr/bin/env bash\n"
                "printf '%s\\n' \"$@\" > \"${CAPTURE_ARGS_FILE}\"\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            bounty_md = root / "sample.bounty.md"
            bounty_md.write_text(render_bounty_markdown(spec_default), encoding="utf-8")
            runner_sh = REPO_ROOT / "scripts" / "bounty_runner.sh"

            for pol, expected_flag in (
                ("turbo", "--dangerously-skip-permissions"),
                ("auto", "auto"),
                ("review", "accept-edits"),
            ):
                cap = root / f"args_{pol}.txt"
                run_env = os.environ.copy()
                run_env.pop("AGENT_LENS_AGY_FLAGS", None)
                run_env["PATH"] = f"{fake_bin}:{run_env.get('PATH', '')}"
                run_env["AGENT_LENS_CLI"] = "agy"
                run_env["BOUNTY_FILE"] = str(bounty_md)
                run_env["BOUNTY_STRIKE"] = "0"
                run_env["BOUNTY_EXECUTION_POLICY"] = pol
                run_env["CAPTURE_ARGS_FILE"] = str(cap)
                proc = subprocess.run(["bash", str(runner_sh)], env=run_env, capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                argv_lines = cap.read_text(encoding="utf-8").splitlines()
                self.assertIn(expected_flag, argv_lines, f"policy={pol} got argv={argv_lines}")
            self.assertFalse(env_log.exists())


if __name__ == "__main__":
    unittest.main()
