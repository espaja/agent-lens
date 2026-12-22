#!/usr/bin/env python3
"""Stress tests for concurrency leases, wall-clock drift immunity, fencing tokens, and SIGKILL recovery."""

from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.bounty.leases import (  # noqa: E402
    claim_lease,
    fenced_update_bounty,
    get_boot_id,
    mono_now,
    reap_dead_leases,
    release_lease,
    renew_lease,
)
from lens_data.bounty.ledger import BountyLedger, build_heartbeat_from_row  # noqa: E402
from lens_data.bounty.models import (  # noqa: E402
    LeaseContentionError,
    LeaseFencedError,
    compute_repo_hash,
)


def _seed_bounty(ledger: BountyLedger, repo: pathlib.Path, bounty_id: str, *, status: str = "PENDING") -> str:
    rh = compute_repo_hash(repo)
    ledger.create_bounty(
        repo_hash=rh,
        repo_path=str(repo),
        bounty_id=bounty_id,
        bounty_file=str(repo / ".bounties" / f"{bounty_id}.bounty.md"),
        title=f"Lease test {bounty_id}",
        mode="deliver",
        status=status,
        max_strikes=2,
        objective="Verify concurrency lease invariants",
        hard_invariants=("Zero double claims",),
    )
    return rh


class TestConcurrencyLeases(unittest.TestCase):
    def test_high_concurrency_claim_contention_zero_double_claim(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            repo.mkdir()
            home = root / "home"
            ledger = BountyLedger(home)
            rh = _seed_bounty(ledger, repo, "race-001", status="PENDING")

            barrier = threading.Barrier(16)
            winners = []
            contended = []
            other_errors = []
            guard = threading.Lock()

            def _contend(_idx: int) -> None:
                barrier.wait()
                try:
                    handle = claim_lease(
                        ledger,
                        rh,
                        "race-001",
                        allowed_statuses=("PENDING",),
                        ttl_sec=60,
                    )
                    with guard:
                        winners.append(handle)
                except LeaseContentionError as exc:
                    with guard:
                        contended.append(exc)
                except Exception as exc:
                    with guard:
                        other_errors.append(exc)

            with ThreadPoolExecutor(max_workers=16) as pool:
                list(pool.map(_contend, range(16)))

            try:
                self.assertEqual(len(other_errors), 0, f"Unexpected errors: {other_errors}")
                self.assertEqual(len(winners), 1, f"Expected strictly 1 winner, got {len(winners)}")
                self.assertEqual(len(contended), 15)
                row = ledger.get_bounty(rh, "race-001")
                self.assertIsNotNone(row)
                assert row is not None
                self.assertEqual(row["status"], "RUNNING")
                self.assertEqual(int(row["lease_epoch"]), winners[0].lease_epoch)
                self.assertEqual(row["active_lease_token"], winners[0].lease_token)
            finally:
                for h in winners:
                    release_lease(ledger, h)

    def test_wall_clock_drift_forward_and_backward_does_not_corrupt_lease_or_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            repo.mkdir()
            home = root / "home"
            ledger = BountyLedger(home)
            rh = _seed_bounty(ledger, repo, "drift-001", status="PENDING")

            base_mono = mono_now()
            cur_mono = [base_mono]

            # Claim with a wall clock wildly in the past (1999)
            handle = claim_lease(
                ledger,
                rh,
                "drift-001",
                allowed_statuses=("PENDING",),
                ttl_sec=30,
                mono_fn=lambda: cur_mono[0],
                now_iso_fn=lambda: "1999-01-01T00:00:00.000000Z",
            )
            try:
                # Wall clock jumps +30 years forward (2029), but monotonic only advanced +5s
                cur_mono[0] = base_mono + 5.0
                with self.assertRaises(LeaseContentionError):
                    claim_lease(
                        ledger,
                        rh,
                        "drift-001",
                        allowed_statuses=("PENDING", "RUNNING"),
                        ttl_sec=30,
                        mono_fn=lambda: cur_mono[0],
                        now_iso_fn=lambda: "2029-06-01T00:00:00.000000Z",
                    )

                # Heartbeat calculation uses monotonic clock (immune to 1999 vs 2099 wall clock!)
                row = ledger.get_bounty(rh, "drift-001")
                assert row is not None
                hb = build_heartbeat_from_row(row, now_ts=4_000_000_000.0, now_mono=base_mono + 12.0)
                self.assertIsNotNone(hb)
                assert hb is not None
                self.assertEqual(hb["elapsedSeconds"], 12)
                self.assertEqual(hb["idleSeconds"], 12)

                # Renew with backward wall-clock jump (1975) -> still succeeds & extends monotonic TTL
                renew_lease(
                    ledger,
                    handle,
                    ttl_sec=30,
                    mono_fn=lambda: base_mono + 25.0,
                    now_iso_fn=lambda: "1975-05-05T00:00:00.000000Z",
                )
                # At +40s (past original 30s, before renewed 55s), lease is STILL held!
                with self.assertRaises(LeaseContentionError):
                    claim_lease(
                        ledger,
                        rh,
                        "drift-001",
                        allowed_statuses=("PENDING", "RUNNING"),
                        ttl_sec=30,
                        mono_fn=lambda: base_mono + 40.0,
                    )
            finally:
                release_lease(ledger, handle)

    def test_fencing_token_blocks_stale_worker_after_ttl_takeover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            repo.mkdir()
            home = root / "home"
            ledger = BountyLedger(home)
            rh = _seed_bounty(ledger, repo, "fence-001", status="PENDING")

            t0 = mono_now()
            h1 = claim_lease(ledger, rh, "fence-001", ttl_sec=10, mono_fn=lambda: t0)
            try:
                # Worker 1 stalls past TTL; Worker 2 fences epoch 1 -> 2
                h2 = claim_lease(
                    ledger,
                    rh,
                    "fence-001",
                    allowed_statuses=("PENDING", "RUNNING"),
                    ttl_sec=30,
                    mono_fn=lambda: t0 + 15.0,
                )
                try:
                    self.assertEqual(h2.lease_epoch, h1.lease_epoch + 1)
                    # Stale Worker 1 tries to renew or mutate state -> MUST fail with LeaseFencedError!
                    with self.assertRaises(LeaseFencedError):
                        renew_lease(ledger, h1, mono_fn=lambda: t0 + 16.0)
                    with self.assertRaises(LeaseFencedError):
                        fenced_update_bounty(
                            ledger,
                            rh,
                            "fence-001",
                            lease_token=h1.lease_token,
                            lease_epoch=h1.lease_epoch,
                            status="GATE_BLOCKED",
                            summary_line="Corrupt state from zombie worker",
                        )
                    # Worker 2's fenced update succeeds cleanly
                    updated = fenced_update_bounty(
                        ledger,
                        rh,
                        "fence-001",
                        lease_token=h2.lease_token,
                        lease_epoch=h2.lease_epoch,
                        phase="gate",
                        summary_line="Healthy worker 2 progress",
                    )
                    self.assertEqual(updated["status"], "RUNNING")
                    self.assertEqual(updated["phase"], "gate")
                finally:
                    release_lease(ledger, h2)
            finally:
                h1.close()

    def test_random_sigkill_worker_leaves_zero_zombie_locks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            repo.mkdir()
            home = root / "home"
            ledger = BountyLedger(home)
            rh = _seed_bounty(ledger, repo, "kill-001", status="PENDING")

            ready_marker = root / "claimed.marker"
            worker_script = root / "lease_holder.py"
            worker_script.write_text(
                "import pathlib, sys, time\n"
                f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                "from lens_data.bounty.ledger import BountyLedger\n"
                "from lens_data.bounty.leases import claim_lease\n"
                f"ledger = BountyLedger(pathlib.Path({str(home)!r}))\n"
                f"h = claim_lease(ledger, {rh!r}, 'kill-001', ttl_sec=300)\n"
                f"pathlib.Path({str(ready_marker)!r}).write_text(str(h.lease_epoch), encoding='utf-8')\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )

            proc = subprocess.Popen(
                [sys.executable, str(worker_script)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 10.0
                while not ready_marker.is_file() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready_marker.is_file(), "Child worker failed to acquire lease")

                # While child is alive, another claimant MUST be blocked even with long TTL
                with self.assertRaises(LeaseContentionError):
                    claim_lease(ledger, rh, "kill-001", allowed_statuses=("PENDING", "RUNNING"), ttl_sec=60)

                # Deliver sudden SIGKILL (cannot run finally blocks!)
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)

            # Immediately after SIGKILL (despite 300s TTL!), kernel flock release allows instant reclaim
            h_new = claim_lease(ledger, rh, "kill-001", allowed_statuses=("PENDING", "RUNNING"), ttl_sec=60)
            try:
                self.assertGreaterEqual(h_new.lease_epoch, 2)
                row = ledger.get_bounty(rh, "kill-001")
                assert row is not None
                self.assertEqual(row["status"], "RUNNING")
                self.assertEqual(int(row["owner_pid"]), os.getpid())
            finally:
                release_lease(ledger, h_new)

    def test_boot_id_change_reaps_stale_lease(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            repo.mkdir()
            home = root / "home"
            ledger = BountyLedger(home)
            rh = _seed_bounty(ledger, repo, "reboot-001", status="PENDING")

            h = claim_lease(
                ledger,
                rh,
                "reboot-001",
                ttl_sec=600,
                boot_id_fn=lambda: "old-boot-uuid-1111",
            )
            try:
                reaped = reap_dead_leases(
                    ledger,
                    rh,
                    boot_id_fn=lambda: get_boot_id() + "-after-reboot",
                )
                self.assertEqual(len(reaped), 1)
                self.assertEqual(reaped[0]["id"], "reboot-001")
                row = ledger.get_bounty(rh, "reboot-001")
                assert row is not None
                self.assertEqual(row["status"], "GATE_BLOCKED")
            finally:
                h.close()


if __name__ == "__main__":
    unittest.main()
