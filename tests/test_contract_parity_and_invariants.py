#!/usr/bin/env python3
"""Automated verification of Repo Hygiene, Mock Isolation, Cross-Stack Contract Parity, and Bounded Liveness."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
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

from lens_data.bounty.engine import (  # noqa: E402
    _safe_kill_child_pgid,
    create_and_run_bounty,
    doctor_preflight,
    inspect_bounty,
    list_bounties_payload,
    merge_bounty,
    purge_bounty,
    repo_transition_lock,
)
from lens_data.bounty.mock_fixtures import (  # noqa: E402
    VALID_MOCK_STATES,
    get_mock_bounties_payload,
    get_mock_inspect_payload,
    get_mock_preflight_payload,
)
from lens_data.bounty.ledger import BountyLedger  # noqa: E402
from lens_data.bounty.models import (  # noqa: E402
    ALLOWED_STATUS_TRANSITIONS,
    BountyParseError,
    CONCRETE_EXECUTION_BACKENDS,
    GateReport,
    InvalidStateError,
    MAX_BOUNTY_STRIKES,
    ManifestError,
    VALID_EXECUTION_BACKENDS,
    VALID_MODES,
    VALID_STATUSES,
    compute_repo_hash,
    is_valid_status_transition,
    load_manifest,
    merge_protected_paths,
    parse_bounty_markdown,
    validate_status_transition,
)
from lens_data.bounty.runner import CommandResult  # noqa: E402
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402


def _parse_ts_union(ts_src: str, type_name: str) -> tuple[str, ...]:
    m = re.search(rf"export\s+type\s+{re.escape(type_name)}\s*=\s*([^;]+);", ts_src, re.MULTILINE)
    if not m:
        raise AssertionError(f"TypeScript union {type_name} not found")
    return tuple(re.findall(r'"([^"]+)"', m.group(1)))


def _parse_ts_interface_fields(ts_src: str, iface_name: str) -> set[str]:
    m = re.search(
        rf"export\s+interface\s+{re.escape(iface_name)}\s*\{{(.*?)\n\}}",
        ts_src,
        re.DOTALL,
    )
    if not m:
        raise AssertionError(f"TypeScript interface {iface_name} not found")
    fields: set[str] = set()
    for line in m.group(1).splitlines():
        fm = re.match(r"^\s*([A-Za-z0-9_]+)\??\s*:", line)
        if fm:
            fields.add(fm.group(1))
    return fields


def _init_git_repo(repo: pathlib.Path, *, gate_cmd: str = "python3 -c 'print(1)'") -> None:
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


class _FakeRunner:
    def __init__(self, result: CommandResult) -> None:
        self._result = result

    def run_shell(self, cmd: str, *, cwd: pathlib.Path, env: object = None, timeout_sec: float = 300.0) -> CommandResult:
        return self._result


class TestContractParityAndInvariants(unittest.TestCase):
    def test_cross_stack_contract_parity_python_and_typescript(self) -> None:
        ts_src = (REPO_ROOT / "web" / "src" / "types" / "bounty.ts").read_text(encoding="utf-8")

        self.assertEqual(set(_parse_ts_union(ts_src, "BountyMode")), set(VALID_MODES))
        self.assertEqual(set(_parse_ts_union(ts_src, "BountyExecutionBackend")), set(VALID_EXECUTION_BACKENDS))
        self.assertEqual(set(_parse_ts_union(ts_src, "ConcreteExecutionBackend")), set(CONCRETE_EXECUTION_BACKENDS))
        self.assertEqual(set(_parse_ts_union(ts_src, "BountyStatus")), set(VALID_STATUSES))

        sample_report = GateReport(
            bounty_id="b-1",
            strike=0,
            stage="merge_gate",
            passed=True,
            exit_code=0,
            reason="ok",
            command="./.harness/merge_gate.sh",
            duration_ms=10,
            diagnostics="",
            created_at="2026-12-03T00:00:00Z",
        ).to_dict()
        ts_gate_fields = _parse_ts_interface_fields(ts_src, "GateReport")
        self.assertEqual(set(sample_report.keys()), ts_gate_fields)

        # Verify merge_gate.sh writes canonical camelCase GateReport keys
        gate_sh = (REPO_ROOT / ".harness" / "merge_gate.sh").read_text(encoding="utf-8")
        for key in sample_report.keys():
            self.assertIn(f'"{key}":', gate_sh, f"merge_gate.sh missing canonical GateReport key {key!r}")

        # Verify BountyLogDrawer uses shared BountyInspectResponse (no stale local GateReport)
        drawer_src = (REPO_ROOT / "web" / "src" / "components" / "drawers" / "BountyLogDrawer.tsx").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("interface GateReport", drawer_src)
        self.assertIn("BountyInspectResponse", drawer_src)

        # Verify BountyListItem, BountyMetrics, BountyListResponse, and BountyInspectResponse parity
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_git_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)
            row = ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="parity-1",
                bounty_file=str(repo / ".bounties" / "parity-1.bounty.md"),
                title="Parity",
                mode="deliver",
                status="PENDING",
                max_strikes=2,
                objective="Parity check",
                hard_invariants=("Keep parity",),
            )
            self.assertEqual(set(ledger.to_public_card(row).keys()), _parse_ts_interface_fields(ts_src, "BountyListItem"))
            self.assertEqual(
                set(ledger.compute_metrics(rh).keys()),
                _parse_ts_interface_fields(ts_src, "BountyMetrics"),
            )
            self.assertEqual(
                set(list_bounties_payload(repo, agent_lens_home=home).keys()),
                _parse_ts_interface_fields(ts_src, "BountyListResponse"),
            )
            live_insp = inspect_bounty(repo, "parity-1", agent_lens_home=home)
            self.assertEqual(
                set(live_insp.keys()),
                _parse_ts_interface_fields(ts_src, "BountyInspectResponse"),
            )
            ts_handoff_fields = _parse_ts_interface_fields(ts_src, "BountyHandoffInfo")
            self.assertEqual(set(live_insp["handoff"].keys()), ts_handoff_fields)
            pf_live = doctor_preflight(repo, agent_lens_home=home)
            self.assertEqual(
                set(pf_live.keys()),
                _parse_ts_interface_fields(ts_src, "BountyPreflightResponse"),
            )
            ts_check_fields = _parse_ts_interface_fields(ts_src, "PreflightCheckItem")
            for chk in pf_live["checks"]:
                self.assertEqual(set(chk.keys()), ts_check_fields)
            pf_mock = get_mock_preflight_payload()
            self.assertEqual(
                set(pf_mock.keys()),
                _parse_ts_interface_fields(ts_src, "BountyPreflightResponse"),
            )
            for chk in pf_mock["checks"]:
                self.assertEqual(set(chk.keys()), ts_check_fields)
            ts_list_fields = _parse_ts_interface_fields(ts_src, "BountyListItem")
            ts_inspect_fields = _parse_ts_interface_fields(ts_src, "BountyInspectResponse")
            seen_mock_backends: set[str] = set()
            for state_name in VALID_MOCK_STATES:
                mock_list = get_mock_bounties_payload(state_name)
                for card in mock_list["bounties"]:
                    self.assertEqual(set(card.keys()), ts_list_fields, f"Mock card parity mismatch in {state_name}:{card['id']}")
                    seen_mock_backends.add(card["executionBackend"])
                    mock_insp = get_mock_inspect_payload(card["id"], state_name)
                    self.assertEqual(
                        set(mock_insp.keys()),
                        ts_inspect_fields,
                        f"Mock inspect parity mismatch for {card['id']}",
                    )
                    self.assertEqual(
                        set(mock_insp["handoff"].keys()),
                        ts_handoff_fields,
                        f"Mock handoff parity mismatch for {card['id']}",
                    )
            self.assertEqual(seen_mock_backends, set(CONCRETE_EXECUTION_BACKENDS))

    def test_mock_fixtures_unreachable_without_mock_only_and_excluded_from_release(self) -> None:
        server_src = (REPO_ROOT / "lens_data" / "server.py").read_text(encoding="utf-8")
        self.assertNotRegex(server_src, r"(?m)^from\s+\.bounty\.mock_fixtures\s+import")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_git_repo(repo)
            store = SessionStore(home_dir=root, code_root=root, global_agents_dir=root / ".agents", gemini_dir=root / ".gemini")

            for endpoint in (
                "/api/bounties?mockState=ready_race",
                "/api/bounties/dlv-ready-001/inspect?mockState=ready_race",
                "/api/snapshot?mockState=ready_race",
                "/api/manage/inventory?mockState=ready_race",
                "/api/bundle/export?mockState=ready_race",
                "/api/preview?path=%2Fmock%2Frepo%2FAGENTS.md&mockState=ready_race",
            ):
                st, _hdrs, body = dispatch_request(
                    "GET",
                    endpoint,
                    store=store,
                    repo_path=repo,
                    mock_only=False,
                    agent_lens_home=home,
                )
                self.assertEqual(st, 403, f"Expected 403 for {endpoint} when mock_only=False")
                self.assertEqual(json.loads(body.decode("utf-8"))["error"], "mock_mode_disabled")

            # Exercise the real packaging step without recursively starting the release gate.
            from scripts._package_host import install, stage_host
            stage_host(REPO_ROOT, home / "host")
            self.assertFalse((home / "host" / "lens_data" / "bounty" / "mock_fixtures.py").exists())
            self.assertTrue((home / "host" / "scripts" / "menubar.sh").is_file())
            self.assertTrue((home / "host" / "macos" / "BackreadMenuBar.swift").is_file())
            install(REPO_ROOT, home / "installed")
            self.assertTrue((home / "installed" / "host" / "scripts" / "menubar.sh").is_file())
            self.assertTrue((home / "installed" / "host" / "macos" / "BackreadMenuBar.swift").is_file())

    def test_bounded_liveness_stale_running_reconciled_and_failure_empty_diff_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_git_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)

            # 1. Orphaned RUNNING row with dead PID must reconcile to GATE_BLOCKED on list_bounties_payload
            ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="stale-dead-pid",
                bounty_file=str(repo / ".bounties" / "stale-dead-pid.bounty.md"),
                title="Orphaned run",
                mode="deliver",
                status="RUNNING",
                max_strikes=2,
                objective="Orphaned run",
                hard_invariants=("Never hang",),
                owner_pid=99999999,
            )
            payload = list_bounties_payload(repo, agent_lens_home=home)
            by_id = {b["id"]: b for b in payload["bounties"]}
            self.assertEqual(by_id["stale-dead-pid"]["status"], "GATE_BLOCKED")

            # 2. Bounded max_strikes upper bound enforcement
            with self.assertRaises(BountyParseError):
                parse_bounty_markdown(
                    f"---\nid: too-many\nmode: deliver\nmax_strikes: {MAX_BOUNTY_STRIKES + 1}\n---\n## Objective\nTest\n"
                )

            # 3. Runner failure cannot reach READY_TO_MERGE even if gate_cmd exits 0
            fail_res = create_and_run_bounty(
                repo,
                bounty_id="runner-fail-1",
                mode="deliver",
                objective="Runner fails",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="exit 1",
                proc_runner=_FakeRunner(
                    CommandResult(
                        argv=("/bin/sh", "-c", "exit 1"),
                        cwd=str(repo),
                        exit_code=1,
                        stdout="",
                        stderr="runner crashed",
                        timed_out=False,
                        killed_by_sigkill=False,
                        duration_ms=5,
                    )
                ),
            )
            self.assertFalse(fail_res["ok"])
            self.assertEqual(fail_res["bounty"]["status"], "GATE_BLOCKED")

            # 4. Runner timeout cannot reach READY_TO_MERGE
            to_res = create_and_run_bounty(
                repo,
                bounty_id="runner-timeout-1",
                mode="deliver",
                objective="Runner times out",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="sleep 10",
                proc_runner=_FakeRunner(
                    CommandResult(
                        argv=("/bin/sh", "-c", "sleep 10"),
                        cwd=str(repo),
                        exit_code=-15,
                        stdout="",
                        stderr="timed out",
                        timed_out=True,
                        killed_by_sigkill=False,
                        duration_ms=100,
                    )
                ),
            )
            self.assertFalse(to_res["ok"])
            self.assertEqual(to_res["bounty"]["status"], "GATE_BLOCKED")

            # 5. Deliver run with empty diff (no file changes) cannot reach READY_TO_MERGE
            noop_res = create_and_run_bounty(
                repo,
                bounty_id="empty-diff-1",
                mode="deliver",
                objective="No-op runner",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=home,
                runner_cmd="true",
            )
            self.assertFalse(noop_res["ok"])
            self.assertEqual(noop_res["bounty"]["status"], "GATE_BLOCKED")

    def test_frontend_mutation_reconciliation_contract(self) -> None:
        hall_src = (REPO_ROOT / "web" / "src" / "components" / "BountyHall.tsx").read_text(encoding="utf-8")
        self.assertIn("reconcileMutationResponse", hall_src)
        self.assertIn("await loadBounties({ manual: true })", hall_src)
        self.assertIn("bountyKey(id, repoPath)", hall_src)
        self.assertIn("busyIdsRef.current.has(key)", hall_src)

    def test_monotonic_tamper_floor_and_fail_closed_gates(self) -> None:
        self.assertEqual(
            merge_protected_paths([".harness/", "tests/"], []),
            (".harness/", "tests/"),
        )
        self.assertEqual(
            merge_protected_paths([".harness/", "tests/"], ["tests/", "extra.py"]),
            (".harness/", "tests/", "extra.py"),
        )

        manifest_text = (REPO_ROOT / ".harness" / "manifest.json").read_text(encoding="utf-8")
        manifest_data = json.loads(manifest_text)
        self.assertIn("tsconfig.app.json", manifest_data["fast_gate_cmd"])
        self.assertIn("tsconfig.node.json", manifest_data["fast_gate_cmd"])

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            _init_git_repo(repo)
            harness_dir = repo / ".harness"
            shutil.copy2(REPO_ROOT / ".harness" / "stage1_hook.sh", harness_dir / "stage1_hook.sh")
            shutil.copy2(REPO_ROOT / ".harness" / "merge_gate.sh", harness_dir / "merge_gate.sh")
            shutil.copy2(REPO_ROOT / ".harness" / "repo_checks.py", harness_dir / "repo_checks.py")
            (harness_dir / "stage1_hook.sh").chmod(0o755)
            (harness_dir / "merge_gate.sh").chmod(0o755)

            # load_manifest must fail on empty protected_paths
            (harness_dir / "manifest.json").write_text(
                json.dumps({"protected_paths": [], "fast_gate_cmd": "true", "merge_gate_cmd": "true"}),
                encoding="utf-8",
            )
            with self.assertRaises(ManifestError):
                load_manifest(repo)

            # stage1_hook fails closed (exit 2) when manifest protected_paths is empty
            p_empty_prot = subprocess.run(
                ["bash", str(harness_dir / "stage1_hook.sh")],
                cwd=str(repo),
                input="{}",
                text=True,
                capture_output=True,
            )
            self.assertEqual(p_empty_prot.returncode, 2, p_empty_prot.stdout + p_empty_prot.stderr)

            # Restore valid manifest and verify merge_gate enforces monotonic tamper floor even with GATE_PROTECTED_PATHS=[]
            (harness_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "protected_paths": [".harness/", "app.py"],
                        "spike_smoke_cmd": f"{sys.executable} -c 'print(1)'",
                        "fast_gate_cmd": f"{sys.executable} -c 'print(1)'",
                        "merge_gate_cmd": f"{sys.executable} -c 'print(1)'",
                    }
                ),
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "add harness"], cwd=str(repo), check=True)

            # Modify protected file app.py and try bypassing via GATE_PROTECTED_PATHS='[]'
            (repo / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
            env_bypass = dict(os.environ)
            for k in (
                "GATE_BASE_REF",
                "GATE_FAST_GATE_CMD",
                "GATE_DIAGNOSTICS_FILE",
                "GATE_REPORT_FILE",
                "BOUNTY_FILE",
                "BOUNTY_ID",
                "BOUNTY_MODE",
                "BOUNTY_STRIKE",
            ):
                env_bypass.pop(k, None)
            env_bypass["GATE_PROTECTED_PATHS"] = "[]"
            p_tamper = subprocess.run(
                ["bash", str(harness_dir / "merge_gate.sh")],
                cwd=str(repo),
                env=env_bypass,
                text=True,
                capture_output=True,
            )
            self.assertEqual(p_tamper.returncode, 10, p_tamper.stdout + p_tamper.stderr)

    def test_toctou_concurrent_merge_serialization_and_cross_process_purge_reaping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "agent_lens_home"
            _init_git_repo(repo)
            harness_dir = repo / ".harness"
            (harness_dir / "stage1_hook.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            (harness_dir / "merge_gate.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            (harness_dir / "stage1_hook.sh").chmod(0o755)
            (harness_dir / "merge_gate.sh").chmod(0o755)
            subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "add simple hooks"], cwd=str(repo), check=True)

            ledger = BountyLedger(home)
            repo_hash = compute_repo_hash(repo)
            ledger.create_bounty(
                repo_hash=repo_hash,
                repo_path=str(repo),
                bounty_id="cas-test-1",
                bounty_file=".bounties/cas-test-1.bounty.md",
                title="CAS check",
                mode="deliver",
                status="RUNNING",
                max_strikes=1,
                objective="CAS check",
                hard_invariants=(),
            )
            self.assertIsNone(
                ledger.update_bounty_if_status(
                    repo_hash,
                    "cas-test-1",
                    expected_statuses=("READY_TO_MERGE",),
                    status="MERGED",
                )
            )
            cas_ok = ledger.update_bounty_if_status(
                repo_hash,
                "cas-test-1",
                expected_statuses=("RUNNING",),
                status="READY_TO_MERGE",
            )
            self.assertIsNotNone(cas_ok)
            assert cas_ok is not None
            self.assertEqual(cas_ok["status"], "READY_TO_MERGE")

            # Concurrent merge serialization on the same READY_TO_MERGE bounty
            mod_runner = root / "mod_runner.py"
            mod_runner.write_text(
                "import pathlib\npathlib.Path('app.py').write_text('VALUE = 2\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            created = create_and_run_bounty(
                repo,
                bounty_id="race-merge-1",
                mode="deliver",
                objective="Concurrent merge serialization",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=f"{sys.executable} {mod_runner}",
            )
            self.assertTrue(created["ok"], created)
            self.assertEqual(created["bounty"]["status"], "READY_TO_MERGE")

            def _do_merge() -> dict:
                try:
                    return merge_bounty(repo, "race-merge-1", agent_lens_home=home)
                except InvalidStateError as exc:
                    return {"ok": False, "error": exc.code}

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_do_merge)
                f2 = pool.submit(_do_merge)
                r1, r2 = f1.result(), f2.result()

            winners = [r for r in (r1, r2) if r.get("ok")]
            losers = [r for r in (r1, r2) if not r.get("ok")]
            self.assertEqual(len(winners), 1, f"Expected exactly 1 winner: r1={r1}, r2={r2}")
            self.assertEqual(len(losers), 1, f"Expected exactly 1 loser: r1={r1}, r2={r2}")
            self.assertEqual(winners[0]["bounty"]["status"], "MERGED")

            # Cross-process child PGID reaping during purge_bounty MUST kill isolated child_proc
            # and MUST NEVER kill the host control-plane process (owner_pid / owner_pgrp).
            host_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                start_new_session=True,
            )
            child_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                start_new_session=True,
            )
            try:
                host_pgid = os.getpgid(host_proc.pid)
                child_pgid = os.getpgid(child_proc.pid)
                self.assertNotEqual(host_pgid, child_pgid)

                ledger2 = BountyLedger(home)
                ledger2.create_bounty(
                    repo_hash=repo_hash,
                    repo_path=str(repo),
                    bounty_id="reap-pgid-1",
                    bounty_file=".bounties/reap-pgid-1.bounty.md",
                    title="Cross-process host-safe reap test",
                    mode="deliver",
                    status="RUNNING",
                    max_strikes=1,
                    objective="Cross-process host-safe reap test",
                    hard_invariants=(),
                    owner_pid=host_proc.pid,
                )
                ledger2.update_bounty(repo_hash, "reap-pgid-1", active_pgid=child_pgid)

                purged = purge_bounty(repo, "reap-pgid-1", agent_lens_home=home)
                self.assertTrue(purged["ok"], purged)
                self.assertEqual(purged["bounty"]["status"], "PURGED")
                exit_rc = child_proc.wait(timeout=5)
                self.assertNotEqual(exit_rc, 0)
                self.assertIsNone(
                    host_proc.poll(),
                    "purge_bounty must NEVER signal owner_pid or owner_pgrp (host control plane)",
                )

                # Guard check: if active_pgid collides with owner_pgrp or caller pgrp, _safe_kill_child_pgid refuses
                self.assertFalse(
                    _safe_kill_child_pgid(
                        host_pgid,
                        owner_pid=host_proc.pid,
                        owner_pgrp=host_pgid,
                        grace_sec=0.1,
                    )
                )
                self.assertFalse(_safe_kill_child_pgid(os.getpgrp(), grace_sec=0.1))
                self.assertFalse(_safe_kill_child_pgid(1, grace_sec=0.1))

                ledger2.create_bounty(
                    repo_hash=repo_hash,
                    repo_path=str(repo),
                    bounty_id="reap-owner-guard-1",
                    bounty_file=".bounties/reap-owner-guard-1.bounty.md",
                    title="Owner pgrp guard test",
                    mode="deliver",
                    status="RUNNING",
                    max_strikes=1,
                    objective="Ensure active_pgid == owner_pgrp is never signaled",
                    hard_invariants=(),
                    owner_pid=host_proc.pid,
                )
                ledger2.update_bounty(repo_hash, "reap-owner-guard-1", active_pgid=host_pgid)
                purged_guard = purge_bounty(repo, "reap-owner-guard-1", agent_lens_home=home)
                self.assertTrue(purged_guard["ok"], purged_guard)
                self.assertEqual(purged_guard["bounty"]["status"], "PURGED")
                self.assertIsNone(
                    host_proc.poll(),
                    "purge_bounty must refuse to signal active_pgid when it matches owner_pgrp",
                )
            finally:
                for proc in (child_proc, host_proc):
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=2)

    def test_explicit_state_machine_transitions_and_ledger_enforcement(self) -> None:
        self.assertEqual(set(ALLOWED_STATUS_TRANSITIONS.keys()), set(VALID_STATUSES))
        self.assertEqual(ALLOWED_STATUS_TRANSITIONS["PURGED"], frozenset())
        self.assertEqual(ALLOWED_STATUS_TRANSITIONS["REVERTED"], frozenset())

        # Allowed edges
        for src, targets in ALLOWED_STATUS_TRANSITIONS.items():
            self.assertTrue(is_valid_status_transition(src, src, allow_same=True))
            self.assertFalse(is_valid_status_transition(src, src, allow_same=False))
            validate_status_transition(src, src, allow_same=True)
            with self.assertRaises(InvalidStateError) as same_err:
                validate_status_transition(src, src, allow_same=False)
            self.assertEqual(same_err.exception.code, "invalid_status_transition")
            for dst in targets:
                self.assertTrue(is_valid_status_transition(src, dst))
                validate_status_transition(src, dst)

        # Rejected edges and unknown statuses
        for src, dst in (
            ("PURGED", "RUNNING"),
            ("PURGED", "READY_TO_MERGE"),
            ("REVERTED", "MERGED"),
            ("REVERTED", "PURGED"),
            ("MERGED", "PURGED"),
            ("MERGED", "RUNNING"),
            ("RUNNING", "MERGED"),
            ("PENDING", "READY_TO_MERGE"),
            ("GATE_BLOCKED", "READY_TO_MERGE"),
            ("AWAITING_TRIAGE", "MERGED"),
        ):
            self.assertFalse(is_valid_status_transition(src, dst))
            with self.assertRaises(InvalidStateError) as edge_err:
                validate_status_transition(src, dst)
            self.assertEqual(edge_err.exception.code, "invalid_status_transition")
            self.assertEqual(edge_err.exception.extra.get("fromStatus"), src)
            self.assertEqual(edge_err.exception.extra.get("toStatus"), dst)

        self.assertFalse(is_valid_status_transition("UNKNOWN", "RUNNING"))
        self.assertFalse(is_valid_status_transition("RUNNING", "FAILED"))
        with self.assertRaises(InvalidStateError) as unk_err:
            validate_status_transition("RUNNING", "FAILED")
        self.assertEqual(unk_err.exception.code, "invalid_bounty_status")

        # Ledger enforcement across create_bounty, upsert_bounty, update_bounty, update_bounty_if_status, update_bounty_if_not_status
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_git_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)

            with self.assertRaises(InvalidStateError) as bad_create:
                ledger.create_bounty(
                    repo_hash=rh,
                    repo_path=str(repo),
                    bounty_id="bad-status-1",
                    bounty_file=".bounties/bad-status-1.bounty.md",
                    title="Bad status",
                    mode="deliver",
                    status="FAILED",
                    max_strikes=1,
                    objective="Should fail",
                    hard_invariants=(),
                )
            self.assertEqual(bad_create.exception.code, "invalid_bounty_status")

            upserted = ledger.upsert_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="fsm-1",
                bounty_file=".bounties/fsm-1.bounty.md",
                title="FSM test",
                mode="deliver",
                status="PENDING",
                max_strikes=1,
                objective="FSM test",
                hard_invariants=(),
                owner_pid=424242,
            )
            self.assertEqual(upserted["owner_pid"], 424242)

            # Legal: PENDING -> RUNNING -> READY_TO_MERGE -> MERGED -> REVERTED
            self.assertEqual(ledger.update_bounty(rh, "fsm-1", status="RUNNING")["status"], "RUNNING")  # type: ignore[index]

            # Illegal edge in update_bounty: RUNNING -> MERGED
            with self.assertRaises(InvalidStateError) as ill_upd:
                ledger.update_bounty(rh, "fsm-1", status="MERGED")
            self.assertEqual(ill_upd.exception.code, "invalid_status_transition")

            # Illegal edge requested via update_bounty_if_status: expected RUNNING -> MERGED raises
            with self.assertRaises(InvalidStateError) as ill_cas:
                ledger.update_bounty_if_status(rh, "fsm-1", expected_statuses=("RUNNING",), status="MERGED")
            self.assertEqual(ill_cas.exception.code, "invalid_status_transition")

            # Legal edge in update_bounty_if_not_status cannot bypass graph (RUNNING cannot become MERGED)
            self.assertIsNone(
                ledger.update_bounty_if_not_status(rh, "fsm-1", forbidden_statuses=(), status="MERGED")
            )

            self.assertEqual(ledger.update_bounty(rh, "fsm-1", status="READY_TO_MERGE")["status"], "READY_TO_MERGE")  # type: ignore[index]
            self.assertEqual(ledger.update_bounty(rh, "fsm-1", status="MERGED")["status"], "MERGED")  # type: ignore[index]

            # MERGED -> PURGED is forbidden
            with self.assertRaises(InvalidStateError):
                ledger.update_bounty(rh, "fsm-1", status="PURGED")
            self.assertIsNone(
                ledger.update_bounty_if_not_status(rh, "fsm-1", forbidden_statuses=(), status="PURGED")
            )

            self.assertEqual(ledger.update_bounty(rh, "fsm-1", status="REVERTED")["status"], "REVERTED")  # type: ignore[index]
            # REVERTED is strictly terminal
            with self.assertRaises(InvalidStateError):
                ledger.update_bounty(rh, "fsm-1", status="PURGED")
            with self.assertRaises(InvalidStateError):
                ledger.update_bounty(rh, "fsm-1", status="RUNNING")

    def test_merge_bounty_rebase_gate_does_not_hold_repo_transition_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "agent_lens_home"
            started_marker = root / "rebase_gate_started.flag"
            release_marker = root / "rebase_gate_release.flag"
            gate_script = root / "gated_rebase_check.py"
            gate_script.write_text(
                "import os, pathlib, sys, time\n"
                "cwd_name = pathlib.Path.cwd().name\n"
                f"started = pathlib.Path({str(started_marker)!r})\n"
                f"release = pathlib.Path({str(release_marker)!r})\n"
                "if cwd_name.startswith('.merge-verify-'):\n"
                "    started.write_text('started\\n', encoding='utf-8')\n"
                "    deadline = time.monotonic() + 5.0\n"
                "    while not release.is_file() and time.monotonic() < deadline:\n"
                "        time.sleep(0.02)\n"
                "    if not release.is_file():\n"
                "        sys.stderr.write('release marker timeout\\n')\n"
                "        sys.exit(1)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            _init_git_repo(repo, gate_cmd=f"{sys.executable} {gate_script}")

            mod_runner = root / "mod_runner.py"
            mod_runner.write_text(
                "import pathlib\npathlib.Path('app.py').write_text('VALUE = 42\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            created = create_and_run_bounty(
                repo,
                bounty_id="rebase-lock-free-1",
                mode="deliver",
                objective="Verify rebase merge gate runs outside repo_transition_lock",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=f"{sys.executable} {mod_runner}",
            )
            self.assertTrue(created["ok"], created)
            self.assertEqual(created["bounty"]["status"], "READY_TO_MERGE")

            # Advance target repo HEAD on an unrelated file so merge_bounty enters rebase-verify path
            (repo / "CHANGELOG.md").write_text("concurrent head move\n", encoding="utf-8")
            subprocess.run(["git", "add", "CHANGELOG.md"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "advance head"], cwd=str(repo), check=True)

            repo_hash = compute_repo_hash(repo)
            result_box: dict = {}

            def _run_merge() -> None:
                try:
                    result_box["res"] = merge_bounty(repo, "rebase-lock-free-1", agent_lens_home=home)
                except BaseException as exc:
                    result_box["exc"] = exc

            t = threading.Thread(target=_run_merge, daemon=True)
            t.start()
            try:
                deadline = time.monotonic() + 5.0
                while not started_marker.is_file() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(started_marker.is_file(), "Rebase merge gate did not start in time")

                # While rebase gate is running, repo_transition_lock MUST NOT be held
                t0 = time.monotonic()
                with repo_transition_lock(home, repo_hash):
                    acquired_in = time.monotonic() - t0
                self.assertLess(acquired_in, 0.5, f"repo_transition_lock was blocked for {acquired_in:.2f}s during rebase gate")

                # list_bounties_payload (which acquires repo_transition_lock) must also respond immediately
                payload = list_bounties_payload(repo, agent_lens_home=home)
                self.assertTrue(payload["ok"])
            finally:
                release_marker.write_text("go\n", encoding="utf-8")
                t.join(timeout=8.0)

            self.assertFalse(t.is_alive(), "merge_bounty thread did not finish")
            self.assertNotIn("exc", result_box, f"merge_bounty failed: {result_box.get('exc')!r}")
            self.assertTrue(result_box["res"]["ok"])
            self.assertEqual(result_box["res"]["bounty"]["status"], "MERGED")
            wt_dir = home / "worktrees" / repo_hash
            leftover = [p for p in wt_dir.iterdir() if p.name.startswith(".merge-verify-")] if wt_dir.exists() else []
            self.assertEqual(leftover, [], f"Leaked merge-verify worktree: {leftover}")

    def test_complete_flywheel_retirement_hygiene_and_frontend_stale_immunity(self) -> None:
        settings_src = (REPO_ROOT / "lens_data" / "settings.py").read_text(encoding="utf-8")
        self.assertNotIn("flywheel_dir", settings_src)
        self.assertNotIn("AGENT_LENS_FLYWHEEL_DIR", settings_src)

        example_cfg = (REPO_ROOT / "human" / "examples" / "settings.example.json").read_text(encoding="utf-8")
        self.assertNotIn("flywheelDir", example_cfg)

        gitignore_src = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for pat in (".bounties/", "IMPOSSIBLE.md", "*.tsbuildinfo", "web/.vite/", ".venv/", ".ruff_cache/"):
            self.assertIn(pat, gitignore_src)

        stale_targets = (
            "web/src/App.tsx",
            "web/src/components/BountyHall.tsx",
            "web/src/components/drawers/BountyLogDrawer.tsx",
            "web/src/components/ManageView.tsx",
            "web/src/components/SessionsWorkspace.tsx",
            "web/src/components/manage/SkillInstallWizard.tsx",
            "web/src/components/manage/BundleImportPanel.tsx",
            "web/src/components/manage/ManagePatchbay.tsx",
        )
        for rel in stale_targets:
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("SeqRef", text, rel)
            self.assertTrue("!== " in text or "=== " in text, rel)
            self.assertTrue("mountedRef" in text or "cancelled" in text, rel)


if __name__ == "__main__":
    unittest.main()
