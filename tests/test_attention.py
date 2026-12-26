#!/usr/bin/env python3
"""Unit and integration tests for strictly read-only Attention projection, metrics parity, WAL safety, and multi-repo batch guards."""

from __future__ import annotations

import json
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.bounty.attention_read import read_bounty_attention_multi, read_bounty_postmortem_source  # noqa: E402
from lens_data.bounty.engine import (  # noqa: E402
    create_and_run_bounty,
    purge_bounty,
    resolve_attention_inbox_batch,
)
from lens_data.bounty.ledger import BountyLedger  # noqa: E402
from lens_data.bounty.models import InvalidStateError, compute_repo_hash  # noqa: E402
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402


def _init_repo(repo: pathlib.Path, *, gate_cmd: str = "python3 -c 'print(1)'") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "att@agent-lens.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Attention Test"], cwd=str(repo), check=True)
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


class TestAttentionProjection(unittest.TestCase):
    def test_missing_ledger_creates_zero_files_or_directories(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            _init_repo(repo)
            home_dir = root / "nonexistent-lens-home"

            res = read_bounty_attention_multi([repo], agent_lens_home=home_dir)
            self.assertTrue(res["ok"])
            self.assertFalse(res["available"])
            self.assertEqual(res["items"], [])
            self.assertFalse(home_dir.exists(), "Read-only attention must never create AGENT_LENS_HOME")

            # M2: read-only postmortem lookup also creates zero files
            st_pm, src_pm, _ = read_bounty_postmortem_source([repo], "missing-id", agent_lens_home=home_dir)
            self.assertEqual(st_pm, 404)
            self.assertIsNone(src_pm)
            self.assertFalse(home_dir.exists(), "Read-only postmortem lookup must never initialize ledger")

    def test_stale_running_and_dependency_waiting_pending_dimensions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "lens-home"
            _init_repo(repo)

            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)
            ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="stale-run-001",
                bounty_file=str(repo / ".bounties" / "stale-run-001.bounty.md"),
                title="Stale running task",
                mode="deliver",
                status="RUNNING",
                max_strikes=2,
                branch_name="bounty/deliver/stale-run-001",
                worktree_path=str(root / "missing-wt"),
                base_commit="HEAD",
                objective="Test stale read-only projection",
                hard_invariants=[],
            )
            with ledger._tx_immediate() as conn:
                conn.execute(
                    """INSERT INTO bounty_leases (
                        repo_hash, bounty_id, lease_token, lease_epoch, holder_pid,
                        boot_id, ttl_sec, acquired_mono, heartbeat_mono, expires_mono,
                        acquired_at, heartbeat_at
                    ) VALUES (?, ?, 'tok1', 1, 999999, 'other-boot', 30, 1.0, 1.0, 2.0,
                              '2026-12-24T00:00:00Z', '2026-12-24T00:00:00Z')""",
                    (rh, "stale-run-001"),
                )

            # M5: Dependency-waiting PENDING task has no lease by design -> must NOT be marked stale
            ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="dep-wait-002",
                bounty_file=str(repo / ".bounties" / "dep-wait-002.bounty.md"),
                title="Queued child task",
                mode="deliver",
                status="PENDING",
                max_strikes=2,
                objective="Wait for upstream",
                hard_invariants=[],
                depends_on=["upstream-001"],
            )

            res = read_bounty_attention_multi([repo], agent_lens_home=home)
            self.assertTrue(res["ok"])
            by_id = {it["bountyId"]: it for it in res["items"]}

            stale_item = by_id["stale-run-001"]
            self.assertEqual(stale_item["freshness"], "stale")
            self.assertEqual(stale_item["attention"], "review_required")
            self.assertEqual(stale_item["execution"], "unknown")

            dep_item = by_id["dep-wait-002"]
            self.assertEqual(dep_item["freshness"], "recent")
            self.assertEqual(dep_item["attention"], "none")
            self.assertEqual(dep_item["execution"], "paused")
            self.assertEqual(dep_item["category"], "dependency_blocked")

            # Verify ledger row and lease row were NOT mutated
            con = sqlite3.connect(str(home / "ledger.db"))
            row_st = con.execute("SELECT status FROM bounties WHERE id = 'stale-run-001'").fetchone()[0]
            lease_cnt = con.execute("SELECT COUNT(*) FROM bounty_leases WHERE bounty_id = 'stale-run-001'").fetchone()[0]
            con.close()
            self.assertEqual(row_st, "RUNNING")
            self.assertEqual(lease_cnt, 1)

    def test_attention_metrics_match_canonical_ledger_across_all_statuses(self) -> None:
        """M6 regression: read-only attention metrics must exactly equal BountyLedger.compute_metrics."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "lens-home"
            _init_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)

            specs = [
                ("m-run", "RUNNING", "", None, None),
                ("m-merged", "MERGED", "abc12345", "2026-12-24T10:00:00Z", "2026-12-24T10:00:30Z"),
                ("m-purged", "PURGED", "", "2026-12-24T10:01:00Z", "2026-12-24T10:01:10Z"),
                ("m-reverted", "REVERTED", "def67890", "2026-12-24T10:02:00Z", "2026-12-24T10:02:20Z"),
                ("m-paused", "PAUSED", "", None, None),
            ]
            for bid, st, sha, ready_at, decided_at in specs:
                ledger.create_bounty(
                    repo_hash=rh, repo_path=str(repo), bounty_id=bid,
                    bounty_file=str(repo / ".bounties" / f"{bid}.bounty.md"),
                    title=bid, mode="deliver", status=st, max_strikes=2,
                    objective=bid, hard_invariants=[],
                )
                with ledger._tx_immediate() as conn:
                    conn.execute(
                        "UPDATE bounties SET merge_commit_sha = ?, ready_at = ?, decided_at = ? WHERE repo_hash = ? AND id = ?",
                        (sha, ready_at, decided_at, rh, bid),
                    )

            canonical = ledger.compute_metrics(rh)
            ro_proj = read_bounty_attention_multi([repo], agent_lens_home=home)
            self.assertTrue(ro_proj["ok"])
            self.assertEqual(ro_proj["metrics"], canonical)
            # 1 purged, 2 mergedEver -> purgeRatio = 1/3 = 33.3% (canonical denominator = purged + mergedEver)
            self.assertIsInstance(ro_proj["metrics"]["purgeRatioPct"], float)
            self.assertIsInstance(ro_proj["metrics"]["revertRatePct"], float)

    def test_wal_concurrent_writer_and_readonly_attention_snapshot_consistency(self) -> None:
        """M1 regression: read-only SQLite opener sees concurrent WAL commits without errors or stale immutable reads."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "lens-home"
            _init_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)
            errors: list[str] = []

            def _writer() -> None:
                for i in range(15):
                    try:
                        ledger.create_bounty(
                            repo_hash=rh, repo_path=str(repo), bounty_id=f"wal-item-{i}",
                            bounty_file=str(repo / ".bounties" / f"wal-item-{i}.bounty.md"),
                            title=f"WAL item {i}", mode="deliver", status="PAUSED",
                            max_strikes=2, objective="wal test", hard_invariants=[],
                        )
                    except Exception as exc:
                        errors.append(f"write:{exc}")

            t = threading.Thread(target=_writer)
            t.start()
            seen_counts = []
            for _ in range(15):
                res = read_bounty_attention_multi([repo], agent_lens_home=home)
                if not res["ok"]:
                    errors.append(f"read:{res.get('error')}")
                else:
                    seen_counts.append(len(res["items"]))
            t.join(timeout=10.0)
            self.assertEqual(errors, [])

            final_res = read_bounty_attention_multi([repo], agent_lens_home=home)
            self.assertTrue(final_res["ok"])
            self.assertEqual(len(final_res["items"]), 15)

    def test_multi_repo_duplicate_ids_require_scoped_identity_and_reject_races(self) -> None:
        """B3 regression: duplicate IDs rejected when ambiguous; repo-scoped items enforce revision and status lock."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            code_root = root / "code"
            repo_a = code_root / "person" / "repo-a"
            repo_b = code_root / "person" / "repo-b"
            home = root / "lens-home"
            _init_repo(repo_a)
            _init_repo(repo_b)

            for rp in (repo_a, repo_b):
                create_and_run_bounty(
                    rp,
                    bounty_id="shared-id-001",
                    mode="deliver",
                    objective="Modify app.py",
                    run_sync=True,
                    agent_lens_home=home,
                    runner_cmd="python3 -c \"open('app.py','a').write('# ok\\n')\"",
                )

            res = read_bounty_attention_multi([repo_a, repo_b], agent_lens_home=home)
            self.assertEqual(len(res["items"]), 2)
            by_repo_name = {it["repoName"]: it for it in res["items"]}

            # 1a. Bare bountyIds on consequential HTTP batch terminate MUST fail with 400 reviewed_state_required (R1)
            store = SessionStore(home_dir=root / "home", code_root=code_root)
            st_bare, hdrs_bare, raw_bare = dispatch_request(
                "POST",
                "/api/bounties/inbox/batch",
                store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=json.dumps({"bountyIds": ["shared-id-001"], "action": "terminate"}).encode("utf-8"),
                repo_path=repo_a,
                agent_lens_home=home,
            )
            self.assertEqual(st_bare, 400, raw_bare.decode("utf-8"))
            self.assertEqual(json.loads(raw_bare.decode("utf-8"))["error"], "reviewed_state_required")
            self.assertNotIn("Access-Control-Allow-Origin", hdrs_bare)

            # 1b. Structured item omitting repoId/repoPath for duplicate ID MUST fail with 409 ambiguous_bounty_id
            item_a = by_repo_name["repo-a"]
            st_amb, hdrs_amb, raw_amb = dispatch_request(
                "POST",
                "/api/bounties/inbox/batch",
                store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=json.dumps({
                    "action": "terminate",
                    "items": [{
                        "bountyId": "shared-id-001",
                        "attentionId": item_a["attentionId"],
                        "expectedRevision": item_a["revision"],
                        "expectedStatus": "READY_TO_MERGE",
                    }],
                }).encode("utf-8"),
                repo_path=repo_a,
                agent_lens_home=home,
            )
            self.assertEqual(st_amb, 409, raw_amb.decode("utf-8"))
            self.assertEqual(json.loads(raw_amb.decode("utf-8"))["error"], "ambiguous_bounty_id")
            self.assertNotIn("Access-Control-Allow-Origin", hdrs_amb)

            # 2. Stale expectedRevision MUST be rejected without mutating either repository
            stale_out = resolve_attention_inbox_batch(
                repo_a,
                items=[{
                    "repoId": item_a["repoId"],
                    "bountyId": "shared-id-001",
                    "attentionId": item_a["attentionId"],
                    "expectedRevision": "stale-rev-0000",
                    "expectedStatus": "READY_TO_MERGE",
                }],
                action="terminate",
                agent_lens_home=home,
            )
            self.assertFalse(stale_out["ok"])
            self.assertEqual(stale_out["results"][0]["error"], "revision_conflict")
            self.assertEqual(stale_out["results"][0]["repoId"], item_a["repoId"])

            # 3. Direct purge TOCTOU check: reviewed status PAUSED cannot purge a READY_TO_MERGE or RUNNING task
            with self.assertRaises(InvalidStateError) as cm:
                purge_bounty(repo_a, "shared-id-001", agent_lens_home=home, expected_statuses=("PAUSED",))
            self.assertEqual(cm.exception.code, "bounty_state_changed")

            # 4. Valid repo-scoped batch terminate mutates ONLY repo-a and leaves repo-b untouched
            st_ok, _, raw_ok = dispatch_request(
                "POST",
                "/api/bounties/inbox/batch",
                store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=json.dumps({
                    "action": "terminate",
                    "items": [{
                        "repoId": item_a["repoId"],
                        "repoPath": item_a["repoPath"],
                        "bountyId": "shared-id-001",
                        "attentionId": item_a["attentionId"],
                        "expectedRevision": item_a["revision"],
                        "expectedStatus": "READY_TO_MERGE",
                    }],
                }).encode("utf-8"),
                repo_path=repo_a,
                agent_lens_home=home,
            )
            self.assertEqual(st_ok, 200, raw_ok.decode("utf-8"))
            body_ok = json.loads(raw_ok.decode("utf-8"))
            self.assertTrue(body_ok["ok"])
            self.assertEqual(body_ok["results"][0]["repoId"], item_a["repoId"])

            after = read_bounty_attention_multi([repo_a, repo_b], agent_lens_home=home)
            self.assertEqual(len(after["items"]), 1)
            self.assertEqual(after["items"][0]["repoName"], "repo-b")

    def test_attention_real_endpoint_and_mock_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            _init_repo(repo)
            store = SessionStore(home_dir=root / "home", code_root=root)
            lens_home = root / "fresh-lens"

            # Non-mock real GET /api/attention succeeds read-only without creating lens_home
            st_live, hdrs_live, raw_live = dispatch_request(
                "GET",
                "/api/attention",
                store,
                host="127.0.0.1:4318",
                repo_path=repo,
                mock_only=False,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_live, 200)
            self.assertNotIn("Access-Control-Allow-Origin", hdrs_live)
            self.assertTrue(json.loads(raw_live.decode("utf-8"))["ok"])
            self.assertFalse(lens_home.exists())

            # Mock-only gating
            st_forbid, _, _ = dispatch_request(
                "GET", "/api/attention?mockState=ready_race", store,
                host="127.0.0.1:4318", mock_only=False, agent_lens_home=lens_home,
            )
            self.assertEqual(st_forbid, 403)

            # Mock contract: blocked_long_error derives dlv-blocked-001 (NOT dlv-ready-001)
            st_blk, _, raw_blk = dispatch_request(
                "GET", "/api/attention?mockState=blocked_long_error", store,
                host="127.0.0.1:4318", mock_only=True, agent_lens_home=lens_home,
            )
            self.assertEqual(st_blk, 200)
            blk_ids = [it["id"] for it in json.loads(raw_blk.decode("utf-8"))["items"]]
            self.assertIn("dlv-blocked-001", blk_ids)
            self.assertNotIn("dlv-ready-001", blk_ids)

            # Mock contract: invalid mockState returns 400 (no unhandled exception)
            st_bad_ms, _, raw_bad_ms = dispatch_request(
                "GET", "/api/attention?mockState=totally_invalid", store,
                host="127.0.0.1:4318", mock_only=True, agent_lens_home=lens_home,
            )
            self.assertEqual(st_bad_ms, 400)
            self.assertEqual(json.loads(raw_bad_ms.decode("utf-8"))["error"], "invalid_mock_state")

            # Mock contract: missing mock session & bounty postmortem return clean 404
            st_ms404, _, raw_ms404 = dispatch_request(
                "GET", "/api/postmortem/draft?kind=session&id=does-not-exist", store,
                host="127.0.0.1:4318", mock_only=True,
            )
            self.assertEqual(st_ms404, 404)
            self.assertEqual(json.loads(raw_ms404.decode("utf-8"))["error"], "session_not_found")

            st_mb404, _, raw_mb404 = dispatch_request(
                "GET", "/api/postmortem/draft?kind=bounty&id=does-not-exist", store,
                host="127.0.0.1:4318", mock_only=True,
            )
            self.assertEqual(st_mb404, 404)
            self.assertEqual(json.loads(raw_mb404.decode("utf-8"))["error"], "bounty_not_found")

            # Mock parity: mock bounty postmortem citation includes repoId just like production
            st_mbok, _, raw_mbok = dispatch_request(
                "GET", "/api/postmortem/draft?kind=bounty&id=dlv-ready-001", store,
                host="127.0.0.1:4318", mock_only=True,
            )
            self.assertEqual(st_mbok, 200)
            mb_data = json.loads(raw_mbok.decode("utf-8"))
            self.assertIn("bounty://deadbeef0001/dlv-ready-001#", mb_data["citations"][0]["ref"])

    def test_r1_running_task_with_residual_cb_incident_cannot_be_batch_terminated(self) -> None:
        """R1 regression: RUNNING task with residual open circuit-breaker incident must NEVER be terminated by inbox batch."""
        from lens_data.bounty.inbox import create_attention_item, resolve_inbox_batch

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)
            ledger.create_bounty(
                repo_hash=rh, repo_path=str(repo), bounty_id="run-cb-001",
                bounty_file=str(repo / ".bounties" / "run-cb-001.bounty.md"),
                title="Active run", mode="deliver", status="RUNNING",
                max_strikes=2, objective="work", hard_invariants=[],
            )
            att_run = create_attention_item(
                ledger, rh, "run-cb-001",
                category="circuit_breaker_high_risk", severity="critical",
                rule_id="cb_sensitive_path_unrequested", title="Residual incident",
                detail="Residual", evidence={"files": [".env"]},
            )
            from lens_data.bounty.inbox import compute_attention_revision
            run_row = ledger.get_bounty(rh, "run-cb-001")
            assert run_row is not None
            run_rev = compute_attention_revision(
                rh, run_row, attention_id=att_run["attentionId"],
                rule_id="cb_sensitive_path_unrequested", evidence_json=json.dumps({"files": [".env"]}),
            )
            term_called: list[str] = []
            out = resolve_inbox_batch(
                ledger, rh,
                items=[{
                    "bountyId": "run-cb-001",
                    "attentionId": att_run["attentionId"],
                    "expectedRevision": run_rev,
                    "expectedStatus": "RUNNING",
                }],
                action="terminate",
                on_approve=lambda b, _c: {"b": b},
                on_retry=lambda b, _c: {"b": b},
                on_terminate=lambda b, _c: (term_called.append(b) or {"b": b}),
                on_merge=lambda b, _c: {"b": b},
            )
            self.assertFalse(out["ok"])
            self.assertEqual(out["results"][0]["error"], "action_not_allowed")
            self.assertEqual(term_called, [])

    def test_r3_slow_merge_rebase_aborts_if_bounty_modified_mid_verification(self) -> None:
        """R3 regression: slow rebase merge path revalidates head_commit and revision before finalizing merge."""
        from lens_data.bounty.engine import merge_bounty

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            marker = root / "gate_running.flag"
            gate_script = root / "slow_gate.py"
            gate_script.write_text(
                "import pathlib, time\n"
                f"m = pathlib.Path({str(marker)!r})\n"
                "if m.exists():\n"
                "    time.sleep(0.35)\n",
                encoding="utf-8",
            )
            _init_repo(repo, gate_cmd=f"{sys.executable} {gate_script}")
            res = create_and_run_bounty(
                repo, bounty_id="race-merge-001", mode="deliver", objective="Edit app.py",
                run_sync=True, agent_lens_home=home,
                runner_cmd="python3 -c \"open('app.py','a').write('# v1\\n')\"",
            )
            self.assertEqual(res["bounty"]["status"], "READY_TO_MERGE")

            # Advance main repo HEAD so merge_bounty takes the slow rebase + re-verify path
            (repo / "other.txt").write_text("main moved\n", encoding="utf-8")
            subprocess.run(["git", "add", "other.txt"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "advance main"], cwd=str(repo), check=True)

            # Enable slow gate and mutate bounty row mid-verification (simulating reopen + re-ready with new commit)
            marker.write_text("1", encoding="utf-8")
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)

            def _mutate_mid_gate() -> None:
                time.sleep(0.12)
                ledger.update_bounty(rh, "race-merge-001", head_commit="deadbeef" * 5, strikes=2)

            mt = threading.Thread(target=_mutate_mid_gate)
            mt.start()
            with self.assertRaises(InvalidStateError) as cm:
                merge_bounty(repo, "race-merge-001", agent_lens_home=home)
            mt.join(timeout=5.0)
            self.assertEqual(cm.exception.code, "revision_conflict")

    def test_m1_cleanly_closed_wal_db_in_readonly_dir_creates_zero_sidecars(self) -> None:
        """M1 regression: cleanly closed WAL DB with absent -wal/-shm opens cleanly without creating sidecars."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)
            ledger.create_bounty(
                repo_hash=rh, repo_path=str(repo), bounty_id="ro-idle-001",
                bounty_file=str(repo / ".bounties" / "ro-idle-001.bounty.md"),
                title="Idle DB", mode="deliver", status="PAUSED",
                max_strikes=2, objective="idle", hard_invariants=[],
            )
            # Cleanly checkpoint & remove -wal/-shm sidecars, then make directory read-only
            with ledger._connect() as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            for sfx in ("-wal", "-shm"):
                sp = pathlib.Path(str(ledger.db_path) + sfx)
                if sp.exists():
                    sp.unlink()
            before_files = sorted(p.name for p in home.iterdir())
            self.assertEqual(before_files, ["ledger.db"])
            home.chmod(0o500)
            try:
                res = read_bounty_attention_multi([repo], agent_lens_home=home)
                self.assertTrue(res["ok"], res.get("error"))
                self.assertEqual(len(res["items"]), 1)
                self.assertEqual(sorted(p.name for p in home.iterdir()), ["ledger.db"])
            finally:
                home.chmod(0o700)

    def test_m4_newer_historical_failure_beats_older_recent_live_tool_end(self) -> None:
        """M4 regression: historical failure recorded after a live tool_end MUST surface instead of being hidden."""
        from unittest import mock
        from lens_data.attention import build_attention_projection
        from lens_data.live_emit import emit_pending_event
        from lens_data.live_inbox import consume_live_inbox
        from lens_data.schema import ts_to_iso

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "lens-home"
            store = SessionStore(home_dir=root / "u_home", code_root=root / "code")
            now_ts = time.time()
            live_ev = {
                "version": 1,
                "observationId": "obs_m4_live_1",
                "source": "claude_hook",
                "sourceInstance": "claude_hook",
                "sessionKey": "sess-m4-race",
                "eventType": "tool_end",
                "occurredAt": ts_to_iso(now_ts - 30.0),
                "cwd": str(root),
                "summary": "tool finished",
            }
            emit_pending_event(live_ev, home_override=str(home))
            self.assertEqual(consume_live_inbox(agent_lens_home=home)["ingested"], 1)

            fake_feed = {
                "sessions": [{
                    "id": "claude:sess-m4-race",
                    "sourceApp": "claude",
                    "title": "Failing session",
                    "workspaceLabel": "repo",
                    "lastModifiedIso": ts_to_iso(now_ts - 10.0),
                    "activity": {
                        "state": "failure",
                        "streak": 2,
                        "failures": 2,
                        "latestFailure": {"tool": "Bash", "result": "error", "code": 1, "ts": ts_to_iso(now_ts - 10.0)},
                    },
                }]
            }
            with mock.patch("lens_data.attention.recent_sessions", return_value=fake_feed):
                proj = build_attention_projection(store, allowed_repos=(), agent_lens_home=home)
            self.assertEqual(proj["counts"]["totalAttention"], 1)
            self.assertEqual(proj["counts"]["reviewRequired"], 1)
            self.assertEqual(proj["items"][0]["attention"], "review_required")
            self.assertEqual(proj["items"][0]["execution"], "failed")

    def test_r1_r3_r5_m1_round3_evidence_binding_and_wal_snapshot(self) -> None:
        """R1 + R3 + R5 + M1 regressions: no row-rev fallback, exact live-* ID, empty-evidence fail-closed, mid-read WAL retry."""
        from lens_data.bounty.engine import merge_bounty
        from lens_data.bounty.inbox import compute_attention_revision, compute_bounty_row_revision, create_attention_item, resolve_inbox_batch
        from lens_data.bounty.models import InvalidStateError
        from lens_data.live_inbox import with_readonly_sqlite_snapshot

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)
            ledger.create_bounty(
                repo_hash=rh, repo_path=str(repo), bounty_id="r1-bind-001",
                bounty_file=str(repo / ".bounties" / "r1-bind-001.bounty.md"),
                title="Paused CB", mode="deliver", status="PAUSED",
                max_strikes=2, objective="work", hard_invariants=[],
            )
            att = create_attention_item(
                ledger, rh, "r1-bind-001",
                category="circuit_breaker_high_risk", severity="critical",
                rule_id="cb_dangerous_shell_cmd", title="Danger cmd",
                detail="rm -rf", evidence={"signature": "sig-1", "matched": "rm -rf /tmp/a"},
            )
            row = ledger.get_bounty(rh, "r1-bind-001")
            assert row is not None
            row_rev = compute_bounty_row_revision(rh, row)
            attn_rev = compute_attention_revision(
                rh, row, attention_id=att["attentionId"],
                rule_id="cb_dangerous_shell_cmd",
                evidence_json=json.dumps({"signature": "sig-1", "matched": "rm -rf /tmp/a"}),
            )

            # 0. R1 default entry-point enforcement: bare bounty_ids, attentionId-without-revision, and direct purge without revision all fail closed!
            from lens_data.bounty.engine import purge_bounty
            from lens_data.bounty.models import BountyError
            with self.assertRaises(BountyError) as cm_bare:
                resolve_attention_inbox_batch(repo, bounty_ids=["r1-bind-001"], action="terminate", agent_lens_home=home)
            self.assertEqual(cm_bare.exception.code, "reviewed_state_required")

            res_no_rev = resolve_attention_inbox_batch(
                repo,
                items=[{"bountyId": "r1-bind-001", "attentionId": att["attentionId"], "expectedStatus": "PAUSED"}],
                action="terminate",
                agent_lens_home=home,
            )
            self.assertFalse(res_no_rev["ok"])
            self.assertEqual(res_no_rev["results"][0]["error"], "reviewed_state_required")

            with self.assertRaises(InvalidStateError) as cm_purge_nr:
                purge_bounty(repo, "r1-bind-001", agent_lens_home=home, expected_attention_id=att["attentionId"])
            self.assertEqual(cm_purge_nr.exception.code, "reviewed_state_required")

            # 1. R1: Row-only revision MUST be rejected when attention item exists
            called: list[str] = []
            res_row_rev = resolve_inbox_batch(
                ledger, rh,
                items=[{"bountyId": "r1-bind-001", "attentionId": att["attentionId"], "expectedRevision": row_rev, "expectedStatus": "PAUSED"}],
                action="terminate",
                on_approve=lambda b, _c: {"b": b},
                on_retry=lambda b, _c: {"b": b},
                on_terminate=lambda b, _c: (called.append(b) or {"b": b}),
                on_merge=lambda b, _c: {"b": b},
            )
            self.assertFalse(res_row_rev["ok"])
            self.assertEqual(res_row_rev["results"][0]["error"], "revision_conflict")
            self.assertEqual(called, [])

            # 2. R1: Incorrect synthetic live-WRONG and superseded live-r1-bind-001 MUST be rejected
            for bad_aid, exp_err in (("live-WRONG", "attention_item_not_found"), ("live-r1-bind-001", "attention_item_superseded")):
                res_bad = resolve_inbox_batch(
                    ledger, rh,
                    items=[{"bountyId": "r1-bind-001", "attentionId": bad_aid, "expectedRevision": attn_rev, "expectedStatus": "PAUSED"}],
                    action="terminate",
                    on_approve=lambda b, _c: {"b": b},
                    on_retry=lambda b, _c: {"b": b},
                    on_terminate=lambda b, _c: (called.append(b) or {"b": b}),
                    on_merge=lambda b, _c: {"b": b},
                )
                self.assertFalse(res_bad["ok"])
                self.assertEqual(res_bad["results"][0]["error"], exp_err)
                self.assertEqual(called, [])

            # 3. R5: Empty-evidence scoped rule MUST fail closed with missing_ack_evidence (no blanket rule exemption)
            att_empty = create_attention_item(
                ledger, rh, "r1-bind-001",
                category="circuit_breaker_high_risk", severity="critical",
                rule_id="cb_dangerous_shell_cmd", title="Missing evidence",
                detail="No sig", evidence={},
            )
            empty_rev = compute_attention_revision(
                rh, row, attention_id=att_empty["attentionId"],
                rule_id="cb_dangerous_shell_cmd", evidence_json="{}",
            )
            res_empty = resolve_inbox_batch(
                ledger, rh,
                items=[{"bountyId": "r1-bind-001", "attentionId": att_empty["attentionId"], "expectedRevision": empty_rev, "expectedStatus": "PAUSED"}],
                action="approve",
                risk_acknowledge=True,
                on_approve=lambda b, _c: (called.append(b) or {"b": b}),
                on_retry=lambda b, _c: {"b": b},
                on_terminate=lambda b, _c: {"b": b},
                on_merge=lambda b, _c: {"b": b},
            )
            self.assertFalse(res_empty["ok"])
            self.assertEqual(res_empty["results"][0]["error"], "missing_ack_evidence")
            self.assertEqual(called, [])

            # 4. R3: Evidence-only mutation during slow merge verification aborts merge even when row_rev was supplied
            repo_m = root / "repo_m"
            home_m = root / "home_m"
            marker = root / "slow_ev.flag"
            gate_script = root / "slow_ev_gate.py"
            gate_script.write_text(
                f"import pathlib, time\nif pathlib.Path({str(marker)!r}).exists():\n    time.sleep(0.35)\n",
                encoding="utf-8",
            )
            _init_repo(repo_m, gate_cmd=f"{sys.executable} {gate_script}")
            res_m = create_and_run_bounty(
                repo_m, bounty_id="ev-merge-001", mode="deliver", objective="Edit app.py",
                run_sync=True, agent_lens_home=home_m,
                runner_cmd="python3 -c \"open('app.py','a').write('# v1\\n')\"",
            )
            self.assertEqual(res_m["bounty"]["status"], "READY_TO_MERGE")
            (repo_m / "main_moved.txt").write_text("moved\n", encoding="utf-8")
            subprocess.run(["git", "add", "main_moved.txt"], cwd=str(repo_m), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "advance main"], cwd=str(repo_m), check=True)

            led_m = BountyLedger(home_m)
            rh_m = compute_repo_hash(repo_m)
            att_m = create_attention_item(
                led_m, rh_m, "ev-merge-001",
                category="ready_for_decision", severity="normal",
                rule_id="ready_review", title="Ready", detail="v1", evidence={"files": ["app.py"]},
            )
            row_m = led_m.get_bounty(rh_m, "ev-merge-001")
            assert row_m is not None
            row_rev_m = compute_bounty_row_revision(rh_m, row_m)
            marker.write_text("1", encoding="utf-8")

            def _mutate_evidence_only() -> None:
                time.sleep(0.1)
                with led_m._tx_immediate() as conn:
                    conn.execute(
                        "UPDATE attention_items SET evidence_json = ? WHERE repo_hash = ? AND attention_id = ?",
                        (json.dumps({"files": ["app.py", ".env"]}), rh_m, att_m["attentionId"]),
                    )

            t_mut = threading.Thread(target=_mutate_evidence_only)
            t_mut.start()
            try:
                with self.assertRaises(InvalidStateError) as cm_ev:
                    merge_bounty(repo_m, "ev-merge-001", agent_lens_home=home_m, expected_revision=row_rev_m)
                self.assertEqual(cm_ev.exception.code, "revision_conflict")
            finally:
                t_mut.join(timeout=5.0)

            # 5. M1: Writer starting mid-immutable snapshot invalidates stale read and retries cleanly on mode=ro
            wal_db = root / "mid_race.db"
            w0 = sqlite3.connect(str(wal_db))
            w0.execute("PRAGMA journal_mode=WAL;")
            w0.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
            w0.execute("INSERT INTO kv VALUES ('x', 'before')")
            w0.commit()
            w0.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            w0.close()
            for sfx in ("-wal", "-shm"):
                sp = pathlib.Path(str(wal_db) + sfx)
                if sp.exists():
                    sp.unlink()
            # Confirm sidecars are absent initially so snapshot tries immutable=1 first
            self.assertFalse(pathlib.Path(str(wal_db) + "-wal").exists())

            writer_conn_holder: list[sqlite3.Connection] = []
            calls = [0]

            def _racing_reader(conn: sqlite3.Connection) -> str:
                calls[0] += 1
                val = str(conn.execute("SELECT v FROM kv WHERE k = 'x'").fetchone()[0])
                if calls[0] == 1:
                    # Simulate a concurrent WAL writer opening and committing mid-immutable read
                    wc = sqlite3.connect(str(wal_db))
                    wc.execute("UPDATE kv SET v = 'after' WHERE k = 'x'")
                    wc.commit()
                    writer_conn_holder.append(wc)
                return val

            try:
                exists_r, result_r = with_readonly_sqlite_snapshot(wal_db, _racing_reader)
                self.assertTrue(exists_r)
                self.assertEqual(calls[0], 2, "Snapshot MUST discard invalidated immutable read and retry under mode=ro")
                self.assertEqual(result_r, "after")
            finally:
                for wc in writer_conn_holder:
                    wc.close()

    def test_optional_matter_code_linkage_roundtrip_api_bundle_and_attention(self) -> None:
        from lens_data.bounty.bundle import import_bounty_bundle, preflight_bounty_bundle
        from lens_data.bounty.models import BountyParseError, parse_bounty_markdown, render_bounty_markdown

        # 1. Markdown frontmatter parse/render round-trip + normalization + invalid rejection
        md = "---\nid: mc-md-1\nmode: deliver\nmatter_code: M-A1B2\n---\n\n## Objective\nLink task to matter.\n"
        spec = parse_bounty_markdown(md)
        self.assertEqual(spec.matter_code, "m-a1b2")
        rendered = render_bounty_markdown(spec)
        self.assertIn("matter_code: m-a1b2", rendered)
        self.assertEqual(parse_bounty_markdown(rendered).matter_code, "m-a1b2")
        with self.assertRaises(BountyParseError):
            parse_bounty_markdown("---\nid: mc-bad\nmode: deliver\nmatter_code: ../escape\n---\n## Objective\nBad\n")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "lens-home"
            _init_repo(repo)
            store = SessionStore(home_dir=root, code_root=root, global_agents_dir=root / ".agents", gemini_dir=root / ".gemini")

            # 2. Legacy DB without matter_code column migrates cleanly
            home.mkdir(parents=True, exist_ok=True)
            legacy_db = home / "ledger.db"
            con = sqlite3.connect(str(legacy_db))
            con.execute(
                """CREATE TABLE bounties (
                    id TEXT NOT NULL, repo_hash TEXT NOT NULL, repo_path TEXT NOT NULL, bounty_file TEXT NOT NULL,
                    title TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL,
                    strikes INTEGER NOT NULL DEFAULT 0, max_strikes INTEGER NOT NULL DEFAULT 2,
                    branch_name TEXT NOT NULL DEFAULT '', worktree_path TEXT NOT NULL DEFAULT '',
                    base_commit TEXT NOT NULL DEFAULT '', head_commit TEXT NOT NULL DEFAULT '', merge_commit_sha TEXT,
                    summary_line TEXT NOT NULL DEFAULT '', objective TEXT NOT NULL DEFAULT '',
                    hard_invariants_json TEXT NOT NULL DEFAULT '[]', last_gate_report_json TEXT,
                    impossible_archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY (repo_hash, id)
                )"""
            )
            con.commit()
            con.close()
            ledger = BountyLedger(home)
            with ledger._connect() as conn:
                cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(bounties)").fetchall()}
            self.assertIn("matter_code", cols)

            # 3. POST /api/bounties rejects invalid matterCode (400) and persists valid matterCode
            for bad_val in (123, True, "../bad", "bad/slash"):
                st_bad, _h, body_bad = dispatch_request(
                    "POST", "/api/bounties", store=store, repo_path=repo, agent_lens_home=home,
                    body=json.dumps({
                        "mode": "deliver", "objective": "Bad matterCode", "matterCode": bad_val,
                        "launchMode": "open_app",
                    }).encode("utf-8"),
                )
                self.assertEqual(st_bad, 400, f"Expected 400 for matterCode={bad_val!r}: {body_bad!r}")

            st_ok, _h, body_ok = dispatch_request(
                "POST", "/api/bounties", store=store, repo_path=repo, agent_lens_home=home,
                body=json.dumps({
                    "id": "mc-api-1", "mode": "deliver", "objective": "Track matter work",
                    "matterCode": "M-F00D", "launchMode": "open_app",
                }).encode("utf-8"),
            )
            self.assertEqual(st_ok, 200, body_ok.decode("utf-8"))
            created_card = json.loads(body_ok.decode("utf-8"))["bounty"]
            self.assertEqual(created_card["matterCode"], "m-f00d")

            # Verify GET /api/bounties, /inspect, /inbox, and /api/attention all surface matterCode
            st_ls, _h, body_ls = dispatch_request("GET", "/api/bounties", store=store, repo_path=repo, agent_lens_home=home)
            self.assertEqual(st_ls, 200)
            by_id = {b["id"]: b for b in json.loads(body_ls.decode("utf-8"))["bounties"]}
            self.assertEqual(by_id["mc-api-1"]["matterCode"], "m-f00d")

            st_in, _h, body_in = dispatch_request("GET", "/api/bounties/mc-api-1/inspect", store=store, repo_path=repo, agent_lens_home=home)
            self.assertEqual(st_in, 200)
            self.assertEqual(json.loads(body_in.decode("utf-8"))["matterCode"], "m-f00d")

            st_ib, _h, body_ib = dispatch_request("GET", "/api/bounties/inbox", store=store, repo_path=repo, agent_lens_home=home)
            self.assertEqual(st_ib, 200)
            ib_items = {it["bountyId"]: it for it in json.loads(body_ib.decode("utf-8"))["items"]}
            self.assertEqual(ib_items["mc-api-1"]["matterCode"], "m-f00d")

            st_att, _h, body_att = dispatch_request(
                "GET", "/api/attention", store=store,
                host="127.0.0.1:4318", origin="http://127.0.0.1:4318",
                repo_path=repo, agent_lens_home=home,
            )
            self.assertEqual(st_att, 200)
            att_bounties = {it["bountyId"]: it for it in json.loads(body_att.decode("utf-8"))["items"] if it.get("kind") == "bounty"}
            self.assertEqual(att_bounties["mc-api-1"]["matterCode"], "m-f00d")

            # 4. Bundle preflight + paused import + DAG preserve matterCode
            bundle_json = json.dumps({
                "version": 1,
                "tasks": [
                    {"id": "mc-bundle-1", "mode": "deliver", "objective": "Bundle task", "matterCode": "M-BEEF"},
                ],
            })
            pf = preflight_bounty_bundle(bundle_json, default_repo=repo, allowed_repos=[repo], agent_lens_home=home)
            self.assertEqual(pf["tasks"][0]["matterCode"], "m-beef")
            imp = import_bounty_bundle(
                bundle_json, default_repo=repo, allowed_repos=[repo], agent_lens_home=home, paused_only=True,
            )
            self.assertTrue(imp["ok"])
            self.assertEqual(imp["bounties"][0]["matterCode"], "m-beef")


if __name__ == "__main__":
    unittest.main()
